"""Platform config service — reads backed by the DB.

Writes go through ``PATCH /v1/me/config`` (``UserConfigService``).

Wire-up in router::

    config = await platform_config_service.get_config(user_id)
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from core.platform_config import get_platform_config
from schemas.platform_config import PlatformConfigBase


class PlatformConfigService:
    """Business logic for per-user platform configuration management.

    Args:
        db: Async DB session for ``users.config_override`` access.
        redis: An optional async Redis client (for caching).
    """

    def __init__(self, db: AsyncSession, redis: Any | None = None) -> None:
        self._db = db
        self._redis = redis

    async def get_config(self, user_id: UUID) -> PlatformConfigBase:
        """Return the stored config for a platform.

        Args:
            user_id: The owner user UUID.

        Returns:
            An ``PlatformConfigBase`` with only explicitly stored fields.
            Unset fields are ``None``.
        """
        return await get_platform_config(
            user_id,
            redis=self._redis,
            db=self._db,
        )
