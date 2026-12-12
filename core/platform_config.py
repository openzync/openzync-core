"""Per-user configuration resolution — cache-first, DB-authoritative.

Every request path and background worker that needs user-level settings (LLM,
embeddings, graph, behaviour) should resolve them through this module.

Resolution order:
1. Redis cache (key ``platform_config:{user_id}``, TTL 5 min) — performance
   optimisation only.  Cache failures are logged at ERROR but the request
   continues to the DB.
2. ``users.config_override`` (the authoritative store).  DB failures
   propagate as hard errors.

There is **no** env-var fallback — if a field is not set in the DB it is
returned as ``None`` and the caller decides what to do.

Writes go through ``PATCH /v1/me/config``, which invalidates the cache
inline; invalidation failures abort the save (503) — the flush-only DB
write rolls back via the request transaction, so stale config is never a
successful save.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import redis.asyncio
import structlog
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import (
    ValidationError as PlatformConfigValidationError,
)
from core.exceptions import sanitize_validation_errors
from schemas.platform_config import PlatformConfigBase

logger = logging.getLogger(__name__)


def _request_id() -> str:
    """Return the current request correlation ID (``""`` outside requests)."""
    return structlog.contextvars.get_contextvars().get("request_id", "")


# ── Constants ─────────────────────────────────────────────────────────────────

PLATFORM_CONFIG_CACHE_TTL: int = 300
"""TTL in seconds for cached platform config (default 5 minutes)."""
CACHE_KEY_PREFIX: str = "platform_config"
"""Redis key prefix for cached platform config."""


# ── Public API ────────────────────────────────────────────────────────────────


def _invalid_field_names(exc: PydanticValidationError) -> list[str]:
    """Extract stored field names from a pydantic error — names only.

    ``sanitize_validation_errors`` strips the rejected ``input`` values
    (which may be secrets — API keys, connection strings) before ``loc``
    extraction.  Only the ``loc`` field names are ever surfaced — never
    values.

    Args:
        exc: The pydantic ``ValidationError`` from config parsing.

    Returns:
        Sorted stored field names that failed validation.
    """
    fields: set[str] = set()
    for err in sanitize_validation_errors(exc.errors()):
        loc = err.get("loc")
        if loc:
            fields.add(str(loc[0]))
    return sorted(fields)


def _with_graph_default(raw: dict[str, Any]) -> PlatformConfigBase:
    """Build an :class:`PlatformConfigBase` defaulting an unset graph backend.

    The ``"falkordb"`` default applies ONLY when ``graph_backend`` is absent
    from ``raw`` — an explicit ``None`` survives as disabled (``None``).

    Args:
        raw: The stored override dict (may be empty).

    Returns:
        The validated config with ``graph_backend="falkordb"`` when unset,
        or ``graph_backend=None`` (disabled) when explicitly null.

    Raises:
        PlatformConfigValidationError: If stored values fail schema validation.
    """
    if "graph_backend" not in raw:
        raw = {**raw, "graph_backend": "falkordb"}
    try:
        return PlatformConfigBase(**raw)
    except PydanticValidationError as exc:
        fields = _invalid_field_names(exc)
        logger.warning(
            "platform_config.stored_config_invalid",
            extra={"fields": fields},
        )
        raise PlatformConfigValidationError(
            message=(
                "Stored platform config failed validation in field(s): "
                f"{', '.join(fields) or 'unknown'}. "
                "Fix via PATCH /v1/me/config."
            ),
            detail={"fields": fields},
        ) from None


async def get_platform_config(
    user_id: UUID,
    redis: redis.asyncio.Redis | None = None,
    db: AsyncSession | None = None,
    *,
    skip_cache: bool = False,
) -> PlatformConfigBase:
    """Fetch the stored config for a user: cache → DB.

    There is no env-var fallback — every field is returned as stored in
    ``users.config_override``.  Callers that need a default value when a
    field is ``None`` must implement that logic themselves.

    Args:
        user_id: The user UUID.
        redis: An optional async Redis client.  When ``None``, caching is
            skipped.
        db: Async DB session for the ``users.config_override`` read.
            Required when the cache misses.
        skip_cache: If ``True``, bypass cache and always fetch from the DB.

    Returns:
        An :class:`PlatformConfigBase` with only the fields that are explicitly
        set.  Unset fields are ``None`` (except ``graph_backend``, which
        defaults to ``"falkordb"`` for new users).

    Raises:
        ValidationError: If the stored config fails schema validation
            (poisoned field values written before stricter constraints).
        RuntimeError: If *db* is ``None`` on a cache miss.
    """
    cache_key = f"{CACHE_KEY_PREFIX}:{user_id}"
    # Resolve the cache client once: skip_cache means "no cache client"
    # for both the read gate below and the write-back gate after the DB read.
    effective_redis = None if skip_cache else redis

    # 1. Try cache
    if effective_redis is not None:
        try:
            cached = await effective_redis.get(cache_key)
            if cached:
                try:
                    return PlatformConfigBase.model_validate_json(cached)
                except PydanticValidationError as exc:
                    # Poisoned cache entry — drop it and fall through to
                    # the DB (authoritative).  Field names only, never values.
                    logger.warning(
                        "platform_config.cache_invalid",
                        extra={
                            "user_id": str(user_id),
                            "fields": _invalid_field_names(exc),
                        },
                    )
                    try:
                        await effective_redis.delete(cache_key)
                    except Exception:
                        logger.error(
                            "platform_config.cache_invalidation_failed",
                            extra={
                                "user_id": str(user_id),
                                "request_id": _request_id(),
                            },
                            exc_info=True,
                        )
        except Exception:
            logger.error(
                "platform_config.cache_read_failed",
                extra={"user_id": str(user_id), "request_id": _request_id()},
                exc_info=True,
            )

    # 2. Fetch from DB (authoritative)
    if db is None:
        raise RuntimeError("get_platform_config requires a DB session on cache miss")
    from repositories.user_repository import (
        UserRepository,  # noqa: PLC0415 — lazy, avoids import cycle
    )

    raw = await UserRepository(db).get_config_override(user_id)
    # New users have {} — default only graph_backend to falkordb
    # (not disabled); all other fields stay None until explicitly set.
    platform_config = _with_graph_default(dict(raw))

    # 3. Write to cache (best-effort)
    if effective_redis is not None:
        try:
            await effective_redis.setex(
                cache_key, PLATFORM_CONFIG_CACHE_TTL, platform_config.model_dump_json()
            )
        except Exception:
            logger.error(
                "platform_config.cache_write_failed",
                extra={"user_id": str(user_id), "request_id": _request_id()},
                exc_info=True,
            )

    return platform_config
