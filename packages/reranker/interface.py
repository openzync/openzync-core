"""Abstract interface for cross-encoder re-rankers.

The ``CrossEncoderReranker`` ABC defines the contract every re-ranker
backend must satisfy.  Concrete implementations:

- :class:`SentenceTransformersReranker` — local ``sentence-transformers``
  cross-encoder model.

Usage::

    reranker: CrossEncoderReranker = SentenceTransformersReranker()
    reranked = await reranker.rerank("query text", candidates, top_n=10)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

# ── Constants ──────────────────────────────────────────────────────────────

RRF_K: int = 60
"""RRF constant — controls how quickly rank contribution decays."""

# ⚠️ BREAKING: default lowered 50 -> 20; configs relying on the default get a
# smaller candidate pool and therefore different result ranking.
DEFAULT_RERANK_TOP_K: int = 20
"""Default number of RRF candidates to pass to the re-ranker."""

DEFAULT_RERANK_TOP_N: int = 10
"""Default number of results to return after re-ranking."""


# ── Abstract interface ─────────────────────────────────────────────────────


class CrossEncoderReranker(ABC):
    """Abstract re-ranker that scores and re-orders candidate documents.

    Subclasses implement :meth:`rerank` for a specific model backend
    (local cross-encoder).
    """

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Human-readable backend identifier for metrics and logging.

        Returns:
            A string like ``"sentence_transformers"``.
        """

    @abstractmethod
    async def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        top_n: int = 10,
    ) -> list[dict[str, Any]]:
        """Re-rank candidate documents by relevance to the query.

        Args:
            query: The search query string.
            candidates: A list of candidate dicts.  Each must have at
                minimum an ``id`` and ``content`` key.  Items without
                ``content`` receive a ``reranker_score`` of ``0.0``.
            top_n: Maximum number of results to return.

        Returns:
            The same dicts with a ``reranker_score: float`` key added,
            sorted by ``reranker_score`` descending, truncated to
            ``top_n``.  The original ``rrf_score`` (if present) from
            the RRF merge is preserved.

        Contract:
            Implementations must return the input candidate dict objects
            (or copies of them) with **every** input key preserved — the
            caller tags candidates with an internal key and strips it
            after ranking, so dropping unknown keys breaks it.
        """
