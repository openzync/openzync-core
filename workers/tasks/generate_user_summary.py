"""User summary generation worker — LLM-driven profiling from conversation history.

Runs as an ARQ background task after enough new conversation data has
accumulated.  Fetches the user's episodic history, extracted facts, graph
entities, and dialog classifications, then renders the default
``user_summary`` prompt and calls the LLM to produce or refresh the user
profile summary.

Pipeline:
    1. Fetch the user's last 100 conversation episodes (chronological).
    2. Fetch extracted facts (subject-predicate-object triples).
    3. Fetch graph entities linked to the user's sessions.
    4. Fetch aggregate dialog classifications (top intents / emotions).
    5. Fetch custom instructions for the ``user_summary`` scope.
    6. Resolve the prompt template from the startup disk cache.
    7. Render the Jinja2 prompt with all gathered context (the renderer
       returns the raw template; the task renders it inline).
    8. Call the LLM backend (temperature 0.3).
    9. Persist the generated summary on the User model.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import structlog

from core.rls import release_tenant_context
from services.worker.prompt_renderer import render_prompt
from workers.tasks.base import with_retry, with_task_metrics

if TYPE_CHECKING:  # pragma: no cover — typing only
    from schemas.platform_config import PlatformConfigBase

logger = structlog.get_logger()


@with_task_metrics
@with_retry(max_retries=2, base_delay_s=5.0)
async def generate_user_summary(
    ctx: object,
    user_id: str,
    project_id: str | None = None,
    trace_id: str = "",
) -> None:
    """Generate or refresh a user profile summary from conversation history.

    Designed as an ARQ task — the ``ctx`` parameter provides a shared DB
    engine from the worker process (``ctx["db_engine"]``).  When ``ctx``
    is absent (direct invocation), a short-lived engine is created as a
    fallback.

    Pipeline:
        1. Fetch last 100 episodes, facts, entities, and classifications.
        2. Fetch custom instructions + resolve prompt template.
        3. Render the default ``user_summary`` Jinja2 prompt (v2) with the
           gathered context.
        4. Call LLM (temperature 0.3).
        5. Persist the summary on the User model via ``UserRepository.update_summary``.

    Args:
        ctx: ARQ worker context (unused — required by ARQ contract).
        user_id: UUID of the owning user (string, from ARQ).
        user_id: UUID of the user to summarise.
        project_id: Optional project UUID to scope data fetching.
        trace_id: Request trace ID for end-to-end correlation across ARQ tasks.

    Raises:
        Exception: Re-raises the last LLM or DB error after retry exhaustion
            (``on_exhaustion="raise"`` default behaviour).
    """
    if trace_id:
        structlog.contextvars.bind_contextvars(trace_id=trace_id)

    from core import rls
    from core.config import settings
    from core.db import get_async_session
    from core.platform_config import get_platform_config

    logger.info(
        "user_summary.started",
        user_id=user_id,
        trace_id=trace_id,
    )

    # ── Resolve DB engine from ARQ worker context (or create fallback) ────
    engine = ctx.get("db_engine") if isinstance(ctx, dict) else None
    if engine is None:
        from core.db import init_db_engine

        engine = init_db_engine(str(settings.DATABASE_URL), pool_size=2, max_overflow=1)
        _own_engine = True
    else:
        _own_engine = False

    session_factory = ctx.get("db_session_factory") if isinstance(ctx, dict) else None
    if session_factory is None:
        session_factory = get_async_session(engine)

    # ── 1-4. Render prompt with auto-injected context ─────────────────────
    # Resolve the graph backend BEFORE rendering — the user-entities
    # provider fails loud on a None backend (a missing backend here is a
    # wiring bug, never a steady state).  Graph-disabled users resolve to
    # None and skip entity context via the GraphBackendUnavailableError
    # path below, mirroring enrich_episode's section-2 skip.
    from core.exceptions import GraphBackendUnavailableError
    from core.llm import build_cache_config, resolve_backend
    from services.usage_service import make_sink
    from workers.backend import resolve_graph_backend

    graph_backend = None
    try:
        async with session_factory() as _backend_db:
            try:
                # The platform-config lookup behind the graph backend is an
                # user-scoped read — bind the tenant first.
                await rls.set_user_context(_backend_db, user_id)
                graph_backend = await resolve_graph_backend(
                    ctx if isinstance(ctx, dict) else {},
                    uuid.UUID(user_id),
                    _backend_db,
                )
            finally:
                await release_tenant_context(_backend_db)
    except GraphBackendUnavailableError:
        logger.error(
            "user_summary.graph_backend_unavailable",
            user_id=user_id,
        )
        raise
    if graph_backend is None:
        logger.warning(
            "user_summary.graph_disabled_entities_skipped",
            user_id=user_id,
        )
        raise GraphBackendUnavailableError(
            f"Graph disabled for user {user_id} — user summary requires "
            "entity context; refusing to render without it."
        )

    try:
        from jinja2.sandbox import (  # noqa: PLC0415 — render-only dependency
            ImmutableSandboxedEnvironment,
        )

        template_text, prompt_ctx = await render_prompt(
            "user_summary",
            user_id=user_id,
            project_id=project_id,
            graph_backend=graph_backend,
            db_session_factory=session_factory,
            return_context=True,
        )
        # S701: plain-text LLM prompt, not HTML — the sandbox, not escaping, is the
        # security control; escaping would corrupt it.
        prompt_text = (
            ImmutableSandboxedEnvironment(autoescape=False)  # noqa: S701
            .from_string(template_text)
            .render(prompt_ctx)
        )
    except Exception:
        logger.error(
            "user_summary.prompt_failed",
            user_id=user_id,
            exc_info=True,
        )
        raise

    # ── 5b. Fetch per-user config for LLM resolution ──────────────────────
    org_cfg: PlatformConfigBase | None = None
    try:
        async with session_factory() as _cfg_db:
            org_cfg = await get_platform_config(
                uuid.UUID(user_id), redis=None, db=_cfg_db
            )
    except Exception:
        logger.warning(
            "user_summary.platform_config_fetch_failed",
            user_id=user_id,
            exc_info=True,
        )

    try:
        sink = make_sink(
            session_factory,
            user_id=uuid.UUID(user_id),
            worker="user_summary",
            project_id=uuid.UUID(project_id) if project_id else None,
        )
        llm = await resolve_backend(
            config=org_cfg.to_llm_config() if org_cfg is not None else None,
            sink=sink,
        )
        response = await llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a user profiling system. Output ONLY the summary text."
                    ),
                },
                {"role": "user", "content": prompt_text},
            ],
            temperature=0.3,
            cache_config=build_cache_config(
                platform_config=org_cfg.model_dump(mode="python")
                if org_cfg is not None
                else None
            ),
            metered=True,
        )
    except Exception as exc:
        logger.error(
            "user_summary.llm_failed",
            user_id=user_id,
            error=str(exc),
        )
        raise  # Let @with_retry handle transient LLM failures

    # ── 9. Persist summary ────────────────────────────────────────────────
    from repositories.user_repository import UserRepository

    try:
        async with session_factory() as db:
            try:
                await rls.set_user_context(db, user_id)
                await UserRepository(db).update_summary(
                    user_id=uuid.UUID(user_id),
                    summary=response.content,
                )
                await db.commit()
            finally:
                await release_tenant_context(db)
    except Exception as exc:
        logger.error(
            "user_summary.persist_failed",
            user_id=user_id,
            error=str(exc),
        )
        raise  # Let @with_retry handle transient DB failures
    finally:
        if _own_engine:
            await engine.dispose()

    logger.info(
        "user_summary.completed",
        user_id=user_id,
        summary_length=len(response.content),
    )
