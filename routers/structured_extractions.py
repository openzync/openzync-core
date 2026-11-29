"""Structured extraction query endpoints — retrieve extraction results.

Endpoints:
    GET /v1/projects/{project_id}/sessions/{session_id}/structured-extractions
        — List extractions for all episodes in a session.
    GET /v1/projects/{project_id}/sessions/{session_id}/structured-extractions/{episode_id}
        — Get extraction for a specific episode.

Every endpoint is guarded by ``require_project_membership`` for unified
authentication and project authorization.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status

from dependencies.auth import require_permission
from dependencies.project_auth import require_project_membership
from dependencies.services import get_extraction_service
from schemas.sorting import ExtractionSortBy, SortDir, SortSpec
from schemas.structured_extractions import (
    StructuredExtractionListResponse,
    StructuredExtractionResponse,
)
from services.structured_extraction_service import (
    StructuredExtractionService,
)

router = APIRouter(
    prefix="/v1/projects/{project_id}/sessions/{session_id}/structured-extractions",
    tags=["Structured Extraction"],
)


# note: private alias for the pre-existing unit-test import path
# (``routers.structured_extractions._get_extraction_service``); new code
# Depends on ``dependencies.services.get_extraction_service`` directly.
_get_extraction_service = get_extraction_service


@router.get(
    "",
    response_model=StructuredExtractionListResponse,
    dependencies=[
        Depends(require_project_membership),
        Depends(require_permission("project:read")),
    ],
)
async def list_structured_extractions(
    request: Request,
    session_id: UUID = Path(...),
    limit: int = Query(
        default=100,
        ge=1,
        le=500,
        description="Maximum results per page (1–500).",
    ),
    cursor: str | None = Query(
        default=None,
        description="Opaque cursor from a previous list response for "
        "pagination.",
    ),
    sort_by: ExtractionSortBy | None = Query(
        default=None,
        description="Sort key (default sequence_number, locked).",
    ),
    sort_dir: SortDir = Query(
        default="asc",
        description="Sort direction (default asc).",
    ),
    service: StructuredExtractionService = Depends(get_extraction_service),
) -> StructuredExtractionListResponse:
    """List structured extractions for episodes in a session (paginated).

    Returns an empty list if no episodes in the session have been processed
    by the ``extract_structured`` worker yet, or if no structured schemas
    are configured for the user.
    """
    user_id = UUID(request.state.user_id)
    project_id = UUID(request.path_params["project_id"])
    items, next_cursor = await service.get_session_extractions(
        user_id=user_id,
        session_id=session_id,
        project_id=project_id,
        sort=SortSpec(sort_by=sort_by, sort_dir=sort_dir),
        limit=limit,
        cursor=cursor,
    )
    total = await service.count_extractions_for_session(
        user_id=user_id,
        session_id=session_id,
        project_id=project_id,
    )
    return StructuredExtractionListResponse(
        items=items,
        total=total,
        next_cursor=next_cursor,
        has_more=next_cursor is not None,
    )


@router.get(
    "/{episode_id}",
    response_model=StructuredExtractionResponse,
    dependencies=[
        Depends(require_project_membership),
        Depends(require_permission("project:read")),
    ],
)
async def get_episode_extraction(
    request: Request,
    session_id: UUID = Path(...),
    episode_id: UUID = Path(...),
    service: StructuredExtractionService = Depends(get_extraction_service),
) -> StructuredExtractionResponse:
    """Get the structured extraction for a specific episode in a session.

    Returns 404 if the episode has not been processed yet or no matching
    extraction exists.
    """
    user_id = UUID(request.state.user_id)
    project_id = UUID(request.path_params["project_id"])
    result = await service.get_episode_extraction(
        user_id=user_id,
        session_id=session_id,
        episode_id=episode_id,
        project_id=project_id,
    )
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"No structured extraction found for episode "
                f"'{episode_id}' in session '{session_id}'"
            ),
        )
    return result
