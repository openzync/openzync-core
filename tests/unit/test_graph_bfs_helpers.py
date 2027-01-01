"""Unit tests for ``bfs_dedupe_sort`` — deterministic tie order contract.

Sort key is ``(distance, seed_rank, name)``: equal-distance rows order by
the seed's rank in ``matched_entities`` then by name, so truncation at
``max_results`` is reproducible and ``seed_rank`` never leaks into the
returned dicts.
"""

from __future__ import annotations

from typing import Any

import pytest

from packages.graph_backend.interface import bfs_dedupe_sort

pytestmark = pytest.mark.unit


def _seed(entity_id: str, name: str) -> dict[str, Any]:
    """A matched entity as returned by ``search_entities``."""
    return {"id": entity_id, "name": name, "type": "Topic", "summary": ""}


def _neighbour(entity_id: str, name: str, depth: int) -> dict[str, Any]:
    """A BFS neighbour as returned by ``traverse`` (carries ``depth``)."""
    return {
        "id": entity_id,
        "name": name,
        "type": "Topic",
        "summary": "",
        "depth": depth,
    }


class TestBfsDedupeSortTieOrder:
    """Equal-distance ties resolve by seed rank, then name — reproducibly."""

    @staticmethod
    def _inputs() -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        matched = [_seed("s1", "Seed One"), _seed("s2", "Seed Two")]
        related = {
            # Deliberately out of name order — the name tie-break sorts them.
            "s1": [_neighbour("n-z", "zeta", 1), _neighbour("n-a", "alpha", 1)],
            "s2": [_neighbour("n-b", "beta", 1)],
        }
        return matched, related

    def test_equal_distance_orders_by_seed_rank_then_name(self) -> None:
        """Seeds first (rank 0, 1), then depth-1 rows by (rank, name)."""
        matched, related = self._inputs()

        result = bfs_dedupe_sort(matched, related, max_results=10)

        assert [r["id"] for r in result] == ["s1", "s2", "n-a", "n-z", "n-b"]

    def test_slice_is_reproducible_across_repeated_calls(self) -> None:
        """Truncation at ``max_results`` keeps the exact same ids each call."""
        matched, related = self._inputs()

        first = bfs_dedupe_sort(matched, related, max_results=3)
        second = bfs_dedupe_sort(matched, related, max_results=3)

        assert [r["id"] for r in first] == ["s1", "s2", "n-a"]
        assert [r["id"] for r in first] == [r["id"] for r in second]

    def test_seed_rank_does_not_leak_into_returned_dicts(self) -> None:
        """Returned rows carry only id/name/type/summary/distance."""
        matched, related = self._inputs()

        result = bfs_dedupe_sort(matched, related, max_results=10)

        for row in result:
            assert set(row) == {"id", "name", "type", "summary", "distance"}
