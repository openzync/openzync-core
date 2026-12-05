"""Unit tests for UserConfigService update path.

Graph connection details moved to env (``OZ_FALKORDB_URL`` /
``OZ_SURREALDB_*``), so every patch key — including the removed
``falkordb_url`` — merges through.
"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from services.user_config_service import UserConfigService

USER_ID = UUID("00000000-0000-0000-0000-000000000002")


def _make_service() -> tuple[UserConfigService, AsyncMock]:
    """Build a service with a mocked user repo (no I/O)."""
    mock_repo = AsyncMock()
    mock_repo.session = AsyncMock()
    service = UserConfigService(
        user_repo=mock_repo,
        redis=None,
        auth_repo=AsyncMock(),
        db=AsyncMock(),
    )
    return service, mock_repo


@pytest.mark.unit
class TestUpdateOverrideSystemManaged:
    """Every patch key merges through (no system-managed lock)."""

    @pytest.mark.asyncio
    async def test_falkordb_url_merges_through(self) -> None:
        """The removed ``falkordb_url`` key merges through."""
        service, mock_repo = _make_service()
        mock_repo.merge_config_override.return_value = {
            "falkordb_url": "redis://other:6379"
        }
        result = await service.update_override(
            USER_ID, {"falkordb_url": "redis://other:6379"}
        )
        assert result == {"falkordb_url": "redis://other:6379"}
        mock_repo.merge_config_override.assert_awaited_once_with(
            USER_ID, {"falkordb_url": "redis://other:6379"}
        )
