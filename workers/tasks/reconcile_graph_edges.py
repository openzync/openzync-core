"""Graph edge reconciliation — expires backend edges with no active fact.

Runs as a periodic ARQ cron job (low-priority worker).  For each
project, active relationships are read from the owner's graph backend
(FalkorDB/SurrealDB) and kept only while an effective-at-now fact
asserts the same edge key ``(subject_entity_id = source_id, predicate =
relationship_type, object_entity_id = target_id)``.  "Effective at now"
means the fact is not hard-retracted and its valid range is open or
extends past now (``valid_to IS NULL OR valid_to > now``), so facts
with a future ``valid_to`` (time-based expiry) still sustain their
edges.  Edges with no matching active fact are expired by enqueueing
the ``expire_graph_edges`` task per edge.

This is the safety net AND the backfill: it self-heals any drift the
post-commit sync missed (worker crash, enqueue loss, pre-existing
edges) without replaying the fact commit — facts remain the source of
truth, the edge expiry is derived state.

Idempotent by construction: the ``expire_graph_edges`` task only
expires still-active edges, so re-expiring an already-invalidated edge
is a no-op (count 0, no error), and overlapping cron ticks never
conflict.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text

from core import rls
from repositories.project_repository import ProjectRepository
from services.worker.worker_settings import settings
from workers.backend import resolve_graph_backend
from workers.tasks.base import enqueue_reconcile_job, with_task_metrics

logger = logging.getLogger(__name__)

RECONCILE_BATCH_SIZE: int = 200
"""Maximum number of stale edges to expire per reconciliation tick.

Limits the burst of enqueued ``expire_graph_edges`` jobs on each run.
"""

EFFECTIVE_FACTS_SQL = """
SELECT subject_entity_id, predicate, object_entity_id
FROM facts
WHERE project_id = :pid
      AND invalid_at IS NULL
      AND (valid_to IS NULL OR valid_to > :now)
      AND subject_entity_id IS NOT NULL
      AND object_entity_id IS NOT NULL
"""
"""Effective-at-now fact triples for one project (project-scoped only)."""


@with_task_metrics
async def reconcile_graph_edges(ctx: dict[str, Any]) -> str:
    """Expire active graph edges that no effective-at-now fact re-asserts.

    Scans every project's backend relationships against its
    effective-at-now fact triples, batch-limited, and enqueues one
    ``expire_graph_edges`` task per stale edge on the low-priority
    queue.  Per-owner backend resolution failures and per-project
    backend errors are logged and skipped — they never abort the tick.

    Args:
        ctx: ARQ worker context dict containing ``db_session_factory``
            and ``redis`` (an :class:`ArqRedis` instance).

    Returns:
        A summary string for the cron log, e.g.
        ``"Enqueued 12 edge expiries (from 30 scanned, ..."``.

    Raises:
        Exception: If listing projects from the DB fails (logged by
            ARQ cron).
    """
    session_factory = ctx.get("db_session_factory")
    if session_factory is None:
        logger.error("reconcile_graph_edges.no_session_factory")
        return "Skipped: no db_session_factory in ARQ ctx"

    arq_redis: Any = ctx.get("redis")
    if arq_redis is None:
        logger.error("reconcile_graph_edges.no_arq_redis")
        return "Skipped: no redis in ARQ ctx"

    # Queue target comes from the worker's own settings.  ARQ never puts
    # ``_queue_name`` in the task context, so the previous ctx lookup always
    # fell back to a hard-coded development queue that no production worker
    # consumes.  ``expire_graph_edges`` runs on the low-priority queue.
    queue_name: str = settings.low_queue_full

    now = datetime.now(UTC)
    enqueued = 0
    scanned = 0
    skipped_empty = 0
    skipped_merged = 0
    errors = 0
    truncated = False

    async with session_factory() as db:
        # Cross-user cron scan: bypass RLS so every user is visible.  The
        # policies read NULLIF(current_setting('app.user_id', true), ''),
        # so an unset context matches no rows — the bypass is what makes
        # the platform-wide scan possible.  The bypass is bound on the
        # session, so it survives a commit instead of silently vanishing.
        await rls.set_bypass_rls(db, True)
        projects = await ProjectRepository(db).list_all(include_archived=True)
        # Materialize plain tuples now: the per-project rollback handlers
        # expire attached ORM instances, and lazy-loading them in async
        # context on the next iteration would raise MissingGreenlet.
        project_pairs = [(p.user_id, p.id) for p in projects]

        # ⚠️ scalability: the scan below is unbounded (every project, every
        # backend edge); RECONCILE_BATCH_SIZE caps enqueues only — a tick
        # over a huge project set still walks all of it.  Add paging or a
        # per-tick project budget if tick duration becomes a problem.
        backend_cache: dict[UUID, Any] = {}
        failed_owners: set[UUID] = set()

        for owner_id, project_id in project_pairs:
            if enqueued >= RECONCILE_BATCH_SIZE:
                truncated = True
                break

            if owner_id in failed_owners:
                continue
            if owner_id not in backend_cache:
                try:
                    backend_cache[owner_id] = await resolve_graph_backend(
                        ctx, owner_id, db,
                    )
                except Exception as exc:
                    failed_owners.add(owner_id)
                    errors += 1
                    logger.error(
                        "reconcile_graph_edges.owner_resolution_failed",
                        extra={
                            "user_id": str(owner_id),
                            "project_id": str(project_id),
                            "error": str(exc),
                        },
                    )
                    # Resolution queries user config on the shared session;
                    # a DB failure there poisons it for the rest of the
                    # tick.  Roll back, then re-apply the bypass (SET LOCAL
                    # is discarded by the rollback).
                    await db.rollback()
                    await rls.set_bypass_rls(db, True)
                    continue
            backend = backend_cache[owner_id]
            if backend is None:
                # Graph disabled for this owner — expected, not an error.
                logger.info(
                    "reconcile_graph_edges.graph_disabled",
                    extra={
                        "user_id": str(owner_id),
                        "project_id": str(project_id),
                    },
                )
                continue

            try:
                facts_result = await db.execute(
                    text(EFFECTIVE_FACTS_SQL), {"pid": project_id, "now": now},
                )
                fact_triples = {
                    (str(row.subject_entity_id), row.predicate,
                     str(row.object_entity_id))
                    for row in facts_result.all()
                }
                entities = await backend.get_all_entities(
                    owner_id, project_id, include_merged=True,
                )
                merged_ids = {
                    str(ent["id"]) for ent in entities if ent.get("is_merged")
                }
                rels = await backend.get_all_relationships(owner_id, project_id)
            except Exception as exc:
                errors += 1
                logger.error(
                    "reconcile_graph_edges.project_scan_failed",
                    extra={
                        "user_id": str(owner_id),
                        "project_id": str(project_id),
                        "error": str(exc),
                    },
                )
                # The facts query runs on the shared session; a DB failure
                # poisons it for the rest of the tick.  Roll back and
                # re-apply the bypass (SET LOCAL is discarded by the
                # rollback).  Safe even for backend-only faults: this
                # session stages no writes (enqueues go to Redis).
                await db.rollback()
                await rls.set_bypass_rls(db, True)
                continue

            for rel in rels:
                if enqueued >= RECONCILE_BATCH_SIZE:
                    truncated = True
                    break
                scanned += 1
                rel_type = rel.get("relationship_type") or rel.get("type")
                src = rel.get("source_id")
                tgt = rel.get("target_id")
                if not src or not tgt or not rel_type:
                    skipped_empty += 1
                    continue
                if str(src) in merged_ids or str(tgt) in merged_ids:
                    skipped_merged += 1
                    continue
                if (str(src), rel_type, str(tgt)) in fact_triples:
                    continue

                edge_id = rel.get("id") or hashlib.sha256(
                    f"{owner_id}|{project_id}|{src}|{tgt}|{rel_type}".encode()
                ).hexdigest()
                try:
                    if await enqueue_reconcile_job(
                        arq_redis,
                        task="expire_graph_edges",
                        queue=queue_name,
                        dedup_id=edge_id,
                        token=f"reconcile_{edge_id[:8]}",
                        user_id=str(owner_id),
                        project_id=str(project_id),
                        source_id=str(src),
                        target_id=str(tgt),
                        relationship_type=rel_type,
                        at_time=now,
                        # Reconcile-sourced expiries have no superseding
                        # fact — carry the edge id as provenance.
                        fact_id=edge_id,
                    ):
                        enqueued += 1
                except Exception as exc:
                    errors += 1
                    logger.warning(
                        "reconcile_graph_edges.enqueue_failed",
                        extra={
                            "user_id": str(owner_id),
                            "project_id": str(project_id),
                            "source_id": str(src),
                            "target_id": str(tgt),
                            "relationship_type": rel_type,
                            "error": str(exc),
                        },
                    )

    if truncated:
        logger.warning(
            "reconcile_graph_edges.truncated_at_batch_cap",
            extra={"enqueued": enqueued, "cap": RECONCILE_BATCH_SIZE},
        )

    summary = (
        f"Enqueued {enqueued} edge expiries (from {scanned} scanned, "
        f"{skipped_empty} skipped_empty, {skipped_merged} skipped_merged, "
        f"{errors} errors)"
    )
    logger.info("reconcile_graph_edges.completed", extra={"summary": summary})
    return summary
