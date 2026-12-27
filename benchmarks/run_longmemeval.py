"""Benchmark harness — LongMemEval and LoCoMo retrieval quality.

This harness queries a live OpenZync instance whose data is already
ingested and enriched outside the harness, waits for no enrichment by
default, runs the search and context endpoints, and evaluates both R@k
(recall at k) and retrieval-judge accuracy. Every question is
checkpointed, so an interrupted run resumes instead of restarting.
LongMemEval runs against one project; LoCoMo (``--benchmark locomo``)
runs one project per conversation, with category-5 adversarial
questions judged by premise non-support and excluded from R@k.

The harness is query-only by default: it reuses a project that already
holds data and raises ``BenchmarkConfigError`` (exit 2) instead of
ingesting when ingestion would be required.  Pass ``--ingest`` to permit
ingesting dataset conversations into a new or empty project.

Usage:
    # Query-only run against pre-ingested data (default):
    python -m benchmarks

    # Permit ingestion into a new or empty project:
    python -m benchmarks --ingest

    # Quick run (10 questions):
    python -m benchmarks --benchmark-limit 10

    # With baseline comparison (pure vector only):
    python -m benchmarks --baseline

    # With reranker enabled:
    python -m benchmarks --reranker

    # Judge 8 questions concurrently (same LLM cost, shorter wall-clock):
    python -m benchmarks --workers 8

    # Oracle variant:
    python -m benchmarks --variant oracle

    # LoCoMo (first 2 conversations, global 20-question cap):
    python -m benchmarks --benchmark locomo --limit-conversations 2 \
        --benchmark-limit 20 --ingest

    # Resume an interrupted run (auto-resumes the newest matching
    # checkpoint, or points at one manifest explicitly):
    python -m benchmarks
    python -m benchmarks --resume \
        benchmarks/results/.in_progress/<manifest>.json

    # Ignore existing checkpoints and start over:
    python -m benchmarks --fresh
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx

from benchmarks import display
from benchmarks.checkpoint import RESULTS_DIR, Checkpoint
from benchmarks.cli import (
    BenchmarkConfigError,
    build_fingerprint,
    build_judge_kwargs,
    dataset_question_ids,
    get_git_info,
    judge_env_settings,
    resolve_checkpoint,
)
from benchmarks.dataset_adapter import BenchmarkData, QuestionEntry
from benchmarks.longmemeval_evaluator import (
    LOCOMO_ADVERSARIAL_JUDGE_SYSTEM_PROMPT,
    EvaluationResult,
    evaluate_retrieval,
)
from benchmarks.longmemeval_utils import compute_accuracy, compute_recall_at_k
from core.llm import LLMStructuredOutputError

if TYPE_CHECKING:
    from core.llm import LLMBackend

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────

BENCHMARK_VARIANT: str = "s"
"""Default dataset variant to use when not overridden by CLI."""

ENRICHMENT_ALL: int = (
    (1 << 0)  # entity extraction
    | (1 << 1)  # episode embedding
    | (1 << 2)  # fact extraction
    | (1 << 3)  # entity-episode linking
    | (1 << 4)  # dialog classification
    | (1 << 5)  # structured extraction
)
"""Bitmask for fully enriched episodes (bits 0-5, excluding observation bit 6)."""

ENRICHMENT_POLL_INTERVAL_S: float = 2.0
"""Seconds between enrichment status polls."""

ENRICHMENT_TIMEOUT_S: int = 300
"""Maximum seconds to wait for enrichment to complete."""


# ═══════════════════════════════════════════════════════════════════════════════
# Private helpers
# ═══════════════════════════════════════════════════════════════════════════════

# Retryable HTTP status codes
_RETRYABLE_STATUSES: set[int] = {429, 502, 503, 504}

# httpx encodes ``data`` as ``application/x-www-form-urlencoded`` unless
# ``files`` is truthy — an empty list/dict silently downgrades a multipart
# call. ``_EMPTY_FILES`` is truthy yet iterates to zero parts, forcing
# genuine multipart encoding with no file parts. Mirrors the SDK's
# ``openzync._http._EMPTY_FILES`` sentinel.
_EMPTY_FILES = iter(())


async def _request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    max_retries: int = 3,
    base_delay_s: float = 1.0,
    **kwargs: Any,
) -> httpx.Response:
    """Make an HTTP request with exponential backoff retry.

    Retries on 429 (rate-limit), 502, 503, 504 (server errors).  Other
    errors (4xx, network errors) propagate immediately.

    Args:
        client: The async HTTP client.
        method: HTTP method (``"GET"``, ``"POST"``, etc.).
        url: Request path (relative to client base URL).
        max_retries: Maximum retry attempts (default 3).
        base_delay_s: Initial backoff delay in seconds (doubles each retry).
        **kwargs: Additional arguments for ``client.request()``.

    Returns:
        The response object on success.

    Raises:
        httpx.HTTPStatusError: If a non-retryable error occurs or retries
            are exhausted.
        httpx.RequestError: On network failures.
    """
    last_exc: Exception | None = None

    for attempt in range(1, max_retries + 2):  # +1 for the initial attempt
        try:
            resp = await client.request(method, url, **kwargs)

            if resp.status_code in _RETRYABLE_STATUSES and attempt <= max_retries:
                delay = base_delay_s * (2 ** (attempt - 1))
                logger.warning(
                    "Retryable HTTP %d on %s %s — retrying in %.1fs (attempt %d/%d)",
                    resp.status_code,
                    method.upper(),
                    url,
                    delay,
                    attempt,
                    max_retries,
                )
                await asyncio.sleep(delay)
                continue

            resp.raise_for_status()
            return resp

        except httpx.TimeoutException as exc:
            if attempt <= max_retries:
                delay = base_delay_s * (2 ** (attempt - 1))
                logger.warning(
                    "Timeout on %s %s — retrying in %.1fs (attempt %d/%d)",
                    method.upper(),
                    url,
                    delay,
                    attempt,
                    max_retries,
                )
                await asyncio.sleep(delay)
                last_exc = exc
                continue
            raise

        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in _RETRYABLE_STATUSES and attempt <= max_retries:
                delay = base_delay_s * (2 ** (attempt - 1))
                logger.warning(
                    "Retryable HTTP %d on %s %s — retrying in %.1fs (attempt %d/%d)",
                    exc.response.status_code,
                    method.upper(),
                    url,
                    delay,
                    attempt,
                    max_retries,
                )
                await asyncio.sleep(delay)
                last_exc = exc
                continue
            raise

    # All retries exhausted — re-raise the last exception with context
    if isinstance(last_exc, httpx.HTTPStatusError):
        raise httpx.HTTPStatusError(
            f"Request failed after {max_retries} retries: {last_exc}",
            request=last_exc.request,
            response=last_exc.response,
        ) from last_exc
    if isinstance(last_exc, httpx.RequestError):
        raise httpx.HTTPStatusError(
            f"Request failed after {max_retries} retries: {last_exc}",
            request=last_exc.request,
            response=None,  # type: ignore[arg-type]
        ) from last_exc
    raise RuntimeError(f"Request failed after {max_retries} retries") from last_exc


async def _login(client: httpx.AsyncClient) -> str:
    """Authenticate using the benchmark credentials and return a JWT token.

    Reads ``BENCH_EMAIL`` and ``BENCH_PASSWORD`` from the environment.

    Returns:
        A JWT access token string.

    Raises:
        RuntimeError: If credentials are missing or login fails.
    """
    email = os.environ.get("BENCH_EMAIL")
    password = os.environ.get("BENCH_PASSWORD")
    if not email or not password:
        raise RuntimeError("BENCH_EMAIL and BENCH_PASSWORD must be set in environment")

    resp = await _request_with_retry(
        client,
        "POST",
        "/v1/auth/login",
        json={"email": email, "password": password},
    )
    data: dict = resp.json()
    return str(data["access_token"])


def _auth_header(token: str) -> dict[str, str]:
    """Return an Authorization header dict for a JWT token."""
    return {"Authorization": f"Bearer {token}"}


async def _find_project_by_name(
    client: httpx.AsyncClient, token: str, name: str
) -> str | None:
    """Look up a project by name.  Returns its ID, or ``None`` if not found.

    Only returns non-archived projects.
    """
    resp = await _request_with_retry(
        client,
        "GET",
        "/v1/projects",
        params={"limit": 200},
        headers=_auth_header(token),
    )
    for project in resp.json():
        if project.get("name") == name and not project.get("is_archived", False):
            return str(project["id"])
    return None


async def _project_has_sessions(
    client: httpx.AsyncClient, token: str, project_id: str
) -> bool:
    """Check whether a project holds any sessions.

    Presence guard for query-only mode: a found project is trusted as
    complete only when it is non-empty. Closed sessions count because
    their episodes/facts remain retrievable, and the dashboard passes
    the same ``include_closed`` flag — do not drop it to "simplify".

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_id: Project UUID to probe.

    Returns:
        True when at least one session exists, False otherwise.
    """
    resp = await _request_with_retry(
        client,
        "GET",
        f"/v1/projects/{project_id}/sessions",
        params={"limit": 1, "include_closed": "true"},
        headers=_auth_header(token),
    )
    payload: Any = resp.json()
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        raw_items = payload.get("data", payload.get("items", []))
        items = raw_items if isinstance(raw_items, list) else []
    else:
        items = []
    return len(items) > 0


async def _ensure_project(
    client: httpx.AsyncClient,
    token: str,
    project_name: str,
    group_id: str,
    checkpoint: Checkpoint,
    allow_ingest: bool,
    allow_legacy_fallback: bool,
) -> tuple[str, bool]:
    """Get or create the persistent project for one benchmark group.

    The harness is query-only by default: backend data is fully
    ingested/enriched and managed outside the harness, so ingestion runs
    only when ``allow_ingest`` (``--ingest``) is set.  Without the flag
    every branch that would require ingestion raises
    ``BenchmarkConfigError`` instead of ingesting or skipping silently.

    Resolution order:
    0. Project id pinned in the checkpoint for ``group_id`` (resumed
       runs) — reused without ingestion only when that group's
       ``ingested`` flag is set; a group checkpointed mid-ingest re-runs
       ingest into the same project (``is_new=True`` with the pinned
       id) when ``allow_ingest``, else raises naming the manifest path,
       group, and project id (re-run WITH ``--ingest`` to complete
       ingestion, or ``--fresh`` to start over)
    1. Look for a project named exactly ``project_name`` — non-empty
       projects are trusted as complete (``is_new=False``); empty
       projects raise without the flag, or ingest into the pinned
       existing id with the flag
    2. Only when ``allow_legacy_fallback`` (LongMemEval only): any
       non-archived project with ``"longmemeval"`` in name — same
       empty/non-empty rules as priority 1
    3. Create a new project with the deterministic name — raises naming
       ``project_name`` without the flag, creates with it
       (``is_new=True``)

    In no-flag mode the operator asserts pre-existing project data is
    complete — the harness trusts a non-empty project without verifying
    per-entry coverage.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_name: Deterministic project name for this group (the
            caller appends ``-baseline`` for baseline runs).
        group_id: Checkpoint key for the group's project pin.
        checkpoint: Checkpoint manifest — supplies known project ids on
            resume and records resolved ids for future resumes.
        allow_ingest: Whether ingestion is permitted (``--ingest``).
            False makes every ingestion-requiring branch a hard error.
        allow_legacy_fallback: Whether priority 2 may reuse a legacy
            ``"longmemeval"``-substring project.

    Returns:
        A tuple of ``(project_id, is_new)`` where ``is_new`` is ``True``
        if the project needs ingestion + enrichment (just created, an
        empty pre-existing project ingested into with the flag, or a
        resumed group whose ingest never completed with the flag).

    Raises:
        BenchmarkConfigError: If ingestion would be required but
            ``allow_ingest`` is False.
    """
    # Priority 0: project id pinned by a resumed checkpoint manifest —
    # no project listing needed. The ingested flag decides whether the
    # data is complete: without it the run was killed mid-ingest and
    # must re-ingest into the same project, not skip to querying.
    pinned_project_id = checkpoint.project_for(group_id)
    if pinned_project_id is not None:
        if checkpoint.is_ingested(group_id):
            logger.info(
                "Reusing project %s (group %s) from checkpoint manifest "
                "— skipping lookup",
                pinned_project_id,
                group_id,
            )
            return pinned_project_id, False
        if not allow_ingest:
            raise BenchmarkConfigError(
                f"Checkpoint {checkpoint.path} pins project "
                f"{pinned_project_id} for group {group_id} but ingest "
                "never completed for this project — re-run WITH --ingest "
                "to complete ingestion (or --fresh to start over)."
            )
        logger.warning(
            "Checkpoint %s pins project %s for group %s but ingest never "
            "completed (interrupted mid-ingest) — re-running ingest into "
            "the same project instead of querying partial data",
            checkpoint.path,
            pinned_project_id,
            group_id,
        )
        return pinned_project_id, True

    # Priority 1: exact match by name
    existing = await _find_project_by_name(client, token, project_name)
    if existing is not None:
        if await _project_has_sessions(client, token, existing):
            logger.warning(
                "Reusing project %s (%s) — trusting pre-existing data, "
                "completeness is operator-managed",
                project_name,
                existing,
            )
            checkpoint.set_project(group_id, existing)
            # ⚠️ Deliberate residual hole: --fresh on a partial project
            # re-trusts it here. Closed fully only by future per-entry
            # ingest tracking.
            # REQUIRED: without this, every questioning-phase kill on a
            # pre-existing project resumes with ingested=False and hits
            # the priority-0 hard error above.
            checkpoint.mark_ingested(group_id)
            return existing, False
        if not allow_ingest:
            raise BenchmarkConfigError(
                f"Project {project_name} ({existing}) exists but holds no "
                "sessions — ingestion would be required. Re-run WITH "
                "--ingest to ingest into it."
            )
        logger.warning(
            "Project %s (%s) exists but is empty — ingesting into the "
            "existing project (zero sessions, no conflict risk)",
            project_name,
            existing,
        )
        checkpoint.set_project(group_id, existing)
        return existing, True

    # Priority 2 (LongMemEval legacy only): any non-archived project with
    # "longmemeval" in its name (catches legacy project names like
    # longmemeval-1783604743). Skipped entirely for LoCoMo groups, whose
    # historical projects must never be borrowed across conversations.
    if allow_legacy_fallback:
        resp = await _request_with_retry(
            client,
            "GET",
            "/v1/projects",
            params={"limit": 200},
            headers=_auth_header(token),
        )
        for project in resp.json():
            if project.get("is_archived", False):
                continue
            name = project.get("name", "")
            if "longmemeval" in name.lower():
                pid = str(project["id"])
                if await _project_has_sessions(client, token, pid):
                    logger.warning(
                        "Reusing existing project %s (%s) — trusting "
                        "pre-existing data, completeness is operator-managed",
                        name,
                        pid,
                    )
                    checkpoint.set_project(group_id, pid)
                    # ⚠️ Deliberate residual hole: --fresh on a partial
                    # project re-trusts it here. Closed fully only by future
                    # per-entry ingest tracking.
                    # REQUIRED: without this, every questioning-phase kill on
                    # a pre-existing project resumes with ingested=False and
                    # hits the priority-0 hard error above.
                    checkpoint.mark_ingested(group_id)
                    return pid, False
                if not allow_ingest:
                    raise BenchmarkConfigError(
                        f"Project {name} ({pid}) exists but holds no sessions "
                        "— ingestion would be required. Re-run WITH --ingest "
                        "to ingest into it."
                    )
                logger.warning(
                    "Project %s (%s) exists but is empty — ingesting into the "
                    "existing project (zero sessions, no conflict risk)",
                    name,
                    pid,
                )
                checkpoint.set_project(group_id, pid)
                return pid, True

    # Priority 3: create new
    if not allow_ingest:
        raise BenchmarkConfigError(
            f"Project {project_name} not found — ingestion would be "
            "required. Re-run WITH --ingest to create and ingest it."
        )
    resp = await _request_with_retry(
        client,
        "POST",
        "/v1/projects",
        json={"name": project_name},
        headers=_auth_header(token),
    )
    data: dict = resp.json()
    project_id = str(data["id"])
    logger.info("Created new project %s (%s)", project_name, project_id)
    checkpoint.set_project(group_id, project_id)
    return project_id, True


async def _set_user_graph_backend(
    client: httpx.AsyncClient, token: str, graph_backend: str = "falkordb"
) -> dict[str, Any]:
    """Update the user's graph backend configuration via ``PATCH /v1/me/config``.

    Used to toggle between full pipeline and baseline (no graph) modes.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        graph_backend: ``"falkordb"`` (full) or ``"none"`` (baseline).

    Returns:
        The updated user config response.
    """
    resp = await _request_with_retry(
        client,
        "PATCH",
        "/v1/me/config",
        json={"config": {"graph_backend": graph_backend}},
        headers=_auth_header(token),
    )
    return resp.json()


async def _create_session(
    client: httpx.AsyncClient,
    token: str,
    project_id: str,
    external_id: str,
) -> str:
    """Create a session within a project.

    Each LongMemEval entry gets its own session so retrieval is measured
    across independent conversation contexts.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_id: Parent project UUID.
        external_id: Caller-defined session identifier (must be unique
            per project).

    Returns:
        The created session's UUID as a string.
    """
    resp = await _request_with_retry(
        client,
        "POST",
        f"/v1/projects/{project_id}/sessions",
        json={"external_id": external_id},
        headers=_auth_header(token),
    )
    data: dict = resp.json()
    return str(data["id"])


async def _find_session_by_external_id(
    client: httpx.AsyncClient,
    token: str,
    project_id: str,
    external_id: str,
) -> str | None:
    """Look up a session by external id, paging the list endpoint.

    Used to resolve a 409 on session create (resume re-ingest into a
    project where a previous attempt already created the session).
    Paginates with the endpoint's actual ``cursor`` query param and
    ``next_cursor``/``has_more`` response fields (see
    ``routers/sessions.py`` list endpoint), tolerating a bare-list
    payload the same way ``_project_has_sessions`` does. Entries that
    indicate deletion (``is_deleted`` truthy or ``status="deleted"``,
    when present) are skipped in favor of a live match.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_id: Parent project UUID.
        external_id: Session external id to find.

    Returns:
        The existing session's UUID as a string, or ``None`` when no
        live session with that external id exists.
    """
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 200, "include_closed": "true"}
        if cursor is not None:
            params["cursor"] = cursor
        resp = await _request_with_retry(
            client,
            "GET",
            f"/v1/projects/{project_id}/sessions",
            params=params,
            headers=_auth_header(token),
        )
        payload: Any = resp.json()
        if isinstance(payload, list):
            items: list[Any] = payload
            next_cursor: Any = None
            has_more: Any = False
        elif isinstance(payload, dict):
            raw_items = payload.get("data", payload.get("items", []))
            items = raw_items if isinstance(raw_items, list) else []
            next_cursor = payload.get("next_cursor")
            has_more = payload.get("has_more")
        else:
            return None

        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("external_id") != external_id:
                continue
            if item.get("is_deleted") or str(item.get("status", "")).lower() == (
                "deleted"
            ):
                continue
            session_id = item.get("id")
            if session_id is not None:
                return str(session_id)

        if not next_cursor or has_more is False or next_cursor == cursor:
            return None
        cursor = str(next_cursor)


async def _ingest_memory(
    client: httpx.AsyncClient,
    token: str,
    project_id: str,
    messages: list[dict[str, str]],
    session_external_id: str,
) -> None:
    """Ingest a batch of messages into a session within a project.

    The session must already exist — the server never auto-creates
    sessions from arbitrary IDs, so a missing ``session_external_id``
    is a 422.

    Enrichment runs asynchronously in the background.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_id: Target project UUID.
        messages: List of ``{"role": str, "content": str}`` dicts.
        session_external_id: Session EXTERNAL id to ingest into (the
            ``IngestMemoryRequest.session_id`` field carries the external
            id, not the internal UUID).
    """
    body: dict[str, object] = {
        "messages": messages,
        "session_id": session_external_id,
    }

    # Always multipart — the backend accepts only multipart/form-data
    # (``data: str = Form(...)``), even for text-only calls; a plain
    # JSON body is rejected with 422. ``files`` must be truthy or httpx
    # silently downgrades to urlencoded — hence the ``_EMPTY_FILES``
    # sentinel (mirrors the SDK's ``request_multipart``).
    try:
        await _request_with_retry(
            client,
            "POST",
            f"/v1/projects/{project_id}/memory",
            data={"data": json.dumps(body)},
            files=_EMPTY_FILES,
            headers=_auth_header(token),
        )
    except httpx.HTTPStatusError as exc:
        logger.error(
            "Ingest failed: HTTP %d on POST /v1/projects/%s/memory — body: %s",
            exc.response.status_code,
            project_id,
            exc.response.text,
        )
        raise


async def _wait_for_enrichment(
    client: httpx.AsyncClient,
    token: str,
    project_id: str,
) -> None:
    """Poll until all episodes in the organization are fully enriched.

    Uses the ``GET /metrics/summary`` endpoint to check enrichment stats
    org-wide.  The ``episode_stats.in_progress`` field counts episodes
    where ``enrichment_status != 63`` (not all 6 bits set).  Polls every
    2 seconds with a 5-minute timeout.

    A brief initial delay is applied after the last ingestion to give the
    worker queue time to pick up tasks before the first poll.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_id: The project UUID to monitor (used for logging only).

    Raises:
        TimeoutError: If enrichment does not complete within the timeout.
    """
    logger.info("Waiting 10s for worker to pick up enrichment tasks before polling...")
    await asyncio.sleep(10)

    deadline = time.monotonic() + ENRICHMENT_TIMEOUT_S
    last_logged: int = -1

    while time.monotonic() < deadline:
        resp = await _request_with_retry(
            client,
            "GET",
            "/metrics/summary",
            headers=_auth_header(token),
        )
        data: dict[str, Any] = resp.json()

        episodes = data.get("episodes", {})
        total = episodes.get("added_total", 0)
        in_progress = episodes.get("in_progress", 0)

        if total == 0:
            logger.info("No episodes found yet — waiting...")
            await asyncio.sleep(ENRICHMENT_POLL_INTERVAL_S)
            continue

        completed = total - in_progress
        pct = int(completed / total * 100)
        if pct != last_logged:
            logger.info(
                "Enrichment progress: %d%% (%d/%d episodes, %d in progress)",
                pct,
                completed,
                total,
                in_progress,
            )
            last_logged = pct

        if in_progress == 0:
            logger.info("All %d episodes fully enriched.", total)
            return

        await asyncio.sleep(ENRICHMENT_POLL_INTERVAL_S)

    raise TimeoutError(
        f"Enrichment did not complete within {ENRICHMENT_TIMEOUT_S}s "
        f"for project {project_id}.  Last progress: {last_logged}%."
    )


async def _search(
    client: httpx.AsyncClient,
    token: str,
    project_id: str,
    query: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Run a hybrid search against a project.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_id: Target project UUID.
        query: Search query string.
        limit: Max results per source type.

    Returns:
        List of search result dicts with at minimum ``content`` and ``score``
        keys.
    """
    resp = await _request_with_retry(
        client,
        "GET",
        f"/v1/projects/{project_id}/search",
        params={"query": query, "limit": limit, "types": "episodes,facts"},
        headers=_auth_header(token),
    )
    data: dict[str, Any] = resp.json()
    return data.get("results", [])


async def _get_context(
    client: httpx.AsyncClient,
    token: str,
    project_id: str,
    query: str,
    limit: int = 20,
) -> str:
    """Retrieve assembled context for a query.

    Args:
        client: Authenticated HTTP client.
        token: JWT access token.
        project_id: Target project UUID.
        query: Context query string.
        limit: Max items per source type.

    Returns:
        The assembled context text.
    """
    resp = await _request_with_retry(
        client,
        "GET",
        f"/v1/projects/{project_id}/context",
        params={"query": query, "limit": limit, "format": "text"},
        headers=_auth_header(token),
    )
    data: dict[str, Any] = resp.json()
    return str(data.get("context", ""))


def build_comparison_rows(
    metrics_full: dict[str, Any],
    metrics_baseline: dict[str, Any] | None,
    *,
    reranker: bool,
    benchmark: str = "longmemeval",
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Build plain-data comparison rows for the benchmark results report.

    Same numbers and strings the old markdown table carried —
    percentages pre-formatted (``"62.5%"``), reference rows identical.
    Presentation (rich tables) lives in ``benchmarks.display``; this
    function only shapes the data.

    The baseline row is emitted if and only if ``metrics_baseline`` was
    provided AND contains a non-``None`` ``overall_accuracy`` — a bare
    ``{}`` or a dict without accuracy yields no baseline row.

    Reference numbers (published, LongMemEval runs only):
        - Zep LongMemEval-S: 90.2% (451/500)
        - Zep LoCoMo: 94.7%
        - Mem0 LongMemEval: 94.4% (new algorithm; old: 67.8%)

    Sources, verified 2026-10-10:
        - https://www.getzep.com/research/
        - https://mem0.ai/blog/mem0-the-token-efficient-memory-algorithm

    These are vendor-published figures, measured with differing
    judge/reader stacks — not apples-to-apples with each other or with
    this harness's own numbers. Vendor reference rows are emitted only
    for LongMemEval runs; LoCoMo runs report OpenZync rows alone (the
    published LoCoMo numbers use a reader LLM this harness does not run).

    Args:
        metrics_full: Results dict from the full pipeline run.
        metrics_baseline: Optional results dict from the baseline run.
        reranker: Whether the reranker was enabled — gates the
            reranker suffix on the full-pipeline conditions string.
        benchmark: Benchmark key — selects the conditions string and
            whether vendor reference rows are included.

    Returns:
        A ``(system_rows, category_rows)`` pair. System rows carry keys
        ``system``, ``accuracy``, ``r1``, ``r5``, ``r10``,
        ``conditions``; category rows carry ``category``, ``accuracy``,
        ``count`` — all values pre-formatted strings. Malformed
        per-category entries are skipped with a warning, never a
        ``KeyError``.
    """
    accuracy_baseline = (
        metrics_baseline.get("overall_accuracy") if metrics_baseline else None
    )

    if benchmark == "locomo":
        full_conditions = "LoCoMo, retrieval-judge" + (
            ", RRF + reranker (server-configured)" if reranker else ""
        )
    elif reranker:
        full_conditions = "LongMemEval-S, RRF + reranker"
    else:
        full_conditions = "LongMemEval-S"

    system_rows = [
        {
            "system": "OpenZync (full)",
            "accuracy": f"{metrics_full.get('overall_accuracy', 0.0):.1%}",
            "r1": f"{metrics_full.get('r1', 0):.1%}",
            "r5": f"{metrics_full.get('r5', 0):.1%}",
            "r10": f"{metrics_full.get('r10', 0):.1%}",
            "conditions": full_conditions,
        }
    ]

    # OpenZync baseline (if available)
    if accuracy_baseline is not None and metrics_baseline is not None:
        system_rows.append(
            {
                "system": "OpenZync (baseline)",
                "accuracy": f"{accuracy_baseline:.1%}",
                "r1": f"{metrics_baseline.get('r1', 0):.1%}",
                "r5": f"{metrics_baseline.get('r5', 0):.1%}",
                "r10": f"{metrics_baseline.get('r10', 0):.1%}",
                "conditions": "Pure vector only",
            }
        )

    # Published reference numbers — LongMemEval runs only; LoCoMo vendor
    # figures come from reader-LLM stacks this harness does not run.
    if benchmark == "longmemeval":
        system_rows.append(
            {
                "system": "Zep",
                "accuracy": "90.2%",
                "r1": "—",
                "r5": "—",
                "r10": "—",
                "conditions": "LongMemEval-S, reader gpt-5.4, cross-encoder",
            }
        )
        system_rows.append(
            {
                "system": "Zep",
                "accuracy": "94.7%",
                "r1": "—",
                "r5": "—",
                "r10": "—",
                "conditions": "LoCoMo",
            }
        )
        system_rows.append(
            {
                "system": "Mem0",
                "accuracy": "94.4%",
                "r1": "—",
                "r5": "—",
                "r10": "—",
                "conditions": "LongMemEval, new algorithm (old: 67.8%)",
            }
        )

    # Per-category breakdown — malformed entries are skipped with a
    # warning so one bad entry cannot KeyError a finished run.
    category_rows: list[dict[str, str]] = []
    per_category = metrics_full.get("per_category", {})
    if not isinstance(per_category, dict):
        logger.warning(
            "skipping per_category breakdown: expected dict, got %s",
            type(per_category).__name__,
        )
    else:
        for cat, stats in sorted(per_category.items()):
            if not isinstance(stats, dict):
                logger.warning(
                    "skipping malformed per_category entry %r: expected dict, got %s",
                    cat,
                    type(stats).__name__,
                )
                continue
            accuracy = stats.get("accuracy")
            total = stats.get("total")
            if accuracy is None or total is None:
                logger.warning(
                    "skipping malformed per_category entry %r: "
                    "missing 'accuracy' or 'total'",
                    cat,
                )
                continue
            category_rows.append(
                {
                    "category": cat,
                    "accuracy": f"{accuracy:.1%}",
                    "count": str(total),
                }
            )

    return system_rows, category_rows


def _recall_rates(
    results: list[dict[str, Any]], *, exclude_adversarial: bool
) -> tuple[float, float, float]:
    """Compute (R@1, R@5, R@10) rates over per-question results.

    LoCoMo category-5 adversarial questions carry no meaningful keyword
    recall (their expected answer is a false premise), so with
    ``exclude_adversarial`` they leave both numerator and denominator —
    they still count in headline accuracy via ``compute_accuracy``.

    Args:
        results: Per-question result dicts with ``r1``/``r5``/``r10``
            booleans and optionally ``adversarial``.
        exclude_adversarial: Drop adversarial entries from the rates.

    Returns:
        ``(r1, r5, r10)`` rates in ``[0.0, 1.0]``; all-zero when no
        considered entries remain.
    """
    considered = [
        r
        for r in results
        if not (exclude_adversarial and bool(r.get("adversarial", False)))
    ]
    total = len(considered) if considered else 1
    return (
        sum(1 for r in considered if r.get("r1", False)) / total,
        sum(1 for r in considered if r.get("r5", False)) / total,
        sum(1 for r in considered if r.get("r10", False)) / total,
    )


def _save_results(
    results: list[dict[str, Any]],
    config: SimpleNamespace,
    git_commit: str | None,
    version: str | None,
    checkpoint: Checkpoint,
    judge_model: str | None = None,
    *,
    benchmark: str = "longmemeval",
    adapted: BenchmarkData | None = None,
) -> Path:
    """Save benchmark results to a timestamped JSON file.

    Args:
        results: List of per-question result dicts.
        config: Benchmark configuration from CLI args.
        git_commit: Current git commit hash.
        version: OpenZync version string.
        checkpoint: Checkpoint manifest of this run — its ``started_at``
            stamps the output file, so a resumed run keeps the original
            run's timestamp.
        judge_model: Judge backend model name for the config label.
            Falls back to ``NVIDIA_MODEL`` env (default NVIDIA model)
            when not provided.
        benchmark: Benchmark key — selects the filename prefix, the
            ``benchmark`` config entry, and R@k denominators (LoCoMo
            excludes adversarial entries).
        adapted: Adapted dataset for this run (LoCoMo config records
            its dataset file sha256).

    Returns:
        Path to the saved results file.
    """
    started_at = datetime.fromisoformat(checkpoint.started_at)
    timestamp = started_at.strftime("%Y%m%d_%H%M%S")
    variant = config.variant or BENCHMARK_VARIANT

    # Compute aggregate metrics
    metrics = compute_accuracy(results)

    metrics["r1"], metrics["r5"], metrics["r10"] = _recall_rates(
        results, exclude_adversarial=(benchmark == "locomo")
    )

    judge_settings = judge_env_settings()
    config_dict: dict[str, Any] = {
        "variant": variant,
        "benchmark": benchmark,
        "reranker_enabled": config.reranker,
        "baseline_mode": config.baseline,
        "benchmark_limit": config.benchmark_limit,
        "llm_judge_model": judge_model
        or os.environ.get("NVIDIA_MODEL", "nvidia/nemotron-3-ultra-550b-a55b"),
        "judge_temperature": 0.0,
        "judge_max_tokens": judge_settings.max_tokens,
        "judge_thinking": judge_settings.thinking,
        "judge_structured": judge_settings.structured,
    }
    if benchmark == "locomo":
        config_dict.update(
            {
                "limit_conversations": getattr(config, "limit_conversations", None),
                "dataset_sha256": adapted.dataset_sha256 if adapted else None,
                "r_k_excludes_adversarial": True,
            }
        )

    output = {
        "version": version or "unknown",
        "git_commit": git_commit or "unknown",
        "date": datetime.now(UTC).isoformat(),
        "config": config_dict,
        "metrics": metrics,
        "per_question": results,
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if benchmark == "locomo":
        filename = f"locomo_{timestamp}.json"
    else:
        filename = f"longmemeval_{variant}_{timestamp}.json"
    filepath = RESULTS_DIR / filename

    with open(filepath, "w") as f:
        json.dump(output, f, indent=2, default=str)

    logger.info("Results saved to %s", filepath)
    return filepath


# ═══════════════════════════════════════════════════════════════════════════════
# Benchmark entry point
# ═══════════════════════════════════════════════════════════════════════════════


async def run_benchmark(
    cfg: SimpleNamespace,
    llm_backend: LLMBackend,
    api_client: httpx.AsyncClient,
    checkpoint: Checkpoint,
    adapted: BenchmarkData,
) -> None:
    """Run the benchmark end-to-end (LongMemEval or LoCoMo).

    This entry point:
    1. Uses the caller-supplied adapted data (already limit-sliced by
       ``cli.main`` — the single load for the whole run)
    2. Resolves each group's persistent project query-only by default
       (ingests only with ``--ingest``)
    3. Waits for enrichment to complete (ingest path only, per group)
    4. For each question: runs search (R@k) and judges the retrieved
       context directly against ground truth, checkpointing after every
       question
    5. If ``--baseline``: repeats with graph backend disabled
    6. Saves results as timestamped JSON and prints a comparison table

    Args:
        cfg: Parsed CLI options — ``benchmark``, ``variant``,
            ``benchmark_limit``, ``limit_conversations``, ``baseline``,
            ``reranker``, ``ingest``, and ``workers``.
        llm_backend: LLM backend for retrieval judging.
        api_client: HTTP client configured with the benchmark API base URL.
        checkpoint: Checkpoint manifest for the full-pipeline run.
        adapted: Normalized dataset (groups + QA entries) from
            ``dataset_adapter``.
    """
    benchmark = getattr(cfg, "benchmark", "longmemeval")
    limit_conversations = getattr(cfg, "limit_conversations", None)
    variant = cfg.variant or BENCHMARK_VARIANT
    limit = cfg.benchmark_limit
    exclude_adversarial = benchmark == "locomo"

    logger.info(
        "Starting %s benchmark: %d questions, variant=%s",
        benchmark,
        len(adapted.entries),
        variant,
    )
    question_ids = dataset_question_ids(adapted.entries)

    # ── Phase 1: Authenticate ──────────────────────────────────────────────
    token = await _login(api_client)
    logger.info("Authenticated successfully")

    # ── Git metadata ───────────────────────────────────────────────────────
    git_commit, version = get_git_info()

    # ── Run header (once per invocation — no second header for baseline) ──
    resumed_ids = checkpoint.completed_ids()
    display.print_run_header(
        variant=variant,
        limit=limit,
        reranker=cfg.reranker,
        baseline=cfg.baseline,
        judge_model=llm_backend.model_name,
        manifest_path=checkpoint.path,
        resumed=bool(resumed_ids),
        completed_count=len(resumed_ids),
        total_count=len(adapted.entries),
        benchmark=benchmark,
    )

    # ── Run full pipeline ──────────────────────────────────────────────────
    results_full = await _run_benchmark_pipeline(
        api_client=api_client,
        token=token,
        adapted=adapted,
        openai_backend=llm_backend,
        reranker=cfg.reranker,
        label="full",
        checkpoint=checkpoint,
        allow_ingest=cfg.ingest,
        workers=cfg.workers,
        baseline=False,
    )

    # ── Run baseline (if requested) ────────────────────────────────────────
    results_baseline = None
    baseline_checkpoint: Checkpoint | None = None
    if cfg.baseline:
        logger.info("Running baseline mode — disabling graph backend...")
        # Switch user config to disable graph backend
        await _set_user_graph_backend(api_client, token, graph_backend="none")
        try:
            # Separate manifest (label "baseline") so the two runs never
            # cross-resume — the fingerprint includes the label.
            judge_settings = judge_env_settings()
            baseline_fingerprint = build_fingerprint(
                variant=variant,
                label="baseline",
                reranker=False,
                judge_model=llm_backend.model_name,
                git_commit=git_commit,
                question_ids=question_ids,
                limit=limit,
                benchmark=benchmark,
                dataset_file_sha256=adapted.dataset_sha256,
                adversarial_prompt_sha=hashlib.sha256(
                    LOCOMO_ADVERSARIAL_JUDGE_SYSTEM_PROMPT.encode()
                ).hexdigest(),
                limit_conversations=limit_conversations,
                judge_max_tokens=judge_settings.max_tokens,
                judge_thinking=judge_settings.thinking,
                judge_structured=judge_settings.structured,
            )
            # The user's --resume path (if any) names a full-run manifest
            # and can never match the baseline fingerprint — resolving with
            # the full cfg would die with exit 2 only AFTER the hours-long
            # full pipeline above. Resolve by auto-discovery (or --fresh).
            baseline_args = SimpleNamespace(resume=None, fresh=cfg.fresh)
            baseline_checkpoint = resolve_checkpoint(
                baseline_fingerprint, baseline_args
            )
            logger.info("Baseline checkpoint manifest: %s", baseline_checkpoint.path)
            results_baseline = await _run_benchmark_pipeline(
                api_client=api_client,
                token=token,
                adapted=adapted,
                openai_backend=llm_backend,
                reranker=False,
                label="baseline",
                checkpoint=baseline_checkpoint,
                allow_ingest=cfg.ingest,
                workers=cfg.workers,
                baseline=True,
            )
        finally:
            # Restore graph backend
            await _set_user_graph_backend(api_client, token, graph_backend="falkordb")

    # ── Compute metrics and output ─────────────────────────────────────────
    metrics_full = compute_accuracy(results_full)
    metrics_full["r1"], metrics_full["r5"], metrics_full["r10"] = _recall_rates(
        results_full, exclude_adversarial=exclude_adversarial
    )

    metrics_baseline = None
    if results_baseline:
        metrics_baseline = compute_accuracy(results_baseline)
        metrics_baseline["r1"], metrics_baseline["r5"], metrics_baseline["r10"] = (
            _recall_rates(results_baseline, exclude_adversarial=exclude_adversarial)
        )

    # Save results
    saved_path = _save_results(
        results_full,
        cfg,
        git_commit,
        version,
        checkpoint,
        judge_model=llm_backend.model_name,
        benchmark=benchmark,
        adapted=adapted,
    )
    if results_baseline and baseline_checkpoint is not None:
        base_config = SimpleNamespace(
            benchmark_limit=cfg.benchmark_limit,
            limit_conversations=limit_conversations,
            baseline=False,
            reranker=False,
            variant=cfg.variant,
        )
        baseline_path = _save_results(
            results_baseline,
            base_config,
            git_commit,
            version,
            baseline_checkpoint,
            judge_model=llm_backend.model_name,
            benchmark=benchmark,
            adapted=adapted,
        )
        # Rename to include _baseline suffix for clarity
        baseline_renamed = baseline_path.with_stem(baseline_path.stem + "_baseline")
        baseline_path.rename(baseline_renamed)
        logger.info("Baseline results saved to %s", baseline_renamed)

    # Results are durable on disk — the manifests can now be closed out.
    # They stay in .in_progress/ for audit (see Checkpoint.mark_completed).
    checkpoint.mark_completed()
    if baseline_checkpoint is not None:
        baseline_checkpoint.mark_completed()

    # Print comparison report (stdout; logging on stderr is untouched)
    system_rows, category_rows = build_comparison_rows(
        metrics_full, metrics_baseline, reranker=cfg.reranker, benchmark=benchmark
    )
    display.print_results(
        system_rows=system_rows,
        category_rows=category_rows,
        saved_path=saved_path,
        manifest_path=checkpoint.path,
        judge_errors=metrics_full["judge_errors"],
        graded_accuracy=metrics_full["graded_accuracy"],
        total=len(results_full),
        benchmark=benchmark,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Pipeline runner
# ═══════════════════════════════════════════════════════════════════════════════


async def _judge_one_question(
    *,
    idx: int,
    entry: QuestionEntry,
    question_id: str,
    api_client: httpx.AsyncClient,
    token: str,
    project_id: str,
    openai_backend: LLMBackend,
    label: str,
    judge_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Judge a single benchmark question (search R@k + retrieval judge).

    Pure computation + I/O — no shared-state mutation. The caller owns
    result recording (``results.append``), progress updates, and
    checkpoint persistence, so concurrent workers can share this safely.

    Args:
        idx: Dataset index of the question (logging context).
        entry: Adapted question entry.
        question_id: Stable question id (``entry.question_id``).
        api_client: Authenticated HTTP client.
        token: JWT access token.
        project_id: Target project UUID.
        openai_backend: LLM backend for retrieval judging.
        label: Short label for logging (e.g. ``"full"``, ``"baseline"``).
        judge_kwargs: Precomputed judge-call kwargs from
            ``cli.build_judge_kwargs`` (``max_tokens`` plus optional
            thinking ``extra_body``). ``None`` preserves the historical
            default of ``max_tokens=512`` with no thinking override.

    Returns:
        Per-question result dict with keys: ``id``, ``question``,
        ``question_type``, ``correct``, ``reasoning``, ``judge_error``,
        ``r1``, ``r5``, ``r10``, ``search_result_count``. ``judge_error``
        is True when the judge LLM failed (fail-closed: ``correct`` stays
        False); False on a genuine graded verdict.
    """
    question = entry.question
    expected_answer = entry.expected_answer
    qtype = entry.question_type
    abstention = entry.abstention

    # R@k via search + retrieval context (independent idempotent GETs,
    # both retry internally).
    search_results, context_text = await asyncio.gather(
        _search(api_client, token, project_id, question, limit=10),
        _get_context(api_client, token, project_id, question, limit=20),
    )

    if entry.adversarial:
        # Keyword recall against a false premise is meaningless; the
        # entry is excluded from R@k denominators via _recall_rates.
        r1 = r5 = r10 = False
    else:
        r1 = compute_recall_at_k(search_results, expected_answer, k=1)
        r5 = compute_recall_at_k(search_results, expected_answer, k=5)
        r10 = compute_recall_at_k(search_results, expected_answer, k=10)

    # The judge LLM grades the retrieved context directly against ground
    # truth — no intermediate model answer is generated.
    try:
        judge_result: EvaluationResult = await evaluate_retrieval(
            backend=openai_backend,
            question=question,
            expected_answer=expected_answer,
            context_text=context_text,
            is_abstention=abstention,
            adversarial=entry.adversarial,
            temperature=0.0,
            **(judge_kwargs if judge_kwargs is not None else {"max_tokens": 512}),
        )
        correct = judge_result.correct
        reasoning = judge_result.reasoning
        judge_error = False
    except LLMStructuredOutputError as exc:
        logger.warning(
            "[%s] Judge LLM failed for %s: %s — marking incorrect",
            label,
            question_id,
            exc,
        )
        correct = False
        reasoning = f"Judge LLM error: {exc}"
        judge_error = True

    return {
        "id": question_id,
        "question": question,
        "question_type": qtype,
        "expected_answer": expected_answer,
        "abstention": abstention,
        "group_id": entry.group_id,
        "adversarial": entry.adversarial,
        "correct": correct,
        "reasoning": reasoning,
        "judge_error": judge_error,
        "r1": r1,
        "r5": r5,
        "r10": r10,
        "search_result_count": len(search_results),
    }


async def _run_benchmark_pipeline(
    api_client: httpx.AsyncClient,
    token: str,
    adapted: BenchmarkData,
    openai_backend: LLMBackend,
    reranker: bool,
    label: str,
    checkpoint: Checkpoint,
    allow_ingest: bool,
    workers: int = 1,
    baseline: bool = False,
) -> list[dict[str, Any]]:
    """Execute one pipeline run over all groups (resolve → ingest → judge).

    Each ``ProjectGroup`` in ``adapted`` resolves its own persistent
    project (``group.project_name``, plus ``-baseline`` for baseline
    runs) whose data is managed outside the harness. Query-only by
    default: existing non-empty projects are trusted as complete and
    queried directly; ingestion runs only when ``allow_ingest``
    (``--ingest``) permits it, per group.

    The question-judge phase runs under ``asyncio.TaskGroup`` bounded by
    a semaphore: ``workers=1`` judges strictly in dataset order
    (sequential-equivalent); higher values shorten wall-clock only — LLM
    cost is identical (1 call per question). Result recording
    (append → progress → checkpoint save) is serialized under a lock so
    the bar and the manifest never disagree. Any unexpected error
    (anything other than a handled judge failure) propagates out of its
    worker, cancels its siblings via the ``TaskGroup``, and aborts the
    run loudly — the manifest keeps every completed question, so a rerun
    resumes instead of restarting.

    Args:
        api_client: Authenticated HTTP client.
        token: JWT access token.
        adapted: Normalized dataset — project groups (with ingest
            units) and QA entries in dataset order.
        openai_backend: LLM backend for retrieval judging.
        reranker: Whether the reranker is enabled for this run.
        label: Short label for logging (e.g. ``"full"``, ``"baseline"``).
        checkpoint: Checkpoint manifest for this run — supplies resumed
            per-group project ids, the set of already-answered
            questions, and per-question incremental persistence.
        allow_ingest: Whether ingestion is permitted (``--ingest``).
        workers: Max questions judged concurrently (``--workers``).
        baseline: Baseline run — project names gain a ``-baseline``
            suffix (the graph backend flip itself is the caller's job).

    Returns:
        List of per-question result dicts with keys: ``id``, ``question``,
        ``question_type``, ``correct``, ``reasoning``, ``r1``, ``r5``,
        ``r10``, ``search_result_count``, ``group_id``, ``adversarial``.

    Raises:
        BenchmarkConfigError: If ingestion would be required but
            ``allow_ingest`` is False, or ``workers`` is below 1 (a
            zero-sized semaphore would deadlock instead of failing loud).
    """
    if workers < 1:
        raise BenchmarkConfigError(f"--workers must be between 1 and 32, got {workers}")
    # Judge-call kwargs (env-configurable max_tokens/thinking) are
    # backend-dependent, so resolve them once here — a thinking setting
    # on a non-openai_like backend fails loud before any ingest/query.
    judge_kwargs = build_judge_kwargs(openai_backend)

    question_ids = dataset_question_ids(adapted.entries)
    completed = checkpoint.completed_ids()
    if completed:
        logger.info(
            "[%s] Resuming from checkpoint %s — %d/%d questions complete",
            label,
            checkpoint.path,
            len(completed),
            len(adapted.entries),
        )
    # Previously completed results lead the list so the running accuracy
    # and the saved file cover the whole run, not just this process.
    results: list[dict[str, Any]] = list(checkpoint.results)
    # Resumed manifests pre-fill the bar — skipped questions never advance
    # it, so the position always reflects judged questions. One bar shared
    # across groups (total = all adapted entries).
    progress, task_id = display.make_question_progress(len(adapted.entries))
    progress.update(task_id, completed=len(completed))

    # Bounded worker pool: one task per unanswered question, at most
    # ``workers`` judging concurrently. Workers only compute (pure I/O in
    # _judge_one_question); all shared-state recording stays in the
    # completion handler under ``state_lock``.
    state_lock = asyncio.Lock()
    sem = asyncio.Semaphore(workers)
    exclude_adversarial = adapted.benchmark == "locomo"

    for group in adapted.groups:
        indexed_entries = [
            (idx, entry)
            for idx, entry in enumerate(adapted.entries)
            if entry.group_id == group.group_id
        ]
        if not indexed_entries:
            continue

        project_name = group.project_name + ("-baseline" if baseline else "")
        project_id, is_new = await _ensure_project(
            api_client,
            token,
            project_name=project_name,
            group_id=group.group_id,
            checkpoint=checkpoint,
            allow_ingest=allow_ingest,
            allow_legacy_fallback=group.allow_legacy_fallback,
        )

        # Invariant: is_new is True only when --ingest was passed — every
        # ingestion-requiring branch in _ensure_project raises without it.
        if is_new:
            # ── Ingest this group's units ─────────────────────────────────
            # Each unit gets its own session so retrieval is measured
            # across independent conversation contexts.
            ingested_count = 0
            with display.enrichment_status(f"[{label}] Ingesting conversations"):
                for unit in group.units:
                    if not unit.messages:
                        logger.warning(
                            "[%s] Unit %s has empty messages — skipping",
                            label,
                            unit.external_id,
                        )
                        continue
                    # Resume after a mid-ingest kill: units already fully
                    # ingested have live sessions server-side — skip them
                    # instead of re-creating (409) or re-sending batches.
                    if unit.external_id in checkpoint.ingested_units(group.group_id):
                        logger.info(
                            "[%s] Skipping unit %s in group %s — already "
                            "ingested in checkpoint",
                            label,
                            unit.external_id,
                            group.group_id,
                        )
                        continue

                    # Create a session for this unit (existence guarantee —
                    # ingest below references it by its external id). A
                    # 409 means a previous attempt already created it
                    # (its batches may be partial — no per-unit record
                    # existed then); reuse that session and re-send.
                    try:
                        await _create_session(
                            api_client,
                            token,
                            project_id,
                            external_id=unit.external_id,
                        )
                    except httpx.HTTPStatusError as exc:
                        if exc.response is None or exc.response.status_code != 409:
                            raise
                        existing_session_id = await _find_session_by_external_id(
                            api_client,
                            token,
                            project_id,
                            unit.external_id,
                        )
                        if existing_session_id is None:
                            raise
                        logger.warning(
                            "[%s] Session for unit %s already exists "
                            "(409) — reusing existing session %s",
                            label,
                            unit.external_id,
                            existing_session_id,
                        )

                    # Conversations may have many messages; batch if needed
                    batch_size = 500
                    for i in range(0, len(unit.messages), batch_size):
                        batch = unit.messages[i : i + batch_size]
                        await _ingest_memory(
                            api_client,
                            token,
                            project_id,
                            batch,
                            session_external_id=unit.external_id,
                        )
                        ingested_count += len(batch)

                    # Residual window: a kill between the last batch POST
                    # and this save replays the unit on resume (409-reuse
                    # tolerates it; batches are not idempotent).
                    checkpoint.mark_unit_ingested(group.group_id, unit.external_id)

            logger.info(
                "[%s] Ingested %d messages across %d units in group %s "
                "(1 session per unit)",
                label,
                ingested_count,
                len(group.units),
                group.group_id,
            )

            # ── Wait for enrichment ────────────────────────────────────────
            logger.info("[%s] Waiting for enrichment to complete...", label)
            with display.enrichment_status(f"[{label}] Waiting for enrichment"):
                try:
                    await _wait_for_enrichment(api_client, token, project_id)
                except TimeoutError:
                    logger.warning(
                        "[%s] Enrichment timed out — proceeding with partial data",
                        label,
                    )
            # Ingest phase is done (all messages sent, enrichment waited
            # out): persist immediately so a resume never mistakes this
            # project for mid-ingest partial data. Set even after a
            # timeout — the timeout path knowingly proceeds to querying.
            checkpoint.mark_ingested(group.group_id)
        else:
            logger.info(
                "[%s] Project %s already has data — skipping ingestion + enrichment",
                label,
                project_id,
            )

        # ── Judge this group's questions against its project ──────────────
        async def _run_one(
            idx: int,
            entry: QuestionEntry,
            question_id: str,
            _project_id: str = project_id,
        ) -> None:
            """Judge one question, then record it under the shared-state lock."""
            async with sem:
                result_entry = await _judge_one_question(
                    idx=idx,
                    entry=entry,
                    question_id=question_id,
                    api_client=api_client,
                    token=token,
                    project_id=_project_id,
                    openai_backend=openai_backend,
                    label=label,
                    judge_kwargs=judge_kwargs,
                )
                async with state_lock:
                    results.append(result_entry)

                    # ── Real-time progress ──────────────────────────────
                    # The bar carries correct answers; failures get one red
                    # line. R@k fields come from _recall_rates so LoCoMo
                    # adversarial entries stay out of the denominators
                    # (accuracy still counts every entry).
                    fields = display.format_progress_fields(
                        sum(1 for r in results if r.get("correct", False)),
                        len(results),
                        0,
                        0,
                        0,
                    )
                    r1_rate, r5_rate, r10_rate = _recall_rates(
                        results, exclude_adversarial=exclude_adversarial
                    )
                    fields["r1"] = f"{r1_rate:.1%}"
                    fields["r5"] = f"{r5_rate:.1%}"
                    fields["r10"] = f"{r10_rate:.1%}"
                    # Same-thread coroutines only, and rich's update performs
                    # no awaits internally — safe to call under the lock.
                    progress.update(
                        task_id,
                        advance=1,
                        acc=fields["acc"],
                        r1=fields["r1"],
                        r5=fields["r5"],
                        r10=fields["r10"],
                    )
                    if not result_entry["correct"]:
                        display.question_failed(question_id, result_entry["reasoning"])

                    # Checkpoint after EVERY question — the manifest (not the
                    # old write-only partial files) is the resume point.
                    checkpoint.append_result(result_entry)
                    checkpoint.save()

        with progress:
            async with asyncio.TaskGroup() as tg:
                # Invariant: with workers=1 the semaphore admits tasks in
                # creation (dataset) order, so execution is
                # sequential-equivalent.
                for idx, entry in indexed_entries:
                    question_id = entry.question_id

                    if question_id in completed:
                        logger.info(
                            "[%s] Skipping %s — already complete in checkpoint",
                            label,
                            question_id,
                        )
                        continue

                    logger.info(
                        "[%s] Query %d/%d: %s",
                        label,
                        idx + 1,
                        len(adapted.entries),
                        question_id,
                    )
                    tg.create_task(_run_one(idx, entry, question_id))

    # Completion order under concurrency is nondeterministic — restore
    # canonical dataset order before saving. The manifest keeps completion
    # order (its set-based skip resume tolerates any order — unchanged).
    order = {qid: i for i, qid in enumerate(question_ids)}
    unknown_ids = [r.get("id") for r in results if r.get("id") not in order]
    if unknown_ids:
        # Zero-fallback: an unknown result id indicates a bug — warn loudly.
        logger.warning(
            "[%s] %d result(s) with ids outside the dataset order: %s",
            label,
            len(unknown_ids),
            unknown_ids,
        )
    results.sort(key=lambda r: order.get(str(r.get("id")), len(order)))

    return results
