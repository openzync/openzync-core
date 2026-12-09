"""Fact service — business logic for batch fact ingestion.

Handles batch validation, deduplication via content hash, and enqueuing
the embedding worker for each ingested fact.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import structlog

if TYPE_CHECKING:
    from redis.asyncio import Redis as AsyncRedis

    from models.fact import Fact
    from packages.graph_backend.interface import GraphBackend
    from services.graph_edge_sync_service import GraphEdgeSyncService

from sqlalchemy.ext.asyncio import AsyncSession

from core.arq import get_arq
from core.config import get_settings
from core.events import EventType
from core.exceptions import NotFoundError
from core.queue_names import get_queue_name
from core.sorting import SortSpec
from repositories.fact_repository import MAX_FACT_CHAIN_ITEMS, FactRepository
from repositories.session_repository import SessionRepository
from repositories.user_repository import UserRepository
from schemas.facts import FactBatchResponse, FactResponse, FactTriple
from services.idempotency_service import IdempotencyService
from services.webhook_service import WebhookService

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────

ARQ_QUEUE = "high"
"""ARQ queue name for fact embedding tasks."""


class FactService:
    """Service layer for batch fact ingestion.

    Args:
        db: An async SQLAlchemy session (request-scoped).
        redis_client: An async Redis client for caching and dedup.
        fact_repo: Repository for fact CRUD.
        user_repo: Repository for user CRUD.
        session_repo: Repository for session CRUD.
        webhook_service: Optional webhook emitter.
        graph_backend_resolver: Optional async callable resolving the
            user's graph backend (``None`` when graph is disabled).  The
            resolved backend powers graph edge expiry on supersession —
            see :class:`GraphEdgeSyncService`.  Resolution failures must
            be surfaced as raises here; ``ingest_facts`` downgrades them
            to a warning so a sync failure never fails a fact commit.
    """

    def __init__(
        self,
        db: AsyncSession,
        redis_client: AsyncRedis,
        fact_repo: FactRepository | None = None,
        user_repo: UserRepository | None = None,
        session_repo: SessionRepository | None = None,
        webhook_service: WebhookService | None = None,
        graph_backend_resolver: (
            Callable[[UUID], Awaitable[GraphBackend | None]] | None
        ) = None,
        idempotency_service: IdempotencyService | None = None,
    ) -> None:
        self._db = db
        self._redis = redis_client
        self._webhook_service = webhook_service
        self._graph_backend_resolver = graph_backend_resolver
        self._idem = idempotency_service or IdempotencyService(redis_client)
        self._fact_repo = fact_repo or FactRepository(db)
        self._user_repo = user_repo or UserRepository(db)
        self._session_repo = session_repo or SessionRepository(db)

    # ── Public API ──────────────────────────────────────────────────────────────

    async def ingest_facts(
        self,
        user_id: UUID,
        project_id: UUID,
        created_by: UUID,
        facts: list[FactTriple],
        session_external_id: str,
    ) -> FactBatchResponse:
        """Ingest a batch of facts for a project.

        Flow:
        1. Atomically claim the content hash (IdempotencyService Lua
           claim — the sole dedup arbiter; losers replay the winner).
        2. Resolve the session (NotFoundError if it does not exist).
        3. Bulk-insert facts via the invalidation service (supersedes any
           conflicting active facts — see ``FactInvalidationService``).
        4. Enqueue ARQ embedding task for each inserted fact.
        5. Return 202 response with job_id.

        Behavior change (ADR-005): conflicting batches no longer raise
        409 — conflicts are resolved by supersession and the batch is
        accepted (202).  ``superseded_count`` reports how many previously
        active facts were replaced.

        Args:
            user_id: The authenticated user UUID.
            project_id: The project UUID.
            created_by: The authenticated user's UUID (attribution).
            facts: List of validated fact triples.
            session_external_id: The session external ID the facts are
                associated with. The session must already exist — it is
                never auto-created.

        Returns:
            A ``FactBatchResponse`` with job_id, accepted_count and
            superseded_count.

        Raises:
            NotFoundError: If the session does not exist in the project.
        """
        # ── Step 1: Atomic content-level dedup claim ─────────────────────
        # One Lua GET-or-SET (IdempotencyService.claim_content_hash) — the
        # sole arbiter. A check-then-set here would let two concurrent
        # identical batches both pass (TOCTOU); losers replay the winner's
        # job_id without inserting anything.
        if not facts:
            return FactBatchResponse(
                job_id="",
                accepted_count=0,
                status="accepted",
                message="No facts to ingest",
            )
        job_id = str(uuid4())
        hash_dicts = [f.model_dump() for f in facts]
        claim = await self._idem.claim_content_hash(
            str(user_id),
            session_external_id,
            hash_dicts,
            payload=job_id,
        )
        if not claim.won:
            logger.info(
                "fact_service.content_dedup_hit",
                extra={
                    "existing_job_id": claim.winner,
                    "project_id": str(project_id),
                },
            )
            return FactBatchResponse(
                job_id=claim.winner,
                accepted_count=len(facts),
                status="accepted",
                message="Facts already ingested; returning existing job_id",
            )
        # A won claim is held from here on — any failure below must
        # release it so a retry re-claims instead of replaying this
        # attempt's job_id.
        try:
            # ── Step 2: Resolve session ──────────────────────────────────
            session = await self._session_repo.get_by_external_id(
                user_id=user_id,
                project_id=project_id,
                external_id=session_external_id,
            )
            if session is None:
                raise NotFoundError(
                    message=f"Session '{session_external_id}' not found "
                    f"in project {project_id}",
                    detail={
                        "session_external_id": session_external_id,
                        "project_id": str(project_id),
                    },
                )
            session_id = session.id

            # ── Step 4: Supersession-aware insert ──────────────────────────
            fact_dicts: list[dict[str, Any]] = [
                {
                    "subject": f.subject,
                    "predicate": f.predicate,
                    "object": f.object,
                    "content": f.content or f"{f.subject} {f.predicate} {f.object}",
                    "confidence": f.confidence,
                    "source_episode_id": None,
                }
                for f in facts
            ]

            from services.cache_service import CacheService
            from services.fact_invalidation_service import (
                PURGE_ONLY_CACHE_TTL,
                FactInvalidationService,
            )

            invalidation = FactInvalidationService(
                db=self._db,
                fact_repo=self._fact_repo,
                webhook_service=self._webhook_service,
                cache_service=(
                    CacheService(self._redis, default_ttl=PURGE_ONLY_CACHE_TTL)
                    if self._redis is not None
                    else None
                ),
                graph_sync=await self._resolve_graph_sync(user_id, project_id),
            )
            result = await invalidation.ingest_with_supersession(
                user_id=user_id,
                project_id=project_id,
                facts=fact_dicts,
            )
            created = result.created

            # ── Step 5: Enqueue embedding tasks (job_id claimed in Step 1) ──
            fact_ids = [str(fact.id) for fact in created]

            await self._enqueue_embedding_tasks(
                job_id=job_id,
                user_id=str(user_id),
                project_id=str(project_id),
                fact_ids=fact_ids,
            )
        except Exception:
            await self._idem.release_content_hash(
                str(user_id), session_external_id, hash_dicts
            )
            raise

        # ── Emit webhook event (best-effort — emit() never raises) ────────
        if self._webhook_service:
            await self._webhook_service.emit(
                user_id=user_id,
                event_type=EventType.FACT_EXTRACTED,
                payload={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "session_id": str(session_id),
                    "fact_count": len(created),
                    "job_id": job_id,
                },
            )

        logger.info(
            "fact_service.facts_ingested",
            extra={
                "job_id": job_id,
                "count": len(created),
                "superseded_count": result.superseded_count,
                "project_id": str(project_id),
                "user_id": str(user_id),
            },
        )

        return FactBatchResponse(
            job_id=job_id,
            accepted_count=len(created),
            status="accepted",
            message=f"{len(created)} facts accepted for processing",
            superseded_count=result.superseded_count,
        )

    async def retract_fact(
        self,
        fact_id: UUID,
        *,
        user_id: UUID,
        project_id: UUID,
        reason: str | None = None,
        at_time: datetime | None = None,
    ) -> Fact:
        """Hard-retract a fact by setting ``invalid_at`` and record its lineage.

        Scoped to ``(user_id, project_id)``: a fact from another
        project (even in the same user) is indistinguishable from a missing
        one — ``NotFoundError`` either way, so the fact's existence is not
        leaked across project boundaries.

        Idempotent: a fact already closed (``invalid_at`` or ``valid_to``
        set — superseded or previously retracted) is returned unchanged
        with no second event row and no re-notification.  The transaction
        is owned by the caller's session — the ``set_invalid_at``
        primitive updates the row and the event insert flushes in the same
        transaction; the request-scoped ``get_db`` dependency commits when
        the handler returns, firing the post-commit retraction effects.

        Args:
            fact_id: The fact to retract.
            user_id: Tenant scope — the fact must belong to this
                user (defense-in-depth; RLS is user-scoped).
            project_id: Project scope — the fact must belong to this
                project or ``NotFoundError`` is raised.
            reason: Optional human-readable explanation.
            at_time: Retraction instant; defaults to now (UTC).

        Returns:
            The fact with ``invalid_at`` set (unchanged on idempotent
            calls).

        Raises:
            NotFoundError: If no fact with the given ID exists in the
                scoped user and project.
        """
        if at_time is None:
            at_time = datetime.now(UTC)

        fact = await self._fact_repo.get_by_id(fact_id, user_id=user_id)
        # NotFoundError, not 403 — a cross-project fact must be
        # indistinguishable from a nonexistent one (no existence leak).
        if fact is None or fact.project_id != project_id:
            raise NotFoundError(
                message=f"Fact {fact_id} not found",
                detail={"fact_id": str(fact_id)},
            )

        # Idempotency gate — a closed fact is a 200 no-op: no second
        # event row, no re-notify.
        if fact.invalid_at is not None or fact.valid_to is not None:
            logger.debug(
                "fact_retraction.requested",
                extra={
                    "user_id": str(fact.user_id),
                    "project_id": str(fact.project_id),
                    "fact_id": str(fact.id),
                    "reason": reason,
                    "idempotent": True,
                },
            )
            return fact

        from services.fact_invalidation_service import FactInvalidationService

        # ADR 005: retracted --> [*] is terminal — a concurrent ingest of
        # the same triple must not slip in between this retraction and its
        # commit. Take the same sup:-namespaced NAME-identity lock the
        # ingest path holds (never a UUID-keyed lock, so string-form and
        # entity-form writers of one triple serialize on one key).
        _name_identity = FactInvalidationService._name_identity_of_fact(fact)
        await self._fact_repo.lock_conflict_identities(
            [
                FactInvalidationService._lock_key_for_identity(
                    fact.user_id, fact.project_id, _name_identity
                )
            ]
        )

        await self._fact_repo.set_invalid_at(fact.id, at_time)
        # The primitive is an UPDATE, not an attribute set — reload the
        # row so the returned/serialized fact reflects invalid_at.
        await self._db.refresh(fact)

        await self._fact_repo.record_invalidation_event(
            user_id=user_id,
            project_id=fact.project_id,
            old_fact_id=fact.id,
            new_fact_id=None,
            kind="retracted",
            reason=reason,
            at_time=at_time,
        )

        from services.cache_service import CacheService
        from services.fact_invalidation_service import PURGE_ONLY_CACHE_TTL

        invalidation = FactInvalidationService(
            db=self._db,
            fact_repo=self._fact_repo,
            webhook_service=self._webhook_service,
            cache_service=(
                CacheService(self._redis, default_ttl=PURGE_ONLY_CACHE_TTL)
                if self._redis is not None
                else None
            ),
            graph_sync=await self._resolve_graph_sync(fact.user_id, fact.project_id),
        )
        invalidation.notify_retraction(
            user_id=fact.user_id,
            project_id=fact.project_id,
            old_fact=fact,
            at_time=at_time,
        )

        logger.info(
            "fact_retraction.requested",
            extra={
                "user_id": str(fact.user_id),
                "project_id": str(fact.project_id),
                "fact_id": str(fact.id),
                "reason": reason,
                "idempotent": False,
            },
        )

        return fact

    async def get_fact_history(
        self,
        fact_id: UUID,
        *,
        user_id: UUID,
        project_id: UUID,
        limit: int = 50,
        offset: int = 0,
        sort: SortSpec | None = None,
    ) -> dict[str, Any]:
        """Fetch a fact and its invalidation-lineage events.

        Scoped to ``(user_id, project_id)`` — same non-leaking
        ``NotFoundError`` behavior as :meth:`retract_fact`.

        Args:
            fact_id: The fact whose lineage to fetch.
            user_id: Tenant scope — the fact must belong to this
                user (defense-in-depth; RLS is user-scoped).
            project_id: Project scope — the fact must belong to this
                project or ``NotFoundError`` is raised.
            limit: Maximum events (capped at 200 by the repository).
            offset: Number of events to skip (offset pagination).
            sort: Validated sort spec (forwarded opaque to the repository).

        Returns:
            A dict with ``fact`` serialized in the ``FactResponse`` shape
            (same as the list endpoint), ``events`` — lineage event
            dicts, newest first — and ``chain``: the server-computed
            supersession chain containing the fact (facts ordered by
            ``(valid_from or created_at, created_at, id)``, transitions
            oldest first, capped at 200 facts TOTAL including the
            target fact, ``truncated`` when the cap was hit).

        Raises:
            NotFoundError: If no fact with the given ID exists in the
                scoped user and project.
        """
        fact = await self._fact_repo.get_by_id(fact_id, user_id=user_id)
        if fact is None or fact.project_id != project_id:
            raise NotFoundError(
                message=f"Fact {fact_id} not found",
                detail={"fact_id": str(fact_id)},
            )

        events = await self._fact_repo.get_fact_history(
            fact_id,
            user_id=user_id,
            limit=limit,
            offset=offset,
            sort=sort,
        )
        chain_data = await self._fact_repo.get_fact_chain(
            fact_id, user_id=user_id, project_id=project_id
        )
        chain_facts: list[Fact] = list(chain_data["facts"])
        # The seed fact is never a traversal candidate (it starts in
        # seen_ids), so include the already-loaded row explicitly.
        if fact.id not in {chain_fact.id for chain_fact in chain_facts}:
            chain_facts.append(fact)
        chain_facts.sort(
            key=lambda chain_fact: (
                chain_fact.valid_from or chain_fact.created_at,
                chain_fact.created_at,
                chain_fact.id,
            )
        )
        is_truncated = bool(chain_data["truncated"]) or (
            len(chain_facts) > MAX_FACT_CHAIN_ITEMS
        )
        if len(chain_facts) > MAX_FACT_CHAIN_ITEMS:
            # Trim to the cap while ALWAYS retaining the target fact:
            # if it fell outside the first MAX, swap it in for the last.
            trimmed = chain_facts[:MAX_FACT_CHAIN_ITEMS]
            if fact.id not in {chain_fact.id for chain_fact in trimmed}:
                trimmed = trimmed[: MAX_FACT_CHAIN_ITEMS - 1] + [fact]
                trimmed.sort(
                    key=lambda chain_fact: (
                        chain_fact.valid_from or chain_fact.created_at,
                        chain_fact.created_at,
                        chain_fact.id,
                    )
                )
            chain_facts = trimmed
        return {
            "fact": FactResponse.model_validate(fact),
            "events": events,
            "chain": {
                "facts": [
                    FactResponse.model_validate(chain_fact)
                    for chain_fact in chain_facts
                ],
                "transitions": chain_data["transitions"],
                "truncated": is_truncated,
            },
        }

    # ── Internal helpers ────────────────────────────────────────────────────────

    async def _resolve_graph_sync(
        self, user_id: UUID, project_id: UUID
    ) -> GraphEdgeSyncService | None:
        """Resolve the user's graph backend and build the edge-sync service.

        Runs lazily, only when an ingest is actually about to supersede.
        A resolution failure (no org config, dispatcher error, external
        service down) NEVER fails the ingest — it is logged as a warning
        and the sync is dropped; the ``reconcile_graph_edges`` cron is
        the documented safety net.  Facts are the source of truth; a sync
        failure must not lose or 500 a fact commit.

        Args:
            user_id: The user UUID.
            project_id: The project UUID (log context).

        Returns:
            A :class:`GraphEdgeSyncService` bound to the resolved backend,
            or ``None`` when the graph is disabled or resolution failed.
        """
        if self._graph_backend_resolver is None:
            return None
        try:
            backend = await self._graph_backend_resolver(user_id)
        except Exception as exc:
            logger.warning(
                "fact_service.graph_backend_resolve_failed",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                    "error": str(exc),
                },
            )
            return None
        if backend is None:
            return None
        from services.graph_edge_sync_service import GraphEdgeSyncService

        return GraphEdgeSyncService(backends=[backend])

    async def _enqueue_embedding_tasks(
        self,
        job_id: str,
        user_id: str,
        project_id: str,
        fact_ids: list[str],
    ) -> None:
        """Enqueue ARQ embedding tasks for each ingested fact.

        Args:
            job_id: The composite job ID for this ingestion.
            user_id: The user UUID string.
            project_id: The project UUID string.
            fact_ids: List of fact UUIDs to embed.
        """
        trace_id = structlog.contextvars.get_contextvars().get(
            "request_id", str(uuid4())
        )
        try:
            arq_pool = get_arq()
            qname = get_queue_name(get_settings().ENVIRONMENT, ARQ_QUEUE)

            # Concurrent fan-out — a sequential loop turns ingest latency
            # into N_fact Redis round-trips (same pattern as the episode
            # enqueue in memory_service).
            await asyncio.gather(
                *(
                    arq_pool.enqueue(
                        "embed_fact",
                        queue_name=qname,
                        fact_id=fact_id,
                        user_id=user_id,
                        project_id=project_id,
                        trace_id=trace_id,
                    )
                    for fact_id in fact_ids
                )
            )

            logger.info(
                "fact_service.embedding_tasks_enqueued",
                extra={
                    "job_id": job_id,
                    "task_count": len(fact_ids),
                    "user_id": user_id,
                },
            )
        except Exception:
            logger.critical(
                "fact_service.arq_enqueue_failed",
                extra={
                    "job_id": job_id,
                    "user_id": user_id,
                    "project_id": project_id,
                    "fact_ids": fact_ids,
                    "error": "ARQ pool unavailable — tasks not enqueued. "
                    "Facts are safe in PostgreSQL; reconciliation needed.",
                },
            )
            raise  # Propagate so ARQ retry mechanism handles it

    # ── List by session ──────────────────────────────────────────────────────

    async def list_facts_by_session(
        self,
        user_id: UUID,
        session_id: UUID,
        episode_id: UUID | None = None,
        limit: int = 50,
        cursor: str | None = None,
        sort: SortSpec | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """List non-invalidated facts extracted from a session's messages.

        Args:
            user_id: Tenant scope.
            session_id: The session to fetch facts for.
            episode_id: Optional episode UUID — when given, only facts
                whose ``source_episode_id`` exactly matches are returned.
            limit: Max results per page (1–200).
            cursor: Opaque base64 cursor from a previous page.
            sort: Validated sort spec (forwarded opaque to the repository).

        Returns:
            Tuple of (list of fact dicts, next_cursor or None).
        """
        return await self._fact_repo.list_by_session(
            user_id=user_id,
            session_id=session_id,
            episode_id=episode_id,
            limit=limit,
            cursor=cursor,
            sort=sort,
        )
