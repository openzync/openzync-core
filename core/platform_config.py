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

On config update the cache is invalidated inline; invalidation failures are
logged at ERROR and abort the save (503) — the flush-only DB write rolls
back via the request transaction, so stale config is never a successful save.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import redis.asyncio
import structlog
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import ServiceUnavailableError
from core.exceptions import (
    ValidationError as PlatformConfigValidationError,
)
from schemas.platform_config import (
    PlatformConfigBase,
    UpdatePlatformConfigRequest,
)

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

    ``exc.errors()`` carries the rejected ``input`` values, which may be
    secrets (API keys, connection strings).  Only the ``loc`` field names
    are ever surfaced — never values.

    Args:
        exc: The pydantic ``ValidationError`` from config parsing.

    Returns:
        Sorted stored field names that failed validation.
    """
    fields: set[str] = set()
    for err in exc.errors():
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
                "Fix via PATCH /admin/platform-config."
            ),
            detail={"fields": fields},
        ) from None


def _require_surreal_configured(graph_backend: str | None) -> None:
    """Reject selecting the surrealdb backend when SurrealDB is unconfigured.

    Presence check only — no dial-out, no probe.

    Args:
        graph_backend: The merged ``graph_backend`` value (stored + candidate).

    Raises:
        PlatformConfigValidationError: If ``graph_backend == "surrealdb"``
            while ``OZ_SURREALDB_URL`` is unset/empty.
    """
    if graph_backend != "surrealdb":
        return
    from core.config import get_settings  # noqa: PLC0415 — lazy, avoids import cycle

    if not get_settings().SURREALDB_URL:
        logger.warning("platform_config.surrealdb_unconfigured_rejected")
        raise PlatformConfigValidationError(
            message="graph_backend 'surrealdb' requires OZ_SURREALDB_URL to be set",
        )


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

    # 1. Try cache (unless skip_cache is set)
    if not skip_cache and redis is not None:
        try:
            cached = await redis.get(cache_key)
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
                        await redis.delete(cache_key)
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
    from repositories.user_repository import UserRepository  # noqa: PLC0415 — lazy, avoids import cycle

    raw = await UserRepository(db).get_config_override(user_id)
    # New users have {} — default only graph_backend to falkordb
    # (not disabled); all other fields stay None until explicitly set.
    platform_config = _with_graph_default(dict(raw))

    # 3. Write to cache (best-effort)
    if not skip_cache and redis is not None:
        try:
            await redis.setex(
                cache_key, PLATFORM_CONFIG_CACHE_TTL, platform_config.model_dump_json()
            )
        except Exception:
            logger.error(
                "platform_config.cache_write_failed",
                extra={"user_id": str(user_id), "request_id": _request_id()},
                exc_info=True,
            )

    return platform_config


async def update_platform_config(
    user_id: UUID,
    update_data: UpdatePlatformConfigRequest | dict[str, Any],
    redis: redis.asyncio.Redis | None = None,
    db: AsyncSession | None = None,
) -> PlatformConfigBase:
    """Update stored user config in the DB, invalidate cache, return fresh config.

    Performs a one-level-deep merge: provided keys replace existing stored
    values; nested dicts (e.g. ``enrichment``) merge key-by-key instead of
    replacing wholesale.  Keys set to ``None`` are removed from the stored
    config (returning ``None`` on next read) — including nested keys, so
    ``{"enrichment": {"facts": None}}`` resets just the ``facts`` toggle
    (restoring its default ``True``) without touching sibling toggles.
    Exception: ``graph_backend`` is exempt — an explicit ``None`` persists
    as ``None`` in the stored JSONB (graph disabled) instead of popping
    the key (which would re-default to ``"falkordb"`` on read).

    The DB (``users.config_override``) is the sole authoritative store —
    there is no dual-write.

    Args:
        user_id: The user UUID.
        update_data: Fields to update.  Can be a :class:`UpdatePlatformConfigRequest`
            or a plain dict.
        redis: An optional async Redis client (for cache invalidation).
        db: Async DB session for the read/write.  Required.

    Returns:
        The freshly stored config after the update.

    Raises:
        ServiceUnavailableError: If Redis cache invalidation fails — the
            save is aborted and the flush-only write rolls back via the
            request-scoped transaction.
    """
    if isinstance(update_data, UpdatePlatformConfigRequest):
        update_dict = update_data.model_dump(exclude_unset=True)
    else:
        update_dict = update_data

    if db is None:
        raise RuntimeError("update_platform_config requires a DB session")
    from repositories.user_repository import UserRepository  # noqa: PLC0415 — lazy, avoids import cycle

    repo = UserRepository(db)

    # 1. Read existing config from DB
    existing = dict(await repo.get_config_override(user_id))

    # 2. Merge: provided keys override; None values remove the key.
    # Nested dicts merge one level deep so a partial ``enrichment``
    # patch (or a nested ``None`` reset) never wipes sibling keys.
    for key, value in update_dict.items():
        if value is None:
            if key == "graph_backend":
                existing[key] = None
            else:
                existing.pop(key, None)
        elif isinstance(value, dict) and isinstance(existing.get(key), dict):
            nested = dict(existing[key])
            for nested_key, nested_value in value.items():
                if nested_value is None:
                    nested.pop(nested_key, None)
                else:
                    nested[nested_key] = nested_value
            existing[key] = nested
        else:
            existing[key] = value

    # Reject a merged surrealdb backend when SurrealDB is unconfigured —
    # evaluated on the merged value so PATCH-other-fields while surrealdb
    # is stored and PUT replace are covered too. Switching away from
    # surrealdb is always allowed.
    _require_surreal_configured(existing.get("graph_backend"))

    # 3. Write to DB (authoritative store)
    await repo.set_config_override(user_id, existing)

    # 4. Invalidate Redis cache
    if redis is not None:
        cache_key = f"{CACHE_KEY_PREFIX}:{user_id}"
        try:
            await redis.delete(cache_key)
        except Exception as exc:
            logger.error(
                "platform_config.cache_invalidation_failed",
                extra={"user_id": str(user_id), "request_id": _request_id()},
                exc_info=True,
            )
            raise ServiceUnavailableError(
                message=(
                    "Config cache invalidation failed; save rolled back. "
                    "Retry when Redis is available."
                ),
                detail={"user_id": str(user_id)},
            ) from exc

    # 5. Re-read from DB (cache is cold — forces fresh read)
    return await get_platform_config(user_id, redis=redis, db=db, skip_cache=True)
