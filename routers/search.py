"""Search endpoint — HTTP adapter layer only.

Provides:
- ``GET /v1/projects/{project_id}/search`` — hybrid search across a
  project's memory (episodes, facts, entities).

Every handler is a thin adapter that:
1. Extracts input from the request (path params, query params).
2. Calls the service layer.
3. Returns the raw search results.

No business logic. No database queries.
"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import GraphBackendUnavailableError
from dependencies.auth import require_permission
from dependencies.db import get_db
from dependencies.platform_config import get_platform_config
from dependencies.project_auth import require_project_membership
from packages.reranker import RerankerFactory
from schemas.platform_config import PlatformConfigBase
from schemas.sorting import SearchSort
from services.hybrid_retriever import HybridRetriever

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/projects/{project_id}/search",
    tags=["Memory"],
)


@router.get(
    "",
    summary="Hybrid search across project memory",
    description="Search across a project's memory using hybrid retrieval "
    "(vector + BM25 + RRF).  Returns episodes, facts, and optionally "
    "entities matching the query.  Results can be filtered by type "
    "using the ``types`` parameter.",
    responses={
        200: {"description": "Search results returned successfully."},
        401: {"description": "Missing or invalid authentication."},
        403: {"description": "Not a member of this project."},
        422: {"description": "Validation error (e.g., empty query)."},
    },
)
async def search_memory(
    request: Request,
    query: str = Query(
        ...,
        min_length=1,
        max_length=2000,
        description="Search query string.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum results per source type (1–100). "
        "When a reranker is enabled and sort is 'relevance', "
        "episode/fact results per type are capped at "
        "min(limit, reranker_top_n) (reranker_top_n defaults to 10); "
        "entities are unaffected; if reranking is unavailable "
        "or fails, results fall back to at most limit per type, "
        "unreranked.",
    ),
    types: str = Query(
        default="episodes,facts",
        description="Comma-separated list of result types to include. "
        "Valid values: ``episodes``, ``facts``, ``entities``, "
        "``communities``.",
    ),
    sort: SearchSort = Query(
        default="relevance",
        description="Result order — ``relevance`` (RRF) or ``recent`` "
        "(created_at DESC per source type).",
    ),
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_project_membership),
    _perm: None = Depends(require_permission("project:read")),
    platform_config: PlatformConfigBase = Depends(get_platform_config),
) -> dict:
    """Hybrid search across a project's memory.

    Searches across the project's episodes (conversation history), extracted
    facts (knowledge triplets), and knowledge-graph entities using a
    three-legged hybrid retrieval pipeline:

    1. **Vector search** — pgvector cosine similarity for semantic matching.
    2. **BM25 search** — PostgreSQL full-text ``ts_rank`` for keyword matching.
    3. **RRF merge** — Reciprocal Rank Fusion to combine and rank results.

    Use the ``types`` parameter to filter which result categories to
    include (default: ``"episodes,facts"``).  Pass ``"entities"`` to
    also include graph entity results (requires a configured graph
    backend).

    Args:
        request: The FastAPI request object — used to access user/project IDs.
        query: The search query string.
        limit: Maximum results per source type.
        types: Comma-separated result type filter.
        sort: Result order — ``relevance`` or ``recent``.
        db: An async SQLAlchemy session (injected).
        platform_config: Platform configuration (injected).

    Returns:
        A dict with ``query`` (the original query), ``results`` (the
        filtered and merged result list), and ``total`` (the count of
        results returned).
    """
    user_id = UUID(request.state.user_id)
    project_id = UUID(request.path_params["project_id"])

    # ── Run hybrid search ───────────────────────────────────────────────
    dispatcher = request.app.state.graph_backend_dispatcher

    # Connect to SurrealDB only when the user explicitly configures it.
    # For falkordb or none backends, skip the pool entirely — avoids
    # unnecessary connections and prevents 503 when SurrealDB isn't running.
    surreal = None
    if platform_config.graph_backend == "surrealdb":
        pool = request.app.state.surreal_connection_pool
        if pool is not None:
            try:
                surreal = await pool.get_or_create(user_id, platform_config)
            except Exception as exc:
                logger.error(
                    "search.surreal_connection_failed",
                    extra={
                        "user_id": str(user_id),
                        "backend": "surrealdb",
                        "error": str(exc),
                    },
                )
                raise GraphBackendUnavailableError(
                    f"SurrealDB connection failed for user {user_id} "
                    f"with graph_backend='surrealdb': {exc}"
                ) from exc

    falkordb_client = getattr(request.app.state, "falkordb_client", None)
    # FalkorDB selected but no client → fail loud (no silent skip).
    if platform_config.graph_backend == "falkordb" and falkordb_client is None:
        raise GraphBackendUnavailableError(
            f"FalkorDB configured for user {user_id} (graph_backend="
            "'falkordb') but no client is available — check OZ_FALKORDB_URL."
        )

    graph_backends = dispatcher.create_all_backends(
        db,
        platform_config,
        surreal=surreal,
        falkordb_client=falkordb_client,
    )
    retriever = HybridRetriever(
        db,
        user_id,
        graph_backends=graph_backends,
        platform_config=platform_config,
        session_factory=request.app.state.db_session_factory,
        reranker=RerankerFactory.create(platform_config),
    )
    results = await retriever.hybrid_search(
        query=query,
        project_id=project_id,
        limit=limit,
        sort=sort,
    )

    # ── Filter by requested types ───────────────────────────────────────
    # The types parameter is a comma-separated string of source category
    # names (e.g. "episodes,facts").  Only the requested categories are
    # included in the response.
    type_filter = set(t.strip() for t in types.split(","))
    data: list[dict] = []

    for source_type in ("episodes", "facts", "entities", "communities"):
        if source_type not in type_filter:
            continue
        data.extend(
            {**item, "source_type": source_type}
            for item in results.get(source_type, [])
        )

    return {
        "query": query,
        "results": data,
        "total": len(data),
    }
