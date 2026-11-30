"""Integration tests for audit-log actor display-name resolution.

Covers ``AuditLogService.resolve_actor_display_names`` against real
Postgres:

    1. Known user / system / anonymous actors resolve to display names.
    2. A dead database raises loudly (never a silent empty label).
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from models.audit_log import AuditLog
from services.audit_log_service import AuditLogService

pytestmark = pytest.mark.integration


def _entry(actor_type: str | None, actor_id: str | None) -> AuditLog:
    return AuditLog(id=uuid4(), actor_type=actor_type, actor_id=actor_id)


class TestAuditLogDisplayNames:
    """Display-name resolution with a live database."""

    @pytest.mark.asyncio
    async def test_names_resolve(
        self, isolated_app: Any, isolated_org_and_key: dict,
    ) -> None:
        """User → name/email, system → 'System', anonymous → '—'."""
        from repositories.auth_repository import AuthRepository

        user_id = isolated_org_and_key["user_id"]
        entries = [
            _entry("user", str(user_id)),
            _entry("user", str(uuid4())),  # deleted/unknown user
            _entry("system", "scheduler"),
            _entry(None, None),
        ]
        async with isolated_app.state.db_session_factory() as db:
            service = AuditLogService(db)
            resolved = await service.resolve_actor_display_names(entries)
            user = await AuthRepository(db).get_user_by_id(user_id)

        assert set(resolved) == {e.id for e in entries}
        expected_user = (
            (user.name or user.email or str(user_id)[:8]) if user else "—"
        )
        assert resolved[entries[0].id] == expected_user
        assert resolved[entries[2].id] == "System"
        assert resolved[entries[3].id] == "—"
        # Unknown user falls back to the sliced actor id, never empty.
        assert resolved[entries[1].id] == (entries[1].actor_id or "")[:8]

    @pytest.mark.asyncio
    async def test_db_down_raises(self) -> None:
        """Unreachable database → raises instead of returning empty labels."""
        engine = create_async_engine("postgresql+asyncpg://127.0.0.1:1/nope")
        try:
            async with AsyncSession(engine) as db:
                service = AuditLogService(db)
                with pytest.raises(Exception):
                    await service.resolve_actor_display_names(
                        [_entry("user", str(uuid4()))]
                    )
        finally:
            await engine.dispose()
