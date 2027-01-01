"""Integration parity tests for FalkorDB frontier-BFS traversal.

Seeds a deterministic graph in the session FalkorDB testcontainer and
asserts ``traverse()`` / ``retrieve_graph()`` return the exact expected
``(id, depth|distance)`` set against the *observed* backend behaviour
(the smoke contract), including the as-of temporal filter: edges with
``invalid_at`` in the past and edges whose ``valid_from`` is in the
future must not be followed.

Traversal is a level-synchronous frontier BFS: one ``get_entity`` for the
start node plus one single-hop query per hop, so round-trip count is
O(depth) — ``1 + hops`` — and never scales with the number of visited
nodes or edges.  Seed shape (12 + 12) keeps per-test seeding cheap in CI
while depths 0/1/2 are pinned exactly; the query-count test compares
max_depth 1 (13 nodes) against max_depth 2 (25 nodes) to show the count
tracks hops only.

Graph key derives from user_id + project_id, so the fixed UUIDs below
isolate this seed from every other test's graph in the shared container.
Seeding is idempotent across tests in a session: ``create_entity``
MERGEs by name (ids stable on re-seed) and edges MERGE by endpoint +
type, so each test can re-seed the same graph safely.
"""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

import pytest

USER_ID = UUID("00000000-0000-0000-0000-00000000aa01")
PROJECT_ID = UUID("00000000-0000-0000-0000-00000000aa02")

HUB_SEARCH_TOKEN = "parityhubtoken"  # noqa: S105 — test fixture token
LEAF_COUNT = 12
DEEP_COUNT = 12


class _SeededGraph(NamedTuple):
    """Deterministic seed outcome: hub id, expected depths, excluded ids."""

    hub_id: UUID
    expected_by_id: dict[str, int]
    excluded_ids: set[str]


class _CountingGraph:
    """Counting proxy around a real ``AsyncGraph`` (delegates ``query``)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.query_count = 0

    async def query(self, *args: Any, **kwargs: Any) -> Any:
        """Count one round-trip, then delegate to the real graph."""
        self.query_count += 1
        return await self._inner.query(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@asynccontextmanager
async def _falkor_backend(falkordb_url: str) -> AsyncGenerator[Any, None]:
    """Yield a ``FalkorGraphBackend`` wired to the testcontainer URL.

    Mirrors the ``_graph_backend_env`` wiring in ``test_graph_queries.py``
    (``BlockingConnectionPool.from_url`` → ``FalkorDB`` client); the
    dispatcher/platform-config layer serves the HTTP routes, this
    backend-level test only needs the client.
    """
    from falkordb.asyncio import FalkorDB
    from redis.asyncio import BlockingConnectionPool

    from packages.graph_backend.falkordb import FalkorGraphBackend

    pool = BlockingConnectionPool.from_url(
        falkordb_url, max_connections=5, decode_responses=True
    )
    client = FalkorDB(connection_pool=pool)
    try:
        yield FalkorGraphBackend(client=client)
    finally:
        await client.connection.aclose()


async def _seed_traverse_graph(backend: Any) -> _SeededGraph:
    """Seed hub → 12 leaves → 12 deeps, plus temporally-excluded neighbours.

    Excluded neighbours (must never appear in a now-traversal):
        * ``expired-direct`` — hub edge with ``invalid_at`` yesterday
          (via ``expire_relationships_matching``).
        * ``expired-deep`` — leaf edge with ``invalid_at`` yesterday,
          proving the filter applies to every rel on a path.
        * ``future-leaf`` — hub edge with ``valid_from`` tomorrow.

    The first ``create_entity`` triggers ``_ensure_schema`` (creates the
    ``:Entity(id)`` index, ``_SCHEMA_VERSION`` 3, traverse relies on).
    """
    now = datetime.now(UTC)
    yesterday = now - timedelta(days=1)

    async def _entity(name: str) -> UUID:
        created = await backend.create_entity(
            USER_ID, PROJECT_ID, name=name, entity_type="Topic"
        )
        return UUID(created["id"])

    async def _edge(source: UUID, target: UUID, **kwargs: Any) -> None:
        await backend.create_relationship(
            USER_ID, PROJECT_ID, source, target, "links", **kwargs
        )

    hub_id = await _entity(f"{HUB_SEARCH_TOKEN} hub")
    leaf_ids = [await _entity(f"parity-leaf-{i:02d}") for i in range(LEAF_COUNT)]
    deep_ids = [await _entity(f"parity-deep-{i:02d}") for i in range(DEEP_COUNT)]
    expired_direct_id = await _entity("parity-expired-direct")
    expired_deep_id = await _entity("parity-expired-deep")
    future_id = await _entity("parity-future-leaf")

    for leaf_id in leaf_ids:
        await _edge(hub_id, leaf_id)
    for leaf_id, deep_id in zip(leaf_ids, deep_ids, strict=True):
        await _edge(leaf_id, deep_id)
    await _edge(hub_id, expired_direct_id)
    await _edge(leaf_ids[0], expired_deep_id)
    await _edge(hub_id, future_id, valid_from=now + timedelta(days=1))

    # invalid_at in the past — excluded by the as-of filter at `now`.
    # On session re-seed the edges are already expired and this is a
    # no-op (returns 0); the parity assertions below fail loudly if the
    # edges were somehow not expired.
    await backend.expire_relationships_matching(
        USER_ID,
        PROJECT_ID,
        source_id=hub_id,
        target_id=expired_direct_id,
        relationship_type="links",
        at_time=yesterday,
    )
    await backend.expire_relationships_matching(
        USER_ID,
        PROJECT_ID,
        source_id=leaf_ids[0],
        target_id=expired_deep_id,
        relationship_type="links",
        at_time=yesterday,
    )

    expected_by_id: dict[str, int] = {str(hub_id): 0}
    expected_by_id.update({str(leaf_id): 1 for leaf_id in leaf_ids})
    expected_by_id.update({str(deep_id): 2 for deep_id in deep_ids})
    return _SeededGraph(
        hub_id=hub_id,
        expected_by_id=expected_by_id,
        excluded_ids={str(expired_direct_id), str(expired_deep_id), str(future_id)},
    )


@pytest.mark.integration
@pytest.mark.asyncio
class TestFalkorTraverseParity:
    """``traverse``/``retrieve_graph`` against a real FalkorDB container."""

    async def test_traverse_exact_depths_and_temporal_exclusions(
        self, falkordb_url: str
    ) -> None:
        """Exact (id, depth) set from hub; expired/future neighbours absent.

        Also asserts ``retrieve_graph`` with a query matching only the
        hub name returns the same set as (id, distance), hub at 0.
        """
        async with _falkor_backend(falkordb_url) as backend:
            seeded = await _seed_traverse_graph(backend)

            nodes = await backend.traverse(
                USER_ID, PROJECT_ID, seeded.hub_id, max_depth=2
            )
            retrieved = await backend.retrieve_graph(
                USER_ID, PROJECT_ID, HUB_SEARCH_TOKEN
            )

        expected = set(seeded.expected_by_id.items())
        assert len(nodes) == len(expected)  # no duplicates collapsed by the set
        assert {(n["id"], n["depth"]) for n in nodes} == expected
        assert {n["id"] for n in nodes}.isdisjoint(seeded.excluded_ids)

        assert {(n["id"], n["distance"]) for n in retrieved} == expected
        hub_rows = [n for n in retrieved if n["id"] == str(seeded.hub_id)]
        assert len(hub_rows) == 1
        assert hub_rows[0]["distance"] == 0

    async def test_traverse_issues_one_plus_hops_queries(
        self, falkordb_url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Frontier BFS: ``1 + hops`` ``graph.query`` round-trips.

        Depth 1 (13 visited nodes) → 2 queries, depth 2 (25 visited
        nodes) → 3 queries: the count tracks hops only — never one query
        per visited node/edge, never a variable-length path query.
        """
        async with _falkor_backend(falkordb_url) as backend:
            seeded = await _seed_traverse_graph(backend)

            proxy = _CountingGraph(backend._get_graph(USER_ID, PROJECT_ID))
            monkeypatch.setattr(backend, "_get_graph", lambda _uid, _pid: proxy)

            shallow = await backend.traverse(
                USER_ID, PROJECT_ID, seeded.hub_id, max_depth=1
            )
            depth1_count = proxy.query_count

            proxy.query_count = 0
            deep = await backend.traverse(
                USER_ID, PROJECT_ID, seeded.hub_id, max_depth=2
            )
            depth2_count = proxy.query_count

        assert len(shallow) == 1 + LEAF_COUNT  # hub + 12 leaves
        assert len(deep) == len(seeded.expected_by_id)  # 25 nodes
        assert depth1_count == 1 + 1  # get_entity + hop 1
        assert depth2_count == 1 + 2  # get_entity + hops 1, 2

    async def test_retrieve_graph_repeated_calls_same_order(
        self, falkordb_url: str
    ) -> None:
        """Two consecutive ``retrieve_graph`` calls return ids in the same order."""
        async with _falkor_backend(falkordb_url) as backend:
            await _seed_traverse_graph(backend)

            first = await backend.retrieve_graph(USER_ID, PROJECT_ID, HUB_SEARCH_TOKEN)
            second = await backend.retrieve_graph(USER_ID, PROJECT_ID, HUB_SEARCH_TOKEN)

        first_ids = [row["id"] for row in first]
        assert len(first_ids) == 1 + LEAF_COUNT + DEEP_COUNT
        assert first_ids == [row["id"] for row in second]

    async def test_traverse_and_retrieve_graph_under_two_seconds(
        self, falkordb_url: str
    ) -> None:
        """traverse + retrieve_graph on the seeded graph finish in < 2s.

        Generous ceiling by design: the regression guarded is orders of
        magnitude (per-node round-trips), and CI scheduling jitter must
        not flake this sanity bound.
        """
        async with _falkor_backend(falkordb_url) as backend:
            seeded = await _seed_traverse_graph(backend)

            start = time.monotonic()
            nodes = await backend.traverse(
                USER_ID, PROJECT_ID, seeded.hub_id, max_depth=2
            )
            retrieved = await backend.retrieve_graph(
                USER_ID, PROJECT_ID, HUB_SEARCH_TOKEN
            )
            elapsed = time.monotonic() - start

        assert len(nodes) == len(seeded.expected_by_id)
        assert len(retrieved) == len(seeded.expected_by_id)
        assert elapsed < 2.0, f"traversal took {elapsed:.3f}s (ceiling 2.0s)"
