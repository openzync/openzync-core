"""Context assembly endpoint — HTTP adapter layer only.

Provides:
- ``GET /v1/projects/{project_id}/context`` — assemble a context block for
  LLM injection from a natural-language query, scoped to a project.

Every handler is a thin adapter that:
1. Extracts input from the request (path params, query params).
2. Calls the service layer.
3. Returns a Pydantic response.

No business logic. No database queries.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import GraphBackendUnavailableError
from core.redis import get_redis_or_none
from dependencies.auth import get_user_id, require_permission
from dependencies.db import get_db
from dependencies.platform_config import get_platform_config
from dependencies.project_auth import require_project_membership
from dependencies.request import get_project_id
from schemas.context import ContextResponse
from schemas.platform_config import PlatformConfigBase
from schemas.sorting import SearchSort
from services.context_service import ContextService

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/projects/{project_id}/context",
    tags=["Memory"],
)


@router.get(
    "",
    response_model=ContextResponse,
    summary="Assemble context block for LLM injection",
    description="Assemble a context block for a project from a natural-language "
    "query.  The context is assembled from recent episodes, extracted facts, "
    "and knowledge-graph entities via hybrid search (vector + BM25 + RRF). "
    "Results are cached in Redis — TTL from the per-user "
    "`context_cache_ttl` config (default 300 seconds).",
    responses={
        200: {"description": "Context block assembled successfully."},
        401: {"description": "Missing or invalid authentication."},
        403: {"description": "Not a member of this project."},
        422: {"description": "Validation error (e.g., empty query)."},
    },
)
async def get_context(
    request: Request,
    query: str = Query(
        ...,
        min_length=1,
        max_length=2000,
        description="Natural-language query describing the context needed.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum items per source type (1–100).",
    ),
    format: str = Query(  # noqa: A002
        default="text",
        pattern=r"^(text|json)$",
        description='Output format — "text" for plain-text or "json" '
        "for structured JSON.",
    ),
    as_of: datetime | None = Query(
        default=None,
        description="Effective-at timestamp (ISO-8601, UTC) for fact "
        "retrieval. Facts superseded before this instant are excluded. "
        "Defaults to now.",
    ),
    sort: SearchSort = Query(
        default="relevance",
        description="Result order — ``relevance`` (RRF) or ``recent`` "
        "(created_at DESC per source type). Part of the Redis cache key.",
    ),
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_project_membership),
    _perm: None = Depends(require_permission("project:read")),
    user_id: str = Depends(get_user_id),
    project_id: UUID = Depends(get_project_id),
    platform_config: PlatformConfigBase = Depends(get_platform_config),
    response: Response = None,  # type: ignore[assignment]
) -> ContextResponse:
    """Get an assembled context block for LLM injection.

    The context is assembled from the project's memory using a hybrid
    retrieval pipeline:

    1. **Vector search** (pgvector cosine similarity) — semantic matching.
    2. **BM25 search** (PostgreSQL full-text ``ts_rank``) — keyword matching.
    3. **Graph BFS** (entity-relationship traversal) — graph-aware context.
    4. **RRF merge** — Reciprocal Rank Fusion across all three sources.

    Results are formatted either as plain text (with section headers,
    source labels, and provenance metadata) or as a structured JSON
    object (with typed arrays per source category).  The formatted
    result is cached in Redis — TTL from the user's `context_cache_ttl`
    config (default 300 seconds) — so subsequent identical queries
    return instantaneously.

    Args:
        request: The FastAPI request object — used to access
            ``request.app.state.redis``.
        query: A natural-language query describing the context needed.
        limit: Maximum items per source type.
        format: Output format (``"text"`` or ``"json"``).
        as_of: Effective-at timestamp for fact retrieval (None = now).
        sort: Result order — ``relevance`` or ``recent``.
        db: An async SQLAlchemy session (injected).
        user_id: The authenticated user ID string (injected), cast to UUID.
        project_id: The project UUID from the path (injected).
        platform_config: Platform configuration (injected).
        response: The FastAPI response object — used for the X-Cache header.

    Returns:
        A ``ContextResponse`` with the assembled context string and
        assembly metadata (cache status, timing, source counts).
    """
    user_uuid = UUID(user_id)

    # Normalize a naive ISO-8601 input (no offset) to UTC-aware so the
    # validity comparison against tz-aware DB timestamps is well-defined.
    if as_of is not None and as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)

    # ── Assemble context ────────────────────────────────────────────────
    redis = get_redis_or_none(request)
    dispatcher = request.app.state.graph_backend_dispatcher

    # Connect to SurrealDB only when the user explicitly configures it.
    # For falkordb or none backends, skip the pool entirely — avoids
    # unnecessary connections and prevents 503 when SurrealDB isn't running.
    surreal = None
    if platform_config.graph_backend == "surrealdb":
        pool = request.app.state.surreal_connection_pool
        if pool is not None:
            try:
                surreal = await pool.get_or_create(user_uuid, platform_config)
            except Exception as exc:
                logger.error(
                    "context.surreal_connection_failed",
                    extra={
                        "user_id": str(user_uuid),
                        "backend": "surrealdb",
                        "error": str(exc),
                    },
                )
                raise GraphBackendUnavailableError(
                    f"SurrealDB connection failed for user {user_uuid} "
                    f"with graph_backend='surrealdb': {exc}"
                ) from exc

    falkordb_client = getattr(request.app.state, "falkordb_client", None)
    # FalkorDB selected but no client → fail loud (no silent skip).
    if platform_config.graph_backend == "falkordb" and falkordb_client is None:
        raise GraphBackendUnavailableError(
            f"FalkorDB configured for user {user_uuid} (graph_backend="
            "'falkordb') but no client is available — check OZ_FALKORDB_URL."
        )

    graph_backends = dispatcher.create_all_backends(
        db,
        platform_config,
        surreal=surreal,
        falkordb_client=falkordb_client,
    )
    service = ContextService(
        db,
        user_uuid,
        redis,
        graph_backends=graph_backends,
        platform_config=platform_config,
        session_factory=request.app.state.db_session_factory,
    )
    result = await service.assemble(
        project_id=project_id,
        query=query,
        limit=limit,
        format=format,
        as_of=as_of,
        sort=sort,
    )

    # Set X-Cache header for observability
    is_cache_hit = (
        result.get("metadata", {}).get("cache_hit", False)
        if result.get("metadata")
        else False
    )
    response.headers["X-Cache"] = "HIT" if is_cache_hit else "MISS"

    return ContextResponse(
        context=result["context"],
        metadata=result.get("metadata"),
    )
