"""Unit tests for UserConfigService update path.

Graph connection details moved to env (``OZ_FALKORDB_URL`` /
``OZ_SURREALDB_*``), so every patch key — including the removed
``falkordb_url`` — merges through.
"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from core.exceptions import ServiceUnavailableError
from core.platform_config import CACHE_KEY_PREFIX
from services.user_config_service import UserConfigService

USER_ID = UUID("00000000-0000-0000-0000-000000000002")


def _make_service(redis: AsyncMock | None = None) -> tuple[UserConfigService, AsyncMock]:
    """Build a service with a mocked user repo (no I/O)."""
    mock_repo = AsyncMock()
    mock_repo.session = AsyncMock()
    service = UserConfigService(
        user_repo=mock_repo,
        redis=redis,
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


@pytest.mark.unit
class TestUpdateOverrideCacheInvalidation:
    """Redis delete after merge; failure propagates as 503, never swallowed."""

    @pytest.mark.asyncio
    async def test_happy_path_deletes_platform_config_key(self) -> None:
        """Merged write is followed by delete of ``platform_config:{user_id}``."""
        redis = AsyncMock()
        redis.delete = AsyncMock(return_value=True)
        service, mock_repo = _make_service(redis=redis)
        mock_repo.merge_config_override.return_value = {"llm_backend": "openai"}

        result = await service.update_override(USER_ID, {"llm_backend": "openai"})

        assert result == {"llm_backend": "openai"}
        redis.delete.assert_awaited_once_with(f"{CACHE_KEY_PREFIX}:{USER_ID}")

    @pytest.mark.asyncio
    async def test_delete_failure_raises_service_unavailable(self) -> None:
        """Redis delete raising -> ServiceUnavailableError (503) propagates."""
        redis = AsyncMock()
        redis.delete = AsyncMock(side_effect=ConnectionError("redis down"))
        service, mock_repo = _make_service(redis=redis)
        mock_repo.merge_config_override.return_value = {"llm_backend": "openai"}

        with pytest.raises(ServiceUnavailableError) as exc_info:
            await service.update_override(USER_ID, {"llm_backend": "openai"})

        assert exc_info.value.status_code == 503
        mock_repo.merge_config_override.assert_awaited_once_with(
            USER_ID, {"llm_backend": "openai"}
        )
