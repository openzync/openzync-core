"""Entity merge dedup worker — ARQ task for weekly scheduled entity deduplication.

Detects and merges duplicate entities within an user's knowledge graph
using exact name matching and backend fuzzy string similarity.

Pipeline:
    1. Query all non-merged entities for a project via the graph backend.
    2. Exact match: group by ``LOWER(name)`` — detect entities with identical
       names (case-insensitive).
    3. Fuzzy match: ``backend.bulk_search_entities()`` — delegate fuzzy search
       to the graph backend (pg_trgm for PostgreSQL, etc.).
    4. For each duplicate cluster:
       a. Select canonical entity (most recently created).
       b. ``backend.merge_entities()`` — ONE atomic call per cluster that
          rewires relationships, deletes duplicates, and marks merged
          entities.
       c. Write an ``audit_log`` entry with before/after snapshot.
    5. 7-day recovery window: soft-delete via ``is_merged`` flag, not hard
       delete.

All raw SQL has been removed — every graph operation goes through the
``GraphBackend`` ABC.  See Wave 3c of the migration.

Bitmask:
    Does NOT set an enrichment bit — this is a data maintenance task, not
    an episode enrichment step.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select

from core.rls import release_tenant_context
from models.project import Project
from models.user import User
from workers.backend import resolve_graph_backend
from workers.tasks.base import with_retry, with_task_metrics

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from packages.graph_backend.interface import GraphBackend

logger = structlog.get_logger()

# ── Constants ──────────────────────────────────────────────────────────────────

FUZZY_SIMILARITY_THRESHOLD: float = 0.85
"""Minimum similarity score for fuzzy duplicate detection."""

MERGE_BATCH_SIZE: int = 100
"""Number of entity clusters to process in a single DB transaction."""

_BULK_SEARCH_LIMIT: int = 100
"""Maximum fuzzy-matching candidates to return per query."""


# ── Public ARQ task (decorated with retry) ─────────────────────────────────────


@with_task_metrics
@with_retry(max_retries=2, base_delay_s=5.0)
async def merge_duplicate_entities(
    ctx: dict,
    user_id: str | None = None,
) -> dict:
    """Merge duplicate entities for a user.

    Can be called:
    - Without ``user_id`` (scheduled weekly run): processes all eligible users.
    - With ``user_id`` (manual trigger): processes a single user.

    Args:
        ctx: ARQ worker context (passed to ``resolve_graph_backend``).
        user_id: Optional user UUID to process (processes all if ``None``).

    Returns:
        Dict with ``status``, ``users_processed``, ``users_failed``,
        ``clusters_merged``, ``entities_merged``,
        ``relationships_rewired``.
    """
    from core import rls
    from core.config import settings
    from core.db import get_async_session

    _engine = ctx.get("db_engine") if isinstance(ctx, dict) else None
    if _engine is None:
        from core.db import init_db_engine

        _engine = init_db_engine(
            str(settings.DATABASE_URL),
            pool_size=5,
            max_overflow=2,
        )
        _own_engine = True
    else:
        _own_engine = False
    _session_factory = ctx.get("db_session_factory") if isinstance(ctx, dict) else None
    if _session_factory is None:
        _session_factory = get_async_session(_engine)

    try:
        async with _session_factory() as db:
            try:
                # Determine which users to process
                if user_id:
                    user_ids = [uuid.UUID(user_id)]
                else:
                    # Platform-wide sweep: the user list is not
                    # tenant-scoped, so the scan runs under the RLS bypass.
                    # The bypass is transaction-scoped on purpose — end the
                    # transaction right after so the per-user work below runs
                    # under the tenant context and not under the bypass.
                    async with rls.rls_bypass(db):
                        user_ids = await _find_eligible_users(db)
                    await db.rollback()

                if not user_ids:
                    logger.info("merge_duplicates.no_eligible_users")
                    return {
                        "status": "skipped",
                        "reason": "No eligible users found",
                    }

                user_errors: list[str] = []
                total_clusters = 0
                total_merged = 0
                total_rewired = 0

                for current_user_id in user_ids:
                    # Bind the session to the user being processed before any
                    # user-scoped query — under enforced RLS an unbound session
                    # sees no rows.
                    await rls.set_user_context(db, current_user_id)
                    try:
                        clusters = await _process_user(
                            ctx,
                            db,
                            current_user_id,
                        )
                        total_clusters += clusters["clusters"]
                        total_merged += clusters["entities_merged"]
                        total_rewired += clusters["relationships_rewired"]
                    except Exception as exc:
                        logger.error(
                            "merge_duplicates.user_failed",
                            user_id=str(current_user_id),
                            error=str(exc),
                        )
                        user_errors.append(str(current_user_id))
                        # Drop the failed user's transaction so the next user
                        # starts on a clean session (an aborted transaction
                        # would reject every following statement).
                        await db.rollback()

                if user_errors and len(user_errors) == len(user_ids):
                    raise RuntimeError(
                        f"All {len(user_ids)} users failed: {', '.join(user_errors)}"
                    )

                logger.info(
                    "merge_duplicates.completed",
                    users_processed=len(user_ids),
                    users_failed=len(user_errors),
                    clusters_merged=total_clusters,
                    entities_merged=total_merged,
                    relationships_rewired=total_rewired,
                )

                return {
                    "status": "completed" if not user_errors else "partial",
                    "users_processed": len(user_ids),
                    "users_failed": len(user_errors),
                    "clusters_merged": total_clusters,
                    "entities_merged": total_merged,
                    "relationships_rewired": total_rewired,
                }
            finally:
                await release_tenant_context(db)

    finally:
        if _own_engine:
            await _engine.dispose()


# ── Private helpers ────────────────────────────────────────────────────────────


async def _find_eligible_users(db: AsyncSession) -> list[uuid.UUID]:
    """Return all user IDs for duplicate-entity processing.

    Returns ALL users — per-user backend resolution and entity-count
    filtering happens in ``_process_user`` / ``_process_project`` via
    ``backend.get_all_entities()``.  Direct PG graph-ORM queries
    are incorrect for non-Postgres backends and silently return zero
    results when entities live in SurrealDB or FalkorDB.

    Args:
        db: Database session.

    Returns:
        List of all user UUIDs.
    """
    result = await db.execute(
        select(User.id).where(
            User.is_active.is_(True),
            User.is_deleted.is_(False),
        )
    )
    return [r[0] for r in result.all()]


async def _process_user(
    ctx: dict,
    db: AsyncSession,
    user_id: uuid.UUID,
) -> dict[str, int]:
    """Run dedup logic for a single user.

    Resolves the per-user graph backend, discovers projects with graph
    data, and processes each project independently.

    Args:
        ctx: ARQ worker context (passed to ``resolve_graph_backend``).
        db: Database session.
        user_id: User UUID.

    Returns:
        Dict with ``clusters``, ``entities_merged``,
        ``relationships_rewired`` counts.
    """
    backend = await resolve_graph_backend(ctx, user_id, db)
    if backend is None:
        logger.warning(
            "merge_duplicates.graph_disabled",
            user_id=str(user_id),
        )
        return {"clusters": 0, "entities_merged": 0, "relationships_rewired": 0}

    # Discover projects for this user
    result = await db.execute(
        select(Project.id).where(
            Project.user_id == user_id,
            Project.is_archived.is_(False),
        )
    )
    project_ids = [r[0] for r in result.all()]

    if not project_ids:
        return {"clusters": 0, "entities_merged": 0, "relationships_rewired": 0}

    cluster_errors: list[str] = []
    total_clusters = 0
    total_merged = 0
    total_rewired = 0

    for project_id in project_ids:
        try:
            result_counts = await _process_project(
                db,
                backend,
                user_id,
                project_id,
            )
            total_clusters += result_counts["clusters"]
            total_merged += result_counts["entities_merged"]
            total_rewired += result_counts["relationships_rewired"]
        except Exception as exc:
            logger.error(
                "merge_duplicates.project_failed",
                user_id=str(user_id),
                project_id=str(project_id),
                error=str(exc),
            )
            cluster_errors.append(str(project_id))

    if cluster_errors and len(cluster_errors) == len(project_ids):
        raise RuntimeError(
            f"All {len(project_ids)} projects failed to merge duplicates "
            f"for user {user_id}: {', '.join(cluster_errors)}"
        )

    await db.commit()

    logger.info(
        "merge_duplicates.user_completed",
        user_id=str(user_id),
        clusters=total_clusters,
        projects_failed=len(cluster_errors),
        entities_merged=total_merged,
        relationships_rewired=total_rewired,
    )

    return {
        "clusters": total_clusters,
        "clusters_failed": len(cluster_errors),
        "entities_merged": total_merged,
        "relationships_rewired": total_rewired,
    }


async def _process_project(
    db: AsyncSession,
    backend: GraphBackend,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
) -> dict[str, int]:
    """Run dedup logic for a single project within an org.

    Args:
        db: Database session (for audit log).
        backend: Graph backend for this user.
        user_id: User UUID.
        project_id: Project UUID.

    Returns:
        Dict with ``clusters``, ``entities_merged``,
        ``relationships_rewired`` counts.
    """
    clusters = await _find_duplicate_clusters(backend, user_id, project_id)

    if not clusters:
        return {"clusters": 0, "entities_merged": 0, "relationships_rewired": 0}

    cluster_errors: list[str] = []
    total_merged = 0
    total_rewired = 0

    for cluster in clusters:
        try:
            result = await _merge_cluster(db, backend, user_id, project_id, cluster)
            total_merged += result["entities_merged"]
            total_rewired += result["relationships_rewired"]
        except Exception as exc:
            logger.error(
                "merge_duplicates.cluster_failed",
                user_id=str(user_id),
                project_id=str(project_id),
                entity_ids=[str(e["id"]) for e in cluster],
                error=str(exc),
            )
            cluster_errors.append(str(cluster[0].get("id", "unknown")))

    if cluster_errors and len(cluster_errors) == len(clusters):
        raise RuntimeError(
            f"All {len(clusters)} clusters failed to merge for project "
            f"{project_id} for user {user_id}: {', '.join(cluster_errors)}"
        )

    return {
        "clusters": len(clusters),
        "clusters_failed": len(cluster_errors),
        "entities_merged": total_merged,
        "relationships_rewired": total_rewired,
    }


async def _find_duplicate_clusters(
    backend: GraphBackend,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
) -> list[list[dict[str, Any]]]:
    """Find duplicate entity clusters using exact and fuzzy matching.

    Two-phase approach:
    1. **Exact match**: Group by ``LOWER(name)`` in Python — entities with
       identical normalized names.
    2. **Fuzzy match**: ``backend.bulk_search_entities()`` for each remaining
       entity, feeding its name as the query.

    All data comes from ``backend.get_all_entities()`` — no raw SQL.

    Args:
        backend: Graph backend for this user.
        user_id: User UUID.
        project_id: Project UUID.

    Returns:
        List of clusters, where each cluster is a list of entity dicts
        (``id``, ``name``, ``entity_type``, ``created_at``).
    """
    entities = await backend.get_all_entities(
        user_id,
        project_id,
        include_merged=False,
    )

    if len(entities) < 2:
        return []

    clusters: list[list[dict[str, Any]]] = []
    seen_ids: set[str] = set()

    # ── Phase 1: Exact name matches (case-insensitive) ──────────────────────
    name_groups: dict[str, list[dict[str, Any]]] = {}
    for entity in entities:
        name_lower = entity["name"].lower().strip()
        name_groups.setdefault(name_lower, []).append(entity)

    for _name_lower, group in name_groups.items():
        if len(group) > 1:
            clusters.append(group)
            for e in group:
                seen_ids.add(e["id"])

    # ── Phase 2: Fuzzy name matches via backend ─────────────────────────────
    remaining = [e for e in entities if e["id"] not in seen_ids]
    processed_fuzzy: set[str] = set()

    for entity in remaining:
        eid = entity["id"]
        if eid in processed_fuzzy:
            continue

        fuzzy_results = await backend.bulk_search_entities(
            user_id=user_id,
            project_id=project_id,
            query=entity["name"],
            fuzzy_threshold=FUZZY_SIMILARITY_THRESHOLD,
            limit=_BULK_SEARCH_LIMIT,
        )

        # Exclude self and entities already locked into exact-match clusters
        fuzzy_ids = [
            r["id"] for r in fuzzy_results if r["id"] != eid and r["id"] not in seen_ids
        ]

        if fuzzy_ids:
            cluster_ids = [eid] + fuzzy_ids
            cluster = [entity] + [e for e in entities if e["id"] in fuzzy_ids]
            clusters.append(cluster)
            processed_fuzzy.update(cluster_ids)
            seen_ids.update(cluster_ids)
        else:
            processed_fuzzy.add(eid)

    return clusters


async def _merge_cluster(
    db: AsyncSession,
    backend: GraphBackend,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
    cluster: list[dict[str, Any]],
) -> dict[str, int]:
    """Merge a single duplicate cluster.

    Steps:
    1. Select canonical entity (most recent ``created_at``).
    2. ``backend.merge_entities()`` — atomic rewire + dedup + soft-delete.
    3. Write ``audit_log`` entry.

    Args:
        db: Database session (for audit log).
        backend: Graph backend for this user.
        user_id: User UUID.
        project_id: Project UUID.
        cluster: List of entity dicts in this cluster (at least 2).

    Returns:
        Dict with ``entities_merged``, ``relationships_rewired`` counts.
    """
    if len(cluster) < 2:
        return {"entities_merged": 0, "relationships_rewired": 0}

    # ── 1. Select canonical entity ──────────────────────────────────────────
    canonical = _select_canonical(cluster)
    duplicate_entities = [e for e in cluster if e["id"] != canonical["id"]]

    # ── 2. Atomic merge via backend ─────────────────────────────────────────
    merge_result = await backend.merge_entities(
        user_id=user_id,
        project_id=project_id,
        canonical_id=uuid.UUID(canonical["id"]),
        merged_ids=[uuid.UUID(e["id"]) for e in duplicate_entities],
    )

    rewired_count = merge_result["rewired_count"]
    deleted_count = merge_result["deleted_count"]
    merged_count = merge_result["merged_count"]

    # ── 3. Write audit log ──────────────────────────────────────────────────
    before_snapshot = [
        {"id": e["id"], "name": e["name"], "entity_type": e["entity_type"]}
        for e in cluster
    ]
    after_snapshot = {
        "canonical_id": canonical["id"],
        "canonical_name": canonical["name"],
        "merged_ids": [e["id"] for e in duplicate_entities],
        "merged_names": [e["name"] for e in duplicate_entities],
    }

    from services.audit_log_service import AuditLogService

    audit_service = AuditLogService(db)
    await audit_service.log_action(
        user_id=user_id,
        actor_id="system",
        actor_type="system",
        action="entity.merge",
        resource_type="graph_entities",
        resource_id=canonical["id"],
        details={
            "action": "merge_duplicate_entities",
            "before": before_snapshot,
            "after": after_snapshot,
            "cluster_size": len(cluster),
            "relationships_rewired": rewired_count + deleted_count,
        },
        ip_address=None,
    )

    logger.info(
        "merge_duplicates.cluster_merged",
        user_id=str(user_id),
        project_id=str(project_id),
        canonical_id=canonical["id"],
        canonical_name=canonical["name"],
        merged_count=merged_count,
        relationships_rewired=rewired_count,
        duplicates_deleted=deleted_count,
    )

    return {
        "entities_merged": merged_count,
        "relationships_rewired": rewired_count + deleted_count,
    }


def _select_canonical(cluster: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the canonical entity from a duplicate cluster.

    Heuristic: most recently ``created_at`` wins.  This is a client-side
    choice — the actual rewire/dedup logic is handled atomically by
    ``backend.merge_entities()``.

    .. note::
        The original heuristic used relationship counts + ``updated_at``,
        but those require extra DB calls that ``get_all_entities()`` does
        not provide.  ``created_at`` is a reasonable proxy: the most recent
        entity in a duplicate cluster was likely created with the most
        complete/up-to-date information.

    Args:
        cluster: List of entity dicts in the cluster.

    Returns:
        The canonical entity dict.
    """
    if len(cluster) == 1:
        return cluster[0]

    def _sort_key(entity: dict[str, Any]) -> str:
        return entity.get("created_at") or ""

    sorted_cluster = sorted(cluster, key=_sort_key, reverse=True)
    return sorted_cluster[0]
