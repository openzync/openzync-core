"""Project wipe — GDPR soft-delete of episodes + facts with S3 sweep."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from core.exceptions import NotFoundError, ValidationError

logger = logging.getLogger(__name__)


class ProjectWipeMixin:
    """Memory-wipe operation for a project."""

    _db: Any
    _project_repo: Any
    _episode_repo: Any
    _fact_repo: Any
    _blob_repo: Any

    async def delete_project_memory(
        self,
        user_id: UUID,
        project_id: UUID,
        *,
        confirm: str,
        actor_id: UUID,
    ) -> tuple[int, int, int, bool]:
        """Soft-delete all memory (episodes + facts) for a project.

        This is the GDPR / memory-wipe operation for a project. It does
        **not** delete sessions — only the data within them. The wipe only
        proceeds when ``confirm`` exactly equals the target project ID;
        anything else is rejected before any write. A successful wipe is
        recorded as a destructive-action audit log entry.

        Args:
            user_id: The authenticated user UUID.
            project_id: The project UUID.
            confirm: Must equal ``str(project_id)`` — proves intent.
            actor_id: The authenticated user's UUID (audit attribution).

        Returns:
            Tuple of ``(episodes_deleted, facts_deleted, blobs_deleted,
            failed)`` — ``failed`` is ``True`` when the best-effort
            post-commit S3 sweep stopped early (partial S3 wipe;
            leftovers stay GC-visible via their soft-deleted blob rows
            for the orphan-blob GC worker).

        Raises:
            ValidationError: If ``confirm`` does not match ``project_id``
                (→ 422, nothing is deleted).
            NotFoundError: If the project does not exist in this
                user scope or is archived (→ 404, nothing is deleted).
                # ⚠️ BREAKING: cross-org wipes previously deleted by
                # project_id alone; they are now rejected.
                # Storage is the global backend (fail-fast Settings) — a
                # misconfigured backend fails loudly instead of silently
                # skipping the S3 sweep; leftovers stay visible to the
                # orphan-blob GC worker via the soft-deleted episodes.
                # Per-page S3 failures below stay best-effort (log + stop
                # the sweep).
        """
        if confirm != str(project_id):
            raise ValidationError(
                "confirm does not match project_id — memory wipe rejected"
            )

        # ⚠️ User gate: the wipe must not touch a project outside the
        # caller's user scope. get_by_id is user-scoped and excludes
        # archived projects, so cross-user/archived/missing all 404 here.
        project = await self._project_repo.get_by_id(user_id, project_id)
        if project is None:
            raise NotFoundError(
                message=f"Project {project_id} not found",
                detail={"project_id": str(project_id)},
            )

        # ── Soft-delete + commit FIRST ────────────────────────────────
        # The DB wipe is the source of truth and commits before any S3
        # I/O — a crash after commit leaves soft-deleted rows pointing
        # at live objects, which cleanup_orphan_blobs retries (S3 + row
        # delete). The S3 sweep below is best-effort: warn, no rollback.
        episodes_deleted = await self._episode_repo.soft_delete_by_project(
            project_id, user_id
        )
        facts_deleted = await self._fact_repo.soft_delete_by_project(
            project_id, user_id
        )
        if episodes_deleted == 0 and facts_deleted == 0:
            # Idempotent re-wipe — the project was already wiped; not an
            # error, but loud so unexpected repeats are visible.
            logger.warning(
                "memory.project_memory_rewipe_noop",
                extra={
                    "user_id": str(user_id),
                    "project_id": str(project_id),
                },
            )
        await self._db.commit()

        from core.blob_storage import BlobStorage, BlobStorageConfig
        from core.config import get_settings
        from services.blob_storage_service import BlobStorageService

        blobs_deleted = 0
        failed = False
        last_id: UUID | None = None
        # One S3 client for the whole sweep — not one per page.
        storage = BlobStorage(BlobStorageConfig.from_settings(get_settings()))
        blob_svc = BlobStorageService(self._db, self._blob_repo)
        while True:
            page = await self._blob_repo.get_by_project_after(
                project_id, last_id, limit=500
            )
            if not page:
                break
            last_id = page[-1].id
            try:
                await blob_svc.delete_blobs(page, storage=storage)
            except Exception:
                logger.warning(
                    "memory.wipe_blob_delete_failed",
                    extra={
                        "user_id": str(user_id),
                        "project_id": str(project_id),
                        "page_size": len(page),
                        "blobs_deleted": blobs_deleted,
                    },
                    exc_info=True,
                )
                failed = True
                break
            blobs_deleted += len(page)

        logger.info(
            "memory.project_memory_deleted",
            extra={
                "project_id": str(project_id),
                "user_id": str(user_id),
                "episodes_deleted": episodes_deleted,
                "facts_deleted": facts_deleted,
                "blobs_deleted": blobs_deleted,
                "failed": failed,
            },
        )

        from services.audit_log_service import AuditLogService

        await AuditLogService(self._db).log_action(
            user_id=user_id,
            actor_id=str(actor_id),
            actor_type="user",
            action="memory.wipe",
            resource_type="memory",
            resource_id=str(project_id),
            details={
                "project_id": str(project_id),
                "confirm": "matched",
                "timestamp": datetime.now(UTC).isoformat(),
                "episodes_deleted": episodes_deleted,
                "facts_deleted": facts_deleted,
                "blobs_deleted": blobs_deleted,
                "failed": failed,
            },
        )

        return episodes_deleted, facts_deleted, blobs_deleted, failed
