"""Backend-backed graph aggregates for admin observability endpoints.

Replaces direct reads of the PostgreSQL ``graph_entities`` stub table
(never written by the FalkorDB/SurrealDB paths) with server-side
``COUNT(*) GROUP BY`` day per project.  Only aggregate numbers leave this
service — entity rows are never exposed via the admin API.

A ``None`` backend (graph disabled, or backend unresolvable) yields zeros,
not errors: admin summary endpoints must stay available in degraded mode,
mirroring how Prometheus outages degrade rather than fail the summary.
Every degraded path logs loudly.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from repositories.project_repository import ProjectRepository

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from packages.graph_backend.interface import GraphBackend

logger = structlog.get_logger(__name__)

_PROJECT_PAGE_SIZE: int = 200


class GraphStatsService:
    """Aggregate entity counts from the graph backend for admin endpoints."""

    def __init__(self, db: AsyncSession, backend: GraphBackend | None) -> None:
        self._db = db
        self._backend = backend

    async def resolve_project_ids(
        self,
        user_id: UUID,
        project_id: UUID | None,
        *,
        include_archived: bool = False,
    ) -> list[UUID]:
        """Resolve the project scope for a user-wide or project-scoped query.

        A concrete ``project_id`` passes through; ``None`` fans out to the
        org's projects (paginated — orgs may exceed one page).

        ``include_archived=False`` (the default) skips archived projects. Pass
        ``True`` for **inventory** aggregates only: archiving is a soft delete
        that preserves data, so counting entities must not shrink when a
        project is archived. Progress aggregates should keep the default.

        Args:
            user_id: Tenant scope.
            project_id: Explicit project scope, or ``None`` for user scope.
            include_archived: If ``True``, fan out to archived projects too.
                Has no effect when ``project_id`` is given — an explicit scope
                is honoured verbatim.

        Returns:
            The list of project UUIDs in scope.
        """
        if project_id is not None:
            return [project_id]
        repo = ProjectRepository(self._db)
        ids: list[UUID] = []
        offset = 0
        while True:
            page = await repo.list(

                user_id=None,
                limit=_PROJECT_PAGE_SIZE,
                offset=offset,
                include_archived=include_archived,
            )
            if not page:
                break
            ids.extend(p.id for p in page)
            if len(page) < _PROJECT_PAGE_SIZE:
                break
            offset += _PROJECT_PAGE_SIZE
        return ids

    async def entity_totals(
        self, user_id: UUID, project_ids: list[UUID]
    ) -> tuple[int, int]:
        """Return ``(entities_total, entities_24h)`` across projects.

        Server-side ``COUNT(*) GROUP BY`` day per project (fanned out via
        ``asyncio.gather`` — the backend client is pool-backed and
        concurrency-safe); the 24h window sums day buckets at/after the
        cutoff date. Per-day maps are one row per day, never entity rows.
        """
        if self._backend is None:
            logger.warning(
                "graph_stats.no_backend_totals_zero",
                user_id=str(user_id),
            )
            return 0, 0
        cutoff_day = (datetime.now(UTC) - timedelta(hours=24)).date().isoformat()
        per_project = await asyncio.gather(
            *(self._backend.count_entities_by_day(user_id, pid) for pid in project_ids)
        )
        total = sum(sum(day_counts.values()) for day_counts in per_project)
        recent = sum(
            cnt
            for day_counts in per_project
            for day, cnt in day_counts.items()
            if day >= cutoff_day
        )
        return total, recent

    async def entity_counts_per_day(
        self,
        user_id: UUID,
        project_ids: list[UUID],
        start: datetime,
        end_exclusive: datetime | None,
    ) -> dict[str, int]:
        """Bucket entity creations per UTC day within ``[start, end)``.

        Returns ``{date_iso: count}`` with date-only keys (``YYYY-MM-DD``).
        Server-side ``COUNT(*) GROUP BY`` day per project (fanned out via
        ``asyncio.gather``); the window filter applies to day keys here.
        Per-day maps are one row per day, never entity rows.
        """
        if self._backend is None:
            logger.warning(
                "graph_stats.no_backend_per_day_empty",
                user_id=str(user_id),
            )
            return {}
        start_day = start.date().isoformat()
        end_day = end_exclusive.date().isoformat() if end_exclusive is not None else None
        per_day: dict[str, int] = {}
        per_project = await asyncio.gather(
            *(self._backend.count_entities_by_day(user_id, pid) for pid in project_ids)
        )
        for day_counts in per_project:
            for day, cnt in day_counts.items():
                if day < start_day:
                    continue
                if end_day is not None and day >= end_day:
                    continue
                per_day[day] = per_day.get(day, 0) + cnt
        return per_day
