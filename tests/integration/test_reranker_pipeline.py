"""Integration tests for the re-ranking pipeline in hybrid retrieval.

Tests cover the integration of ``CrossEncoderReranker`` within the
full retrieval-and-format pipeline:

1. Re-ranker disabled → RRF-only results (no ``reranker_score``).
2. Re-ranker enabled → results include ``reranker_score``.
3. Re-ranker failure → degrades to unreranked RRF (``degraded=True``,
   ``failed_legs`` includes ``"reranker"``; raises only when all legs fail).
4. Context assembly formatting includes ``reranker_score``.

Uses the testcontainers PostgreSQL + Redis stack from ``conftest.py``,
but mocks the individual search legs to return controlled data without
requiring seeded DB content.
"""

from __future__ import annotations

import contextlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.reranker.sentence_transformers import _MODEL_CACHE, _MODEL_LOCKS
from schemas.platform_config import PlatformConfigBase
from services.context_service import ContextService
from services.hybrid_retriever import HybridRetriever

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


# ═══════════════════════════════════════════════════════════════════════════════
# Shared test data
# ═══════════════════════════════════════════════════════════════════════════════


ORG_ID = UUID("00000000-0000-0000-0000-000000000001")


PROJECT_ID = uuid4()


@pytest.fixture
def mock_db_session() -> AsyncMock:
    """Mock DB session — no real queries executed in these tests.

    The individual search methods on ``HybridRetriever`` are mocked
    separately, so the session just needs to be a valid ``AsyncSession``
    for instantiation.

    The ``execute`` → ``scalars`` → ``all`` chain is configured so that
    ``EpisodeBlobRepository`` methods (called during context assembly
    for episodes with results) don't raise ``AttributeError`` on the
    mock coroutine chain.
    """
    from unittest.mock import MagicMock

    mock = AsyncMock(spec=AsyncSession)

    # Wire the execute → scalars → all chain so blob-lookup calls
    # like ``await session.execute(...).scalars().all()`` work.
    # ``scalars()`` is synchronous in SQLAlchemy (not async), so the
    # result wrapper uses ``MagicMock`` (not ``AsyncMock``).
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = []

    mock_result = MagicMock()
    mock_result.scalars.return_value = mock_scalars

    mock.execute.return_value = mock_result

    return mock


@pytest.fixture
def sample_search_results() -> dict[str, Any]:
    """Controlled RRF-worthy results for the ``HybridRetriever`` search legs.

    ``episode_vector_results`` and ``episode_bm25_results`` overlap in
    ``id`` so the RRF merge can deduplicate and fuse scores.  The
    ``reranker_score`` is *not* set here — the re-ranker adds it.
    """
    return {
        "episode_vector": [
            {
                "id": "ep-1",
                "content": "Python is a programming language",
                "score": 0.92,
            },
            {
                "id": "ep-2",
                "content": "FastAPI is a Python web framework",
                "score": 0.75,
            },
            {"id": "ep-3", "content": "JavaScript runs in the browser", "score": 0.60},
        ],
        "episode_bm25": [
            {
                "id": "ep-1",
                "content": "Python is a programming language",
                "score": 0.85,
            },
            {
                "id": "ep-2",
                "content": "FastAPI is a Python web framework",
                "score": 0.70,
            },
        ],
        "fact_vector": [
            {
                "id": "fact-1",
                "content": "Guido van Rossum created Python",
                "score": 0.88,
            },
        ],
        "fact_bm25": [
            {
                "id": "fact-1",
                "content": "Guido van Rossum created Python",
                "score": 0.80,
            },
        ],
    }


# ═══════════════════════════════════════════════════════════════════════════════
# Helper: build a HybridRetriever with mocked search legs
# ═══════════════════════════════════════════════════════════════════════════════


def _sibling_factory(db: AsyncMock) -> MagicMock:
    """Build a sibling-session factory yielding ``db`` (strict factory contract)."""
    ctx = AsyncMock()
    ctx.__aenter__.return_value = db
    return MagicMock(return_value=ctx)


@contextlib.contextmanager
def _patched_legs(sample: dict[str, Any]) -> Any:
    """Class-level leg stubs + tenant patches for one ``hybrid_search`` call.

    Scoped sibling-session copies don't see instance stubs, so legs are
    stubbed on the class; tenant RLS binding is stubbed in the retriever
    namespace.
    """
    with (
        patch("services.hybrid_retriever.set_user_context", new=AsyncMock()),
        patch("services.hybrid_retriever.release_tenant_context", new=AsyncMock()),
        patch.object(
            HybridRetriever, "_embed_query", new=AsyncMock(return_value=[0.1, 0.2, 0.3])
        ),
        patch.object(
            HybridRetriever,
            "_vector_search_episodes",
            new=AsyncMock(return_value=sample["episode_vector"]),
        ),
        patch.object(
            HybridRetriever,
            "_vector_search_facts",
            new=AsyncMock(return_value=sample["fact_vector"]),
        ),
        patch.object(
            HybridRetriever,
            "_bm25_search_episodes",
            new=AsyncMock(return_value=sample["episode_bm25"]),
        ),
        patch.object(
            HybridRetriever,
            "_bm25_search_facts",
            new=AsyncMock(return_value=sample["fact_bm25"]),
        ),
        patch.object(
            HybridRetriever, "_graph_bfs_search", new=AsyncMock(return_value=[])
        ),
    ):
        yield


def _scoring_rerank(scores: dict[str, float]) -> Any:
    """Build a ``rerank`` side_effect that behaves like a real reranker.

    Reads the passed candidates (keeping the internal kind tag intact),
    attaches ``reranker_score``, sorts descending and slices to ``top_n``.
    """

    async def _rerank(
        _query: str, candidates: list[dict[str, Any]], top_n: int = 10
    ) -> list[dict[str, Any]]:
        scored = [{**c, "reranker_score": scores.get(c["id"], 0.0)} for c in candidates]
        scored.sort(key=lambda x: x["reranker_score"], reverse=True)
        return scored[:top_n]

    return _rerank


def _build_mocked_retriever(
    db: AsyncSession,
    user_id_val: UUID,
    sample: dict[str, Any],
    *,
    platform_config: PlatformConfigBase | None = None,
    reranker: Any = None,
    session_factory: MagicMock | None = None,
) -> HybridRetriever:
    """Construct a ``HybridRetriever`` with a sibling-session factory.

    Legs are stubbed at class level per ``hybrid_search``/``assemble``
    call via :func:`_patched_legs`, so this helper only wires the
    strict-contract ``session_factory`` (defaults to yielding ``db``).

    Args:
        db: A mock async session.
        user_id_val: Organisation UUID (for tenant isolation).
        sample: The controlled search results to return (used by
            :func:`_patched_legs` at call time; kept for signature parity).
        platform_config: Optional org-level configuration.
        reranker: An optional re-ranker instance (real or mock).
        session_factory: Optional sibling-session factory (defaults to
            one yielding ``db``).

    Returns:
        A ``HybridRetriever`` instance with a session factory.
    """
    return HybridRetriever(
        db=db,
        user_id=user_id_val,
        redis=None,
        graph_backends=[],
        platform_config=platform_config,
        reranker=reranker,
        session_factory=session_factory or _sibling_factory(db),  # type: ignore[arg-type]
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Test: reranker disabled
# ═══════════════════════════════════════════════════════════════════════════════


class TestRerankerDisabled:
    """Pipeline behaviour when re-ranking is not configured."""

    async def test_reranker_disabled_returns_rrf_results(
        self,
        mock_db_session: AsyncMock,
        sample_search_results: dict[str, Any],
    ) -> None:
        """With ``reranker_backend=None``, results have ``rrf_score`` but no
        ``reranker_score``.

        The RRF merge runs on the mocked search legs; the output should
        contain only the RRF-fused score, not a cross-encoder score.
        """
        platform_config = PlatformConfigBase(reranker_backend=None)
        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample_search_results,
            platform_config=platform_config,
            reranker=None,
        )

        with _patched_legs(sample_search_results):
            result = await retriever.hybrid_search("python", PROJECT_ID, limit=20)

        episodes = result["episodes"]
        facts = result["facts"]

        # All episode results should have ``rrf_score``
        for ep in episodes:
            assert "rrf_score" in ep, "RRF-fused results must have rrf_score"
            assert isinstance(ep["rrf_score"], float)
            assert ep["rrf_score"] > 0, "rrf_score should be positive"

        # No result should have ``reranker_score``
        for ep in episodes:
            assert "reranker_score" not in ep, (
                "Without re-ranker, reranker_score must not appear"
            )

        for fact in facts:
            assert "reranker_score" not in fact, (
                "Without re-ranker, reranker_score must not appear"
            )
            # Facts should still have rrf_score
            assert "rrf_score" in fact

        # Verify RRF ordering: ep-1 appears in both vector and BM25 → highest RRF
        assert episodes[0]["id"] == "ep-1"

    async def test_disabled_returns_expected_source_counts(
        self,
        mock_db_session: AsyncMock,
        sample_search_results: dict[str, Any],
    ) -> None:
        """Source counts are accurate when re-ranking is disabled."""
        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample_search_results,
            platform_config=PlatformConfigBase(reranker_backend=None),
            reranker=None,
        )

        with _patched_legs(sample_search_results):
            result = await retriever.hybrid_search("python", PROJECT_ID, limit=20)

        counts = result["source_counts"]
        assert counts["episodes"]["vector"] == 3
        assert counts["episodes"]["bm25"] == 2
        assert counts["facts"]["vector"] == 1
        assert counts["facts"]["bm25"] == 1


# ═══════════════════════════════════════════════════════════════════════════════
# Test: reranker enabled
# ═══════════════════════════════════════════════════════════════════════════════


class TestRerankerEnabled:
    """Pipeline behaviour when re-ranking is active."""

    @pytest.fixture(autouse=True)
    def _clear_model_cache(self) -> None:
        """Reset module-level cache to avoid cross-test pollution."""
        _MODEL_CACHE.clear()
        _MODEL_LOCKS.clear()

    @pytest.fixture
    def mock_reranker(self) -> AsyncMock:
        """A mock re-ranker that scores candidates deterministically.

        Returns candidates in a different order than RRF to make it
        obvious that re-ranking took effect.
        """
        reranker = AsyncMock()
        reranker.rerank.side_effect = _scoring_rerank(
            {"ep-1": 0.80, "ep-2": 0.95, "ep-3": 0.10, "fact-1": 0.50}
        )
        return reranker

    async def test_reranker_enabled_has_reranker_score(
        self,
        mock_db_session: AsyncMock,
        sample_search_results: dict[str, Any],
        mock_reranker: AsyncMock,
    ) -> None:
        """With re-ranking enabled, results include ``reranker_score``.

        The mock re-ranker returns items with ``reranker_score`` set;
        the pipeline propagates these through to the output.
        """
        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample_search_results,
            platform_config=PlatformConfigBase(
                reranker_backend="sentence_transformers"
            ),
            reranker=mock_reranker,
        )

        with _patched_legs(sample_search_results):
            result = await retriever.hybrid_search("python", PROJECT_ID, limit=20)

        episodes = result["episodes"]

        # All episodes should have both scores
        for ep in episodes:
            assert "reranker_score" in ep, "Re-ranked results must have reranker_score"
            assert "rrf_score" in ep, "Re-ranked results must preserve rrf_score"

        # Order should match re-ranker: ep-2 (0.95) first, then ep-1 (0.80)
        assert episodes[0]["id"] == "ep-2"
        assert episodes[0]["reranker_score"] == 0.95
        assert episodes[1]["id"] == "ep-1"
        assert episodes[1]["reranker_score"] == 0.80

        # One batched call spanning episodes + facts (3 + 1 candidates).
        assert mock_reranker.rerank.await_count == 1
        args, _kwargs = mock_reranker.rerank.await_args
        assert len(args[1]) == 4

    async def test_reranker_called_with_query_and_candidates(
        self,
        mock_db_session: AsyncMock,
        sample_search_results: dict[str, Any],
        mock_reranker: AsyncMock,
    ) -> None:
        """The re-ranker is invoked with the query and RRF-merged candidates."""
        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample_search_results,
            platform_config=PlatformConfigBase(
                reranker_backend="sentence_transformers"
            ),
            reranker=mock_reranker,
        )

        with _patched_legs(sample_search_results):
            await retriever.hybrid_search("python", PROJECT_ID, limit=20)

        # One batched call with episodes + facts combined (3 + 1).
        assert mock_reranker.rerank.call_count == 1
        args, _ = mock_reranker.rerank.call_args_list[0]
        assert args[0] == "python", "Expected 'query' as the first positional argument"
        assert isinstance(args[1], list), (
            "Expected candidates list as the second positional argument"
        )
        assert len(args[1]) == 4
        assert {c["id"] for c in args[1]} == {"ep-1", "ep-2", "ep-3", "fact-1"}
        # Candidates passed to the re-ranker should have rrf_score (set by RRF)
        assert all("rrf_score" in c for c in args[1]), (
            "Candidates should already have rrf_score from RRF merge"
        )

    async def test_reranker_top_n_respected(
        self,
        mock_db_session: AsyncMock,
        sample_search_results: dict[str, Any],
    ) -> None:
        """The ``reranker_top_n`` config limits re-ranked output count.

        Even though RRF returns 2+ candidates, the re-ranker should only
        return the configured top-n.
        """
        reranker = AsyncMock()
        # Score + sort like a real reranker (tags intact), returning the
        # whole pool — fusion enforces the per-type top_n slice.
        reranker.rerank.side_effect = _scoring_rerank(
            {"ep-1": 0.90, "ep-2": 0.50, "ep-3": 0.10, "fact-1": 0.40}
        )

        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample_search_results,
            platform_config=PlatformConfigBase(
                reranker_backend="sentence_transformers",
                reranker_top_n=1,
            ),
            reranker=reranker,
        )

        with _patched_legs(sample_search_results):
            result = await retriever.hybrid_search("python", PROJECT_ID, limit=20)

        # Per-type top_n=1: one episode and one fact survive the slice.
        assert reranker.rerank.call_count == 1
        assert len(result["episodes"]) == 1
        assert len(result["facts"]) == 1
        assert result["episodes"][0]["id"] == "ep-1"


# ═══════════════════════════════════════════════════════════════════════════════
# Test: reranker failure
# ═══════════════════════════════════════════════════════════════════════════════


class TestRerankerFailure:
    """Pipeline behaviour when the re-ranker raises an exception."""

    @pytest.fixture(autouse=True)
    def _clear_model_cache(self) -> None:
        """Reset module-level cache to avoid cross-test pollution."""
        _MODEL_CACHE.clear()
        _MODEL_LOCKS.clear()

    @pytest.fixture
    def failing_reranker(self) -> AsyncMock:
        """A re-ranker that always raises an exception."""
        reranker = AsyncMock()
        reranker.rerank.side_effect = RuntimeError("Model inference failed")
        return reranker

    async def test_reranker_failure_propagates(
        self,
        mock_db_session: AsyncMock,
        sample_search_results: dict[str, Any],
        failing_reranker: AsyncMock,
    ) -> None:
        """When the re-ranker fails, search degrades to unreranked RRF order."""
        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample_search_results,
            platform_config=PlatformConfigBase(
                reranker_backend="sentence_transformers"
            ),
            reranker=failing_reranker,
        )

        with _patched_legs(sample_search_results):
            result = await retriever.hybrid_search("python", PROJECT_ID, limit=20)

        assert result["degraded"] is True
        assert "reranker" in result["failed_legs"]
        episodes = result["episodes"]
        assert [ep["id"] for ep in episodes] == ["ep-1", "ep-2", "ep-3"]
        for ep in episodes:
            assert "reranker_score" not in ep
            assert "rrf_score" in ep
        assert result["facts"]

    async def test_reranker_failure_logs_and_raises(
        self,
        mock_db_session: AsyncMock,
        sample_search_results: dict[str, Any],
        failing_reranker: AsyncMock,
    ) -> None:
        """A failed re-rank logs an error and degrades (no raise)."""
        from unittest.mock import patch

        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample_search_results,
            platform_config=PlatformConfigBase(
                reranker_backend="sentence_transformers"
            ),
            reranker=failing_reranker,
        )

        with (
            patch("services.hybrid_retriever.logger") as mock_logger,
            _patched_legs(sample_search_results),
        ):
            result = await retriever.hybrid_search("python", PROJECT_ID, limit=20)

            # Verify the error was logged with the rerank_failed event
            mock_logger.error.assert_called_once()
            args, kwargs = mock_logger.error.call_args
            assert args[0] == "hybrid_retriever.rerank_failed"
            assert kwargs["extra"]["leg"] == "reranker"

        assert result["degraded"] is True
        assert "reranker" in result["failed_legs"]
        assert result["episodes"]


# ═══════════════════════════════════════════════════════════════════════════════
# Test: context assembly formatting with reranker
# ═══════════════════════════════════════════════════════════════════════════════


class TestContextAssemblyWithReranker:
    """Context assembly output format includes ``reranker_score``."""

    @pytest.fixture(autouse=True)
    def _clear_model_cache(self) -> None:
        """Reset module-level cache to avoid cross-test pollution."""
        _MODEL_CACHE.clear()
        _MODEL_LOCKS.clear()

    async def test_context_assembly_with_reranker_adds_score_to_format(
        self,
        mock_db_session: AsyncMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The formatted text output includes the ``reranker_score`` when
        re-ranking is active.

        This tests that the score propagates all the way through:
        retriever → context service → formatter → final string.
        """
        # Build a mock re-ranker with deterministic output
        mock_reranker = AsyncMock()
        mock_reranker.rerank.side_effect = _scoring_rerank({"ep-1": 0.92, "ep-2": 0.85})

        # Build the retriever with mocked search legs and the mock reranker
        sample = {
            "episode_vector": [
                {
                    "id": "ep-1",
                    "content": "Python is great for data science",
                    "score": 0.92,
                },
                {
                    "id": "ep-2",
                    "content": "FastAPI makes async web apps easy",
                    "score": 0.75,
                },
            ],
            "episode_bm25": [
                {
                    "id": "ep-1",
                    "content": "Python is great for data science",
                    "score": 0.88,
                },
            ],
            "fact_vector": [],
            "fact_bm25": [],
        }

        platform_config = PlatformConfigBase(
            reranker_backend="sentence_transformers",
            reranker_top_n=5,
        )

        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample,
            platform_config=platform_config,
            reranker=mock_reranker,
        )

        # Build a ContextService with a mock retriever, but then swap in
        # our fully-mocked one
        service = ContextService(
            db=mock_db_session,
            user_id=ORG_ID,
            redis=None,
            graph_backends=[],
            platform_config=platform_config,
        )
        # Replace the internal retriever with our pre-configured one
        service._retriever = retriever

        with _patched_legs(sample):
            result = await service.assemble(
                project_id=PROJECT_ID,
                query="python fastapi",
                limit=20,
                format="text",
            )

        context_str: str = result["context"]

        # The formatted text should include the reranker_score values
        assert "score=0.9200" in context_str or "score=0.92" in context_str, (
            "Formatted output should include the reranker_score for episodes. "
            f"Got: {context_str[:500]}"
        )
        assert "score=0.8500" in context_str or "score=0.85" in context_str, (
            "Formatted output should include the reranker_score for the second episode. "
            f"Got: {context_str[:500]}"
        )

        # The content should appear in the output
        assert "Python is great for data science" in context_str
        assert "FastAPI makes async web apps easy" in context_str

        # Metadata should be present
        assert result["metadata"]["cache_hit"] is False
        assert result["metadata"]["assembly_time_ms"] > 0

    async def test_context_assembly_without_reranker_no_extra_score(
        self,
        mock_db_session: AsyncMock,
    ) -> None:
        """Without re-ranking, the formatted output uses ``rrf_score``
        (not ``reranker_score``).
        """
        sample = {
            "episode_vector": [
                {"id": "ep-1", "content": "Python great", "score": 0.92},
            ],
            "episode_bm25": [
                {"id": "ep-1", "content": "Python great", "score": 0.88},
            ],
            "fact_vector": [],
            "fact_bm25": [],
        }

        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample,
            platform_config=PlatformConfigBase(reranker_backend=None),
            reranker=None,
        )

        service = ContextService(
            db=mock_db_session,
            user_id=ORG_ID,
            redis=None,
            graph_backends=[],
            platform_config=PlatformConfigBase(reranker_backend=None),
        )
        service._retriever = retriever

        with _patched_legs(sample):
            result = await service.assemble(
                project_id=PROJECT_ID,
                query="python",
                limit=20,
                format="text",
            )

        context_str: str = result["context"]

        # Should mention the content
        assert "Python great" in context_str

        # Should NOT contain "reranker_score" anywhere in the output
        assert "reranker_score" not in context_str, (
            "Formatted output should not reference reranker_score when "
            "re-ranking is disabled"
        )

    async def test_context_assembly_reranker_failure_propagates(
        self,
        mock_db_session: AsyncMock,
    ) -> None:
        """When the re-ranker fails, assembly degrades to unreranked RRF."""
        failing_reranker = AsyncMock()
        failing_reranker.rerank.side_effect = RuntimeError("API timeout")

        sample = {
            "episode_vector": [
                {"id": "ep-1", "content": "Python great", "score": 0.92},
            ],
            "episode_bm25": [
                {"id": "ep-1", "content": "Python great", "score": 0.88},
            ],
            "fact_vector": [],
            "fact_bm25": [],
        }

        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample,
            platform_config=PlatformConfigBase(
                reranker_backend="sentence_transformers"
            ),
            reranker=failing_reranker,
        )

        service = ContextService(
            db=mock_db_session,
            user_id=ORG_ID,
            redis=None,
            graph_backends=[],
            platform_config=PlatformConfigBase(
                reranker_backend="sentence_transformers"
            ),
        )
        service._retriever = retriever

        with _patched_legs(sample):
            result = await service.assemble(
                project_id=PROJECT_ID,
                query="python",
                limit=20,
                format="text",
            )

        context_str: str = result["context"]
        assert "Python great" in context_str
        assert "reranker_score" not in context_str
        assert result["metadata"]["cache_hit"] is False


# ═══════════════════════════════════════════════════════════════════════════════
# Test: RRF merge produces correct scores
# ═══════════════════════════════════════════════════════════════════════════════


class TestRRFMergeWithRerankerConfig:
    """RRF merge uses ``reranker_top_k`` as the candidate pool size."""

    async def test_rrf_merge_uses_reranker_top_k_as_pool(
        self,
        mock_db_session: AsyncMock,
    ) -> None:
        """When re-ranking is enabled, the RRF merge collects a
        ``reranker_top_k``-sized pool (not the ``limit`` parameter) so the
        re-ranker has enough candidates to choose from — but the final
        results are still truncated to effective
        ``top_n = min(limit, reranker_top_n)``.
        """
        many_results = [
            {"id": f"ep-{i}", "content": f"Result {i}", "score": 1.0 / (i + 1)}
            for i in range(30)
        ]

        sample = {
            "episode_vector": many_results,
            "episode_bm25": many_results[:10],
            "fact_vector": [],
            "fact_bm25": [],
        }

        # With reranker_top_k=50 and only 30 results, all 30 are in the pool
        # fed to the re-ranker (pool-in); the rerank output is truncated to
        # effective top_n (truncated-out) — see assertions below.
        platform_config = PlatformConfigBase(
            reranker_backend="sentence_transformers",
            reranker_top_k=50,
        )
        mock_reranker = AsyncMock()
        # Simulate a no-op reranker that returns all RRF candidates unchanged
        mock_reranker.rerank.side_effect = lambda q, c, top_n=10: c

        retriever = _build_mocked_retriever(
            mock_db_session,
            ORG_ID,
            sample,
            platform_config=platform_config,
            reranker=mock_reranker,
        )

        with _patched_legs(sample):
            result = await retriever.hybrid_search("python", PROJECT_ID, limit=20)

        # The RRF merge pool is reranker_top_k-sized (50); with only 30 unique
        # items the re-ranker receives all 30 (verified below). But the final
        # results are rerank-truncated to effective
        # top_n = min(limit=20, reranker_top_n default 10) = 10 — even though
        # this no-op mock returns the full pool ignoring top_n (it doubles as
        # the over-returning-reranker case; fusion enforces the slice).
        assert len(result["episodes"]) == 10, (
            "final results should be rerank-truncated to effective top_n "
            "= min(limit=20, reranker_top_n default 10), even though the "
            "pool fed to the reranker was 30/top_k-sized"
        )

        # Verify the re-ranker received the full pool (candidates is positional arg)
        args, _ = mock_reranker.rerank.call_args_list[0]
        assert len(args[1]) == 30
