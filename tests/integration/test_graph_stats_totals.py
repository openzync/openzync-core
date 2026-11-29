"""Integration tests for graph-stats aggregation over two projects.

Covers the ``asyncio.gather`` fan-out in ``GraphStatsService`` with a
stub backend (no graph container needed):

    1. ``entity_totals`` sums entities across projects, 24h windowed.
    2. ``entity_counts_per_day`` buckets creations per UTC day.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from services.graph_stats_service import GraphStatsService

pytestmark = pytest.mark.integration


class _StubBackend:
    """Minimal graph backend: canned entities per project."""

    def __init__(self, rows: dict[UUID, list[dict[str, Any]]]) -> None:
        self._rows = rows

    async def get_all_entities(
        self, user_id: UUID, project_id: UUID,
    ) -> list[dict[str, Any]]:
        return self._rows[project_id]


def _entity(created_at: datetime | None) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "name": "node",
        "created_at": created_at.isoformat() if created_at else None,
    }


class TestGraphStatsTotals:
    """Totals + per-day buckets across two projects (gather path)."""

    @pytest.mark.asyncio
    async def test_totals_and_per_day_two_projects(
        self, isolated_app: Any,
    ) -> None:
        """Totals sum both projects; per-day buckets split by UTC date."""
        now = datetime.now(UTC)
        old = now - timedelta(days=3)
        user_id = uuid4()
        project_a, project_b = uuid4(), uuid4()
        backend = _StubBackend({
            # project A: 2 recent + 1 old; project B: 2 recent.
            project_a: [_entity(now), _entity(now), _entity(old)],
            project_b: [_entity(now), _entity(now)],
        })

        async with isolated_app.state.db_session_factory() as db:
            service = GraphStatsService(db, backend)  # type: ignore[arg-type]
            total, recent = await service.entity_totals(
                user_id, [project_a, project_b]
            )
            per_day = await service.entity_counts_per_day(
                user_id,
                [project_a, project_b],
                start=now - timedelta(days=7),
                end_exclusive=now + timedelta(days=1),
            )

        assert total == 5
        assert recent == 4
        assert sum(per_day.values()) == 5
        assert per_day[now.date().isoformat()] == 4
        assert per_day[old.date().isoformat()] == 1
