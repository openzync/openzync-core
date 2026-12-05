"""Single episode enrichment task — replaces 4 separate LLM calls.

This worker replaces ``classify_dialog``, ``extract_entities``, ``extract_facts``,
and ``extract_structured`` with a single LLM call that produces all outputs in
one pass.  Each enrichment section is processed independently with savepoint
isolation, so partial failures don't lose completed work.

Bitmask:
    Sets ``episodes.enrichment_status`` bits 0, 2, 4, 5, 8
    (``ENRICHMENT_ENTITIES | ENRICHMENT_FACTS | ENRICHMENT_CLASSIFICATION |
     ENRICHMENT_STRUCTURED_EXTRACTION | LLM_INVALIDATION_BIT``) on success.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any, cast

import structlog
from sqlalchemy import select

from core.exceptions import (
    EpisodeNotFoundError,
    GraphBackendUnavailableError,
    ValidationError,
)
from services.worker.prompt_renderer import (
    DataSource,
    build_enrichment_prompt,
    render_prompt,
)
from workers.tasks.base import (
    ENRICHMENT_CLASSIFICATION,
    ENRICHMENT_ENTITIES,
    ENRICHMENT_FACTS,
    ENRICHMENT_STRUCTURED_EXTRACTION,
    LLM_INVALIDATION_BIT,
    with_retry,
    with_task_metrics,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from models.fact import Fact
    from schemas.platform_config import PlatformConfigBase

logger = structlog.get_logger()


class PartialEnrichmentError(Exception):
    """Raised when one or more enrichment sections fail.

    The ``successful_bits`` attribute tracks which sections completed,
    so retries can skip already-done work.
    """

    def __init__(self, message: str, successful_bits: int = 0) -> None:
        self.successful_bits = successful_bits
        super().__init__(message)


def _is_retryable(exc: Exception) -> bool:
    """Retry everything except permanent input errors.

    A missing episode or an invalid payload will fail identically on
    every attempt — retrying burns ``@with_retry`` attempts without
    healing.  They fail fast; everything else (timeouts, pool pressure,
    transient LLM errors) is retried.
    """
    return not isinstance(exc, (EpisodeNotFoundError, ValidationError))


async def _resolve_existing_fact_refs(
    db: AsyncSession, existing_facts: list[dict[str, object]]
) -> dict[str, Fact]:
    """Map prompt E-references to the Fact rows the LLM was shown.

    The render context's ``existing_facts`` dicts (from
    :meth:`FactRepository.list_by_session`) carry the row ids; a single
    query avoids N+1 and returns real ORM rows for the invalidation
    service (which reads ``valid_to``/entity columns off the ORM objects).

    Args:
        db: Active session, RLS-scoped to the user.
        existing_facts: The exact list rendered into the prompt's
            EXISTING FACTS table, in table order.

    Returns:
        ``{"E<1-based index>": Fact}`` for every rendered table row.

    Raises:
        RuntimeError: If a rendered row is missing from the DB — a
            data-integrity anomaly that must not be silently skipped.
    """
    from models.fact import Fact  # noqa: PLC0415 — lazy import

    ids: set[uuid.UUID] = set()
    for fact_dict in existing_facts:
        raw = fact_dict.get("id")
        if raw is None:
            continue
        try:
            ids.add(uuid.UUID(str(raw)))
        except (ValueError, AttributeError, TypeError):
            # Malformed id must not poison the whole task — skip and warn.
            logger.warning(
                "enrich_episode.malformed_fact_id_skipped",
                raw_id=str(raw)[:64],
            )
    if not ids:
        return {}

    result = await db.execute(select(Fact).where(Fact.id.in_(ids)))
    by_id = {fact.id: fact for fact in result.scalars().all()}

    ref_to_fact: dict[str, Fact] = {}
    for index, fact_dict in enumerate(existing_facts, start=1):
        fact_id = uuid.UUID(str(fact_dict["id"]))
        fact_row = by_id.get(fact_id)
        if fact_row is None:
            raise RuntimeError(
                f"existing fact {fact_id} rendered as E{index} "
                "disappeared before invalidation"
            )
        ref_to_fact[f"E{index}"] = fact_row
    return ref_to_fact


async def _emit_enrichment_webhooks(
    session_factory: Any,
    caller_session: Any,
    user_id: str,
    episode_id: str,
    events: list[tuple[str, dict[str, Any]]],
) -> None:
    """Emit collected enrichment webhooks on a fresh tenant-bound session.

    Mirrors ``PostCommitEffectsMixin._make_webhook_effect``: the endpoint
    lookup inside ``WebhookService.emit`` is RLS-scoped, so the fresh
    session (same bind, from the worker's session factory) is bound to
    the emitting user via ``rls.init_context`` before emitting —
    otherwise the lookup silently matches zero rows.  ``emit`` itself
    never raises (existing contract); fan-out failures are logged and
    counted inside it.

    The WHOLE wrapper (session checkout, RLS bind, UUID parse, commit)
    is guarded: those steps sit outside ``emit``'s never-raises
    contract, and a failure there must never fail/retry the task — the
    enrichment rows are already committed, and a retry would re-enter
    as already-done and silently lose the events.  Failures are logged
    loudly with episode/user context and swallowed (best-effort
    post-commit fan-out, same contract as ``emit``).

    Args:
        session_factory: Worker session factory for a fresh session.
        caller_session: The task's own session, already committed. The
            fan-out commit below applies only to a session this wrapper
            opened itself — production ``async_sessionmaker`` factories
            always return a fresh session, so the identity guard is
            inert in deployment and only keeps a singleton factory's
            transaction boundary caller-owned.
        user_id: Tenant scope (webhook recipients).
        episode_id: Episode being enriched (failure log context).
        events: ``(event_type, payload)`` pairs collected during the run,
            one per created row, in section order.
    """
    try:
        from core import rls  # noqa: PLC0415 — lazy import
        from repositories.webhook_repository import (  # noqa: PLC0415
            WebhookRepository,
        )
        from services.webhook_service import WebhookService  # noqa: PLC0415

        target_user_id = uuid.UUID(user_id)
        async with session_factory() as fresh:
            await rls.init_context(fresh, str(user_id))
            service = WebhookService(repo=WebhookRepository(fresh))
            for event_type, payload in events:
                await service.emit(
                    user_id=target_user_id,
                    event_type=event_type,
                    payload=payload,
                )
            # ``emit`` may backfill a NULL signing secret via a
            # flush-only repo write — commit so it persists instead of
            # rolling back when the fresh session closes uncommitted.
            if fresh is not caller_session:
                await fresh.commit()
    except Exception:
        logger.exception(
            "enrich_episode.webhook_emit_failed",
            episode_id=episode_id,
            user_id=str(user_id),
        )


@with_task_metrics
@with_retry(max_retries=3, base_delay_s=2.0, is_retryable=_is_retryable)
async def enrich_episode(
    ctx: object,
    episode_id: str,
    user_id: str,
    project_id: str,
    content: str | None = None,
    session_id: str | None = None,
    trace_id: str = "",
    metadata: dict | None = None,
    role: str = "user",
    enrichments: dict | None = None,
    enrichment_gate: dict | None = None,
) -> None:
    """Single enrichment pass: classify + extract entities/facts/structured.

    Pipeline:
        1. Open session, set RLS context.
        2. Check idempotency — skip if all 5 LLM bits already set.
        3. Resolve ``user_id`` from the episode record.
        4. Render the default ``enrich_episode`` prompt
           (``enrich_episode_v2.jinja2``) with auto-injected
           context (entities, facts, schemas, history, …).
        5. Resolve LLM backend from platform config.
        6. Single LLM call with ``CombinedLLMOutput`` as ``response_model``.
        7. Process each enrichment section in an independent savepoint:
           - Classification  (bit 4)
           - Entities        (bit 0)
           - Facts           (bit 2) + LLM-driven invalidations (bit 8)
           - Structured      (bit 5)
        8. Commit all successful savepoints.
        9. Raise ``PartialEnrichmentError`` if any section failed.

    Each section is independently rolled back on failure, so completed
    sections are never lost.  On ``PartialEnrichmentError`` the ARQ retry
    mechanism re-runs; the idempotency check at the top skips already-set
    bits.

    Args:
        ctx: ARQ worker context (``db_session_factory``, ``redis``).
        episode_id: UUID of the source episode (string, from ARQ).
        user_id: UUID of the owning user.
        project_id: UUID of the project for project scoping.
        content: Legacy payload from older enqueues — ignored.  Text is
            always loaded from the episode row (``episode_id``-only jobs).
        session_id: UUID of the session (for FK and context assembly).
        trace_id: Request trace ID for end-to-end correlation.
        metadata: Optional metadata dict from the episode.
        role: Message role (default ``"user"``; passed for compatibility
            with the memory service enqueue but not used internally).
        enrichments: Effective per-episode toggles forwarded from ingest
            (``None`` on old jobs → all-ON). Disabled LLM sections are
            mark-skipped, never run.
        enrichment_gate: Effective gate config forwarded from ingest
            (``None`` on old jobs → gate-off). When ON, low-signal
            episodes stamp the LLM bits via the mark-skipped path and
            return without the LLM call.

    Raises:
        EpisodeNotFoundError: If the episode does not exist.
        PartialEnrichmentError: If one or more sections failed after
            retry exhaustion (carries ``successful_bits`` for partial retry).
        Exception: Re-raises the last unexpected error after retry exhaustion.
    """
    if trace_id:
        structlog.contextvars.bind_contextvars(trace_id=trace_id)

    # Effective toggles for this episode — resolved at ingest
    # (system < org < request param) and forwarded in the ARQ payload.
    # Old jobs without the field default to all-ON.
    from core.enrichment_config import ENRICHMENT_KEY_BITS, all_enabled

    enabled: dict[str, bool] = dict(all_enabled())
    if isinstance(enrichments, dict):
        unknown = set(enrichments) - set(ENRICHMENT_KEY_BITS)
        if unknown:
            raise ValidationError(
                f"Unknown enrichment keys: {sorted(unknown)}. "
                f"Expected a subset of: {sorted(ENRICHMENT_KEY_BITS)}."
            )
        for key, value in enrichments.items():
            if not isinstance(value, bool):
                raise ValidationError(
                    f"Enrichment toggle {key!r} must be a boolean, "
                    f"got {type(value).__name__}."
                )
            enabled[key] = value

    # Lazy imports — ARQ workers run in a separate process.
    from core import rls
    from core.config import settings
    from core.db import get_async_session
    from core.llm import build_cache_config, resolve_backend
    from core.platform_config import get_platform_config
    from repositories.entity_repository import EntityRepository
    from repositories.episode_blob_repository import EpisodeBlobRepository
    from repositories.episode_repository import EpisodeRepository
    from repositories.fact_repository import FactRepository
    from repositories.project_repository import ProjectRepository
    from schemas.llm_outputs import (
        CombinedLLMOutput,
        EntityExtractionOutput,
        FactExtractionOutput,
    )
    from services.usage_service import make_sink
    from workers.backend import resolve_graph_backend
    from workers.tasks.classify_dialog import process_classification_output
    from workers.tasks.extract_entities import process_entities_output
    from workers.tasks.extract_facts import process_facts_output
    from workers.tasks.extract_structured import process_structured_output

    metadata = metadata or {}

    log = logger.bind(
        episode_id=episode_id,
        user_id=user_id,
        project_id=project_id,
        trace_id=trace_id,
    )

    # ── Resolve DB engine ─────────────────────────────────────────────────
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

    arq_redis = ctx.get("redis") if isinstance(ctx, dict) else None

    try:
        async with session_factory() as db:
            # ── 1-2. Set RLS context + idempotency check ─────────────────
            # The binding is remembered by the session, so the commit at the
            # end of the task re-applies it — a bare ``set_config`` would
            # leave the session un-tenanted after that commit.
            await rls.set_user_context(db, user_id)

            episode_repo = EpisodeRepository(db)
            # Lock-free read: the gate infer below is CPU-bound, so the
            # row lock is only taken later on the gate-skip stamp path.
            episode = await episode_repo.get_by_id(uuid.UUID(episode_id))
            if episode is None:
                raise EpisodeNotFoundError(
                    message=f"Episode {episode_id} not found for enrichment.",
                    detail={"episode_id": episode_id},
                )

            llm_bits = (
                ENRICHMENT_ENTITIES
                | ENRICHMENT_FACTS
                | ENRICHMENT_CLASSIFICATION
                | ENRICHMENT_STRUCTURED_EXTRACTION
                | LLM_INVALIDATION_BIT
            )
            if (episode.enrichment_status & llm_bits) == llm_bits:
                log.info("enrich_episode.already_done")
                return

            # ── 2b. Archived-project guard: pause-and-resume ────────────
            # Fail-closed (missing row counts as archived). Early return
            # sets no bits, so un-archiving resumes via reconcile or retry.
            if await ProjectRepository(db).is_archived(
                uuid.UUID(user_id), uuid.UUID(project_id)
            ):
                log.info(
                    "enrich_episode.project_archived_skipping",
                    episode_id=episode_id,
                    user_id=user_id,
                    project_id=project_id,
                )
                return

            user_id: str = str(episode.user_id)

            # ── 2c. Mark-skipped: stamp bits for disabled LLM sections ──
            # Disabled work is never run, but its bit is still set so the
            # episode reads as fully enriched to reconcile/monitoring.
            # The in-memory status is updated too so the section guards
            # below (and the LLM-need check) skip naturally.
            for _key, _bit in (
                ("entities", ENRICHMENT_ENTITIES),
                ("facts", ENRICHMENT_FACTS),
                ("classification", ENRICHMENT_CLASSIFICATION),
                ("structured", ENRICHMENT_STRUCTURED_EXTRACTION),
                ("llm_invalidation", LLM_INVALIDATION_BIT),
            ):
                if not enabled.get(_key, True) and not (
                    episode.enrichment_status & _bit
                ):
                    await episode_repo.apply_enrichment_bits(
                        uuid.UUID(episode_id), _bit
                    )
                    # Explicit async refresh — plain access of an expired
                    # attr raises MissingGreenlet on AsyncSession.
                    await db.refresh(episode, ["enrichment_status"])
                    log.info(
                        "enrich_episode.enrichment_skipped",
                        section=_key,
                        episode_id=episode_id,
                    )

            # All LLM sections done or disabled — persist the
            # mark-skipped bits and return without an LLM call.
            if (episode.enrichment_status & llm_bits) == llm_bits:
                await db.commit()
                log.info("enrich_episode.all_skipped_or_done")
                return

            # ── 2d. In-process enrichment gate (MiniLM should_enrich signal) ────
            # When the gate resolves ON (system.enabled AND org is not
            # False), score the episode text in-process.  A score below
            # threshold means low-signal — stamp the LLM
            # bits via the same mark-skipped path as disabled toggles and
            # return without the LLM call.  High scores enrich normally.
            # Embed + link still run as
            # their own ARQ tasks.  Old jobs (no gate field) default off.
            # The payload is parsed defensively — a poisoned value fails
            # open (gate off), never into an ARQ retry loop.  Scoring
            # itself never raises (fail-open inside ``core.enrichment_gate``).
            from core.enrichment_gate import (
                DEFAULT_MODEL,
                DEFAULT_THRESHOLD,
                should_skip,
            )

            gate_on = False
            gate_threshold = DEFAULT_THRESHOLD
            gate_model = DEFAULT_MODEL
            if isinstance(enrichment_gate, dict):
                gate_on = enrichment_gate.get("enabled") is True
                raw_threshold = enrichment_gate.get("threshold", DEFAULT_THRESHOLD)
                if (
                    isinstance(raw_threshold, (int, float))
                    and not isinstance(raw_threshold, bool)
                    and 0.0 <= raw_threshold <= 1.0
                ):
                    gate_threshold = float(raw_threshold)
                raw_model = enrichment_gate.get("model", DEFAULT_MODEL)
                if isinstance(raw_model, str) and raw_model.strip():
                    gate_model = raw_model
            if gate_on:
                gate_skip, gate_score = await should_skip(
                    episode.content,
                    threshold=gate_threshold,
                    model=gate_model,
                )
                # skipped=True means low-signal (score below threshold).
                log.info(
                    "enrich_episode.enrichment_gate",
                    score=round(gate_score, 6),
                    threshold=gate_threshold,
                    skipped=gate_skip,
                )
                if gate_skip:
                    # Lock only now that infer is done, then re-verify: a
                    # concurrent worker may have stamped bits (or finished
                    # the episode) while infer was running — stamp only
                    # bits that are still unset.
                    locked = await episode_repo.get_by_id_for_update(
                        uuid.UUID(episode_id)
                    )
                    if locked is None:
                        raise EpisodeNotFoundError(
                            message=f"Episode {episode_id} not found for enrichment.",
                            detail={"episode_id": episode_id},
                        )
                    if (locked.enrichment_status & llm_bits) != llm_bits:
                        for _key, _bit in (
                            ("entities", ENRICHMENT_ENTITIES),
                            ("facts", ENRICHMENT_FACTS),
                            ("classification", ENRICHMENT_CLASSIFICATION),
                            ("structured", ENRICHMENT_STRUCTURED_EXTRACTION),
                            ("llm_invalidation", LLM_INVALIDATION_BIT),
                        ):
                            if not (locked.enrichment_status & _bit):
                                await episode_repo.apply_enrichment_bits(
                                    uuid.UUID(episode_id), _bit
                                )
                                # Explicit async refresh — the next loop
                                # iteration re-reads locked.enrichment_status.
                                await db.refresh(locked, ["enrichment_status"])
                                log.info(
                                    "enrich_episode.enrichment_skipped",
                                    section=_key,
                                    episode_id=episode_id,
                                    reason="gate",
                                )
                        log.info("enrich_episode.gate_skipped")
                    else:
                        log.info("enrich_episode.already_done")
                    await db.commit()
                    return

            # ── 2c. Resolve graph backend BEFORE render — the
            # SESSION_ENTITIES provider needs it for known_entities;
            # without it render silently injects [].  Same fail-loud
            # contract as §6b: configured-but-unresolvable raises,
            # disabled (None) renders with empty known_entities.
            graph_backend = None
            try:
                graph_backend = await resolve_graph_backend(
                    ctx if isinstance(ctx, dict) else {},
                    uuid.UUID(user_id),
                    db,
                )
            except GraphBackendUnavailableError:
                log.error(
                    "enrich_episode.graph_backend_unavailable",
                    user_id=user_id,
                    episode_id=episode_id,
                )
                raise
            except Exception:
                log.error(
                    "enrich_episode.graph_backend_resolve_failed",
                    user_id=user_id,
                    episode_id=episode_id,
                    exc_info=True,
                )
                raise

            # ── 3. Render prompt with auto-injected context ──────────────
            # Cost-aware: disabled toggles skip their DB providers (no
            # context tokens, no provider reads) and hide their OUTPUT
            # SCHEMA sections via include_* flags (no output tokens).
            # Always kept: EPISODE_CONTENT, SESSION_RECENT_HISTORY,
            # EPISODE_METADATA. SIMILAR_EPISODES only pays off when
            # entities or facts need it. Invalidation-off skips no
            # source (facts still need SESSION_FACTS) — only the
            # INVALIDATIONS block is hidden.
            # note: no RELATED_FACTS DataSource exists — the related_facts
            # context key is produced by the SIMILAR_FACTS provider.
            skip_sources: set[DataSource] = set()
            if not enabled.get("entities", True):
                skip_sources |= {
                    DataSource.SESSION_ENTITIES,
                    DataSource.ORG_ENTITY_TYPES,
                }
            if not enabled.get("facts", True):
                skip_sources |= {
                    DataSource.SESSION_FACTS,
                    DataSource.SIMILAR_FACTS,
                }
            if not enabled.get("structured", True):
                skip_sources.add(DataSource.ORG_STRUCTURED_SCHEMAS)
            if not enabled.get("classification", True):
                skip_sources.add(DataSource.ORG_CLASSIFICATION_LABELS)
            if not (enabled.get("entities", True) or enabled.get("facts", True)):
                skip_sources.add(DataSource.SIMILAR_EPISODES)
            try:
                system_prompt, prompt_ctx = await render_prompt(
                    "enrich_episode",
                    user_id=user_id,
                    episode_id=episode_id,
                    session_id=session_id,
                    project_id=project_id,
                    graph_backend=graph_backend,
                    db_session_factory=session_factory,
                    return_context=True,
                    skip_sources=skip_sources,
                    metadata=metadata,
                )
                prompt = build_enrichment_prompt(
                    system_prompt,
                    prompt_ctx,
                    include_classification=enabled.get("classification", True),
                    include_entities=enabled.get("entities", True),
                    include_facts=enabled.get("facts", True),
                    include_structured=enabled.get("structured", True),
                    include_invalidations=enabled.get("llm_invalidation", True),
                )
            except Exception:
                log.exception("enrich_episode.prompt_render_failed")
                raise

            blob_count: int = 0
            # ── 3b. Append blob extracted text to prompt (best-effort) ──
            try:
                blob_repo = EpisodeBlobRepository(db)
                blobs = await blob_repo.get_by_episode(uuid.UUID(episode_id))
                blob_texts = [b for b in blobs if b.extracted_text]
                if blob_texts:
                    blob_parts: list[str] = ["\n\n## ATTACHED FILE CONTENTS\n"]
                    for b in blob_texts:
                        blob_parts.append(
                            f"### {b.file_name} ({b.mime_type})\n{b.extracted_text}\n"
                        )
                    prompt += "".join(blob_parts)
                    blob_count = len(blob_texts)
                    log.info(
                        "enrich_episode.blob_text_appended",
                        extra={
                            "blob_count": blob_count,
                            "total_blobs": len(blobs),
                        },
                    )
            except Exception:
                # Non-critical: blob text is optional context.
                # If loading blob records or extracted_text hasn't been
                # populated yet, enrichment proceeds with just the
                # conversation text.
                log.warning(
                    "enrich_episode.blob_text_fetch_failed",
                    exc_info=True,
                )

            # ── 4. Fetch per-user config ────────────────────────
            org_cfg: PlatformConfigBase | None = None
            try:
                org_cfg = await get_platform_config(
                    uuid.UUID(user_id), redis=None, db=db
                )
            except Exception:
                # No silent default fallback: enriching under the wrong
                # model/policy silently misroutes cost attribution and
                # quality.  Fail loud so ARQ retries with the real config.
                log.error(
                    "enrich_episode.platform_config_fetch_failed",
                    exc_info=True,
                )
                raise

            # ── 5. Single LLM call ──────────────────────────────────────
            disabled_keys = frozenset(k for k, v in enabled.items() if not v)
            log.info(
                "enrich_episode.llm_call_start",
                enabled_sections=sorted(k for k, v in enabled.items() if v),
            )
            try:
                sink = make_sink(
                    db,
                    user_id=uuid.UUID(user_id),
                    worker="enrich_episode",
                    project_id=uuid.UUID(project_id),
                    episode_id=uuid.UUID(episode_id),
                    session_id=uuid.UUID(session_id) if session_id else None,
                )
                llm = await resolve_backend(
                    config=org_cfg.to_llm_config() if org_cfg is not None else None,
                    sink=sink,
                )
                response = await llm.chat(
                    [
                        {
                            "role": "system",
                            "content": "You are an episode enrichment system.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    response_model=CombinedLLMOutput,
                    temperature=0.0,
                    max_tokens=8192,
                    cache_config=build_cache_config(
                        platform_config=org_cfg.model_dump(mode="python")
                        if org_cfg is not None
                        else None
                    ),
                    metered=True,
                    validation_context={"disabled": disabled_keys},
                )
            except Exception:
                log.exception("enrich_episode.llm_call_failed")
                raise

            # chat() was called with response_model=CombinedLLMOutput, so a
            # successful call guarantees validated_data is a CombinedLLMOutput.
            parsed = cast("CombinedLLMOutput", response.validated_data)
            log.info(
                "enrich_episode.llm_call_done",
                has_classification=(
                    parsed.classification.intent is not None
                    or parsed.classification.emotion is not None
                ),
                entity_count=len(parsed.entities),
                relationship_count=len(parsed.relationships),
                fact_count=len(parsed.facts),
                structured_count=len(parsed.structured_extractions),
                blob_count=blob_count,
            )

            # ── LLM-driven fact invalidation gate ───────────────────────
            # Default ON; the user opts out with ``llm_fact_invalidation_enabled:
            # false``.  The single LLM call above succeeding is the availability
            # gate — resolve_backend raises without an user-level llm_backend,
            # so a completed call means an LLM is actually configured.
            invalidation_enabled = (
                org_cfg is not None
                and org_cfg.llm_fact_invalidation_enabled is not False
            ) and enabled.get("llm_invalidation", True)

            # ── 6b. Graph backend (resolved pre-render in §2c, reused) ──
            # No Postgres fallback here: a disabled org ("none" / no config)
            # resolves to None → entities section skips persistence but still
            # sets the bit; a configured-but-unavailable backend raised in
            # §2c and fails the task via ARQ retry so the bit is never set
            # without entities actually being persisted.

            # Build shared repos
            entity_repo = (
                EntityRepository(db=db, graph_backend=graph_backend)
                if graph_backend
                else None
            )
            fact_repo = FactRepository(db)

            # Pre-fetch context from prompt data sources
            entity_types: list[str] = prompt_ctx.get("entity_types", [])
            known_entities: list[dict] = prompt_ctx.get("known_entities", [])
            existing_facts: list[dict] = prompt_ctx.get("existing_facts", [])
            schemas: list[dict] = prompt_ctx.get("schemas", [])

            # Track errors per section + accumulated bits for partial-retry
            errors: list[str] = []
            set_bits = 0

            # ── Webhook emits collected per section ─────────────────────
            # One (event_type, payload) per row actually created in THIS
            # run, appended only after that section's savepoint releases
            # and fired after the outer commit (below) — mid-transaction
            # emits would claim events for work a rollback can still
            # undo. Sections skipped by an already-set bit (idempotent
            # retry) collect nothing.
            from core.events import EventType

            pending_events: list[tuple[str, dict[str, Any]]] = []
            episode_session_id = str(episode.session_id)

            # ── SECTION 1: Classification (bit 4) ────────────────────────
            if not (episode.enrichment_status & ENRICHMENT_CLASSIFICATION):
                try:
                    async with db.begin_nested():
                        classification_created = await process_classification_output(
                            db=db,
                            user_id=user_id,
                            episode_id=episode_id,
                            project_id=project_id,
                            parsed=parsed.classification,
                            validation_sets=None,
                            episode_repo=episode_repo,
                        )
                    set_bits |= ENRICHMENT_CLASSIFICATION
                    if isinstance(classification_created, dict) and (
                        classification_created.get("classification_id")
                    ):
                        pending_events.append(
                            (
                                EventType.CLASSIFICATION_CREATED,
                                {
                                    "classification_id": classification_created.get(
                                        "classification_id"
                                    ),
                                    "intent": classification_created.get("intent"),
                                    "emotion": classification_created.get("emotion"),
                                    "valence": classification_created.get("valence"),
                                    "arousal": classification_created.get("arousal"),
                                    "confidence": classification_created.get(
                                        "confidence"
                                    ),
                                    "episode_id": episode_id,
                                    "session_id": episode_session_id,
                                    "project_id": project_id,
                                    "user_id": user_id,
                                },
                            )
                        )
                    log.info("enrich_episode.classification_done")
                except Exception:
                    log.exception("enrich_episode.classification_failed")
                    errors.append("classification")
            else:
                set_bits |= ENRICHMENT_CLASSIFICATION

            # ── SECTION 2: Entities (bit 0) ──────────────────────────────
            entity_name_map: Any = {}
            if not (episode.enrichment_status & ENRICHMENT_ENTITIES):
                try:
                    async with db.begin_nested():
                        if entity_repo is not None and graph_backend is not None:
                            entity_name_map = await process_entities_output(
                                db=db,
                                graph_backend=graph_backend,
                                entity_repo=entity_repo,
                                episode_repo=episode_repo,
                                user_id=user_id,
                                episode_id=episode_id,
                                project_id=project_id,
                                parsed=EntityExtractionOutput(
                                    entities=parsed.entities,
                                    relationships=parsed.relationships,
                                ),
                                entity_types=entity_types,
                            )
                            # Merge newly created entities into known_entities
                            # so the facts section can resolve against them.
                            known_names: set[str] = {
                                e.get("name", "").lower()
                                for e in known_entities
                                if e.get("name")
                            }
                            for ename, eid in entity_name_map.items():
                                if ename.lower() not in known_names:
                                    known_entities.append({"name": ename, "id": eid})
                        else:
                            # Graph disabled for this user — nothing was
                            # persisted to a graph.  The bit is still set so
                            # the episode is not re-enriched; entities can be
                            # back-filled later once a backend exists.
                            log.info(
                                "enrich_episode.graph_disabled_entities_skipped",
                                entity_count=len(parsed.entities),
                            )
                    set_bits |= ENRICHMENT_ENTITIES
                    # EntityNameMap carries created/updated actions + the
                    # edges materialised this run (plain dicts from older
                    # doubles carry neither — getattr yields no events).
                    for entity_event in getattr(entity_name_map, "entity_events", []):
                        if not isinstance(entity_event, dict):
                            continue
                        action = entity_event.get("action")
                        if action not in ("created", "updated"):
                            continue
                        pending_events.append(
                            (
                                EventType.GRAPH_ENTITY_CREATED
                                if action == "created"
                                else EventType.GRAPH_ENTITY_UPDATED,
                                {
                                    "entity_id": entity_event.get("entity_id"),
                                    "name": entity_event.get("name"),
                                    "type": entity_event.get("type"),
                                    "episode_id": episode_id,
                                    "session_id": episode_session_id,
                                    "project_id": project_id,
                                    "user_id": user_id,
                                },
                            )
                        )
                    for edge_event in getattr(entity_name_map, "edge_events", []):
                        if not isinstance(edge_event, dict):
                            continue
                        pending_events.append(
                            (
                                EventType.GRAPH_EDGE_CREATED,
                                {
                                    "edge_id": edge_event.get("edge_id"),
                                    "subject": edge_event.get("subject"),
                                    "predicate": edge_event.get("predicate"),
                                    "object": edge_event.get("object"),
                                    "type": edge_event.get("type"),
                                    "source_id": edge_event.get("source_id"),
                                    "target_id": edge_event.get("target_id"),
                                    "episode_id": episode_id,
                                    "session_id": episode_session_id,
                                    "project_id": project_id,
                                    "user_id": user_id,
                                },
                            )
                        )
                    log.info("enrich_episode.entities_done")
                except Exception:
                    log.exception("enrich_episode.entities_failed")
                    errors.append("entities")
            else:
                set_bits |= ENRICHMENT_ENTITIES

            # ── SECTION 3: Facts (bit 2) + LLM invalidations (bit 8) ────
            # Runs only when ``facts`` is enabled (disabled sections were
            # mark-skipped above, so this guard also gates the embed_fact
            # chaining inside ``process_facts_output``).
            if not (episode.enrichment_status & ENRICHMENT_FACTS):
                try:
                    async with db.begin_nested():
                        facts_result = await process_facts_output(
                            db=db,
                            graph_backend=graph_backend,
                            entity_repo=entity_repo,
                            fact_repo=fact_repo,
                            episode_repo=episode_repo,
                            user_id=user_id,
                            episode_id=episode_id,
                            project_id=project_id,
                            session_id=session_id or "",
                            trace_id=trace_id,
                            parsed=FactExtractionOutput(
                                facts=parsed.facts,
                            ),
                            known_entities=known_entities,
                            existing_facts=existing_facts,
                            arq_redis=arq_redis,
                            return_slot_map=True,
                        )
                        slot_map: dict[int, Fact | None]
                        if isinstance(facts_result, tuple):
                            _, slot_map = facts_result
                        else:
                            # Legacy test doubles return the plain id list.
                            slot_map = {}

                        # ── LLM-driven fact invalidations — inside the same
                        # savepoint as the facts they depend on, so a failure
                        # rolls back the persisted facts AND the invalidations
                        # together.
                        invalidations = (
                            parsed.invalidations
                            if isinstance(parsed.invalidations, list)
                            else []
                        )
                        if invalidation_enabled and invalidations:
                            from repositories.webhook_repository import (
                                WebhookRepository,
                            )
                            from services.cache_service import CacheService
                            from services.fact_invalidation_service import (
                                PURGE_ONLY_CACHE_TTL,
                                FactInvalidationService,
                            )
                            from services.graph_edge_sync_service import (
                                GraphEdgeSyncService,
                            )
                            from services.webhook_service import WebhookService

                            ref_to_fact = await _resolve_existing_fact_refs(
                                db, existing_facts
                            )
                            # Every output slot gets an entry — None when the
                            # slot's fact wasn't actually inserted (filtered,
                            # deduplicated, or skipped by the conflict scan),
                            # so a pure retraction never KeyErrors on lookup.
                            successor_by_ref = {
                                f"N{i}": slot_map.get(i)
                                for i in range(1, len(parsed.facts) + 1)
                            }
                            invalidation_svc = FactInvalidationService(
                                db=db,
                                fact_repo=fact_repo,
                                # LLM invalidations from the worker must
                                # emit FACT_INVALIDATED post-commit like
                                # the API path; without a webhook service
                                # the queued effects are dropped.
                                webhook_service=WebhookService(
                                    repo=WebhookRepository(db)
                                ),
                                cache_service=(
                                    CacheService(
                                        arq_redis, default_ttl=PURGE_ONLY_CACHE_TTL
                                    )
                                    if arq_redis is not None
                                    else None
                                ),
                                graph_sync=(
                                    GraphEdgeSyncService(backends=[graph_backend])
                                    if graph_backend is not None
                                    else None
                                ),
                            )
                            invalidation_result = (
                                await invalidation_svc.apply_llm_invalidations(
                                    user_id=uuid.UUID(user_id),
                                    project_id=uuid.UUID(project_id),
                                    invalidations=[
                                        inv.model_dump() for inv in invalidations
                                    ],
                                    ref_to_fact=ref_to_fact,
                                    successor_by_ref=successor_by_ref,
                                )
                            )
                            log.info(
                                "enrich_episode.invalidations_applied",
                                closed_count=invalidation_result.closed_count,
                                skipped_count=invalidation_result.skipped_count,
                            )

                        # Invalidation bit — stamped unconditionally: an
                        # episode whose facts are persisted and invalidation
                        # assessed (or skipped because disabled / no
                        # invalidations) must not re-enrich.
                        await episode_repo.apply_enrichment_bits(
                            uuid.UUID(episode_id), LLM_INVALIDATION_BIT
                        )
                    set_bits |= ENRICHMENT_FACTS | LLM_INVALIDATION_BIT
                    # facts_result[0] is the created-fact list (slot-map
                    # mode); plain-list legacy doubles carry no rows to
                    # describe, so they collect nothing.
                    if isinstance(facts_result, tuple) and isinstance(
                        facts_result[0], list
                    ):
                        for fact_row in facts_result[0]:
                            fact_id = getattr(fact_row, "id", None)
                            if fact_id is None:
                                continue
                            pending_events.append(
                                (
                                    EventType.FACT_EXTRACTED,
                                    {
                                        "fact_id": str(fact_id),
                                        "subject": str(
                                            getattr(fact_row, "subject", "") or ""
                                        ),
                                        "predicate": str(
                                            getattr(fact_row, "predicate", "") or ""
                                        ),
                                        "object": str(
                                            getattr(fact_row, "object", "") or ""
                                        ),
                                        "content": str(
                                            getattr(fact_row, "content", "") or ""
                                        ),
                                        "source_episode_id": str(
                                            getattr(fact_row, "source_episode_id", None)
                                            or episode_id
                                        ),
                                        "episode_id": episode_id,
                                        "session_id": episode_session_id,
                                        "project_id": project_id,
                                        "user_id": user_id,
                                    },
                                )
                            )
                    log.info("enrich_episode.facts_done")
                except Exception:
                    log.exception("enrich_episode.facts_failed")
                    errors.append("facts")
            else:
                set_bits |= ENRICHMENT_FACTS
                # Pre-invalidation episodes carry bit 2 but not bit 8 —
                # stamp bit 8 so the top-level check stops re-running the
                # LLM.  There is no stored LLM output to invalidate against
                # retroactively, so the bit is marked assessed.
                if not (episode.enrichment_status & LLM_INVALIDATION_BIT):
                    await episode_repo.apply_enrichment_bits(
                        uuid.UUID(episode_id), LLM_INVALIDATION_BIT
                    )
                    set_bits |= LLM_INVALIDATION_BIT

            # ── SECTION 4: Structured Extraction (bit 5) ─────────────────
            if not (episode.enrichment_status & ENRICHMENT_STRUCTURED_EXTRACTION):
                try:
                    async with db.begin_nested():
                        structured_created = await process_structured_output(
                            db=db,
                            user_id=user_id,
                            episode_id=episode_id,
                            project_id=project_id,
                            session_id=session_id or "",
                            parsed=parsed.structured_extractions,
                            schemas=schemas,
                            episode_repo=episode_repo,
                        )
                    set_bits |= ENRICHMENT_STRUCTURED_EXTRACTION
                    if isinstance(structured_created, list):
                        for created_row in structured_created:
                            if not isinstance(created_row, dict):
                                continue
                            pending_events.append(
                                (
                                    EventType.EXTRACTION_CREATED,
                                    {
                                        "extraction_id": created_row.get(
                                            "extraction_id"
                                        ),
                                        "schema_id": created_row.get("schema_id"),
                                        "schema_name": created_row.get(
                                            "schema_name"
                                        ),
                                        "episode_id": episode_id,
                                        "session_id": episode_session_id,
                                        "project_id": project_id,
                                        "user_id": user_id,
                                    },
                                )
                            )
                    log.info("enrich_episode.structured_done")
                except Exception:
                    log.exception("enrich_episode.structured_failed")
                    errors.append("structured")
            else:
                set_bits |= ENRICHMENT_STRUCTURED_EXTRACTION

            # ── 7. Commit all successful savepoints ─────────────────────
            try:
                await db.commit()
                log.info("enrich_episode.commit_done", set_bits=set_bits)
            except Exception:
                log.exception("enrich_episode.commit_failed")
                raise

            # ── 7b. Fire collected webhook emits post-commit ────────────
            # Per-row events fire even when another section failed (their
            # savepoints committed); episode.processed is reserved for a
            # fully successful pass — gate-skipped, already-done and
            # partial runs never emit it.
            if not errors:
                # Counts are per-run emitted counts: on a partial-retry
                # completion they cover only rows created in THIS run
                # (earlier partial runs already emitted theirs).
                pending_events.append(
                    (
                        EventType.EPISODE_PROCESSED,
                        {
                            "episode_id": episode_id,
                            "session_id": episode_session_id,
                            "project_id": project_id,
                            "user_id": user_id,
                            "classification_count": sum(
                                1
                                for kind, _ in pending_events
                                if kind == EventType.CLASSIFICATION_CREATED
                            ),
                            "entity_created_count": sum(
                                1
                                for kind, _ in pending_events
                                if kind == EventType.GRAPH_ENTITY_CREATED
                            ),
                            "entity_updated_count": sum(
                                1
                                for kind, _ in pending_events
                                if kind == EventType.GRAPH_ENTITY_UPDATED
                            ),
                            "edge_created_count": sum(
                                1
                                for kind, _ in pending_events
                                if kind == EventType.GRAPH_EDGE_CREATED
                            ),
                            "fact_extracted_count": sum(
                                1
                                for kind, _ in pending_events
                                if kind == EventType.FACT_EXTRACTED
                            ),
                            "extraction_created_count": sum(
                                1
                                for kind, _ in pending_events
                                if kind == EventType.EXTRACTION_CREATED
                            ),
                        },
                    )
                )
            if pending_events:
                await _emit_enrichment_webhooks(
                    session_factory, db, user_id, episode_id, pending_events
                )

        # ── Report partial failure for ARQ retry ──────────────────────────
        if errors:
            raise PartialEnrichmentError(
                f"Enrichment sections failed for episode {episode_id}: "
                f"{', '.join(errors)}. Successful bits: {set_bits}",
                successful_bits=set_bits,
            )

        log.info("enrich_episode.complete", successful_bits=set_bits)

    except Exception:
        log.error(
            "enrich_episode.failed",
            episode_id=episode_id,
            user_id=user_id,
        )
        raise
    finally:
        if _own_engine:
            await engine.dispose()
