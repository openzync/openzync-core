"""Unit tests for HybridRetriever — RRF fusion and hybrid search orchestration.

Tests the static ``_rrf_merge`` method directly (pure algorithm, no I/O) and
``hybrid_search`` with all retrieval legs mocked at the service boundary.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from core.exceptions import SearchLegFailedError
from services.hybrid_retriever import MAX_BFS_RESULTS, HybridRetriever


@pytest.mark.unit
class TestHybridRetriever:
    """Unit tests for ``HybridRetriever`` — RRF fusion and search orchestration."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
    PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _make_item(item_id: str, score: float, **extra: Any) -> dict[str, Any]:
        """Build a result dict matching what retrieval legs return."""
        return {"id": item_id, "score": score, **extra}

    def _make_service(self) -> tuple[HybridRetriever, AsyncMock]:
        """Create a HybridRetriever with mocked DB session and sibling factory.

        The merged retriever requires a ``session_factory`` (strict
        contract: ``hybrid_search`` raises without one), so the factory
        yields the same ``mock_db`` — rollbacks land on ``mock_db`` and
        existing rollback assertions keep working. Leg stubs are applied
        per-test at class level (scoped copies don't see instance stubs).
        """
        mock_db = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__.return_value = mock_db
        factory = MagicMock(return_value=ctx)
        service = HybridRetriever(
            db=mock_db, user_id=self.ORG_ID, session_factory=factory
        )
        return service, mock_db

    def _make_reranker_service(
        self,
        mock_reranker: AsyncMock,
        *,
        rerank_top_k: int | None = None,
        rerank_top_n: int | None = None,
    ) -> HybridRetriever:
        """HybridRetriever wired with a fake reranker + sibling factory."""
        mock_db = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__.return_value = mock_db
        factory = MagicMock(return_value=ctx)
        platform_config = None
        if rerank_top_k is not None or rerank_top_n is not None:
            platform_config = MagicMock()
            platform_config.reranker_top_k = rerank_top_k
            platform_config.reranker_top_n = rerank_top_n
        return HybridRetriever(
            db=mock_db,
            user_id=self.ORG_ID,
            reranker=mock_reranker,
            platform_config=platform_config,
            session_factory=factory,
        )

    async def _search_with_legs(
        self,
        service: HybridRetriever,
        *,
        episode_vector: list[dict[str, Any]] | None = None,
        fact_vector: list[dict[str, Any]] | None = None,
        episode_bm25: list[dict[str, Any]] | None = None,
        fact_bm25: list[dict[str, Any]] | None = None,
        query: str = "query",
        **search_kwargs: Any,
    ) -> tuple[dict[str, Any], dict[str, AsyncMock]]:
        """Run hybrid_search with all legs stubbed; return (result, leg mocks)."""
        mocks = {
            "embed": AsyncMock(return_value=[0.1, 0.2, 0.3]),
            "ep_vector": AsyncMock(return_value=episode_vector or []),
            "fact_vector": AsyncMock(return_value=fact_vector or []),
            "ep_bm25": AsyncMock(return_value=episode_bm25 or []),
            "fact_bm25": AsyncMock(return_value=fact_bm25 or []),
            "graph": AsyncMock(return_value=[]),
        }
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=mocks["embed"]),
            patch.object(
                HybridRetriever, "_vector_search_episodes", new=mocks["ep_vector"]
            ),
            patch.object(
                HybridRetriever, "_vector_search_facts", new=mocks["fact_vector"]
            ),
            patch.object(
                HybridRetriever, "_bm25_search_episodes", new=mocks["ep_bm25"]
            ),
            patch.object(HybridRetriever, "_bm25_search_facts", new=mocks["fact_bm25"]),
            patch.object(HybridRetriever, "_graph_bfs_search", new=mocks["graph"]),
        ):
            result = await service.hybrid_search(
                query, self.PROJECT_ID, **search_kwargs
            )
        return result, mocks

    # ── _rrf_merge — static method, pure logic, no mocking needed ────────────

    def test_rrf_merge_combines_two_lists(self) -> None:
        """RRF merge combines items from both ranked lists by fused score."""
        list_a = [
            self._make_item("id1", 0.9),
            self._make_item("id2", 0.8),
            self._make_item("id3", 0.7),
        ]
        list_b = [
            self._make_item("id2", 0.85),
            self._make_item("id4", 0.75),
            self._make_item("id5", 0.65),
        ]

        merged = HybridRetriever._rrf_merge([list_a, list_b], top_n=5)

        # All 5 unique items should appear
        assert len(merged) == 5
        merged_ids = {item["id"] for item in merged}
        assert merged_ids == {"id1", "id2", "id3", "id4", "id5"}
        # id2 appears in both lists → highest RRF score → ranked first
        assert merged[0]["id"] == "id2"
        assert "rrf_score" in merged[0]

    def test_rrf_merge_single_list_passthrough(self) -> None:
        """RRF merge of a single list returns items in original order."""
        items = [
            self._make_item("a", 0.9),
            self._make_item("b", 0.8),
        ]
        merged = HybridRetriever._rrf_merge([items], top_n=5)
        assert len(merged) == 2
        assert merged[0]["id"] == "a"
        assert merged[1]["id"] == "b"

    def test_rrf_merge_dedup_same_id_multiple_lists(self) -> None:
        """Same result ID from multiple lists is deduplicated — one entry with fused score."""
        list_a = [self._make_item("dup", 0.9)]
        list_b = [self._make_item("dup", 0.85), self._make_item("other", 0.7)]

        merged = HybridRetriever._rrf_merge([list_a, list_b], top_n=5)

        assert len(merged) == 2
        dup = [m for m in merged if m["id"] == "dup"]
        assert len(dup) == 1
        # rrf_score should reflect contributions from both lists
        # RRF_K=60, rank 1 in both lists → 1/61 + 1/61, rounded to 6dp
        expected = round(1.0 / 61 + 1.0 / 61, 6)
        assert dup[0]["rrf_score"] == expected

    def test_rrf_merge_empty_lists(self) -> None:
        """RRF merge of empty lists returns empty list."""
        merged = HybridRetriever._rrf_merge([[], []], top_n=5)
        assert merged == []

    def test_rrf_merge_respects_top_n(self) -> None:
        """RRF merge caps results at top_n."""
        list_a = [self._make_item(f"id{i}", 0.9) for i in range(10)]
        list_b = [self._make_item(f"id{i}", 0.8) for i in range(10)]

        merged = HybridRetriever._rrf_merge([list_a, list_b], top_n=3)
        assert len(merged) == 3

    # ── _rrf_merge — edge cases ─────────────────────────────────────────────

    def test_rrf_merge_empty_sublist(self) -> None:
        """RRF merge skips empty sub-lists gracefully."""
        items = [self._make_item("a", 0.9)]
        merged = HybridRetriever._rrf_merge([[], items, []], top_n=5)
        assert len(merged) == 1
        assert merged[0]["id"] == "a"

    # ── hybrid_search — orchestration with mocked legs ──────────────────────

    @pytest.mark.asyncio
    async def test_hybrid_search_success(self) -> None:
        """Happy path: all five legs return results, merged by RRF."""
        service, _mock_db = self._make_service()
        query = "test query"
        limit = 20

        # Mock all five retrieval legs to return controlled results
        mock_vector_eps = [self._make_item("v1", 0.9, content="v1")]
        mock_vector_facts = [self._make_item("vf1", 0.85, content="vf1")]
        mock_bm25_eps = [self._make_item("b1", 0.8, content="b1")]
        mock_bm25_facts = [self._make_item("bf1", 0.75, content="bf1")]
        mock_entity = [self._make_item("e1", 1.0, distance=0.5)]

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=mock_vector_eps)
        m_vf = AsyncMock(return_value=mock_vector_facts)
        m_be = AsyncMock(return_value=mock_bm25_eps)
        m_bf = AsyncMock(return_value=mock_bm25_facts)
        m_g = AsyncMock(return_value=mock_entity)
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search(query, self.PROJECT_ID, limit=limit)

        assert "episodes" in result
        assert "facts" in result
        assert "entities" in result
        assert "source_counts" in result
        assert result["total_items"] >= 0
        # All five leg mocks were called
        m_ve.assert_awaited_once()
        m_vf.assert_awaited_once()
        m_be.assert_awaited_once()
        m_bf.assert_awaited_once()
        m_g.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_embeds_query_exactly_once(self) -> None:
        """Single-embed: the query is embedded ONCE and shared by both vector legs."""
        service, _mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            await service.hybrid_search("test query", self.PROJECT_ID, limit=20)

        # Exactly one embed call for the whole search — both vector legs
        # receive the same precomputed vector.
        m_embed.assert_awaited_once_with("test query", self.PROJECT_ID)
        embedding = m_embed.return_value
        m_ve.assert_awaited_once_with(
            embedding,
            self.PROJECT_ID,
            20,
        )
        m_vf.assert_awaited_once_with(
            embedding,
            self.PROJECT_ID,
            20,
        )

    @pytest.mark.asyncio
    async def test_hybrid_search_episode_vector_leg_failure(self) -> None:
        """Single episode-vector failure degrades — surviving legs still merge."""
        service, mock_db = self._make_service()

        # Failing leg returns nothing; every other leg returns data.
        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(
            side_effect=RuntimeError("pgvector down"),
        )
        m_vf = AsyncMock(return_value=[self._make_item("vf1", 0.85)])
        m_be = AsyncMock(return_value=[self._make_item("b1", 0.8)])
        m_bf = AsyncMock(return_value=[self._make_item("bf1", 0.75)])
        m_g = AsyncMock(return_value=[self._make_item("e1", 1.0, distance=0.5)])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "episode_vector" in result["failed_legs"]
        # Surviving legs still contribute merged results.
        assert result["facts"]
        assert result["entities"]
        # The failed leg wrapped + rolled back the shared session.
        mock_db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_fact_vector_leg_failure(self) -> None:
        """Single fact-vector failure degrades — surviving legs still merge."""
        service, mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[self._make_item("v1", 0.9)])
        m_vf = AsyncMock(
            side_effect=RuntimeError("pgvector down on facts"),
        )
        m_be = AsyncMock(return_value=[self._make_item("b1", 0.8)])
        m_bf = AsyncMock(return_value=[self._make_item("bf1", 0.75)])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "fact_vector" in result["failed_legs"]
        assert result["episodes"]
        mock_db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_episode_bm25_leg_failure(self) -> None:
        """Single episode-BM25 failure degrades — vector legs still merge."""
        service, mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[self._make_item("v1", 0.9)])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(
            side_effect=RuntimeError("tsquery parse error"),
        )
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "episode_bm25" in result["failed_legs"]
        # The vector episode leg still merged.
        assert result["episodes"]
        mock_db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_fact_bm25_leg_failure(self) -> None:
        """Single fact-BM25 failure degrades — vector fact legs still merge."""
        service, mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[])
        m_vf = AsyncMock(return_value=[self._make_item("vf1", 0.85)])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(
            side_effect=RuntimeError("tsquery parse error on facts"),
        )
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "fact_bm25" in result["failed_legs"]
        assert result["facts"]
        mock_db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_graph_bfs_searchleg_failed_error_passthrough(
        self,
    ) -> None:
        """A ``SearchLegFailedError`` from graph_bfs degrades, unwrapped.

        The handler catches ``SearchLegFailedError`` from the leg, records
        ``graph_bfs`` in ``failed_legs`` and merges the surviving legs —
        it never propagates. The passthrough skips the generic handler,
        so no rollback or extra logging wraps it.
        """
        service, mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[self._make_item("v1", 0.9)])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(
            side_effect=SearchLegFailedError(
                leg_name="graph_bfs",
                original_error="Already a SearchLegFailedError from downstream",
            ),
        )
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "graph_bfs" in result["failed_legs"]
        assert result["episodes"]
        # Factory path: the sibling session rolls back on passthrough.
        mock_db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_graph_bfs_leg_failure(self) -> None:
        """Graph BFS failure degrades — vector/BM25 legs still merge."""
        service, mock_db = self._make_service()

        # Mock earlier legs to succeed
        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[self._make_item("v1", 0.9)])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(
            side_effect=RuntimeError("graph backend timeout"),
        )
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "graph_bfs" in result["failed_legs"]
        assert result["episodes"]
        assert result["entities"] == []
        mock_db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_embed_query_failure_raises(self) -> None:
        """An embed failure degrades both vector legs — BM25/graph still run.

        The query is embedded once upstream; its failure marks
        ``episode_vector`` + ``fact_vector`` degraded while keyword and
        graph legs still execute and merge.
        """
        service, mock_db = self._make_service()
        m_embed = AsyncMock(
            side_effect=SearchLegFailedError(
                leg_name="embedding",
                original_error="embedding API timeout",
            ),
        )
        m_ve = AsyncMock()
        m_vf = AsyncMock()
        m_be = AsyncMock(return_value=[self._make_item("b1", 0.8)])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "episode_vector" in result["failed_legs"]
        assert "fact_vector" in result["failed_legs"]
        # Keyword legs still ran and merged — no silent empty return.
        assert result["episodes"]
        m_be.assert_awaited_once()
        m_bf.assert_awaited_once()
        m_g.assert_awaited_once()
        # Vector legs never execute without an embedding to search with.
        m_ve.assert_not_awaited()
        m_vf.assert_not_awaited()
        mock_db.rollback.assert_not_called()

    @pytest.mark.asyncio
    async def test_hybrid_search_embed_query_failure_discards_ready_legs(
        self,
    ) -> None:
        """Embed failure keeps BM25/graph results — partial, not raised.

        Even with every leg mocked to return data, an embed failure
        degrades to the BM25/graph subset instead of raising.
        """
        service, _mock_db = self._make_service()
        m_embed = AsyncMock(
            side_effect=SearchLegFailedError(
                leg_name="embedding",
                original_error="dimension mismatch",
            ),
        )
        m_ve = AsyncMock(return_value=[self._make_item("v1", 0.9)])
        m_vf = AsyncMock(return_value=[self._make_item("vf1", 0.85)])
        m_be = AsyncMock(return_value=[self._make_item("b1", 0.8)])
        m_bf = AsyncMock(return_value=[self._make_item("bf1", 0.75)])
        m_g = AsyncMock(return_value=[self._make_item("e1", 1.0)])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "episode_vector" in result["failed_legs"]
        assert "fact_vector" in result["failed_legs"]
        # BM25/graph data survives the embed failure.
        assert result["episodes"]
        assert result["facts"]
        assert result["entities"]

    @pytest.mark.asyncio
    async def test_hybrid_search_vector_leg_failure_discards_other_leg_results(
        self,
    ) -> None:
        """A failing vector leg keeps survivors — partial return, no raise.

        The fact/BM25/graph legs all return data and the episode vector
        leg fails: the search degrades with the survivors merged instead
        of raising ``SearchLegFailedError``.
        """
        service, mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(
            side_effect=RuntimeError("pgvector down"),
        )
        m_vf = AsyncMock(return_value=[self._make_item("vf1", 0.85)])
        m_be = AsyncMock(return_value=[self._make_item("b1", 0.8)])
        m_bf = AsyncMock(return_value=[self._make_item("bf1", 0.75)])
        m_g = AsyncMock(return_value=[self._make_item("e1", 1.0)])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "episode_vector" in result["failed_legs"]
        assert result["facts"]
        assert result["entities"]
        mock_db.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hybrid_search_all_legs_fail_raises(self) -> None:
        """All five legs failing raises ``SearchLegFailedError`` (leg=all)."""
        service, _mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(
            side_effect=RuntimeError("pgvector down"),
        )
        m_vf = AsyncMock(
            side_effect=RuntimeError("pgvector down"),
        )
        m_be = AsyncMock(
            side_effect=RuntimeError("tsquery down"),
        )
        m_bf = AsyncMock(
            side_effect=RuntimeError("tsquery down"),
        )
        m_g = AsyncMock(
            side_effect=RuntimeError("graph down"),
        )
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
            pytest.raises(SearchLegFailedError) as exc_info,
        ):
            await service.hybrid_search("query", self.PROJECT_ID)

        assert exc_info.value.detail.get("leg") == "all"

    @pytest.mark.asyncio
    async def test_hybrid_search_empty_query(self) -> None:
        """Empty query string does not cause errors — legs handle it."""
        service, _mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("", self.PROJECT_ID, limit=20)

        assert result["episodes"] == []
        assert result["facts"] == []
        assert result["entities"] == []
        assert result["total_items"] == 0

    @pytest.mark.asyncio
    async def test_hybrid_search_all_legs_empty(self) -> None:
        """All five legs return empty results — total_items=0 and empty lists."""
        service, _mock_db = self._make_service()

        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        m_ve = AsyncMock(return_value=[])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search(
                "test query", self.PROJECT_ID, limit=20
            )

        assert result["episodes"] == []
        assert result["facts"] == []
        assert result["entities"] == []
        assert result["total_items"] == 0
        assert result["source_counts"]["episodes"]["vector"] == 0
        assert result["source_counts"]["episodes"]["bm25"] == 0
        assert result["source_counts"]["facts"]["vector"] == 0
        assert result["source_counts"]["facts"]["bm25"] == 0
        assert result["source_counts"]["entities"]["graph_bfs"] == 0

    @pytest.mark.asyncio
    async def test_hybrid_search_with_reranker(self) -> None:
        """When a reranker is configured, one batched rerank call covers both types."""
        mock_reranker = AsyncMock()
        mock_reranker.backend_name = "test"

        async def _scoring_rerank(
            _query: str, candidates: list[dict[str, Any]], top_n: int = 10
        ) -> list[dict[str, Any]]:
            scored = [
                {**c, "reranker_score": round(1.0 - i * 0.01, 4)}
                for i, c in enumerate(candidates)
            ]
            scored.sort(key=lambda x: x["reranker_score"], reverse=True)
            return scored[:top_n]

        mock_reranker.rerank.side_effect = _scoring_rerank

        service = self._make_reranker_service(mock_reranker)
        result, _mocks = await self._search_with_legs(
            service,
            episode_vector=[self._make_item("e1", 0.9), self._make_item("e2", 0.8)],
            fact_vector=[self._make_item("f1", 0.7)],
            limit=20,
            sort="relevance",
        )

        # Single batched call spanning episodes + facts (2 + 1 candidates).
        assert mock_reranker.rerank.await_count == 1
        args, kwargs = mock_reranker.rerank.await_args
        assert args[0] == "query"
        assert len(args[1]) == 3
        assert kwargs["top_n"] == 3
        assert [e["id"] for e in result["episodes"]] == ["e1", "e2"]
        assert [f["id"] for f in result["facts"]] == ["f1"]
        assert all("reranker_score" in e for e in result["episodes"])
        assert all("reranker_score" in f for f in result["facts"])
        assert result["degraded"] is False

    @pytest.mark.asyncio
    async def test_hybrid_search_uses_reranker_retrieval_limit(self) -> None:
        """With reranker, the retrieval limit passed to each leg is max(limit, rerank_top_k)."""
        mock_reranker = AsyncMock()
        mock_reranker.rerank.return_value = []
        mock_reranker.backend_name = "test"

        mock_org_config = MagicMock()
        mock_org_config.reranker_top_k = 75
        mock_org_config.reranker_top_n = 10
        mock_org_config.to_llm_config_dict.return_value = None

        mock_db = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__.return_value = mock_db
        factory = MagicMock(return_value=ctx)
        service = HybridRetriever(
            db=mock_db,
            user_id=self.ORG_ID,
            reranker=mock_reranker,
            platform_config=mock_org_config,
            session_factory=factory,
        )
        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])

        m_ve = AsyncMock(return_value=[])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])

        limit = 5
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            await service.hybrid_search("query", self.PROJECT_ID, limit=limit)

        # With reranker_top_k=75 and limit=5, retrieval_limit = max(5, 75) = 75
        expected_limit = 75
        # Single-embed: both vector legs receive the SAME precomputed vector
        # (the ``_embed_query`` stub's return value), not the query string.
        embedding = [0.1, 0.2, 0.3]
        m_ve.assert_awaited_once_with(
            embedding,
            self.PROJECT_ID,
            expected_limit,
        )
        m_vf.assert_awaited_once_with(
            embedding,
            self.PROJECT_ID,
            expected_limit,
        )
        m_be.assert_awaited_once_with(
            "query",
            self.PROJECT_ID,
            expected_limit,
        )
        m_bf.assert_awaited_once_with(
            "query",
            self.PROJECT_ID,
            expected_limit,
        )

    @pytest.mark.asyncio
    async def test_hybrid_search_with_reranker_failure(self) -> None:
        """Reranker failure degrades to unreranked RRF order — no raise."""
        mock_reranker = AsyncMock()
        mock_reranker.rerank.side_effect = RuntimeError("reranker model OOM")
        mock_reranker.backend_name = "test"

        mock_db = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__.return_value = mock_db
        factory = MagicMock(return_value=ctx)
        service = HybridRetriever(
            db=mock_db,
            user_id=self.ORG_ID,
            reranker=mock_reranker,
            session_factory=factory,
        )
        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])

        m_ve = AsyncMock(return_value=[self._make_item("a", 0.9)])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        assert "reranker" in result["failed_legs"]
        # Retrieval legs already succeeded — their results survive unreranked.
        assert result["episodes"]

    @pytest.mark.asyncio
    async def test_hybrid_search_rerank_failure(self) -> None:
        """Reranker crash degrades — ``failed_legs`` carries ``reranker``."""
        mock_reranker = AsyncMock()
        mock_reranker.rerank.side_effect = RuntimeError("reranker crashed")
        mock_reranker.backend_name = "test"

        mock_db = AsyncMock()
        ctx = AsyncMock()
        ctx.__aenter__.return_value = mock_db
        factory = MagicMock(return_value=ctx)
        service = HybridRetriever(
            db=mock_db,
            user_id=self.ORG_ID,
            reranker=mock_reranker,
            session_factory=factory,
        )
        m_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])

        m_ve = AsyncMock(return_value=[self._make_item("a", 0.9)])
        m_vf = AsyncMock(return_value=[])
        m_be = AsyncMock(return_value=[])
        m_bf = AsyncMock(return_value=[])
        m_g = AsyncMock(return_value=[])
        with (
            patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
            patch(
                "services.hybrid_retriever.release_tenant_context",
                new=AsyncMock(),
            ),
            patch.object(HybridRetriever, "_embed_query", new=m_embed),
            patch.object(HybridRetriever, "_vector_search_episodes", new=m_ve),
            patch.object(HybridRetriever, "_vector_search_facts", new=m_vf),
            patch.object(HybridRetriever, "_bm25_search_episodes", new=m_be),
            patch.object(HybridRetriever, "_bm25_search_facts", new=m_bf),
            patch.object(HybridRetriever, "_graph_bfs_search", new=m_g),
        ):
            result = await service.hybrid_search("query", self.PROJECT_ID)

        assert result["degraded"] is True
        # The rerank failure is recorded by leg name, not raised.
        assert "reranker" in result["failed_legs"]
        assert result["episodes"]

    # ── Retrieval contracts: recent / relevance × reranker ─────────────────

    @pytest.mark.asyncio
    async def test_recent_with_reranker_skips_rerank_and_does_not_widen(self) -> None:
        """Recent+reranker: legs fetch at ``limit``, rerank never called, order kept."""
        mock_reranker = AsyncMock()
        mock_reranker.backend_name = "test"
        service = self._make_reranker_service(
            mock_reranker, rerank_top_k=75, rerank_top_n=10
        )

        older = self._make_item(
            "older", 0.9, created_at=datetime(2026, 6, 1, tzinfo=UTC)
        )
        newer = self._make_item(
            "newer", 0.8, created_at=datetime(2026, 6, 2, tzinfo=UTC)
        )
        fact = self._make_item(
            "fact1", 0.7, created_at=datetime(2026, 6, 3, tzinfo=UTC)
        )
        result, mocks = await self._search_with_legs(
            service,
            episode_vector=[older, newer],
            fact_vector=[fact],
            limit=2,
            sort="recent",
        )

        # Legs fetched at limit=2, NOT widened to rerank_top_k=75.
        embedding = [0.1, 0.2, 0.3]
        mocks["ep_vector"].assert_awaited_once_with(embedding, self.PROJECT_ID, 2)
        mocks["fact_vector"].assert_awaited_once_with(embedding, self.PROJECT_ID, 2)
        mocks["ep_bm25"].assert_awaited_once_with("query", self.PROJECT_ID, 2)
        mocks["fact_bm25"].assert_awaited_once_with("query", self.PROJECT_ID, 2)
        mock_reranker.rerank.assert_not_awaited()
        assert len(result["episodes"]) <= 2
        assert len(result["facts"]) <= 2
        # Recency order preserved (newest first), not RRF/score order.
        assert [e["id"] for e in result["episodes"]] == ["newer", "older"]

    @pytest.mark.parametrize(
        ("limit", "expected_top_n"),
        [(5, 5), (20, 10)],
    )
    @pytest.mark.asyncio
    async def test_relevance_rerank_top_n_is_min_of_limit_and_reranker_top_n(
        self, limit: int, expected_top_n: int
    ) -> None:
        """Relevance+reranker: per-type output sliced to min(limit, reranker_top_n)."""
        mock_reranker = AsyncMock()
        mock_reranker.backend_name = "test"

        async def _honest_rerank(
            _query: str, candidates: list[dict[str, Any]], top_n: int = 10
        ) -> list[dict[str, Any]]:
            scored = [
                {**c, "reranker_score": round(1.0 - i * 0.001, 4)}
                for i, c in enumerate(candidates)
            ]
            scored.sort(key=lambda x: x["reranker_score"], reverse=True)
            return scored[:top_n]

        mock_reranker.rerank.side_effect = _honest_rerank
        service = self._make_reranker_service(
            mock_reranker, rerank_top_k=75, rerank_top_n=10
        )
        episodes = [self._make_item(f"e{i}", 0.9 - i * 0.01) for i in range(15)]
        facts = [self._make_item(f"f{i}", 0.8 - i * 0.01) for i in range(15)]

        result, _mocks = await self._search_with_legs(
            service,
            episode_vector=episodes,
            fact_vector=facts,
            limit=limit,
            sort="relevance",
        )

        # One batched call over the combined pool (15 episodes + 15 facts);
        # the per-type slice happens in fusion, not in the reranker call.
        assert mock_reranker.rerank.await_count == 1
        args, kwargs = mock_reranker.rerank.await_args
        assert len(args[1]) == 30
        assert kwargs["top_n"] == 30
        assert len(result["episodes"]) == expected_top_n
        assert len(result["facts"]) == expected_top_n
        assert not any(
            "_rerank_kind" in x for x in result["episodes"] + result["facts"]
        )

    @pytest.mark.asyncio
    async def test_rerank_failure_clamps_results_to_limit(self) -> None:
        """Rerank failure: widened pool clamped to ``limit`` per type, degraded."""
        mock_reranker = AsyncMock()
        mock_reranker.backend_name = "test"
        mock_reranker.rerank.side_effect = RuntimeError("reranker exploded")
        service = self._make_reranker_service(
            mock_reranker, rerank_top_k=75, rerank_top_n=10
        )
        episodes = [self._make_item(f"e{i}", 0.9 - i * 0.01) for i in range(8)]
        facts = [self._make_item(f"f{i}", 0.8 - i * 0.01) for i in range(8)]

        result, _mocks = await self._search_with_legs(
            service,
            episode_vector=episodes,
            fact_vector=facts,
            limit=3,
            sort="relevance",
        )

        assert result["degraded"] is True
        assert "reranker" in result["failed_legs"]
        assert len(result["episodes"]) <= 3
        assert len(result["facts"]) <= 3

    @pytest.mark.asyncio
    async def test_over_returning_reranker_is_sliced_to_top_n(self) -> None:
        """Over-returning reranker (tags intact) is sliced to per-type top_n.

        The fake returns MORE items than top_n but keeps the internal kind
        tag on every item, so the partition succeeds — proving the slice
        happens on the success path, not via degrade.
        """
        mock_reranker = AsyncMock()
        mock_reranker.backend_name = "test"

        async def _greedy_rerank(
            _query: str, candidates: list[dict[str, Any]], top_n: int = 10
        ) -> list[dict[str, Any]]:
            scored = [
                {**c, "reranker_score": round(1.0 - i * 0.01, 4)}
                for i, c in enumerate(candidates)
            ]
            scored += [
                {**c, "id": f"{c['id']}-extra", "reranker_score": 0.01}
                for c in candidates
            ]
            scored.sort(key=lambda x: x["reranker_score"], reverse=True)
            return scored

        mock_reranker.rerank.side_effect = _greedy_rerank
        service = self._make_reranker_service(
            mock_reranker, rerank_top_k=75, rerank_top_n=3
        )
        episodes = [self._make_item(f"e{i}", 0.9 - i * 0.01) for i in range(6)]
        facts = [self._make_item(f"f{i}", 0.8 - i * 0.01) for i in range(3)]

        result, _mocks = await self._search_with_legs(
            service,
            episode_vector=episodes,
            fact_vector=facts,
            limit=20,
            sort="relevance",
        )

        # One batched call with combined candidates; success path, not degrade.
        assert mock_reranker.rerank.await_count == 1
        args, _kwargs = mock_reranker.rerank.await_args
        assert len(args[1]) == 9
        assert result["degraded"] is False
        assert "reranker" not in result["failed_legs"]
        # Effective top_n = min(limit=20, reranker_top_n=3) = 3 per type.
        assert len(result["episodes"]) == 3
        assert len(result["facts"]) == 3
        assert not any(e["id"].endswith("-extra") for e in result["episodes"])
        assert not any(
            "_rerank_kind" in x for x in result["episodes"] + result["facts"]
        )

    @pytest.mark.asyncio
    async def test_recent_without_reranker_respects_limit(self) -> None:
        """Recent+off regression: per-type results stay within ``limit``."""
        service, _mock_db = self._make_service()
        episodes = [
            self._make_item(
                f"e{i}",
                0.9 - i * 0.01,
                created_at=datetime(2026, 6, i + 1, tzinfo=UTC),
            )
            for i in range(6)
        ]

        result, _mocks = await self._search_with_legs(
            service,
            episode_vector=episodes,
            limit=2,
            sort="recent",
        )

        assert len(result["episodes"]) <= 2
        assert result["degraded"] is False


@pytest.mark.unit
class TestEmbedQuery:
    """Tests for ``HybridRetriever._embed_query`` — embedding generation."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
    PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")

    @staticmethod
    def _make_item(item_id: str, score: float, **extra: Any) -> dict[str, Any]:
        return {"id": item_id, "score": score, **extra}

    def _make_service(self) -> tuple[HybridRetriever, AsyncMock]:
        mock_db = AsyncMock()
        service = HybridRetriever(db=mock_db, user_id=self.ORG_ID)
        return service, mock_db

    @pytest.mark.asyncio
    async def test_embed_query_success(self) -> None:
        """Happy path: returns the vector from the local embedder."""
        embedding = [0.1] * 768  # canonical dim (nomic-embed-text-v1.5)
        embedder = AsyncMock(return_value=[embedding])

        with patch("core.embeddings.embed_query", embedder):
            service, _ = self._make_service()
            result = await service._embed_query("test query")

        assert result == embedding
        embedder.assert_awaited_once_with(["test query"])

    @pytest.mark.asyncio
    async def test_embed_query_uses_query_prefix(self) -> None:
        """The query leg must use ``embed_query``, never ``embed_passage``.

        ``nomic-embed-text-v1.5`` is trained with asymmetric search/document
        prefixes.  Using the passage prefix here would still return 768 valid
        floats and silently degrade recall, so this is pinned explicitly.
        """
        passage = AsyncMock(return_value=[[0.1] * 768])
        query = AsyncMock(return_value=[[0.2] * 768])

        with (
            patch("core.embeddings.embed_query", query),
            patch("core.embeddings.embed_passage", passage),
        ):
            service, _ = self._make_service()
            result = await service._embed_query("test query")

        assert result == [0.2] * 768
        query.assert_awaited_once()
        passage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_embed_query_empty_embeddings(self) -> None:
        """Embedder returns no vectors — SearchLegFailedError is raised."""
        embedder = AsyncMock(return_value=[])

        with patch("core.embeddings.embed_query", embedder):
            service, _ = self._make_service()
            with pytest.raises(SearchLegFailedError) as exc_info:
                await service._embed_query("test")

        assert exc_info.value.detail.get("leg") == "embedding"

    @pytest.mark.asyncio
    async def test_embed_query_failure(self) -> None:
        """The embedder raises — SearchLegFailedError is raised."""
        embedder = AsyncMock(side_effect=RuntimeError("onnx inference timeout"))

        with patch("core.embeddings.embed_query", embedder):
            service, _ = self._make_service()
            with pytest.raises(SearchLegFailedError) as exc_info:
                await service._embed_query("test")

        assert exc_info.value.detail.get("leg") == "embedding"

    @pytest.mark.asyncio
    async def test_embed_query_tracks_embedding_dim(self) -> None:
        """``_last_query_embedding_dim`` is set to the length of the embedding vector."""
        embedding = [0.1] * 768  # canonical dim (nomic-embed-text-v1.5)
        embedder = AsyncMock(return_value=[embedding])

        with patch("core.embeddings.embed_query", embedder):
            service, _ = self._make_service()
            assert service._last_query_embedding_dim is None

            await service._embed_query("test")

        assert service._last_query_embedding_dim == 768

    @pytest.mark.asyncio
    async def test_embed_query_wrong_dim_rejected(self) -> None:
        """A wrong-dim vector is refused, never searched with."""
        embedder = AsyncMock(return_value=[[0.1] * 512])

        with patch("core.embeddings.embed_query", embedder):
            service, _ = self._make_service()
            with pytest.raises(SearchLegFailedError) as exc_info:
                await service._embed_query("test")

        assert exc_info.value.detail.get("leg") == "embedding"
        # The wrapper keeps the original reason in detail, not in str().
        assert "len 512" in exc_info.value.detail["original_error"]

    @pytest.mark.asyncio
    async def test_embed_query_ignores_org_config(self) -> None:
        """Org config is irrelevant to embedding — no provider is resolved.

        Retained from the frozen-model era: the guarantee is now stronger.
        An org config carrying legacy ``embedding_*`` keys cannot influence
        which model runs, because there is no provider to route to.
        """
        mock_org_config = MagicMock()
        mock_org_config.to_llm_config_dict.return_value = {"provider": "openai"}
        mock_org_config.reranker_top_k = None
        mock_org_config.reranker_top_n = None

        embedding = [0.1] * 768  # canonical dim (nomic-embed-text-v1.5)
        embedder = AsyncMock(return_value=[embedding])
        service = HybridRetriever(
            db=AsyncMock(),
            user_id=self.ORG_ID,
            platform_config=mock_org_config,
        )

        with (
            patch("core.embeddings.embed_query", embedder),
            patch("core.llm.resolve_backend") as mock_resolve,
        ):
            result = await service._embed_query("test")

        assert result == embedding
        embedder.assert_awaited_once_with(["test"])
        mock_resolve.assert_not_called()


@pytest.mark.unit
class TestVectorSearch:
    """Tests for ``HybridRetriever._vector_search_episodes`` and ``_vector_search_facts``."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
    PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")

    @staticmethod
    def _make_item(item_id: str, score: float, **extra: Any) -> dict[str, Any]:
        return {"id": item_id, "score": score, **extra}

    def _make_service(self) -> tuple[HybridRetriever, AsyncMock]:
        mock_db = AsyncMock()
        service = HybridRetriever(db=mock_db, user_id=self.ORG_ID)
        return service, mock_db

    @pytest.mark.asyncio
    async def test_vector_search_episodes_success(self) -> None:
        """Episode vector search returns results from ``_execute_ranked_query``.

        The query embedding is a precomputed parameter now — the leg no
        longer embeds internally (single-embed lives in ``hybrid_search``).
        """
        service, _ = self._make_service()
        mock_results = [
            {
                "id": "ep1",
                "score": 0.95,
                "content": "test episode",
                "role": "assistant",
            },
        ]

        service._execute_ranked_query = AsyncMock(return_value=mock_results)

        results = await service._vector_search_episodes(
            [0.1, 0.2, 0.3],
            self.PROJECT_ID,
            limit=20,
        )

        assert results == mock_results
        service._execute_ranked_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_vector_search_facts_success(self) -> None:
        """Fact vector search returns results from ``_execute_ranked_query``."""
        service, _ = self._make_service()
        mock_results = [
            {
                "id": "f1",
                "score": 0.92,
                "content": "test fact",
                "subject": "S",
                "predicate": "P",
            },
        ]

        service._execute_ranked_query = AsyncMock(return_value=mock_results)

        results = await service._vector_search_facts(
            [0.1, 0.2, 0.3],
            self.PROJECT_ID,
            limit=20,
        )

        assert results == mock_results
        service._execute_ranked_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_vector_search_episodes_empty_results(self) -> None:
        """Episode vector search returns empty list when no matches found."""
        service, _ = self._make_service()

        service._execute_ranked_query = AsyncMock(return_value=[])

        results = await service._vector_search_episodes(
            [0.1, 0.2, 0.3],
            self.PROJECT_ID,
            limit=20,
        )

        assert results == []

    @pytest.mark.asyncio
    async def test_vector_search_facts_empty_results(self) -> None:
        """Fact vector search returns empty list when no matches found."""
        service, _ = self._make_service()

        service._execute_ranked_query = AsyncMock(return_value=[])

        results = await service._vector_search_facts(
            [0.1, 0.2, 0.3],
            self.PROJECT_ID,
            limit=20,
        )

        assert results == []

    @pytest.mark.asyncio
    async def test_vector_search_facts_include_validity_keys(self) -> None:
        """Fact vector leg returns dicts carrying valid_from, valid_to, invalid_at."""
        service, _ = self._make_service()
        mock_results = [
            {
                "id": "f1",
                "score": 0.92,
                "content": "test fact",
                "subject": "S",
                "predicate": "P",
                "valid_from": datetime(2026, 1, 1, tzinfo=UTC),
                "valid_to": datetime(2026, 6, 1, tzinfo=UTC),
                "invalid_at": None,
            },
        ]

        service._execute_ranked_query = AsyncMock(return_value=mock_results)

        results = await service._vector_search_facts(
            [0.1, 0.2, 0.3],
            self.PROJECT_ID,
            limit=20,
        )

        assert len(results) == 1
        assert results[0]["valid_from"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert results[0]["valid_to"] == datetime(2026, 6, 1, tzinfo=UTC)
        assert results[0]["invalid_at"] is None


@pytest.mark.unit
class TestGraphBFSSearch:
    """Tests for ``HybridRetriever._graph_bfs_search`` — graph traversal and dedup."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
    PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")

    @staticmethod
    def _make_item(item_id: str, score: float, **extra: Any) -> dict[str, Any]:
        return {"id": item_id, "score": score, **extra}

    def _make_service(
        self,
        graph_backends: list[Any] | None = None,
    ) -> HybridRetriever:
        mock_db = AsyncMock()
        return HybridRetriever(
            db=mock_db,
            user_id=self.ORG_ID,
            graph_backends=graph_backends,
        )

    @pytest.mark.asyncio
    async def test_graph_bfs_no_backends(self) -> None:
        """No graph backends configured → returns empty list."""
        service = self._make_service(graph_backends=[])
        result = await service._graph_bfs_search("query", self.PROJECT_ID)
        assert result == []

    @pytest.mark.asyncio
    async def test_graph_bfs_multiple_backends(self) -> None:
        """Multiple backends return entities that are merged together."""
        backend1 = AsyncMock()
        backend1.retrieve_graph.return_value = [
            {"id": "1", "name": "Entity A", "distance": 0.1},
            {"id": "2", "name": "Entity B", "distance": 0.3},
        ]
        backend2 = AsyncMock()
        backend2.retrieve_graph.return_value = [
            {"id": "3", "name": "Entity C", "distance": 0.2},
        ]

        service = self._make_service(graph_backends=[backend1, backend2])
        result = await service._graph_bfs_search("query", self.PROJECT_ID)

        # All 3 unique entities returned, sorted by distance
        assert len(result) == 3
        assert [r["id"] for r in result] == ["1", "3", "2"]

    @pytest.mark.asyncio
    async def test_graph_bfs_deduplicates_by_id(self) -> None:
        """Duplicate entities from multiple backends are deduplicated by ``id``."""
        backend1 = AsyncMock()
        backend1.retrieve_graph.return_value = [
            {"id": "1", "name": "Entity A", "distance": 0.1},
        ]
        backend2 = AsyncMock()
        backend2.retrieve_graph.return_value = [
            {"id": "1", "name": "Entity A", "distance": 0.2},
        ]

        service = self._make_service(graph_backends=[backend1, backend2])
        result = await service._graph_bfs_search("query", self.PROJECT_ID)

        assert len(result) == 1
        assert result[0]["id"] == "1"
        # First occurrence wins — distance from backend1
        assert result[0]["distance"] == 0.1

    @pytest.mark.asyncio
    async def test_graph_bfs_sorts_by_distance(self) -> None:
        """Results are returned sorted by distance ascending (closest match first)."""
        backend = AsyncMock()
        backend.retrieve_graph.return_value = [
            {"id": "3", "distance": 0.5},
            {"id": "1", "distance": 0.1},
            {"id": "2", "distance": 0.3},
        ]

        service = self._make_service(graph_backends=[backend])
        result = await service._graph_bfs_search("query", self.PROJECT_ID)

        assert [r["id"] for r in result] == ["1", "2", "3"]
        assert [r["distance"] for r in result] == [0.1, 0.3, 0.5]

    @pytest.mark.asyncio
    async def test_graph_bfs_respects_max_results(self) -> None:
        """Only ``MAX_BFS_RESULTS`` items are returned, no more."""
        backend = AsyncMock()
        backend.retrieve_graph.return_value = [
            {"id": str(i), "distance": 0.01 * i} for i in range(100)
        ]

        service = self._make_service(graph_backends=[backend])
        result = await service._graph_bfs_search("query", self.PROJECT_ID)

        assert len(result) == MAX_BFS_RESULTS

    @pytest.mark.asyncio
    async def test_graph_bfs_all_backends_failing_raises(self) -> None:
        """Every backend failing → ``SearchLegFailedError(leg_name="graph_bfs")``."""
        backend1 = AsyncMock()
        backend1.retrieve_graph.side_effect = RuntimeError("backend down")
        backend2 = AsyncMock()
        backend2.retrieve_graph.side_effect = RuntimeError("also down")

        service = self._make_service(graph_backends=[backend1, backend2])
        with pytest.raises(SearchLegFailedError) as exc_info:
            await service._graph_bfs_search("query", self.PROJECT_ID)

        assert exc_info.value.detail["leg"] == "graph_bfs"
        assert "backend down" in exc_info.value.detail["original_error"]
        assert "also down" in exc_info.value.detail["original_error"]

    @pytest.mark.asyncio
    async def test_graph_bfs_partial_failure_returns_survivor(self) -> None:
        """One backend failing → survivor's results only, no raise."""
        broken = AsyncMock()
        broken.retrieve_graph.side_effect = RuntimeError("backend down")
        healthy = AsyncMock()
        healthy.retrieve_graph.return_value = [
            {"id": "1", "name": "Entity A", "distance": 0.1},
            {"id": "2", "name": "Entity B", "distance": 0.3},
        ]

        service = self._make_service(graph_backends=[broken, healthy])
        result = await service._graph_bfs_search("query", self.PROJECT_ID)

        assert [r["id"] for r in result] == ["1", "2"]


@pytest.mark.unit
class TestExecuteRankedQuery:
    """Tests for ``HybridRetriever._execute_ranked_query`` — row mapping and score rounding."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
    PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")

    @staticmethod
    def _make_item(item_id: str, score: float, **extra: Any) -> dict[str, Any]:
        return {"id": item_id, "score": score, **extra}

    def _make_service(self) -> tuple[HybridRetriever, AsyncMock]:
        mock_db = AsyncMock()
        service = HybridRetriever(db=mock_db, user_id=self.ORG_ID)
        return service, mock_db

    @pytest.mark.asyncio
    async def test_execute_ranked_query_returns_dicts(self) -> None:
        """``_db.execute`` rows with ``_mapping`` are converted to regular dicts."""
        service, mock_db = self._make_service()

        mock_row = MagicMock()
        mock_row._mapping = {"id": "1", "score": 0.95, "content": "test"}
        mock_result = MagicMock()
        mock_result.all.return_value = [mock_row]
        mock_db.execute.return_value = mock_result

        stmt = MagicMock()  # not used — db.execute is mocked
        results = await service._execute_ranked_query(stmt)

        assert len(results) == 1
        assert results[0] == {"id": "1", "score": 0.95, "content": "test"}

    @pytest.mark.asyncio
    async def test_execute_ranked_query_rounds_scores(self) -> None:
        """Score is rounded to 6 decimal places to avoid floating-point noise."""
        service, mock_db = self._make_service()

        mock_row = MagicMock()
        mock_row._mapping = {"id": "1", "score": 0.123456789}
        mock_result = MagicMock()
        mock_result.all.return_value = [mock_row]
        mock_db.execute.return_value = mock_result

        results = await service._execute_ranked_query(MagicMock())

        assert results[0]["score"] == round(0.123456789, 6)

    @pytest.mark.asyncio
    async def test_execute_ranked_query_null_score_handled(self) -> None:
        """When score is None, it remains None (not rounded)."""
        service, mock_db = self._make_service()

        mock_row = MagicMock()
        mock_row._mapping = {"id": "1", "score": None}
        mock_result = MagicMock()
        mock_result.all.return_value = [mock_row]
        mock_db.execute.return_value = mock_result

        results = await service._execute_ranked_query(MagicMock())

        assert results[0]["score"] is None

    @pytest.mark.asyncio
    async def test_execute_ranked_query_passes_validity_keys(self) -> None:
        """Validity columns in ``row._mapping`` flow through into result dicts."""
        service, mock_db = self._make_service()

        mock_row = MagicMock()
        mock_row._mapping = {
            "id": "1",
            "score": 0.95,
            "valid_from": datetime(2026, 1, 1, tzinfo=UTC),
            "valid_to": datetime(2026, 6, 1, tzinfo=UTC),
            "invalid_at": None,
        }
        mock_result = MagicMock()
        mock_result.all.return_value = [mock_row]
        mock_db.execute.return_value = mock_result

        results = await service._execute_ranked_query(MagicMock())

        assert len(results) == 1
        assert results[0]["valid_from"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert results[0]["valid_to"] == datetime(2026, 6, 1, tzinfo=UTC)
        assert results[0]["invalid_at"] is None


@pytest.mark.unit
class TestBM25Search:
    """Tests for ``HybridRetriever._bm25_search_facts`` — the BM25 fact leg."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
    PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")

    def _make_service(self) -> tuple[HybridRetriever, AsyncMock]:
        mock_db = AsyncMock()
        service = HybridRetriever(db=mock_db, user_id=self.ORG_ID)
        return service, mock_db

    @pytest.mark.asyncio
    async def test_bm25_search_facts_include_validity_keys(self) -> None:
        """Fact BM25 leg returns dicts carrying valid_from, valid_to, invalid_at."""
        from unittest.mock import patch

        service, _ = self._make_service()
        mock_results = [
            {
                "id": "f1",
                "score": 0.5,
                "content": "test fact",
                "subject": "S",
                "predicate": "P",
                "valid_from": datetime(2026, 1, 1, tzinfo=UTC),
                "valid_to": datetime(2026, 6, 1, tzinfo=UTC),
                "invalid_at": None,
            },
        ]

        with patch(
            "services.hybrid_retriever.FactRepository",
        ) as mock_repo_cls:
            mock_repo_cls.return_value.search_by_bm25 = AsyncMock(
                return_value=mock_results
            )
            results = await service._bm25_search_facts(
                "test",
                self.PROJECT_ID,
                limit=20,
            )
            mock_repo_cls.return_value.search_by_bm25.assert_awaited_once_with(
                query="test",
                project_id=self.PROJECT_ID,
                user_id=self.ORG_ID,
                limit=20,
                effective_at=None,
            )

        assert len(results) == 1
        assert results[0]["valid_from"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert results[0]["valid_to"] == datetime(2026, 6, 1, tzinfo=UTC)
        assert results[0]["invalid_at"] is None
