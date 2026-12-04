"""API Key service — business logic for project-scoped API key management.

Handles key generation, hashing, and persistence.  Sits between
``routers/project_api_keys.py`` and ``repositories/api_key_repository.py``
to keep business logic out of the HTTP layer.

Every key created through this service is scoped to a project — there are
no user-wide API keys.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import redis.asyncio as aioredis
import structlog

from core.exceptions import ValidationError
from core.sorting import SortSpec
from models.api_key import ApiKey
from repositories.api_key_repository import ApiKeyRepository
from schemas.api_keys import CreateApiKeyRequest
from utils.crypto import compute_lookup_hash, generate_api_key, hash_api_key

logger = structlog.get_logger(__name__)

# Cache key prefixes — must match middleware/auth.py.
_AUTH_CACHE_PREFIX = "auth:key:"
_AUTH_NEG_CACHE_PREFIX = "auth:neg:"

LAST_USED_SEEN_TTL_SEC: int = 300
"""Sampling window for ``last_used_at`` writes.

The middleware guards the touch with ``SET auth:seen:{id} NX EX 300`` —
at most one DB write per key per window, no matter the request rate.
"""

_LAST_USED_TASKS_MAX: int = 128
"""Cap on tracked ``last_used`` background tasks (unbounded sets leak)."""

_LAST_USED_TASKS: set[asyncio.Task[None]] = set()
"""Live ``last_used`` touch-tasks — retained only for exception retrieval."""


async def _touch_last_used(db_factory: Any, key_id: UUID) -> None:
    """Fire-and-forget ``last_used_at`` write (never raises)."""
    try:
        async with db_factory() as session:
            await ApiKeyRepository(session).update_last_used(key_id)
            await session.commit()
    except Exception:
        logger.warning(
            "api_key.last_used_update_failed",
            key_id=str(key_id),
            exc_info=True,
        )


async def schedule_sampled_last_used_touch(
    redis: aioredis.Redis | None,
    db_factory: Any,
    key_id: UUID,
) -> None:
    """Sample the ``last_used_at`` write to one DB hit per window per key.

    Claims ``auth:seen:{key_id}`` (``SET NX EX``); only the claim winner
    schedules the write as a background task — the hot path awaits just
    the Redis guard, never the DB.  All failures are logged and swallowed:
    ``last_used_at`` is observability, never request fate.

    Args:
        redis: Async Redis client, or ``None`` (no-op).
        db_factory: Session factory for the background write.
        key_id: The API key UUID to touch.
    """
    if redis is None or db_factory is None:
        return
    try:
        seen = await redis.set(
            f"auth:seen:{key_id}", "1", nx=True, ex=LAST_USED_SEEN_TTL_SEC
        )
    except Exception:
        logger.warning(
            "api_key.last_used_seen_guard_failed",
            key_id=str(key_id),
            exc_info=True,
        )
        return
    if not seen:
        return
    task = asyncio.get_running_loop().create_task(
        _touch_last_used(db_factory, key_id)
    )
    # Keep a bounded set of live touch-tasks so unretrieved exceptions
    # surface in logs instead of "exception was never retrieved" noise.
    _LAST_USED_TASKS.add(task)
    if len(_LAST_USED_TASKS) > _LAST_USED_TASKS_MAX:
        _LAST_USED_TASKS.pop()
    task.add_done_callback(_LAST_USED_TASKS.discard)


class ApiKeyService:
    """Business logic for API key lifecycle management.

    Args:
        repo: The API key repository instance.
        redis: Optional async Redis client for auth cache invalidation.
            When ``None`` (e.g. no Redis configured), cache invalidation
            is a no-op.
    """

    def __init__(
        self,
        repo: ApiKeyRepository,
        redis: aioredis.Redis | None = None,
    ) -> None:
        self._repo = repo
        self._redis = redis

    async def create_project_key(
        self,
        user_id: UUID,
        project_id: UUID,
        payload: CreateApiKeyRequest,
        actor_permissions: frozenset[str] | None = None,
    ) -> tuple[ApiKey, str]:
        """Create a new API key scoped to a specific project.

        Generates a cryptographically random key, hashes it, and persists
        the hash.  The raw key is returned exactly once.

        Args:
            user_id: The owning user UUID — persisted as ``created_by``,
                the key's single owner (RLS owner and request identity).
            project_id: The project UUID to scope this key to.
            payload: Validated key request — name plus project-scoped
                permissions (the schema validator rejects non-project
                permissions before this layer is reached).
            actor_permissions: The creator's grantable permission set,
                resolved by the ``get_actor_permissions`` router dependency.
                ``None`` = wildcard (admin) — no cap applied.

        Returns:
            A tuple of ``(ApiKey record, raw_key_string)``.
        """
        raw_key = generate_api_key(prefix="oz_live_")
        key_hash, salt = hash_api_key(raw_key)
        lookup_hash = compute_lookup_hash(raw_key)

        # Project-only vocabulary is enforced at the boundary (the
        # CreateApiKeyRequest validator rejects any non-project permission
        # and requires a non-empty list), so nothing is filtered here —
        # silently dropping a permission would hide the caller's mistake.
        # ``payload.permissions`` is already validated non-empty by the
        # schema, so no default-seeding fallback is applied.  The actor cap
        # below is the only rule that needs runtime context the schema
        # cannot see.
        requested = list(payload.permissions)
        if actor_permissions is not None:
            # Cap the key at the creator's own set — keys never escalate.
            requested = sorted(set(requested) & set(actor_permissions))
        if not requested:
            raise ValidationError(
                "API key must include at least one project:* permission "
                "within your permission set."
            )

        api_key = await self._repo.create(
            user_id=user_id,
            project_id=project_id,
            lookup_hash=lookup_hash,
            key_hash=key_hash,
            salt=salt,
            prefix="oz_live_",
            name=payload.name,
            permissions=requested,
        )

        logger.info(
            "api_key.created",
            key_id=str(api_key.id),
            project_id=str(project_id),
            user_id=str(user_id),
        )

        return api_key, raw_key

    async def list_project_keys(
        self,
        user_id: UUID,
        project_id: UUID,
        sort: SortSpec | None = None,
    ) -> list[ApiKey]:
        """List all non-revoked API keys for a project.

        Default ``created_at/desc``; whitelist ``name``, ``created_at``,
        ``last_used_at``.

        Args:
            user_id: The owning user UUID.
            project_id: The project UUID to list keys for.
            sort: Validated sort spec (forwarded opaque to the repository).

        Returns:
            A list of ``ApiKey`` records, newest first by default.
        """
        return list(
            await self._repo.list_by_user(
                user_id=user_id,
                project_id=project_id,
                include_revoked=False,
                sort=sort,
            )
        )

    async def _invalidate_auth_cache(self, api_key: ApiKey) -> None:
        """Delete Redis auth cache entries so revoked keys are rejected immediately.

        Clears both the positive cache (``auth:key:{lookup_hash}``) and
        negative cache (``auth:neg:{lookup_hash}``).  Safe to call when
        Redis is not available — logs a warning and continues.

        Args:
            api_key: The revoked ``ApiKey`` record (must have
                ``lookup_hash`` populated).
        """
        if self._redis is None:
            return
        try:
            await self._redis.delete(
                f"{_AUTH_CACHE_PREFIX}{api_key.lookup_hash}",
                f"{_AUTH_NEG_CACHE_PREFIX}{api_key.lookup_hash}",
            )
            logger.info(
                "api_key.cache_invalidated",
                key_id=str(api_key.id),
            )
        except Exception:
            logger.warning(
                "api_key.cache_invalidation_failed",
                key_id=str(api_key.id),
                exc_info=True,
            )

    async def revoke_project_key(
        self,
        user_id: UUID,
        project_id: UUID,
        key_id: UUID,
    ) -> ApiKey | None:
        """Revoke (soft-delete) an API key scoped to a project.

        Persists the revocation to the database and invalidates the
        Redis auth cache so the key is rejected on the next request.

        Args:
            user_id: The owning user UUID.
            project_id: The project UUID scope.
            key_id: The UUID of the API key to revoke.

        Returns:
            The revoked ``ApiKey``, or ``None`` if not found within the
            given user + project scope.
        """
        api_key = await self._repo.revoke(
            user_id=user_id,
            project_id=project_id,
            key_id=key_id,
        )

        if api_key is not None:
            await self._invalidate_auth_cache(api_key)
            logger.info(
                "api_key.revoked",
                key_id=str(key_id),
                project_id=str(project_id),
                user_id=str(user_id),
            )

        return api_key
