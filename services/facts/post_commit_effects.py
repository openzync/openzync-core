"""Fact post-commit effects — queued side effects fired after commit."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from core.events import EventType
from middleware.metrics import (
    facts_invalidated_total,
    facts_retracted_total,
    facts_superseded_total,
)

if TYPE_CHECKING:
    from domain.events.supersession_event import SupersessionEvent
    from services.cache_service import CacheService

logger = logging.getLogger(__name__)

# CacheService requires a non-None ``default_ttl`` at construction, but the
# purge path (``invalidate_project_context``) is scan+delete only and never
# reads it — the context writer passes an explicit TTL (``context_service``
# hardcodes 30s) and the user's real ``context_cache_ttl`` only gates whether a
# cache exists at all.  This placeholder satisfies the constructor contract
# for the purge path; it is never used for cache expiry.
PURGE_ONLY_CACHE_TTL: int = 30
async def _inc_superseded_total(count: int) -> None:
    """Post-commit metric bump (async wrapper so it queues like the rest).

    Args:
        count: Number of superseded facts to add to the counter.
    """
    facts_superseded_total.inc(count)


async def _inc_retracted_total(count: int) -> None:
    """Post-commit metric bump for manual retractions.

    Args:
        count: Number of retracted facts to add to the counter.
    """
    facts_retracted_total.inc(count)


async def _inc_invalidated_total(count: int) -> None:
    """Post-commit metric bump for LLM-driven invalidations.

    Args:
        count: Number of invalidated facts to add to the counter.
    """
    facts_invalidated_total.inc(count)


async def _purge_project_context(
    cache_service: CacheService, user_id: UUID, project_id: UUID
) -> None:
    """Post-commit context-cache purge wrapper.

    Discards ``invalidate_project_context``'s deleted-key count so the
    effect matches the queue's ``Awaitable[None]`` contract.

    Args:
        cache_service: The cache service to purge through.
        user_id: Tenant scope (cache key prefix).
        project_id: Project scope (cache key prefix).
    """
    await cache_service.invalidate_project_context(str(user_id), str(project_id))
    # Bump the generation too: versioned ctx:..:v{gen} keys minted after the
    # SCAN+DEL must not reuse the pre-purge generation.
    await cache_service.bump_context_version(str(user_id), str(project_id))

class PostCommitEffectsMixin:
    """Composed into :class:`FactInvalidationService`."""

    _db: Any
    _fact_repo: Any
    _webhook_service: Any
    _cache_service: Any
    _graph_sync: Any
    _pending_effects: list
    _events_attached: bool
    _savepoint_snapshots: dict[Any, int]

    def _queue_post_commit_effect(self, effect: Callable[[], Awaitable[None]]) -> None:
        """Queue an async effect to run only after the caller commits.

        Attaches the session's one-shot commit hooks on first use; the
        hooks drain the queue and stay attached (idempotent no-ops) for
        the session's lifetime, so a reused session never double-fires.

        Args:
            effect: Zero-argument async callable to run post-commit.
        """
        self._pending_effects.append(effect)
        self._attach_post_commit_events()
    def _make_webhook_effect(
        self,
        *,
        user_id: UUID,
        project_id: UUID,
        old_id: UUID,
        new_id: UUID | None,
        triple: dict[str, str],
        event_type: str = EventType.FACT_SUPERSEDED,
        reason: str | None = None,
    ) -> Callable[[], Awaitable[None]]:
        """Build a post-commit fact webhook effect.

        The endpoint lookup inside ``WebhookService.emit`` runs on the
        injected service's session.  By the time this effect fires, the
        request session is mid-teardown (``close()`` races the checkout),
        so a real service bound to that session is rebuilt against a
        fresh session for the lookup.  Mocks (unit tests) pass through
        untouched.

        Args:
            user_id: Tenant scope (webhook recipients).
            project_id: Project scope (payload only).
            old_id: Superseded/invalidated fact ID (payload only).
            new_id: Replacing fact ID, or ``None`` for a retraction-style
                invalidation (payload only).
            triple: The SPO triple (payload only).
            event_type: The event to emit — defaults to
                ``FACT_SUPERSEDED``; retraction and LLM invalidation
                paths pass their own.
            reason: Optional invalidation reason, included in the payload
                only when set (keeps the superseded payload shape stable).

        Returns:
            An async effect that emits the webhook once the txn commits.
        """
        from repositories.webhook_repository import WebhookRepository
        from services.webhook_service import WebhookService

        payload = {
            "old_fact_id": str(old_id),
            "new_fact_id": str(new_id) if new_id is not None else None,
            "triple": triple,
            "project_id": str(project_id),
            "user_id": str(user_id),
        }
        if reason is not None:
            payload["reason"] = reason

        def _reuse() -> bool:
            return (
                isinstance(self._webhook_service, WebhookService)
                and getattr(self._webhook_service, "_repo", None) is not None
                and getattr(self._webhook_service._repo, "_db", None) is self._db
            )

        async def _effect() -> None:
            fresh: AsyncSession | None = None
            service = self._webhook_service
            if _reuse():
                from core import rls

                fresh = AsyncSession(bind=self._db.bind, expire_on_commit=False)
                # The fresh session checks out its own pooled connection,
                # which may carry no tenant (or a stale one).  The
                # ``webhook_endpoints`` lookup inside ``emit`` is
                # RLS-scoped, so bind the session to the emitting org
                # before it reads — an un-bound session matches no rows and
                # the event would be silently dropped.
                await rls.init_context(fresh, str(user_id))
                service = WebhookService(repo=WebhookRepository(fresh))
            try:
                await service.emit(
                    user_id=user_id,
                    event_type=event_type,
                    payload=payload,
                )
                if fresh is not None:
                    # ``emit`` may backfill a NULL signing secret via a
                    # flush-only repo write — commit so the backfill
                    # persists instead of rolling back when the fresh
                    # session closes uncommitted. This session performs
                    # no other writes.
                    await fresh.commit()
            finally:
                if fresh is not None:
                    await fresh.close()

        return _effect
    def _make_graph_sync_effect(
        self,
        *,
        user_id: UUID,
        project_id: UUID,
        events: list[SupersessionEvent],
        at_time: datetime,
    ) -> Callable[[], Awaitable[None]]:
        """Build the post-commit graph edge-sync effect.

        The effect runs once the caller's transaction has committed —
        the after_commit queue already guarantees a rolled-back
        transaction emits nothing.  Expiry is external-only (ARQ
        ``expire_graph_edges`` on the low queue); failures degrade to a
        loud log while ``reconcile_graph_edges`` self-heals, never
        500ing committed work.

        Args:
            user_id: Tenant scope.
            project_id: Project scope.
            events: Supersession transitions recorded during ingest.
            at_time: The supersession instant (deterministic).
        """
        from services.graph_edge_sync_service import GraphEdgeSyncService

        async def _effect() -> None:
            sync = self._graph_sync
            if sync is None:
                return
            try:
                await GraphEdgeSyncService(
                    backends=list(sync.backends), arq_pool=sync.arq_pool
                ).sync_supersessions(
                    user_id=user_id,
                    project_id=project_id,
                    events=events,
                    at_time=at_time,
                )
            except Exception:
                # Any post-commit failure degrades — facts are already
                # committed and reconcile_graph_edges self-heals.
                # Never 500 committed work.
                logger.exception(
                    "fact_invalidation.graph_sync_degraded",
                    extra={
                        "user_id": str(user_id),
                        "project_id": str(project_id),
                        "event_count": len(events),
                    },
                )

        return _effect
    def _attach_post_commit_events(self) -> None:
        """Attach commit/rollback hooks to the session.

        Idempotent per service instance.  Listeners stay attached for the
        session's lifetime (per-request / per-task here) and no-op when
        the queue is empty — they must never be removed from inside the
        handler itself, since the event dispatcher iterates the listener
        list while dispatching.
        """
        if self._events_attached:
            return
        if getattr(self, "_savepoint_snapshots", None) is None:
            self._savepoint_snapshots = {}
        event.listen(self._db.sync_session, "after_commit", self._on_after_commit)
        event.listen(self._db.sync_session, "after_rollback", self._on_after_rollback)
        event.listen(
            self._db.sync_session,
            "after_transaction_create",
            self._on_after_transaction_create,
        )
        event.listen(
            self._db.sync_session,
            "after_soft_rollback",
            self._on_after_soft_rollback,
        )
        self._events_attached = True

    @staticmethod
    def _current_transaction(session: Session) -> Any:
        """Return the session's current transaction, or ``None``.

        ``Session.get_transaction()`` (SQLAlchemy 2.1) returns the
        transaction ``after_commit``/``after_rollback`` is firing for:
        on a savepoint release/rollback it is the still-active OUTER
        transaction; on the outermost commit/rollback it is the ending
        transaction (no longer active).  Doubles without the method (or
        sessions outside any transaction) yield ``None`` and are treated
        as outermost — the direct-hook test doubles rely on that.
        """
        get_transaction = getattr(session, "get_transaction", None)
        if not callable(get_transaction):
            return None
        try:
            return get_transaction()
        except Exception:
            return None

    def _on_after_transaction_create(
        self, _session: Session, transaction: Any
    ) -> None:
        """Snapshot the queue length when a savepoint (nested txn) opens.

        A later rollback of that savepoint truncates the queue back to
        this length, dropping only the effects queued inside it — work
        from earlier savepoints in the same outer transaction survives.
        """
        if getattr(transaction, "parent", None) is not None:
            self._savepoint_snapshots[transaction] = len(self._pending_effects)

    def _on_after_soft_rollback(
        self, _session: Session, previous_transaction: Any
    ) -> None:
        """Drop precisely the rolled-back scope's queued effects.

        Fires for nested rollbacks (truncate to the savepoint snapshot)
        and for outermost rollbacks (clear everything).  Residual:
        snapshots for savepoints that RELEASED successfully are only
        reaped at the outermost commit/rollback — bounded by the
        per-request/per-task session lifetime.
        """
        if getattr(previous_transaction, "parent", None) is None:
            self._pending_effects = []
            self._savepoint_snapshots.clear()
            return
        snapshot = self._savepoint_snapshots.pop(previous_transaction, None)
        if snapshot is not None:
            del self._pending_effects[snapshot:]

    def _on_after_commit(self, _session: Session) -> None:
        """Sync event hook — schedule queued effects at the OUTERMOST commit.

        ``after_commit`` also fires when a savepoint RELEASES (nested
        commit); draining then would emit webhooks/metrics for work the
        still-open outer transaction may yet roll back (phantom emits,
        duplicates on retry).  Guard: drain only when the current
        transaction is not a still-active outer transaction — verified
        against SQLAlchemy 2.1.9's event ordering (savepoint release:
        outer txn still active; root commit: txn inactive).  Runs inside
        ``await db.commit()`` where the event loop is active, so the
        queued async work is dispatched as a task rather than awaited
        here.  Failures inside that task are logged loudly — the
        transaction is already committed, so there is nothing left to
        roll back.  No-op when nothing is queued.
        """
        txn = self._current_transaction(_session)
        if txn is not None and (
            getattr(txn, "parent", None) is not None
            or getattr(txn, "is_active", False)
        ):
            return
        pending, self._pending_effects = self._pending_effects, []
        self._savepoint_snapshots.clear()
        if not pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.error(
                "fact_invalidation.post_commit_no_loop",
                extra={"queued_effects": len(pending)},
            )
            return
        loop.create_task(self._run_pending_effects(pending))

    def _on_after_rollback(self, _session: Session) -> None:
        """Sync hook — drop queued effects when the OUTERMOST txn rolls back.

        A savepoint rollback also fires ``after_rollback`` (with the
        outer transaction still active); clearing there would drop
        effects from earlier savepoints of the same outer transaction.
        Nested scopes are truncated precisely by
        ``_on_after_soft_rollback`` instead.
        """
        txn = self._current_transaction(_session)
        if txn is not None and getattr(txn, "is_active", False):
            return
        self._pending_effects = []
        self._savepoint_snapshots.clear()

    async def _run_pending_effects(
        self, pending: list[Callable[[], Awaitable[None]]]
    ) -> None:
        """Await queued post-commit effects, logging any failure loudly."""
        for effect in pending:
            try:
                await effect()
            except Exception:
                logger.exception("fact_invalidation.post_commit_effect_failed")
