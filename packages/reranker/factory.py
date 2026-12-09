"""Factory for constructing a ``CrossEncoderReranker`` from user-level config.

Inspects ``PlatformConfigBase.reranker_backend`` to decide which backend
to create.  Returns ``None`` when re-ranking is not configured or
the required dependencies are not installed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from packages.reranker.sentence_transformers import SentenceTransformersReranker

if TYPE_CHECKING:
    from schemas.platform_config import PlatformConfigBase

logger = logging.getLogger(__name__)

# Cached probe result so the import (and its warning) happens once per
# process, not per request. Tradeoff: a package installed mid-process
# is only noticed after restart.
_SENTENCE_TRANSFORMERS_AVAILABLE: bool | None = None


class RerankerFactory:
    """Factory for constructing a ``CrossEncoderReranker`` from config.

    Inspects ``PlatformConfigBase.reranker_backend`` to decide which backend
    to create.  Returns ``None`` when re-ranking is not configured or
    the required dependencies are not installed.
    """

    @staticmethod
    def create(  # noqa: PLR0911
        platform_config: PlatformConfigBase,
    ) -> SentenceTransformersReranker | None:
        """Build a re-ranker from a user's platform configuration.

        Args:
            platform_config: Platform configuration with ``reranker_backend``
                and optional ``reranker_model``, ``reranker_top_k``, and
                ``reranker_top_n`` fields.

        Returns:
            A configured re-ranker instance, or ``None`` if the backend
            is not set, unknown, or its dependencies are missing.
        """
        backend = platform_config.reranker_backend
        if not backend:
            return None

        if backend == "sentence_transformers":
            return RerankerFactory._create_sentence_transformers(platform_config)

        logger.warning(
            "reranker.unknown_backend",
            extra={
                "backend": backend,
                "supported": ["sentence_transformers"],
            },
        )
        return None

    @staticmethod
    def _create_sentence_transformers(
        platform_config: PlatformConfigBase,
    ) -> SentenceTransformersReranker | None:
        """Create a local cross-encoder re-ranker.

        Returns ``None`` silently if ``sentence-transformers`` is not
        installed (the caller can fall back gracefully).
        """
        global _SENTENCE_TRANSFORMERS_AVAILABLE
        if _SENTENCE_TRANSFORMERS_AVAILABLE is None:
            try:
                from sentence_transformers import CrossEncoder  # noqa: F401, PLC0415

                _SENTENCE_TRANSFORMERS_AVAILABLE = True
            except ImportError:
                _SENTENCE_TRANSFORMERS_AVAILABLE = False
                logger.warning(
                    "reranker.sentence_transformers_not_installed",
                    extra={"hint": "pip install openzync[reranker]"},
                )
        if not _SENTENCE_TRANSFORMERS_AVAILABLE:
            return None

        return SentenceTransformersReranker(
            model_name=platform_config.reranker_model,
        )
