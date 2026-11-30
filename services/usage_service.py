"""LLM usage metering — sink construction and read orchestration.

Write path: :func:`make_sink` builds a :class:`UsageSink
<core.llm.UsageSink>` carrying user/worker/entity scope for
:func:`core.llm.resolve_backend` callers. The sink persists records via
:class:`LLMUsageRepository <repositories.llm_usage_repository
.LLMUsageRepository>` in an isolated session (session factory) or a
savepoint (active session). The sink is fail-open: persistence failures
are logged (``usage.sink_failed``) and swallowed — metering must never
fail the call it meters.

Read path: :func:`list_usage` / :func:`summarize_usage` forward filters
to the repository for the admin read API.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from core.llm import UsageSink
from core.sorting import SortSpec
from domain.events.usage_record import UsageRecord
from domain.value_objects.daily_usage_bucket import DailyUsageBucket
from domain.value_objects.usage_summary import UsageSummary
from repositories.llm_usage_repository import LLMUsageRepository

if TYPE_CHECKING:
    from models.llm_usage import LLMUsage

logger = logging.getLogger(__name__)

SessionTarget = AsyncSession | Callable[[], AsyncSession]
"""Isolated-session factory (e.g. ``async_sessionmaker``) or an active session.

Prefer the caller's active session whenever one is open (workers): the
sink then writes in a savepoint owned by that transaction — no extra pool
checkout, and a sink failure rolls back only the metering row. Pass a
factory only when no session is open (request-path previews); the sink
then opens an isolated RLS-scoped session + commit. Holding a session
*and* passing a factory double-checkouts the pool under concurrency.
"""


async def _persist(target: SessionTarget, record: UsageRecord) -> None:
    """Insert *record* via an isolated session or a savepoint.

    Args:
        target: Session factory or active session (see :data:`SessionTarget`).
        record: Complete metering payload (user scope already filled).

    Raises:
        RuntimeError: If the record has no user scope — a wiring bug that
            must stay loud inside the sink's ``try`` so it logs, never
            propagates.
    """
    if record.user_id is None:
        raise RuntimeError("usage sink received a record without user_id")
    if isinstance(target, Callable):
        await LLMUsageRepository.create_scoped(target, record)
    else:
        async with target.begin_nested():
            await LLMUsageRepository(target).create(record)


def make_sink(
    target: SessionTarget,
    *,
    user_id: UUID,
    worker: str,
    project_id: UUID | None = None,
    episode_id: UUID | None = None,
    session_id: UUID | None = None,
    community_id: UUID | None = None,
    task_run_id: UUID | None = None,
) -> UsageSink:
    """Build a metering sink carrying user/worker/entity scope.

    The returned sink fills scope fields the metering wrapper leaves
    empty, then persists via :func:`_persist`. Fail-open by contract (see
    :class:`UsageSink <core.llm.UsageSink>`): persistence failures are
    logged as ``usage.sink_failed`` and swallowed, so a metering outage is
    visible in logs instead of failing the call it meters or spamming
    retries with duplicate usage rows.

    Args:
        target: Active session (preferred when the caller holds one) or
            session factory (only when no session is open).
        user_id: Owning user.
        worker: Task vocabulary label (e.g. ``"enrich_episode"``).
        project_id: Project scope, when known.
        episode_id: Source episode, when the call enriches one.
        session_id: Source session, when known.
        community_id: Community being summarised, when applicable.
        task_run_id: Owning task run, when applicable.

    Returns:
        An async callable accepting a :class:`UsageRecord`. Never raises
        except on task cancellation (``asyncio.CancelledError`` always
        propagates).
    """

    async def _sink(record: UsageRecord) -> None:
        """Fill scope and persist. Fail-open: logs failures, never raises."""
        full = replace(
            record,
            user_id=record.user_id or user_id,
            worker=record.worker or worker,
            project_id=record.project_id or project_id,
            episode_id=record.episode_id or episode_id,
            session_id=record.session_id or session_id,
            community_id=record.community_id or community_id,
            task_run_id=record.task_run_id or task_run_id,
        )
        try:
            await _persist(target, full)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Fail-open: metering must never fail enrichment. The row is
            # lost; the log line is the alert.
            logger.exception(
                "usage.sink_failed",
                extra={"worker": worker, "user_id": str(user_id)},
            )

    return _sink


async def list_usage(
    db: AsyncSession,
    *,
    user_id: UUID,
    start: datetime | None = None,
    end: datetime | None = None,
    project_id: UUID | None = None,
    worker: str | None = None,
    model: str | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: SortSpec | None = None,
    sitewide: bool = False,
) -> tuple[list[LLMUsage], int]:
    """List metering rows for a user with optional filters.

    Args:
        db: Active async session (RLS-scoped to the user).
        user_id: Owning user.
        start: Include rows created at/after this instant.
        end: Include rows created before this instant (exclusive).
        project_id: Exact-match filter on project scope.
        worker: Exact-match filter on worker label.
        model: Exact-match filter on model identifier.
        limit: Max rows per page.
        offset: Pagination offset.
        sort: Validated sort spec.
        sitewide: When ``True`` read across all users (the caller runs
            under an RLS bypass); ``user_id`` is then only informational.

    Returns:
        Tuple of (rows, total_count).
    """
    if sitewide:
        return await LLMUsageRepository(db).list_paginated_sitewide(
            start=start,
            end=end,
            project_id=project_id,
            worker=worker,
            model=model,
            limit=limit,
            offset=offset,
            sort=sort,
        )
    return await LLMUsageRepository(db).list_paginated(
        user_id,
        start=start,
        end=end,
        project_id=project_id,
        worker=worker,
        model=model,
        limit=limit,
        offset=offset,
        sort=sort,
    )


async def list_usage_daily(
    db: AsyncSession,
    *,
    user_id: UUID,
    start: datetime | None = None,
    end: datetime | None = None,
    project_id: UUID | None = None,
    worker: str | None = None,
    model: str | None = None,
    limit: int = 365,
    offset: int = 0,
    sitewide: bool = False,
    sort_dir: Literal["asc", "desc"] = "desc",
) -> tuple[list[DailyUsageBucket], int]:
    """Aggregate metering rows into sparse UTC-day buckets.

    Buckets carry no model/duration_ms, so ``sort_by`` is N/A — only
    ``sort_dir`` orders them by date (default newest first).

    Args:
        db: Active async session (RLS-scoped to the user).
        user_id: Owning user.
        start: Include rows created at/after this instant.
        end: Include rows created before this instant (exclusive).
        project_id: Exact-match filter on project scope.
        worker: Exact-match filter on worker label.
        model: Exact-match filter on model identifier.
        limit: Max day buckets per page.
        offset: Pagination offset over day buckets.
        sitewide: When ``True`` read across all users (the caller runs
            under an RLS bypass); ``user_id`` is then only informational.
        sort_dir: Bucket date direction (``"asc"``/``"desc"``).

    Returns:
        Tuple of (buckets, day_count).
    """
    if sitewide:
        return await LLMUsageRepository(db).list_daily_buckets_sitewide(
            start=start,
            end=end,
            project_id=project_id,
            worker=worker,
            model=model,
            limit=limit,
            offset=offset,
            sort_dir=sort_dir,
        )
    return await LLMUsageRepository(db).list_daily_buckets(
        user_id,
        start=start,
        end=end,
        project_id=project_id,
        worker=worker,
        model=model,
        limit=limit,
        offset=offset,
        sort_dir=sort_dir,
    )


async def summarize_usage(
    db: AsyncSession,
    *,
    user_id: UUID,
    start: datetime | None = None,
    end: datetime | None = None,
    project_id: UUID | None = None,
    worker: str | None = None,
    model: str | None = None,
    sitewide: bool = False,
) -> UsageSummary:
    """Aggregate metering totals for a user over the filtered window.

    Args:
        db: Active async session (RLS-scoped to the user).
        user_id: Owning user.
        start: Include rows created at/after this instant.
        end: Include rows created before this instant (exclusive).
        project_id: Exact-match filter on project scope.
        worker: Exact-match filter on worker label.
        model: Exact-match filter on model identifier.
        sitewide: When ``True`` read across all users (the caller runs
            under an RLS bypass); ``user_id`` is then only informational.

    Returns:
        A ``UsageSummary`` with call counts, token sums, and the
        average call duration.
    """
    if sitewide:
        return await LLMUsageRepository(db).get_summary_sitewide(
            start=start,
            end=end,
            project_id=project_id,
            worker=worker,
            model=model,
        )
    return await LLMUsageRepository(db).get_summary(
        user_id,
        start=start,
        end=end,
        project_id=project_id,
        worker=worker,
        model=model,
    )
