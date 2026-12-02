"""Redis connection management and FastAPI dependency.

Usage in a FastAPI application:

    from contextlib import asynccontextmanager
    from fastapi import FastAPI
    from core.config import settings
    from core.redis import init_redis, close_redis

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        redis_client = init_redis(str(settings.REDIS_URL))
        app.state.redis = redis_client
        yield
        await close_redis(redis_client)

    app = FastAPI(lifespan=lifespan)

Then in routers:

    from fastapi import Depends
    from core.redis import get_redis

    @router.get("/health")
    async def health(redis: redis.asyncio.Redis = Depends(get_redis)): ...
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis
from fastapi import FastAPI, Request

logger = logging.getLogger(__name__)


def init_redis(redis_url: str) -> aioredis.Redis:
    """Create and return an async Redis client with connection pooling.

    Args:
        redis_url: Redis connection string (e.g. ``redis://localhost:6379/0``).

    Returns:
        A configured :class:`redis.asyncio.Redis` instance.

    Raises:
        ValueError: If the URL scheme is not supported.
    """
    client = aioredis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=10,
        retry_on_timeout=True,
        health_check_interval=30,
        max_connections=50,
    )
    return client


async def close_redis(client: aioredis.Redis) -> None:
    """Gracefully close the Redis connection and its pool.

    Args:
        client: The async Redis client to shut down.
    """
    await client.aclose()


def get_redis_or_none(source: Request | FastAPI | None) -> aioredis.Redis | None:
    """Return the Redis client from app state, or ``None`` when unavailable.

    Fail-open helper: accepts a :class:`Request` (reads
    ``request.app.state.redis``) or a :class:`FastAPI` app (reads
    ``app.state.redis``). Returns ``None`` for ``None`` or whenever any hop
    is missing — never raises. Use :func:`get_redis` when a missing client
    is a hard error.

    Args:
        source: A FastAPI request, the app itself, or ``None``.

    Returns:
        The async Redis client, or ``None`` when absent.
    """
    if source is None:
        return None
    app = getattr(source, "app", None)
    state = getattr(app if app is not None else source, "state", None)
    if state is None:
        return None
    return getattr(state, "redis", None)


async def get_redis(request: Request) -> aioredis.Redis:
    """FastAPI dependency that yields an async Redis client.

    The client is read from ``request.app.state.redis`` and **must** be
    initialised during the application lifespan (e.g. via ``init_redis()``).

    Usage:

        @router.get("/cache")
        async def get_cache(redis: aioredis.Redis = Depends(get_redis)): ...

    Returns:
        An :class:`redis.asyncio.Redis` instance.

    Raises:
        RuntimeError: If the client is not available on ``app.state``.
    """
    client = get_redis_or_none(request)
    if client is None:
        raise RuntimeError(
            "Redis client not found on app.state. "
            "Ensure init_redis() was called and app.state.redis was set "
            "during the application lifespan."
        )
    return client


def dedupe_key(*parts: str) -> str:
    """Build a namespaced idempotency/dedupe key from parts.

    Single helper for every dedupe key (enqueue guards, webhook job keys,
    idempotency claims) so key formats stay consistent and greppable.

    Args:
        *parts: Key segments, joined with ``:``.

    Returns:
        The joined key string.
    """
    return ":".join(parts)


async def cache_set(
    client: aioredis.Redis, key: str, value: str, ttl: int | None
) -> bool:
    """Write a cache key with a mandatory TTL.

    Args:
        client: An async Redis client.
        key: The full Redis key.
        value: The string value to cache.
        ttl: TTL in seconds — required. ``None`` (or non-positive) raises
            instead of writing an unevictable key.

    Returns:
        ``True`` if the value was set.

    Raises:
        ValueError: If ``ttl`` is missing — a cache write without expiry
            is a bug (unevictable keys push queue state toward OOM).
    """
    if ttl is None or ttl <= 0:
        raise ValueError(
            f"cache write for key {key!r} requires a positive TTL — "
            "refusing to write an unevictable key"
        )
    return await client.setex(key, ttl, value)  # type: ignore[return-value]


async def check_redis_health(client: aioredis.Redis) -> bool:
    """Check whether the Redis server is reachable via PING.

    Args:
        client: An async Redis client.

    Returns:
        ``True`` if PONG was received, ``False`` otherwise.
    """
    try:
        return await client.ping()
    except Exception:
        logger.warning("Redis health check failed.", exc_info=True)
        return False
