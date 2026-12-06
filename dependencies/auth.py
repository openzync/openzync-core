"""FastAPI dependencies for authentication and authorization.

Provides the following auth dependencies:

1. ``get_user_id`` — Mandatory auth.  Returns the user ID if authenticated,
   raises 401 otherwise.  Works with both API keys and JWT tokens.

2. ``require_permission(permission)`` — Dependency factory.  Requires the
   authenticated principal to hold a specific permission string.  API keys
   are checked against ``request.state.api_key_permissions``; JWT users
   against their explicit ``permissions`` column (Redis-cached,
   fail-closed — role is label-only).  Raises
   403 if missing.

3. ``require_permission_or_self(permission)`` — Dependency factory.  The
   authenticated user may always access their own sub-resource; otherwise
   the same permission check as ``require_permission`` applies.

4. ``get_dashboard_user`` — Returns ``request.state.user_id`` if the
   request is authenticated via JWT (dashboard session), ``None`` otherwise.

5. ``get_actor_permissions`` — Returns the principal's grantable permission
   set (fail-closed — an empty set caps to nothing).  Routers pass it to
   services to cap permission grants; raises 503 when Redis is down.

All dependencies rely on ``request.state`` attributes set by
:class:`AuthMiddleware <openzync.middleware.auth.AuthMiddleware>`.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import Depends, HTTPException, Path, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import (
    AsyncSession,  # noqa: TC002 (runtime import — FastAPI resolves annotation names)
)

from core.rbac import (
    PROJECT_PERMISSIONS,
    get_effective_permissions,
    get_must_change_password,
)
from core.redis import get_redis_or_none
from core.rls import rls_bypass
from dependencies.db import get_db
from repositories.project_repository import ProjectRepository

# ═══════════════════════════════════════════════════════════════════════════════
# Bearer token scheme — auto-adds to OpenAPI docs
# ═══════════════════════════════════════════════════════════════════════════════

bearer_scheme = HTTPBearer(auto_error=False)
"""FastAPI ``HTTPBearer`` scheme with ``auto_error=False``.

When used as a dependency, this extracts the ``Authorization: Bearer <token>``
header and populates the OpenAPI docs with a security scheme.  Setting
``auto_error=False`` means it does not raise on missing headers — our
middleware handles that.
"""


# ═══════════════════════════════════════════════════════════════════════════════
# Must-change-password exemption
# ═══════════════════════════════════════════════════════════════════════════════

MUST_CHANGE_PASSWORD_EXEMPT_PATHS: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/v1/auth/change-password"),
    ("GET", "/v1/auth/me"),
    ("POST", "/v1/auth/logout"),
    ("POST", "/v1/auth/refresh"),
})
"""Paths a user with ``must_change_password=True`` may still call.

The change-password endpoint itself, the profile read (so the UI can
discover the flag), logout, and refresh.  Everything else returns 403
until the password is changed.
"""


# ═══════════════════════════════════════════════════════════════════════════════
# Dependency functions
# ═══════════════════════════════════════════════════════════════════════════════


async def get_user_id(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),  # noqa: ARG001
) -> str:
    """Require the authenticated user ID from the request state.

    The ``user_id`` is set by :class:`AuthMiddleware` after verifying the
    API key (key owner's UUID) or JWT token (``sub`` claim).  Row ownership
    is enforced by the ``user_isolation`` RLS policies
    (``row.user_id = app.user_id``); a ``platform:manage`` holder bypasses
    RLS via ``get_db_admin``.

    The ``credentials`` parameter is included to ensure FastAPI parses the
    ``Authorization`` header and adds it to the OpenAPI schema.  Actual
    authentication is handled by the middleware; the credential presence
    only selects the 401 payload: a supplied-but-unusable bearer token
    means no valid authentication was presented, while a missing bearer
    token means the session carries no user identifier.

    Args:
        request: The incoming HTTP request.
        credentials: Parsed Bearer credentials (OpenAPI schema + 401
            payload selection only).

    Returns:
        The authenticated user UUID string.

    Raises:
        HTTPException: 401 if no valid authentication is present.
    """
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        if credentials is not None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "type": "https://errors.openzync.tech/authentication_error",
                    "title": "Authentication Required",
                    "status": 401,
                    "detail": (
                        "A valid API key or JWT token is required for this endpoint. "
                        "Provide it via the Authorization: Bearer <token> header."
                    ),
                },
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "type": "https://errors.openzync.tech/authentication_error",
                "title": "Invalid Session",
                "status": 401,
                "detail": "The JWT token does not contain a valid user identifier.",
            },
        )
    return str(user_id)


# ═══════════════════════════════════════════════════════════════════════════════
# Permission-based authorization
# ═══════════════════════════════════════════════════════════════════════════════


async def _check_permission(
    request: Request,
    db: AsyncSession,
    required_permission: str,
) -> None:
    """Raise 403 unless the authenticated principal holds the permission.

    Dispatches on ``request.state.auth_type``:

    - **API key**: the key's permission list
      (``request.state.api_key_permissions``), intersected with
      ``PROJECT_PERMISSIONS``, must contain the required permission — a
      key can never satisfy a non-project permission, even if a stale
      or hand-edited key row carries one.
    - **JWT (dashboard user)**: the user must carry the permission in
      their explicit ``permissions`` column (Redis-cached for 60 s,
      fail-closed to deny — role is label-only).  Ownership of the
      target rows is enforced by RLS, not here.

    Shared by :func:`require_permission` and
    :func:`require_permission_or_self` so both enforce the same decision.

    Args:
        request: The incoming HTTP request.
        db: Request-scoped async DB session (role/permission lookups).
        required_permission: The permission string the principal must hold.

    Raises:
        HTTPException: 401 if a JWT session is missing a user id.
        HTTPException: 503 if Redis is not configured on app state.
        HTTPException: 403 if the principal lacks the permission.
    """
    auth_type: str | None = getattr(request.state, "auth_type", None)

    if auth_type == "api_key":
        key_permissions: list[str] = getattr(
            request.state, "api_key_permissions", []
        )
        # Enforce the project-only vocabulary at check time, not only at
        # mint time: a hand-edited/legacy row (or stale cache entry)
        # carrying e.g. platform:manage must never satisfy a non-project
        # permission. Decision point is here — shared by
        # require_permission / require_permission_or_self / direct callers.
        key_permissions = [
            p for p in key_permissions if p in PROJECT_PERMISSIONS
        ]
        if required_permission not in key_permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "type": "https://errors.openzync.tech/authorization_error",
                    "title": "Insufficient Permissions",
                    "status": 403,
                    "detail": (
                        f"Your API key does not have the required permission: "
                        f"'{required_permission}'.  "
                        f"Available permissions: {key_permissions}"
                    ),
                },
            )
        return

    # JWT (dashboard user)
    user_id = await get_user_id(request)

    redis = get_redis_or_none(request)
    if redis is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "type": "https://errors.openzync.tech/service_unavailable",
                "title": "Service Unavailable",
                "status": 503,
                "detail": (
                    "The authorization cache is not configured. "
                    "Contact the administrator."
                ),
            },
        )

    permissions = await get_effective_permissions(redis, db, UUID(user_id))
    if required_permission not in permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "type": "https://errors.openzync.tech/authorization_error",
                "title": "Insufficient Permissions",
                "status": 403,
                "detail": (
                    f"This action requires the '{required_permission}' permission."
                ),
            },
        )


def require_permission(required_permission: str):
    """Dependency factory requiring a specific permission string.

    Works for both API keys (``request.state.api_key_permissions``) and
    JWT dashboard users (the user's explicit ``permissions`` column —
    role is label-only).  Fails closed:
    any lookup error denies with 403.  Ownership of the target rows is
    enforced by the ``user_isolation`` RLS policies
    (``row.user_id = token.sub``), not here.

    Args:
        required_permission: The permission string the principal must hold
            (e.g. ``"configuration:write"``, ``"members:read"``).

    Returns:
        A dependency callable that returns the ``user_id`` if the permission
        is held, or raises 401/403/503.
    """

    async def _permission_checker(
        request: Request,
        user_id: str = Depends(get_user_id),  # noqa: B008
        db: AsyncSession = Depends(get_db),  # noqa: B008
    ) -> str:
        """Inner dependency that performs the permission check.

        Args:
            request: The incoming HTTP request.
            user_id: The authenticated user ID.
            db: Request-scoped async DB session (role/permission lookups).

        Returns:
            The ``user_id`` if the permission check passes.

        Raises:
            HTTPException: 401/403/503 via :func:`_check_permission`.
        """
        await _check_permission(request, db, required_permission)
        return user_id

    return _permission_checker


def require_permission_or_self(required_permission: str):
    """Dependency factory requiring the permission, or acting on oneself.

    The authenticated user may always access their **own** sub-resource
    (``str(user_id) == request.state.user_id``); otherwise the same
    permission check as :func:`require_permission` applies.  Intended for
    per-user sub-resources (e.g. ``GET /users/{user_id}/summary``).

    Args:
        required_permission: The permission string required for acting on
            another user's resource.

    Returns:
        A dependency callable that returns the caller's ``user_id``.
    """

    async def _permission_or_self_checker(
        request: Request,
        user_id: UUID = Path(...),  # noqa: B008
        caller_id: str = Depends(get_user_id),  # noqa: B008
        db: AsyncSession = Depends(get_db),  # noqa: B008
    ) -> str:
        """Inner dependency that performs the self-or-permission check.

        Args:
            request: The incoming HTTP request.
            user_id: The target user's UUID (path param).
            caller_id: The authenticated caller's user ID.
            db: Request-scoped async DB session (role/permission lookups).

        Returns:
            The caller's ``user_id`` if the caller is the target user or
            holds the required permission.

        Raises:
            HTTPException: 401/403/503 via :func:`_check_permission`.
        """
        # Self-bypass is JWT-session only: API keys authenticate as the
        # key owner's UUID, and must not reach personal endpoints via a
        # creator identity.
        auth_type: str | None = getattr(request.state, "auth_type", None)
        actor_user_id = await get_user_id(request)
        if auth_type == "jwt" and str(user_id) == actor_user_id:
            return caller_id
        await _check_permission(request, db, required_permission)
        return caller_id

    return _permission_or_self_checker


async def get_actor_permissions(
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> frozenset[str]:
    """Resolve the calling principal's grantable permission set.

    Used to cap permission grants so a principal can never escalate beyond
    its own set.  API keys resolve from
    ``request.state.api_key_permissions`` (always populated by
    :class:`AuthMiddleware` — ``None`` is treated as an empty set,
    fail-closed).  JWT sessions resolve via the cached explicit
    permission set (role is label-only).

    Args:
        request: The incoming HTTP request.
        db: Request-scoped async DB session (permission lookup).

    Returns:
        The actor's permission set used to cap grants (empty caps to
        nothing — fail-closed).

    Raises:
        HTTPException: 401 if a JWT session is missing a user id or org id.
        HTTPException: 503 if Redis is not configured on app state.
    """
    if getattr(request.state, "auth_type", None) == "api_key":
        key_permissions: list[str] | None = getattr(
            request.state, "api_key_permissions", None
        )
        return frozenset(key_permissions or [])

    user_id = await get_user_id(request)

    redis = get_redis_or_none(request)
    if redis is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "type": "https://errors.openzync.tech/service_unavailable",
                "title": "Service Unavailable",
                "status": 503,
                "detail": (
                    "The authorization cache is not configured. "
                    "Contact the administrator."
                ),
            },
        )

    return await get_effective_permissions(redis, db, UUID(user_id))


# ═══════════════════════════════════════════════════════════════════════════════
# Dashboard-specific dependencies
# ═══════════════════════════════════════════════════════════════════════════════


async def get_dashboard_user(
    request: Request,
    user_id: str = Depends(get_user_id),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> str:
    """Require a JWT-authenticated dashboard user.

    Returns the ``user_id`` from the JWT claims.  Raises 401 if the
    request is authenticated via API key instead of JWT.

    **Must-change-password gate**: after resolving the user, if the DB
    row has ``must_change_password=True`` and the request path is not in
    :data:`MUST_CHANGE_PASSWORD_EXEMPT_PATHS`, a 403 is raised — the
    seeded root credential must be replaced before the dashboard is
    usable.  API-key auth paths are unaffected.  The flag is read from
    the DB (Redis-cached briefly, fail-closed to "must change") via
    :func:`core.rbac.get_must_change_password`.

    Args:
        request: The incoming HTTP request.
        user_id: The authenticated user ID (from ``get_user_id``).
        db: Request-scoped async DB session (flag lookup).

    Returns:
        The dashboard user's UUID string.

    Raises:
        HTTPException: 401 if not a JWT-authenticated session.
        HTTPException: 403 if the user must change their password and the
            path is not exempt.
    """
    auth_type: str | None = getattr(request.state, "auth_type", None)
    if auth_type != "jwt":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "type": "https://errors.openzync.tech/authentication_error",
                "title": "Dashboard Authentication Required",
                "status": 401,
                "detail": (
                    "This endpoint requires a JWT token (dashboard session). "
                    "API key authentication is not sufficient."
                ),
            },
        )

    user_id = await get_user_id(request)

    # ── Must-change-password gate (JWT dashboard sessions only) ──────────
    # Fail closed: absent Redis (or a lookup error inside
    # get_must_change_password, which degrades to "must change") must never
    # let a session through that the DB would have blocked.
    path = request.url.path
    if (request.method, path) not in MUST_CHANGE_PASSWORD_EXEMPT_PATHS:
        redis = get_redis_or_none(request)
        if redis is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "type": "https://errors.openzync.tech/service_unavailable",
                    "title": "Service Unavailable",
                    "status": 503,
                    "detail": (
                        "The authorization cache is not configured. "
                        "Contact the administrator."
                    ),
                },
            )
        must_change = await get_must_change_password(
            redis,
            db,
            UUID(user_id),
        )
        if must_change:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "type": "https://errors.openzync.tech/authorization_error",
                        "title": "Password Change Required",
                        "status": 403,
                        "detail": (
                            "You must set a new password before using the "
                            "dashboard."
                        ),
                    },
                )

    return user_id


async def resolve_platform_scope(
    request: Request,
    db: AsyncSession,
    target_user_id: UUID | None,
    project_id: UUID | None,
) -> tuple[UUID, bool]:
    """Gate the ``user_id``/``project_id`` filters on platform read endpoints.

    ``platform:manage`` holders read site-wide
    by default; everyone else stays caller-scoped:

    - Both filters together → 422.
    - ``target_user_id`` from a non-holder → 403; from a holder it
      scopes the read to that user (under an RLS bypass at the call site).
    - ``project_id`` is owner-validated for ALL callers (grant holders
      included): unknown ids → 404, ids owned by another user →
      403.  Only then does the holder branch narrow the site-wide read
      to that project (under an RLS bypass at the call site) while
      non-holders stay caller-scoped.
    - Neither filter: holders go site-wide, others stay caller-scoped.

    Args:
        request: The incoming HTTP request (app-state Redis).
        db: Request-scoped async DB session (role/permission/project reads).
        target_user_id: Optional ``user_id`` query filter (holder-only).
        project_id: Optional project filter (owner-verified for all callers).

    Caller identity is resolved internally from the request (401
    fail-closed if unauthenticated).

    Returns:
        ``(effective_user_id, sitewide)`` — the user scope to query and
        whether to use the site-wide repository methods (callers wrap
        those in :func:`core.rls.rls_bypass`).

    Raises:
        HTTPException: 422 if both filters are supplied, 403 if a
            non-holder filters by user or by a project they do not own,
            404 if the project does not exist.
    """
    caller_id = UUID(await get_user_id(request))
    if target_user_id is not None and project_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Pass either user_id or project_id, not both.",
        )
    redis = get_redis_or_none(request)
    # Role is label-only — only the explicit grant counts.
    holder_has_platform_perm = "platform:manage" in await get_effective_permissions(
        redis, db, caller_id
    )
    if target_user_id is not None:
        if not holder_has_platform_perm:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "type": "https://errors.openzync.tech/authorization_error",
                    "title": "Insufficient Permissions",
                    "status": 403,
                    "detail": (
                        "Filtering by user_id requires the "
                        "'platform:manage' permission."
                    ),
                },
            )
        return target_user_id, False
    if project_id is not None:
        # Owner validation runs for EVERY caller — grant holders
        # included (previously holders skipped it and read site-wide on a
        # fake id).  Bypassed lookup so a real-but-unowned project 403s
        # instead of collapsing into 404 under creator-only RLS.
        async with rls_bypass(db):
            project = await ProjectRepository(db).get_by_id(
                caller_id, project_id
            )
        if project is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Project not found",
            )
        # Oracle note: fake-id 404 vs foreign-owned 403 is distinguishable
        # by design here (read-only stats); do NOT copy this to write paths.
        # ⚠️ owner-only: active members of a shared project 403 here —
        # their own rows remain visible through the unfiltered scope.
        if project.user_id != caller_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "type": "https://errors.openzync.tech/authorization_error",
                    "title": "Insufficient Permissions",
                    "status": 403,
                    "detail": "This project does not belong to the caller.",
                },
            )
    return caller_id, holder_has_platform_perm
