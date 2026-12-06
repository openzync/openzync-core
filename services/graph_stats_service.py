"""Backend-backed graph aggregates for admin observability endpoints.

Replaces direct reads of the PostgreSQL graph stub tables
(``graph_entities`` / ``graph_observations`` / ``graph_relationships`` —
never written by the FalkorDB/SurrealDB paths) with counts derived from
the platform-configured graph backend (``get_all_entities``,
``get_all_relationships``, paginated ``get_observations``) plus Python-side
aggregation.  Only aggregate numbers leave this service — entity rows are
never exposed via the admin API.

Each project is paired with its owner's user ID: FalkorDB keys graphs
``openzync_{user_id}_{project_id}``, so site-wide / ``?user_id=`` fan-out
must read every project under its own owner, not the caller's ID.

A ``None`` backend (graph disabled, or backend unresolvable) yields zeros,
not errors: admin summary endpoints must stay available in degraded mode,
mirroring how Prometheus outages degrade rather than fail the summary.
Every degraded path logs loudly.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog

from repositories.project_repository import ProjectRepository

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from packages.graph_backend.interface import GraphBackend

logger = structlog.get_logger(__name__)

_PROJECT_PAGE_SIZE: int = 200
_OBSERVATION_PAGE_SIZE: int = 200


def _parse_ts(raw: Any) -> datetime | None:
    """Parse a backend ``created_at`` value into an aware datetime.

    Returns ``None`` for missing or unparseable values — the caller counts
    the entity in totals but skips time-bucketing it.
    """
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _bucket_per_day(
    groups: list[list[dict[str, Any]]],
    start: datetime,
    end_exclusive: datetime | None,
) -> dict[str, int]:
    """Bucket ``created_at`` values per UTC day within ``[start, end)``.

    Rows with missing/unparseable ``created_at`` are skipped (counted in
    the skipped debug log) — they still count toward totals.

    Args:
        groups: Per-project row groups from the graph backend.
        start: Window start (inclusive).
        end_exclusive: Window end (exclusive), or ``None`` for open-ended.

    Returns:
        ``{date_iso: count}`` with UTC date-only keys (``YYYY-MM-DD``).
    """
    per_day: dict[str, int] = {}
    skipped = 0
    for group in groups:
        for row in group:
            ts = _parse_ts(row.get("created_at"))
            if ts is None:
                skipped += 1
                continue
            if ts < start:
                continue
            if end_exclusive is not None and ts >= end_exclusive:
                continue
            day = ts.astimezone(UTC).date().isoformat()
            per_day[day] = per_day.get(day, 0) + 1
    if skipped:
        logger.debug(
            "graph_stats.per_day_skipped_unparseable",
            skipped=skipped,
        )
    return per_day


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
        sitewide: bool = False,
    ) -> list[tuple[UUID, UUID]]:
        """Resolve ``(owner_user_id, project_id)`` pairs for a graph query.

        Pairs (not bare project IDs) because FalkorDB keys graphs
        ``openzync_{user_id}_{project_id}`` — every project must be read
        under its owner's ID, not the caller's.

        A concrete ``project_id`` passes through as
        ``[(user_id, project_id)]`` (ownership validated upstream);
        ``None`` fans out to projects (paginated — orgs may exceed one
        page).

        ``include_archived=False`` (the default) skips archived projects. Pass
        ``True`` for **inventory** aggregates only: archiving is a soft delete
        that preserves data, so counting entities must not shrink when a
        project is archived. Progress aggregates should keep the default.

        Args:
            user_id: Tenant scope (the effective user for non-sitewide
                reads).
            project_id: Explicit project scope, or ``None`` for fan-out.
            include_archived: If ``True``, fan out to archived projects too.
                Has no effect when ``project_id`` is given — an explicit scope
                is honoured verbatim.
            sitewide: If ``True``, list every project in the org (the
                caller runs under an RLS bypass); otherwise list only
                ``user_id``'s projects.

        Returns:
            ``(owner_user_id, project_id)`` pairs in scope.
        """
        if project_id is not None:
            return [(user_id, project_id)]
        repo = ProjectRepository(self._db)
        pairs: list[tuple[UUID, UUID]] = []
        offset = 0
        while True:
            page = await repo.list(
                user_id=None if sitewide else user_id,
                limit=_PROJECT_PAGE_SIZE,
                offset=offset,
                include_archived=include_archived,
            )
            if not page:
                break
            pairs.extend((p.user_id, p.id) for p in page)
            if len(page) < _PROJECT_PAGE_SIZE:
                break
            offset += _PROJECT_PAGE_SIZE
        return pairs

    async def entity_totals(
        self, project_pairs: list[tuple[UUID, UUID]]
    ) -> tuple[int, int]:
        """Return ``(entities_total, entities_24h)`` across projects.

        Counts come from ``get_all_entities`` + Python-side ``len()``;
        the 24h window filters on parsed ``created_at`` (unparseable
        timestamps count toward the total only). Per-project backend
        calls fan out via ``asyncio.gather`` — the backend client is
        pool-backed and concurrency-safe (no shared ``AsyncSession``).

        Args:
            project_pairs: ``(owner_user_id, project_id)`` pairs in scope.

        Returns:
            Tuple of ``(entities_total, entities_24h)``; ``(0, 0)`` when
            no backend is resolved (logged loudly).
        """
        if self._backend is None:
            logger.warning(
                "graph_stats.no_backend_totals_zero",
                pairs_count=len(project_pairs),
            )
            return 0, 0
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        total = 0
        recent = 0
        all_entities = await asyncio.gather(
            *(
                self._backend.get_all_entities(owner_id, pid)
                for owner_id, pid in project_pairs
            )
        )
        for entities in all_entities:
            total += len(entities)
            recent += sum(
                1
                for e in entities
                if (ts := _parse_ts(e.get("created_at"))) is not None and ts >= cutoff
            )
        return total, recent

    async def entity_counts_per_day(
        self,
        project_pairs: list[tuple[UUID, UUID]],
        start: datetime,
        end_exclusive: datetime | None,
    ) -> dict[str, int]:
        """Bucket entity creations per UTC day within ``[start, end)``.

        Args:
            project_pairs: ``(owner_user_id, project_id)`` pairs in scope.
            start: Window start (inclusive).
            end_exclusive: Window end (exclusive), or ``None`` for open-ended.

        Returns:
            ``{date_iso: count}`` with UTC date-only keys (``YYYY-MM-DD``);
            ``{}`` when no backend is resolved (logged loudly). Rows with
            missing/unparseable ``created_at`` are skipped at debug level.
            Per-project backend calls fan out via ``asyncio.gather``
            (pool-backed, concurrency-safe client).
        """
        if self._backend is None:
            logger.warning(
                "graph_stats.no_backend_per_day_empty",
                pairs_count=len(project_pairs),
            )
            return {}
        all_entities = await asyncio.gather(
            *(
                self._backend.get_all_entities(owner_id, pid)
                for owner_id, pid in project_pairs
            )
        )
        return _bucket_per_day(list(all_entities), start, end_exclusive)

    async def relationship_total(
        self, project_pairs: list[tuple[UUID, UUID]]
    ) -> int:
        """Return the count of currently-active relationships in scope.

        ``get_all_relationships`` returns only non-expired rows
        (``invalid_at IS NULL``), so this is the active-edge inventory.

        Args:
            project_pairs: ``(owner_user_id, project_id)`` pairs in scope.

        Returns:
            Total active relationships; ``0`` when no backend is resolved
            (logged loudly).
        """
        if self._backend is None:
            logger.warning(
                "graph_stats.no_backend_relationship_total_zero",
                pairs_count=len(project_pairs),
            )
            return 0
        groups = await asyncio.gather(
            *(
                self._backend.get_all_relationships(owner_id, pid)
                for owner_id, pid in project_pairs
            )
        )
        return sum(len(group) for group in groups)

    async def relationship_counts_per_day(
        self,
        project_pairs: list[tuple[UUID, UUID]],
        start: datetime,
        end_exclusive: datetime | None,
    ) -> dict[str, int]:
        """Bucket active-relationship creations per UTC day in ``[start, end)``.

        Edges are currently-active relationships
        (``get_all_relationships`` returns ``invalid_at IS NULL`` only)
        bucketed by creation date; day keys are UTC.

        Args:
            project_pairs: ``(owner_user_id, project_id)`` pairs in scope.
            start: Window start (inclusive).
            end_exclusive: Window end (exclusive), or ``None`` for open-ended.

        Returns:
            ``{date_iso: count}`` with UTC date-only keys; ``{}`` when no
            backend is resolved (logged loudly). Rows with
            missing/unparseable ``created_at`` are skipped at debug level.
        """
        if self._backend is None:
            logger.warning(
                "graph_stats.no_backend_relationship_per_day_empty",
                pairs_count=len(project_pairs),
            )
            return {}
        groups = await asyncio.gather(
            *(
                self._backend.get_all_relationships(owner_id, pid)
                for owner_id, pid in project_pairs
            )
        )
        return _bucket_per_day(list(groups), start, end_exclusive)

    async def _fetch_all_observations(
        self, owner_user_id: UUID, project_id: UUID
    ) -> list[dict[str, Any]]:
        """Fetch every observation for one project via cursor pagination.

        Args:
            owner_user_id: Project owner (graph scope).
            project_id: Project scope.

        Returns:
            All observation dicts for the pair. Pagination stops when
            ``has_more`` is false; a ``next_cursor`` that is ``None`` or
            repeats also stops the walk (logged loudly) so a misbehaving
            backend cannot loop forever.
        """
        collected: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        while True:
            page = await self._backend.get_observations(
                owner_user_id,
                project_id,
                limit=_OBSERVATION_PAGE_SIZE,
                cursor=cursor,
            )
            collected.extend(page.get("items") or [])
            if not page.get("has_more"):
                break
            next_cursor = page.get("next_cursor")
            if next_cursor is None or next_cursor in seen_cursors:
                logger.warning(
                    "graph_stats.observations_pagination_stalled",
                    user_id=str(owner_user_id),
                    project_id=str(project_id),
                    cursor=str(cursor),
                    next_cursor=str(next_cursor),
                )
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return collected

    async def observation_counts_per_day(
        self,
        project_pairs: list[tuple[UUID, UUID]],
        start: datetime,
        end_exclusive: datetime | None,
    ) -> dict[str, int]:
        """Bucket observation creations per UTC day within ``[start, end)``.

        Args:
            project_pairs: ``(owner_user_id, project_id)`` pairs in scope.
            start: Window start (inclusive).
            end_exclusive: Window end (exclusive), or ``None`` for open-ended.

        Returns:
            ``{date_iso: count}`` with UTC date-only keys; ``{}`` when no
            backend is resolved (logged loudly). Rows with
            missing/unparseable ``created_at`` are skipped at debug level.
        """
        if self._backend is None:
            logger.warning(
                "graph_stats.no_backend_observation_per_day_empty",
                pairs_count=len(project_pairs),
            )
            return {}
        groups = await asyncio.gather(
            *(
                self._fetch_all_observations(owner_id, pid)
                for owner_id, pid in project_pairs
            )
        )
        return _bucket_per_day(list(groups), start, end_exclusive)
