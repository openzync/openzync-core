"""Admin dashboard quick-actions endpoint — context-aware action suggestions.

Returns a list of actionable items for the platform-level overview page,
based on the platform user's current state (projects, config, users, etc.).

All endpoints require JWT authentication (dashboard session).
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends

from dependencies.auth import get_user_id
from dependencies.services import get_quick_actions_service
from schemas.quick_actions import QuickActionItem, QuickActionsResponse
from services.quick_actions_service import QuickActionsService

router = APIRouter(
    prefix="/v1/admin/quick-actions",
    tags=["Admin - Quick Actions"],
)


@router.get(
    "",
    response_model=QuickActionsResponse,
    summary="Context-aware quick actions for the dashboard overview",
)
async def list_quick_actions(
    service: QuickActionsService = Depends(get_quick_actions_service),
    user_id: str = Depends(get_user_id),
) -> QuickActionsResponse:
    """Return a prioritized list of quick actions based on platform state.

    Args:
        service: Quick actions service (injected).
        user_id: Authenticated dashboard user ID (ensures JWT auth).

    Returns:
        QuickActionsResponse with ordered list of actions.
    """
    actions = await service.get_actions(UUID(user_id))
    return QuickActionsResponse(
        actions=[QuickActionItem.model_validate(a) for a in actions]
    )
