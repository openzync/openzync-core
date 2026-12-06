"""Platform admin endpoints — HTTP adapter layer only.

⚠️ BREAKING: ``GET/PATCH /admin/system/config`` are removed (dead surface —
every key 422'd / returned ``{}``; no prod caller). Use
``GET/PATCH /admin/system/registration`` and ``GET /admin/platform-config``
(writes via ``PATCH /v1/me/config``).

Every endpoint requires an explicit permission grant (JWT dashboard
session): ``configuration:read``/``configuration:write`` for
registration, ``members:write`` for member-role changes — and for the
latter the RLS-bypass session ``get_db_admin``.

⚠️ BREAKING: role collapse — the ``superadmin`` role is gone.  Only the
platform root (``external_id='root'``) holds ``admin`` with full powers;
former ``superadmin`` rows are now ``admin``, former ``admin`` rows are
now permission-scoped ``member``.  Nobody may promote — not even root;
grant permissions instead.

⚠️ BREAKING: multi-org approval endpoints are removed (single platform
org): ``GET /admin/system/orgs``, ``POST .../approve``,
``POST .../reject`` are gone.
⚠️ BREAKING: cross-user ``GET/PATCH /admin/system/orgs/{user_id}/config``
are removed — per-user config is self-serve via
``GET /admin/platform-config`` / ``PATCH /v1/me/config`` (single-platform
mode made the cross-user variants meaningless).

Endpoints:
    GET    /admin/system/registration                  — instance registration mode
    PATCH  /admin/system/registration                  — update registration mode
    PATCH  /admin/system/users/{user_id}/role          — demote-only (promotion frozen 422)
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from core.audit import audit_action
from core.exceptions import NotFoundError, ValidationError
from core.redis import get_redis_or_none
from dependencies.auth import require_permission
from dependencies.services import (
    get_admin_instance_settings_service,
    get_admin_user_service,
    get_instance_settings_service,
)
from schemas.admin_system import (
    MemberRoleResponse,
    UpdateMemberRoleRequest,
)
from schemas.instance_settings import (
    DefaultBackends,
    InstanceSettingsResponse,
    UpdateRegistrationModeRequest,
)
from services.instance_settings_service import InstanceSettingsService
from services.user_service import UserService

router = APIRouter(
    prefix="/admin/system",
    tags=["Admin - System"],
)


# ── Dependency factories ─────────────────────────────────────────────────────


def _get_redis(request: Request) -> object:
    """Return the Redis client from app state (``None`` when unavailable)."""
    return get_redis_or_none(request)


# ═══════════════════════════════════════════════════════════════════════════════
# Instance registration (admin-only view of the singleton settings row)
# ═══════════════════════════════════════════════════════════════════════════════


def _to_registration_response(row: object) -> InstanceSettingsResponse:
    """Map an InstanceSettings row to its secrets-free response shape."""
    return InstanceSettingsResponse(
        registration_mode=getattr(row, "registration_mode") or "invite_only",
        initialized=bool(getattr(row, "initialized")),
        default_backends=DefaultBackends.model_validate(
            getattr(row, "default_backends") or {}
        ),
    )


@router.get(
    "/registration",
    response_model=InstanceSettingsResponse,
    summary="Get instance registration mode",
    description=(
        "Returns the platform registration mode, setup-wizard state, and "
        "default backends.  Secrets are never returned.  Requires the "
        "``configuration:read`` permission."
    ),
)
async def get_instance_registration(
    _user_id: str = Depends(require_permission("configuration:read")),  # noqa: B008
    service: InstanceSettingsService = Depends(get_instance_settings_service),  # noqa: B008
) -> InstanceSettingsResponse:
    """Return the singleton instance registration settings.

    Args:
        _user_id: Admin user UUID (admin-gated).
        service: Instance settings service (singleton row has no RLS).

    Returns:
        Secrets-free :class:`InstanceSettingsResponse`.
    """
    row = await service.get_registration()
    return _to_registration_response(row)


@router.patch(
    "/registration",
    response_model=InstanceSettingsResponse,
    summary="Update instance registration mode",
    description=(
        "Updates the platform registration mode.  Invalid modes are "
        "rejected with 422 at the schema boundary.  Requires the "
        "``configuration:write`` permission."
    ),
)
@audit_action(
    "system.registration.update", "system", "Registration mode updated"
)
async def update_instance_registration(
    body: UpdateRegistrationModeRequest,
    _user_id: str = Depends(require_permission("configuration:write")),  # noqa: B008
    service: InstanceSettingsService = Depends(get_admin_instance_settings_service),  # noqa: B008
) -> InstanceSettingsResponse:
    """Update the platform registration mode.

    Args:
        body: New registration mode (``open``/``invite_only``/``approval``).
        _user_id: Admin user UUID (admin-gated).
        service: Instance settings service (RLS-bypass singleton-row write).

    Returns:
        Secrets-free :class:`InstanceSettingsResponse` with the new mode.
    """
    row = await service.update_registration_mode(
        registration_mode=body.registration_mode
    )
    return _to_registration_response(row)


# ═══════════════════════════════════════════════════════════════════════════════
# Member roles (platform-wide — the singleton scope has no per-user membership)
# ═══════════════════════════════════════════════════════════════════════════════


@router.patch(
    "/users/{user_id}/role",
    response_model=MemberRoleResponse,
    summary="Demote a member (promotion disabled)",
    description=(
        "Demotes an admin to member.  Role promotion is disabled (422) — "
        "the ``admin`` role is frozen, even for root; grant permissions "
        "via ``PATCH /v1/users/{user_id}`` instead.  Requires the "
        "``members:write`` permission.  The root user's role is frozen. "
        # ⚠️ BREAKING: admin promotion removed — ``role`` accepts only
        # ``member`` (schema 422 otherwise); the service raises 422 for
        # ``admin``, even from root.
    ),
)
@audit_action("org.member.role_changed", "user", "Member role changed by admin")
async def update_member_role(
    user_id: UUID,
    body: UpdateMemberRoleRequest,
    _admin_id: str = Depends(require_permission("members:write")),  # noqa: B008
    service: UserService = Depends(get_admin_user_service),  # noqa: B008
) -> MemberRoleResponse:
    """Set a member's role (demotion only — promotion is frozen).

    Args:
        user_id: The member's user UUID.
        body: The new role (only ``member``).
        service: Admin UserService (bypass session).
        _admin_id: Admin's user ID (admin-gated).

    Returns:
        The updated member's id/role.

    Raises:
        HTTPException: 404 if the user does not exist.
        HTTPException: 422 if the target is root, ``admin`` is requested
            (frozen, even for root), or the last admin would be demoted.
    """
    try:
        user = await service.update_member_role(
            user_id=user_id,
            role=body.role,
        )
    except NotFoundError:
        raise HTTPException(
            status_code=404,
            detail=f"User {user_id} not found.",
        ) from None
    except ValidationError:
        raise HTTPException(
            status_code=422,
            detail="Role change not allowed for this user and actor.",
        ) from None
    return MemberRoleResponse(
        id=user.id,
        user_id=user.id,
        role=user.role,
    )
