"""Unit tests for dependencies/auth.py — auth/dashboard dependency functions."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi import HTTPException, Request

pytestmark = pytest.mark.unit


class TestGetOrgId:
    """get_user_id: mandatory user_id extraction from request.state."""

    ORG_ID_STR = "00000000-0000-0000-0000-000000000001"

    @pytest.mark.asyncio
    async def test_returns_user_id_when_present(self) -> None:
        """user_id present in request.state → returns it."""
        from dependencies.auth import get_user_id

        request = MagicMock(spec=Request)
        request.state.user_id = self.ORG_ID_STR
        result = await get_user_id(request, None)
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_returns_none_when_missing(self) -> None:
        """user_id absent (None) → 401 (mandatory auth, fail-closed)."""
        from dependencies.auth import get_user_id

        request = MagicMock(spec=Request)
        request.state.user_id = None
        with pytest.raises(HTTPException) as exc:
            await get_user_id(request, None)
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_returns_none_when_state_attr_missing(self) -> None:
        """request.state has no user_id attribute → 401."""
        from dependencies.auth import get_user_id

        request = MagicMock(spec=Request)
        del request.state.user_id
        with pytest.raises(HTTPException) as exc:
            await get_user_id(request, None)
        assert exc.value.status_code == 401


class TestRequireOrgId:
    """get_user_id (mandatory): raises 401 on missing."""

    ORG_ID_STR = "00000000-0000-0000-0000-000000000001"

    @pytest.mark.asyncio
    async def test_returns_user_id_when_authenticated(self) -> None:
        """Valid user_id → returns it unchanged."""
        from dependencies.auth import get_user_id

        request = MagicMock(spec=Request)
        request.state.user_id = self.ORG_ID_STR
        result = await get_user_id(request, None)
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_raises_401_when_none(self) -> None:
        """None user_id → raises HTTPException 401."""
        from dependencies.auth import get_user_id

        request = MagicMock(spec=Request)
        request.state.user_id = None
        with pytest.raises(HTTPException) as exc:
            await get_user_id(request, None)
        assert exc.value.status_code == 401


class TestRequirePermission:
    """require_permission: permission-based gate for JWT users and API keys.

    Contract (explicit grants only — role is label-only):
    - JWT member WITH the permission → passes.
    - JWT member WITHOUT → 403.
    - API key with the permission → passes.
    - API key without → 403.
    - Redis not configured on app.state → 503.
    """

    ORG_ID_STR = "00000000-0000-0000-0000-000000000001"
    USER_ID_STR = "00000000-0000-0000-0000-000000000002"

    def _jwt_request(self) -> MagicMock:
        """JWT session with Redis configured on app state."""
        request = MagicMock(spec=Request)
        request.state.auth_type = "jwt"
        request.state.user_id = self.USER_ID_STR
        request.app.state.redis = AsyncMock()
        return request

    @pytest.mark.asyncio
    async def test_jwt_admin_role_allows_any_permission(self) -> None:
        """JWT holder with explicit grant → passes (role is label-only)."""
        from dependencies.auth import require_permission

        checker = require_permission("configuration:write")
        request = self._jwt_request()

        with patch(
            "dependencies.auth.get_effective_permissions",
            new=AsyncMock(return_value=frozenset({"configuration:write"})),
        ):
            result = await checker(request, self.ORG_ID_STR, db=MagicMock())
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_jwt_admin_role_allows_members_write(self) -> None:
        """JWT holder with members:write grant → passes."""
        from dependencies.auth import require_permission

        checker = require_permission("members:write")
        request = self._jwt_request()

        with patch(
            "dependencies.auth.get_effective_permissions",
            new=AsyncMock(return_value=frozenset({"members:write"})),
        ):
            result = await checker(request, self.ORG_ID_STR, db=MagicMock())
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_jwt_member_with_permission_passes(self) -> None:
        """JWT member whose explicit permissions contain the required one → passes."""
        from dependencies.auth import require_permission

        checker = require_permission("project:write")
        request = self._jwt_request()

        with patch(
            "dependencies.auth.get_effective_permissions",
            new=AsyncMock(return_value=frozenset({"project:read", "project:write"})),
        ):
            result = await checker(request, self.ORG_ID_STR, db=MagicMock())
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_jwt_member_without_permission_raises_403(self) -> None:
        """JWT member lacking the permission → 403 with the permission named."""
        from dependencies.auth import require_permission

        checker = require_permission("configuration:read")
        request = self._jwt_request()

        with (
            patch(
                "dependencies.auth.get_effective_permissions",
                new=AsyncMock(return_value=frozenset({"project:read"})),
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await checker(request, self.ORG_ID_STR, db=MagicMock())
        assert exc.value.status_code == 403
        assert "configuration:read" in exc.value.detail["detail"]

    @pytest.mark.asyncio
    async def test_api_key_with_permission_passes(self) -> None:
        """API key whose permission list contains the required one → passes."""
        from dependencies.auth import require_permission

        checker = require_permission("project:read")
        request = MagicMock(spec=Request)
        request.state.auth_type = "api_key"
        request.state.api_key_permissions = ["project:read", "project:write"]

        result = await checker(request, self.ORG_ID_STR)
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_api_key_without_permission_raises_403(self) -> None:
        """API key missing the permission → 403 naming key + available set."""
        from dependencies.auth import require_permission

        checker = require_permission("project:write")
        request = MagicMock(spec=Request)
        request.state.auth_type = "api_key"
        request.state.api_key_permissions = ["project:read"]

        with pytest.raises(HTTPException) as exc:
            await checker(request, self.ORG_ID_STR)
        assert exc.value.status_code == 403
        assert "project:write" in exc.value.detail["detail"]
        assert "project:read" in exc.value.detail["detail"]

    @pytest.mark.asyncio
    async def test_api_key_empty_permissions_raises_403(self) -> None:
        """API key with an empty permission list → 403."""
        from dependencies.auth import require_permission

        checker = require_permission("project:read")
        request = MagicMock(spec=Request)
        request.state.auth_type = "api_key"
        request.state.api_key_permissions = []

        with pytest.raises(HTTPException) as exc:
            await checker(request, self.ORG_ID_STR)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_api_key_hand_edited_platform_manage_is_denied_403(self) -> None:
        """Hand-edited key row carrying platform:manage → 403 (intersection)."""
        from dependencies.auth import require_permission

        checker = require_permission("platform:manage")
        request = MagicMock(spec=Request)
        request.state.auth_type = "api_key"
        request.state.api_key_permissions = ["platform:manage", "project:read"]

        with pytest.raises(HTTPException) as exc:
            await checker(request, self.ORG_ID_STR)
        assert exc.value.status_code == 403
        assert "platform:manage" in exc.value.detail["detail"]

    @pytest.mark.asyncio
    async def test_api_key_with_stored_platform_manage_passes_project_read(self) -> None:
        """Same hand-edited key still passes a legitimate project:read check."""
        from dependencies.auth import require_permission

        checker = require_permission("project:read")
        request = MagicMock(spec=Request)
        request.state.auth_type = "api_key"
        request.state.api_key_permissions = ["platform:manage", "project:read"]

        result = await checker(request, self.ORG_ID_STR)
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_auth_type_none_without_user_id_raises_401(self) -> None:
        """auth_type unset → JWT branch → missing user_id → 401."""
        from dependencies.auth import require_permission

        checker = require_permission("project:read")
        request = MagicMock(spec=Request)
        request.state.auth_type = None
        request.state.user_id = None

        with pytest.raises(HTTPException) as exc:
            await checker(request, self.ORG_ID_STR)
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_jwt_missing_user_id_raises_401(self) -> None:
        """JWT session without a user id → 401 (never a silent grant)."""
        from dependencies.auth import require_permission

        checker = require_permission("project:read")
        request = self._jwt_request()
        request.state.user_id = None

        with pytest.raises(HTTPException) as exc:
            await checker(request, self.ORG_ID_STR, db=MagicMock())
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_missing_redis_on_app_state_raises_503(self) -> None:
        """Redis not configured on app.state → 503 (explicit, never silent)."""
        from dependencies.auth import require_permission

        checker = require_permission("project:read")
        request = self._jwt_request()
        request.app.state.redis = None

        with pytest.raises(HTTPException) as exc:
            await checker(request, self.ORG_ID_STR, db=MagicMock())
        assert exc.value.status_code == 503

    @pytest.mark.asyncio
    async def test_infra_failure_fails_closed_to_403(self) -> None:
        """Empty perms → 403 deny (fail-closed)."""
        from dependencies.auth import require_permission

        checker = require_permission("project:read")
        request = self._jwt_request()

        with (
            patch(
                "dependencies.auth.get_effective_permissions",
                new=AsyncMock(return_value=frozenset()),
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await checker(request, self.ORG_ID_STR, db=MagicMock())
        assert exc.value.status_code == 403


class TestRequirePermissionOrSelf:
    """require_permission_or_self: self always passes; others need the permission."""

    ORG_ID_STR = "00000000-0000-0000-0000-000000000001"
    USER_ID_STR = "00000000-0000-0000-0000-000000000002"
    OTHER_USER_ID_STR = "00000000-0000-0000-0000-000000000003"

    def _jwt_request(self, user_id: str) -> MagicMock:
        """JWT session with Redis configured on app state."""
        request = MagicMock(spec=Request)
        request.state.auth_type = "jwt"
        request.state.user_id = user_id
        request.app.state.redis = AsyncMock()
        return request

    def _api_key_request(self, user_id: str) -> MagicMock:
        """API-key principal carrying its creator's id in state.user_id."""
        request = MagicMock(spec=Request)
        request.state.auth_type = "api_key"
        request.state.user_id = user_id
        request.state.api_key_permissions = []
        return request

    @pytest.mark.asyncio
    async def test_self_passes_without_permission(self) -> None:
        """Acting on one's OWN user id → passes with no permission lookup."""
        from dependencies.auth import require_permission_or_self

        checker = require_permission_or_self("members:read")
        request = self._jwt_request(self.USER_ID_STR)

        with patch(
            "dependencies.auth._check_permission",
            new=AsyncMock(side_effect=AssertionError("must not be called")),
        ):
            result = await checker(
                request,
                UUID(self.USER_ID_STR),
                self.ORG_ID_STR,
                db=MagicMock(),
            )
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_non_self_with_permission_passes(self) -> None:
        """Acting on ANOTHER user with members:read → passes."""
        from dependencies.auth import require_permission_or_self

        checker = require_permission_or_self("members:read")
        request = self._jwt_request(self.USER_ID_STR)

        with patch(
            "dependencies.auth.get_effective_permissions",
            new=AsyncMock(return_value=frozenset({"members:read"})),
        ):
            result = await checker(
                request,
                UUID(self.OTHER_USER_ID_STR),
                self.ORG_ID_STR,
                db=MagicMock(),
            )
        assert result == self.ORG_ID_STR

    @pytest.mark.asyncio
    async def test_non_self_without_permission_raises_403(self) -> None:
        """Acting on ANOTHER user without members:read → 403."""
        from dependencies.auth import require_permission_or_self

        checker = require_permission_or_self("members:read")
        request = self._jwt_request(self.USER_ID_STR)

        with (
            patch(
                "dependencies.auth.get_effective_permissions",
                new=AsyncMock(return_value=frozenset({"project:read"})),
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await checker(
                request,
                UUID(self.OTHER_USER_ID_STR),
                self.ORG_ID_STR,
                db=MagicMock(),
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_api_key_matching_user_id_still_requires_permission(self) -> None:
        """API key whose creator matches the path user → 403 (no self-bypass)."""
        from dependencies.auth import require_permission_or_self

        checker = require_permission_or_self("members:read")
        request = self._api_key_request(self.USER_ID_STR)

        with pytest.raises(HTTPException) as exc:
            await checker(
                request,
                UUID(self.USER_ID_STR),
                self.ORG_ID_STR,
                db=MagicMock(),
            )
        assert exc.value.status_code == 403
        assert "members:read" in exc.value.detail["detail"]


class TestGetDashboardUser:
    """get_dashboard_user: requires JWT auth, returns user_id."""

    ORG_ID_STR = "00000000-0000-0000-0000-000000000001"
    USER_ID_STR = "00000000-0000-0000-0000-000000000002"

    def _jwt_request(self, path: str = "/v1/users", method: str = "GET"):
        request = MagicMock(spec=Request)
        request.state.auth_type = "jwt"
        request.state.user_id = self.USER_ID_STR
        request.url.path = path
        request.method = method
        redis = AsyncMock()
        redis.get.return_value = b"0"
        request.app.state.redis = redis
        return request

    @pytest.mark.asyncio
    async def test_jwt_with_user_id_returns_id(self) -> None:
        """JWT auth with valid user_id → returns user_id string."""
        from dependencies.auth import get_dashboard_user

        request = self._jwt_request()

        result = await get_dashboard_user(request, self.ORG_ID_STR, AsyncMock())
        assert result == self.USER_ID_STR

    @pytest.mark.asyncio
    async def test_api_key_auth_raises_401(self) -> None:
        """API key auth → raises 401 (dashboard requires JWT)."""
        from dependencies.auth import get_dashboard_user

        request = MagicMock(spec=Request)
        request.state.auth_type = "api_key"

        with pytest.raises(HTTPException) as exc:
            await get_dashboard_user(request, self.ORG_ID_STR)
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_no_auth_type_raises_401(self) -> None:
        """auth_type missing → raises 401."""
        from dependencies.auth import get_dashboard_user

        request = MagicMock(spec=Request)
        request.state.auth_type = None

        with pytest.raises(HTTPException) as exc:
            await get_dashboard_user(request, self.ORG_ID_STR)
        assert exc.value.status_code == 401

    @pytest.mark.asyncio
    async def test_jwt_missing_user_id_raises_401(self) -> None:
        """JWT auth without user_id → raises 401."""
        from dependencies.auth import get_dashboard_user

        request = MagicMock(spec=Request)
        request.state.auth_type = "jwt"
        request.state.user_id = None

        with pytest.raises(HTTPException) as exc:
            await get_dashboard_user(request, self.ORG_ID_STR)
        assert exc.value.status_code == 401

    def _flag_request(self, path: str, method: str = "GET") -> MagicMock:
        """Build a JWT request with a Redis mock whose flag reads True."""
        request = self._jwt_request(path=path, method=method)
        redis = MagicMock()
        redis.get.return_value = b"1"
        request.app.state.redis = redis
        return request

    @pytest.mark.asyncio
    async def test_must_change_password_blocks_normal_route_403(self) -> None:
        """Flag set → 403 on a normal dashboard route."""
        from dependencies.auth import get_dashboard_user

        request = self._flag_request("/v1/users")
        with patch(
            "dependencies.auth.get_must_change_password",
            new=AsyncMock(return_value=True),
        ), pytest.raises(HTTPException) as exc:
            await get_dashboard_user(request, self.ORG_ID_STR, AsyncMock())
        assert exc.value.status_code == 403
        assert "Password Change Required" in exc.value.detail["title"]

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/auth/change-password"),
            ("GET", "/v1/auth/me"),
            ("POST", "/v1/auth/logout"),
            ("POST", "/v1/auth/refresh"),
        ],
    )
    @pytest.mark.asyncio
    async def test_must_change_password_exempt_paths_pass(
        self, method: str, path: str
    ) -> None:
        """Flag set → exempt paths still resolve the user (no 403)."""
        from dependencies.auth import get_dashboard_user

        request = self._flag_request(path, method=method)
        with patch(
            "dependencies.auth.get_must_change_password",
            new=AsyncMock(return_value=True),
        ):
            result = await get_dashboard_user(request, self.ORG_ID_STR, AsyncMock())
        assert result == self.USER_ID_STR

    @pytest.mark.asyncio
    async def test_must_change_password_cleared_passes(self) -> None:
        """Flag cleared → normal routes resolve normally."""
        from dependencies.auth import get_dashboard_user

        request = self._flag_request("/v1/users")
        with patch(
            "dependencies.auth.get_must_change_password",
            new=AsyncMock(return_value=False),
        ):
            result = await get_dashboard_user(request, self.ORG_ID_STR, AsyncMock())
        assert result == self.USER_ID_STR


class TestRequireAdmin:
    """require_permission('platform:manage'): explicit-grant gate (no role wildcard)."""

    ADMIN_USER_ID_STR = "00000000-0000-0000-0000-0000000000bb"

    def _admin_request(self) -> MagicMock:
        """JWT request with Redis configured on app state."""
        request = MagicMock(spec=Request)
        request.state.auth_type = "jwt"
        request.state.user_id = self.ADMIN_USER_ID_STR
        request.url.path = "/admin/system/registration"
        request.method = "GET"
        redis = MagicMock()
        request.app.state.redis = redis
        return request

    @pytest.mark.asyncio
    async def test_admin_role_passes(self) -> None:
        """Explicit platform:manage grant → returns user_id."""
        from dependencies.auth import require_permission

        request = self._admin_request()
        with patch(
            "dependencies.auth.get_effective_permissions",
            new=AsyncMock(return_value=frozenset({"platform:manage"})),
        ):
            result = await require_permission("platform:manage")(
                request,
                self.ADMIN_USER_ID_STR,
                AsyncMock(),
            )
        assert result == self.ADMIN_USER_ID_STR

    @pytest.mark.asyncio
    async def test_legacy_superadmin_string_denied_403(self) -> None:
        """Role label alone grants nothing — empty perms → 403."""
        from dependencies.auth import require_permission

        request = self._admin_request()
        with (
            patch(
                "dependencies.auth.get_effective_permissions",
                new=AsyncMock(return_value=frozenset()),
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await require_permission("platform:manage")(
                request,
                self.ADMIN_USER_ID_STR,
                AsyncMock(),
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_member_role_denied_403(self) -> None:
        """Non-holder → 403 (fail-closed)."""
        from dependencies.auth import require_permission

        request = self._admin_request()
        with (
            patch(
                "dependencies.auth.get_effective_permissions",
                new=AsyncMock(return_value=frozenset({"project:read"})),
            ),
            pytest.raises(HTTPException) as exc,
        ):
            await require_permission("platform:manage")(
                request,
                self.ADMIN_USER_ID_STR,
                AsyncMock(),
            )
        assert exc.value.status_code == 403


class TestGetCurrentUserId:
    """get_user_id: mandatory auth returns the user-id string."""

    ORG_ID_STR = "00000000-0000-0000-0000-000000000001"
    USER_ID_STR = "00000000-0000-0000-0000-000000000002"

    @pytest.mark.asyncio
    async def test_returns_uuid_when_user_id_present(self) -> None:
        """user_id in request.state → returns the id string."""
        from dependencies.auth import get_user_id

        request = MagicMock(spec=Request)
        request.state.user_id = self.USER_ID_STR

        result = await get_user_id(request, None)
        assert result == self.USER_ID_STR

    @pytest.mark.asyncio
    async def test_raises_401_when_user_id_missing(self) -> None:
        """user_id absent → raises 401."""
        from dependencies.auth import get_user_id

        request = MagicMock(spec=Request)
        request.state.user_id = None

        with pytest.raises(HTTPException) as exc:
            await get_user_id(request, None)
        assert exc.value.status_code == 401
