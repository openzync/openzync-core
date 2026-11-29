"""Admin LLM usage read API — HTTP adapter layer only.

Exposes metered inference rows for the authenticated user scope,
windowed by days/from/to with optional project/worker/model filters,
plus aggregates over the same window. No SQL here — all queries go
through ``services.usage_service``.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.rls import rls_bypass
from core.sorting import SortSpec
from dependencies.auth import get_user_id, resolve_platform_scope
from dependencies.db import get_db
from schemas.llm_usage import (
    LlmUsageDailyBucket,
    LLMUsageDailyListResponse,
    LLMUsageListResponse,
    LLMUsageResponse,
    UsageSummaryResponse,
)
from services.usage_service import list_usage, list_usage_daily, summarize_usage

logger = structlog.get_logger(__name__)

router = APIRouter(
    prefix="/v1/admin/llm-usage",
    tags=["Admin - LLM Usage"],
)

LLMUsageSortBy = Literal["created_at", "duration_ms", "model", "total_tokens"]
"""Whitelisted sort keys for the usage endpoint."""


def _resolve_window(
    days: int | None,
    from_date: date | None,
    to_date: date | None,
) -> tuple[datetime, datetime | None]:
    """Resolve query window into (start, end_exclusive).

    Rules:
    - If both from and to provided: use custom range, validate from<=to,
      build start at 00:00 UTC of from_date and end_exclusive at 00:00 UTC
      of to_date+1d. Ignore days.
    - Elif days is not None: start = now - days, no end filter.
    - Else: default days=30.

    Raises 422 if only one of from/to is provided or if from > to.
    """
    if from_date is not None or to_date is not None:
        if from_date is None or to_date is None:
            raise HTTPException(
                status_code=422,
                detail="Both `from` and `to` must be provided together",
            )
        if from_date > to_date:
            raise HTTPException(
                status_code=422,
                detail="`from` must be <= `to`",
            )
        start = datetime.combine(from_date, time.min, tzinfo=UTC)
        end_exclusive = datetime.combine(
            to_date + timedelta(days=1), time.min, tzinfo=UTC
        )
        return start, end_exclusive
    if days is not None:
        start = datetime.now(UTC) - timedelta(days=days)
        return start, None
    start = datetime.now(UTC) - timedelta(days=30)
    return start, None


@router.get(
    "",
    response_model=LLMUsageListResponse | LLMUsageDailyListResponse,
    summary="List metered LLM usage",
    description=(
        "Returns paginated metering rows for the authenticated user scope "
        "plus aggregates over the same window. Windowed by days/from/to "
        "with optional project_id, worker, and model filters. "
        "Default window is last 30 days. "
        "Pass ``group_by=day`` for sparse per-day buckets "
        "(``{date, total_tokens, calls}``, newest first) instead of rows; "
        "limit/offset then paginate days and ``total`` is the day count."
    ),
)
async def list_llm_usage(
    request: Request,
    days: int | None = Query(default=None, ge=1, le=365),
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    project_id: UUID | None = Query(default=None),
    target_user_id: UUID | None = Query(default=None, alias="user_id"),
    worker: str | None = Query(default=None),
    model: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    sort_by: LLMUsageSortBy | None = Query(default=None),
    sort_dir: Literal["asc", "desc"] = Query(default="desc"),
    group_by: Literal["day"] | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_user_id),
) -> LLMUsageListResponse | LLMUsageDailyListResponse:
    """List metering rows with a window summary.

    ``platform:manage`` holders read site-wide by default; ``user_id``
    scopes a holder's read to one user, ``project_id`` to one project
    (both together is 422; non-holders passing ``user_id`` get 403, and
    a ``project_id`` they do not own gets 403).

    Args:
        request: FastAPI request (app-state Redis for the holder check).
        days: Look-back window in days (1-365). Ignored if from/to provided.
        from_date: Inclusive start date (YYYY-MM-DD).
        to_date: Inclusive end date (YYYY-MM-DD).
        project_id: Optional project scope filter.
        target_user_id: Holder-only user filter (``?user_id=``).
        worker: Optional worker label filter (e.g. ``enrich_episode``).
        model: Optional model identifier filter.
        limit: Max rows per page (1-500). Paginates day buckets when grouped.
        offset: Pagination offset.
        sort_by: Sort key (``created_at``, ``duration_ms``, ``model``,
            ``total_tokens``). Ignored when ``group_by=day`` (buckets
            order by date; ``sort_dir`` still honored).
        sort_dir: Sort direction (rows and ``group_by=day`` buckets).
        group_by: ``None`` for metering rows (default); ``"day"`` for sparse
            per-day buckets. Any other value is rejected with 422.
        db: Async database session.
        user_id: Authenticated user ID (from JWT or API key).

    Returns:
        ``LLMUsageListResponse`` with rows, total, and summary — or, when
        ``group_by=day``, ``LLMUsageDailyListResponse`` with day buckets.
        # ⚠️ BREAKING (grouped only): total=data day-bucket count, not call count.
    """
    effective, sitewide = await resolve_platform_scope(
        request, db, target_user_id, project_id
    )
    start, end_exclusive = _resolve_window(days, from_date, to_date)

    async def _build() -> LLMUsageListResponse | LLMUsageDailyListResponse:
        if group_by == "day":
            buckets, day_total = await list_usage_daily(
                db,
                user_id=effective,
                start=start,
                end=end_exclusive,
                project_id=project_id,
                worker=worker,
                model=model,
                limit=limit,
                offset=offset,
                sitewide=sitewide,
                sort_dir=sort_dir,
            )
            summary = await summarize_usage(
                db,
                user_id=effective,
                start=start,
                end=end_exclusive,
                project_id=project_id,
                worker=worker,
                model=model,
                sitewide=sitewide,
            )
            return LLMUsageDailyListResponse(
                data=[
                    LlmUsageDailyBucket(
                        date=bucket.day.date().isoformat(),
                        total_tokens=bucket.total_tokens,
                        calls=bucket.calls,
                    )
                    for bucket in buckets
                ],
                total=day_total,
                summary=UsageSummaryResponse(
                    calls=summary.calls,
                    prompt_tokens=summary.prompt_tokens,
                    completion_tokens=summary.completion_tokens,
                    reasoning_tokens=summary.reasoning_tokens,
                    total_tokens=summary.total_tokens,
                    avg_duration_ms=summary.avg_duration_ms,
                ),
            )

        sort = SortSpec(sort_by=sort_by, sort_dir=sort_dir)

        rows, total = await list_usage(
            db,
            user_id=effective,
            start=start,
            end=end_exclusive,
            project_id=project_id,
            worker=worker,
            model=model,
            limit=limit,
            offset=offset,
            sort=sort,
            sitewide=sitewide,
        )
        summary = await summarize_usage(
            db,
            user_id=effective,
            start=start,
            end=end_exclusive,
            project_id=project_id,
            worker=worker,
            model=model,
            sitewide=sitewide,
        )
        return LLMUsageListResponse(
            data=[LLMUsageResponse.model_validate(row) for row in rows],
            total=total,
            summary=UsageSummaryResponse(
                calls=summary.calls,
                prompt_tokens=summary.prompt_tokens,
                completion_tokens=summary.completion_tokens,
                reasoning_tokens=summary.reasoning_tokens,
                total_tokens=summary.total_tokens,
                avg_duration_ms=summary.avg_duration_ms,
            ),
        )

    ctx = (
        rls_bypass(db) if (effective != UUID(user_id) or sitewide) else nullcontext()
    )
    async with ctx:
        return await _build()
