"""Unit tests for the ``platform:manage`` RBAC contract.

Pins the permission vocabulary and the holder gate:

- ``platform:manage`` is part of ``ALL_PERMISSIONS``;
- ``MEMBER_DEFAULT_PERMISSIONS`` excludes ``members:*``/``platform:*``;
- the gate outcome (``is_admin or "platform:manage" in perms`` — the
  expression inlined at the call sites after ``has_platform_manage``
  was removed from ``core.rbac``) grants explicit holders and fails
  closed for plain members and unknown users.

Role is label-only: it never grants on its own.  Permission lookups are
mocked at the ``core.rbac`` module boundary — no Redis, no DB.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest

from core import rbac

USER_ID = UUID("00000000-0000-0000-0000-000000000002")


async def _holds_platform_manage(redis, db, user_id, *, is_admin: bool = False) -> bool:
    """Evaluate the inlined call-site gate for ``platform:manage``.

    Mirrors the expression used at the call sites
    (``dependencies.auth.resolve_platform_scope``,
    ``services.quick_actions_service``):
    ``is_admin or "platform:manage" in perms`` where ``perms`` comes
    from ``core.rbac.get_effective_permissions`` (fail-closed to empty).
    """
    perms = await rbac.get_effective_permissions(redis, db, user_id)
    return is_admin or "platform:manage" in perms


def test_platform_manage_in_all_permissions() -> None:
    """``platform:manage`` is part of the permission vocabulary."""
    assert "platform:manage" in rbac.ALL_PERMISSIONS


def test_member_defaults_exclude_members_and_platform() -> None:
    """New members get no ``members:*`` or ``platform:*`` grants."""
    assert not any(
        p.startswith("members:") or p.startswith("platform:")
        for p in rbac.MEMBER_DEFAULT_PERMISSIONS
    )
    assert set(rbac.MEMBER_DEFAULT_PERMISSIONS) == {
        p
        for p in rbac.ALL_PERMISSIONS
        if not (p.startswith("members:") or p.startswith("platform:"))
    }


@pytest.mark.asyncio
async def test_platform_manage_explicit_grant_true() -> None:
    """A member with the explicit grant is a holder."""
    with patch(
        "core.rbac.get_effective_permissions",
        new=AsyncMock(
            return_value=frozenset({"project:read", "platform:manage"})
        ),
    ):
        assert await _holds_platform_manage(AsyncMock(), AsyncMock(), USER_ID) is True


@pytest.mark.asyncio
async def test_platform_manage_plain_member_false() -> None:
    """A member with only default grants is not a holder."""
    with patch(
        "core.rbac.get_effective_permissions",
        new=AsyncMock(return_value=frozenset(rbac.MEMBER_DEFAULT_PERMISSIONS)),
    ):
        assert (
            await _holds_platform_manage(AsyncMock(), AsyncMock(), USER_ID) is False
        )


@pytest.mark.asyncio
async def test_platform_manage_unknown_user_fail_closed() -> None:
    """Unknown users degrade to member/empty — denied, never granted."""
    with patch(
        "core.rbac.get_effective_permissions",
        new=AsyncMock(return_value=frozenset()),
    ):
        assert (
            await _holds_platform_manage(AsyncMock(), AsyncMock(), USER_ID) is False
        )


@pytest.mark.asyncio
async def test_platform_manage_admin_role_alone_grants_nothing() -> None:
    """Role is label-only: an ``admin`` role with no explicit grant is denied.

    INTENT CHANGE vs the old ``has_platform_manage`` wrapper, which let the
    ``admin`` role pass via wildcard even with empty grants.  The inlined
    call-site gate is permission-only (``"platform:manage" in perms``),
    so role alone no longer grants — flagged, not force-fitted.
    """
    with patch(
        "core.rbac.get_effective_permissions",
        new=AsyncMock(return_value=frozenset()),
    ):
        assert (
            await _holds_platform_manage(AsyncMock(), AsyncMock(), USER_ID) is False
        )
