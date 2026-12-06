"""Unit tests for the backend-based ``reconcile_graph_edges`` cron task.

For each project: effective-at-now fact triples come from Postgres,
relationships/entities from the owner's graph backend; stale edges
(no matching fact triple, not touching merged entities) enqueue one
``expire_graph_edges`` job each. No I/O — session factory, project
listing, backend resolution, backend, and enqueue are mocked.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from services.worker.worker_settings import settings
from workers.tasks.reconcile_graph_edges import reconcile_graph_edges

pytestmark = pytest.mark.unit

OWNER_ID = UUID("00000000-0000-0000-0000-000000000001")
OTHER_OWNER_ID = UUID("00000000-0000-0000-0000-000000000009")
PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")
PROJECT_ID_2 = UUID("00000000-0000-0000-0000-000000000003")
SRC_ENTITY = UUID("00000000-0000-0000-0000-00000000aaaa")
TGT_ENTITY = UUID("00000000-0000-0000-0000-00000000bbbb")
EDGE_ID = "00000000-0000-0000-0000-000000000100"

MOD = "workers.tasks.reconcile_graph_edges"


def _project(project_id: UUID = PROJECT_ID, owner_id: UUID = OWNER_ID) -> SimpleNamespace:
    return SimpleNamespace(id=project_id, user_id=owner_id)


def _fact_row(
    subject: UUID = SRC_ENTITY,
    predicate: str = "works_at",
    obj: UUID = TGT_ENTITY,
) -> SimpleNamespace:
    return SimpleNamespace(
        subject_entity_id=subject, predicate=predicate, object_entity_id=obj
    )


def _rel(**overrides) -> dict:
    rel = {
        "id": EDGE_ID,
        "source_id": str(SRC_ENTITY),
        "target_id": str(TGT_ENTITY),
        "relationship_type": "works_at",
    }
    rel.update(overrides)
    return rel


def _make_db(fact_rows: list[SimpleNamespace]) -> AsyncMock:
    db = AsyncMock()
    db.__aenter__.return_value = db
    db.__aexit__.return_value = None
    result = MagicMock()
    result.all.return_value = fact_rows
    db.execute = AsyncMock(return_value=result)
    db.rollback = AsyncMock()
    return db


def _make_backend(
    rels: list[dict] | None = None, entities: list[dict] | None = None
) -> AsyncMock:
    backend = AsyncMock()
    backend.get_all_relationships = AsyncMock(return_value=rels or [])
    backend.get_all_entities = AsyncMock(return_value=entities or [])
    return backend


def _factory(db: AsyncMock) -> MagicMock:
    factory = MagicMock()
    factory.return_value = db
    return factory


class _ExpiringProject:
    """ORM Project double: attribute access raises once ``state`` flips.

    Simulates SQLAlchemy expiry — after a rollback, attached ORM
    instances are expired and lazy-loading them in async context
    raises (MissingGreenlet). SimpleNamespace doubles masked this.
    """

    def __init__(self, user_id: UUID, project_id: UUID, state: dict) -> None:
        self._user_id = user_id
        self._project_id = project_id
        self._state = state

    def _check(self) -> None:
        if self._state["expired"]:
            raise RuntimeError("MissingGreenlet: lazy load after rollback")

    @property
    def user_id(self) -> UUID:
        self._check()
        return self._user_id

    @property
    def id(self) -> UUID:
        self._check()
        return self._project_id


class _Harness:
    """Patches the cron's collaborators and captures enqueued jobs."""

    def __init__(
        self,
        *,
        projects: list[SimpleNamespace] | None = None,
        fact_rows: list[SimpleNamespace] | None = None,
        backend: AsyncMock | None = None,
        resolve_side_effect=None,
    ) -> None:
        self.db = _make_db(fact_rows or [])
        self.backend = backend if backend is not None else _make_backend()
        self.projects = projects or [_project()]
        self.enqueued: list[dict] = []
        self.resolve_side_effect = resolve_side_effect
        self.repo: MagicMock | None = None
        self.bypass = AsyncMock()
        self.resolve = AsyncMock(
            return_value=self.backend, side_effect=resolve_side_effect
        )
        self.ctx = {
            "db_session_factory": _factory(self.db),
            "redis": AsyncMock(),
        }

    async def _enqueue(self, _redis, **kwargs) -> bool:
        self.enqueued.append(kwargs)
        return True

    def patches(self):
        repo = MagicMock()
        repo.list_all = AsyncMock(return_value=self.projects)
        self.repo = repo
        return (
            patch(f"{MOD}.rls.set_bypass_rls", self.bypass),
            patch(
                f"{MOD}.ProjectRepository", return_value=repo
            ),
            patch(f"{MOD}.resolve_graph_backend", self.resolve),
            patch(
                f"{MOD}.enqueue_reconcile_job",
                AsyncMock(side_effect=self._enqueue),
            ),
        )

    async def run(self, **extra_patches) -> str:
        patches = list(self.patches()) + list(extra_patches.values())
        for p in patches:
            p.start()
        try:
            return await reconcile_graph_edges(self.ctx)
        finally:
            for p in patches:
                p.stop()


class TestReconcileGraphEdges:
    """Stale-edge detection against backend relationships + PG facts."""

    @pytest.mark.asyncio
    async def test_stale_edge_enqueued_with_provenance(self) -> None:
        """Rel with no matching fact triple → expire job carrying edge id."""
        h = _Harness(backend=_make_backend(rels=[_rel()]))

        summary = await h.run()

        assert summary == (
            "Enqueued 1 edge expiries (from 1 scanned, "
            "0 skipped_empty, 0 skipped_merged, 0 errors)"
        )
        assert h.bypass.await_count >= 1
        assert h.repo is not None
        h.repo.list_all.assert_awaited_once_with(include_archived=True)
        assert len(h.enqueued) == 1
        job = h.enqueued[0]
        assert job["task"] == "expire_graph_edges"
        assert job["queue"] == settings.low_queue_full
        assert job["user_id"] == str(OWNER_ID)
        assert job["project_id"] == str(PROJECT_ID)
        assert job["source_id"] == str(SRC_ENTITY)
        assert job["target_id"] == str(TGT_ENTITY)
        assert job["relationship_type"] == "works_at"
        # Edge id is both dedup id and fact provenance (no superseding fact).
        assert job["dedup_id"] == EDGE_ID
        assert job["fact_id"] == EDGE_ID

    @pytest.mark.asyncio
    async def test_stale_edge_with_type_key_variant(self) -> None:
        """``type`` key (SurrealDB shape) resolves like ``relationship_type``."""
        rel = _rel(type="knows")
        del rel["relationship_type"]
        h = _Harness(backend=_make_backend(rels=[rel]))

        summary = await h.run()

        assert "Enqueued 1" in summary
        assert h.enqueued[0]["relationship_type"] == "knows"

    @pytest.mark.asyncio
    async def test_matching_fact_is_noop(self) -> None:
        """Rel re-asserted by an effective fact → nothing enqueued."""
        h = _Harness(
            fact_rows=[_fact_row()], backend=_make_backend(rels=[_rel()])
        )

        summary = await h.run()

        assert summary.startswith("Enqueued 0 edge expiries (from 1 scanned")
        assert h.enqueued == []

    @pytest.mark.asyncio
    async def test_merged_touching_rel_skipped(self) -> None:
        """Rel touching a merged entity is skipped, never enqueued."""
        h = _Harness(
            backend=_make_backend(
                rels=[_rel()],
                entities=[{"id": str(SRC_ENTITY), "is_merged": True}],
            )
        )

        summary = await h.run()

        assert "0 skipped_empty, 1 skipped_merged" in summary
        assert h.enqueued == []

    @pytest.mark.asyncio
    async def test_empty_field_rel_skipped(self) -> None:
        """Rel missing a target is skipped as empty."""
        h = _Harness(backend=_make_backend(rels=[_rel(target_id="")]))

        summary = await h.run()

        assert "1 skipped_empty" in summary
        assert h.enqueued == []

    @pytest.mark.asyncio
    async def test_missing_edge_id_uses_sha256_dedup(self) -> None:
        """No rel ``id`` → sha256(owner|project|src|tgt|type) dedup/provenance."""
        rel = _rel()
        del rel["id"]
        expected = hashlib.sha256(
            f"{OWNER_ID}|{PROJECT_ID}|{SRC_ENTITY}|{TGT_ENTITY}|works_at".encode()
        ).hexdigest()
        h = _Harness(backend=_make_backend(rels=[rel]))

        await h.run()

        assert h.enqueued[0]["dedup_id"] == expected
        assert h.enqueued[0]["fact_id"] == expected

    @pytest.mark.asyncio
    async def test_batch_cap_truncates(self) -> None:
        """Enqueues stop at RECONCILE_BATCH_SIZE."""
        rels = [
            _rel(id=f"edge-{i}", target_id=str(TGT_ENTITY))
            for i in range(3)
        ]
        h = _Harness(backend=_make_backend(rels=rels))

        summary = await h.run(cap=patch(f"{MOD}.RECONCILE_BATCH_SIZE", 2))

        assert len(h.enqueued) == 2
        assert summary.startswith("Enqueued 2 edge expiries")

    @pytest.mark.asyncio
    async def test_resolution_failure_cached_per_owner(self) -> None:
        """A failed owner resolution is not retried for its other projects."""
        h = _Harness(
            projects=[_project(), _project(PROJECT_ID_2)],
            resolve_side_effect=RuntimeError("backend down"),
        )

        summary = await h.run()

        assert h.resolve.await_count == 1
        assert "1 errors" in summary
        assert h.enqueued == []

    @pytest.mark.asyncio
    async def test_missing_session_factory_skips(self) -> None:
        summary = await reconcile_graph_edges(ctx={"redis": AsyncMock()})
        assert summary == "Skipped: no db_session_factory in ARQ ctx"

    @pytest.mark.asyncio
    async def test_missing_redis_skips(self) -> None:
        summary = await reconcile_graph_edges(
            ctx={"db_session_factory": _factory(_make_db([]))}
        )
        assert summary == "Skipped: no redis in ARQ ctx"

    @pytest.mark.asyncio
    async def test_rollback_expiry_second_project_still_enqueued(self) -> None:
        """Materialized pairs survive a per-project rollback; old code died.

        Why this pins the fix: the rollback handlers expire attached
        ORM Project objects. The old loop re-read ``p.user_id``/``p.id``
        on iteration 2 and raised MissingGreenlet, aborting the tick.
        Materializing ``(owner_id, project_id)`` tuples right after
        ``list_all`` makes iteration 2 read plain tuples instead.
        """
        state = {"expired": False}
        events: list[str] = []

        async def _bypass(*_args) -> None:
            events.append("bypass")

        async def _rollback() -> None:
            state["expired"] = True
            events.append("rollback")

        h = _Harness(
            projects=[
                _ExpiringProject(OWNER_ID, PROJECT_ID, state),  # type: ignore[arg-type]
                _ExpiringProject(OWNER_ID, PROJECT_ID_2, state),  # type: ignore[arg-type]
            ],
            backend=_make_backend(rels=[_rel()]),
        )
        h.bypass = AsyncMock(side_effect=_bypass)
        h.db.rollback = AsyncMock(side_effect=_rollback)
        facts_ok = MagicMock()
        facts_ok.all.return_value = []
        # Iteration 1's facts query faults (-> rollback); iteration 2 works.
        h.db.execute = AsyncMock(
            side_effect=[RuntimeError("db fault"), facts_ok]
        )

        summary = await h.run()

        assert summary == (
            "Enqueued 1 edge expiries (from 1 scanned, "
            "0 skipped_empty, 0 skipped_merged, 1 errors)"
        )
        # Bypass re-applied AFTER the rollback (SET LOCAL was discarded).
        assert events == ["bypass", "rollback", "bypass"]
        assert state["expired"] is True
        assert len(h.enqueued) == 1
        assert h.enqueued[0]["project_id"] == str(PROJECT_ID_2)
        assert h.repo is not None
        h.repo.list_all.assert_awaited_once_with(include_archived=True)

    @pytest.mark.asyncio
    async def test_enqueue_failure_counted_and_tick_continues(self) -> None:
        """Enqueue raising for one stale edge: errors++, tick completes."""
        h = _Harness(
            backend=_make_backend(rels=[_rel(), _rel(id="edge-2")])
        )

        async def _flaky(_redis, **kwargs) -> bool:
            if kwargs["dedup_id"] == EDGE_ID:
                raise RuntimeError("redis down")
            h.enqueued.append(kwargs)
            return True

        h._enqueue = _flaky  # type: ignore[method-assign]

        summary = await h.run()

        assert summary == (
            "Enqueued 1 edge expiries (from 2 scanned, "
            "0 skipped_empty, 0 skipped_merged, 1 errors)"
        )
        assert [job["dedup_id"] for job in h.enqueued] == ["edge-2"]
