"""Integration tests for the platform system-config cache contract.

Covers ``core.system_config.get_system_config`` against the real Redis
(testcontainers; no new containers):

    1. Cache hit serves without touching the database.
    2. Cache miss without a DB session raises (fails loud, never empty).
"""

from __future__ import annotations

from typing import Any

import pytest

from core.system_config import CACHE_KEY, get_system_config
from schemas.system_config import SystemConfigResponse

pytestmark = pytest.mark.integration


class TestSystemConfigCache:
    """Cache-first resolution with loud failure on cache miss."""

    @pytest.mark.asyncio
    async def test_cache_hit_serves_without_db(
        self, isolated_app: Any,
    ) -> None:
        """Pre-populated Redis key → config returned, ``db=None`` untouched."""
        redis = isolated_app.state.redis
        await redis.setex(
            CACHE_KEY, 300, SystemConfigResponse().model_dump_json()
        )
        try:
            config = await get_system_config(redis=redis, db=None)
        finally:
            await redis.delete(CACHE_KEY)
        assert isinstance(config, SystemConfigResponse)

    @pytest.mark.asyncio
    async def test_cache_miss_without_db_raises(
        self, isolated_app: Any,
    ) -> None:
        """Empty cache + ``db=None`` → RuntimeError (never silent defaults)."""
        redis = isolated_app.state.redis
        await redis.delete(CACHE_KEY)
        with pytest.raises(RuntimeError):
            await get_system_config(redis=redis, db=None)
