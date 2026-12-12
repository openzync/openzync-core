"""Ingest orchestration — the primary entry point for persisting memory.

Steps (see :meth:`IngestMixin.ingest`): idempotency → session resolve →
atomic dedup claim → episode build/PII/lock/insert → blob upload →
commit → post-commit fan-out. Step implementations live in the sibling
mixins; this module only sequences them and owns the transaction boundary.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from uuid import UUID

from core.exceptions import NotFoundError, ValidationError
from schemas.memory import IngestMemoryResponse, Message

if TYPE_CHECKING:
    from fastapi import UploadFile

    from models.session import Session

logger = logging.getLogger(__name__)


class IngestMixin:
    """Ingest orchestration plus session resolution."""

    _db: Any
    _redis: Any
    _webhook_service: Any
    _idem: Any
    _session_repo: Any
    _project_repo: Any

    async def ingest(
        self,
        user_id: UUID,
        project_id: UUID,
        created_by: UUID,
        session_external_id: str,
        messages: list[Message],
        uploaded_blobs: list[UploadFile] | None = None,
        idempotency_key: str | None = None,
        body_hash: str | None = None,
        enrichments: dict[str, bool] | None = None,
    ) -> IngestMemoryResponse:
        """Ingest messages into a project's memory.

        Flow:
        1. Reject archived/missing projects (404, before any state).
        2. Resolve the effective enrichment toggles
           (org < per-ingest param, all-ON by default) — 422
           on unknown keys or non-boolean values, before any state.
        3. Idempotency check (Redis) — replay or 409 on key reuse.
        4. Resolve the session (never auto-created).
        5. Atomically claim the batch (Redis Lua + ``ingest_dedup``
           UNIQUE backstop) — losers replay the winner.
        6. Build episode dicts, PII-redact (fail-closed, BEFORE the
           lock), lock the session row, assign sequences, batch-insert.
        7. Upload blobs + persist blob rows (same transaction;
           pre-commit failures compensate S3 inline).
        8. Commit — workers can now see episodes + blobs.
        9. Post-commit: enqueue ARQ tasks + blob extraction, store the
           idempotency key, purge context cache, emit webhooks
           (all best-effort — never fail a committed ingest).

        Args:
            user_id: The authenticated user UUID.
            project_id: The project UUID for scoping.
            created_by: The authenticated user's UUID (attribution).
            session_external_id: The session external ID. The session must
                already exist — it is never auto-created.
            messages: List of validated message objects.
            uploaded_blobs: Optional uploaded files from a multipart
                request, indexed by ``BlobMetadata.blob_id``.
            idempotency_key: Optional ``Idempotency-Key`` header value.
            body_hash: Optional SHA-256 of the canonical request body,
                pre-computed by the router when ``idempotency_key`` is set.
            enrichments: Optional per-ingest enrichment toggles (highest
                precedence — overrides the org/platform config; no system
                layer is applied at ingest).

        Returns:
            An ``IngestMemoryResponse`` with job_id, episode_count,
            and blob_count.

        Raises:
            ConflictError: Key reused with a different body, or a lost
                sequence-number race (retry the request).
            NotFoundError: Project missing/archived, or session unknown.
            PIIUnavailableError: PII policy fetch/redaction failed (503).
            ExternalServiceError: Blob storage config unreadable (502).
            ValidationError: Unknown enrichment keys, non-boolean
                toggle values, or blob reference integrity failures
                (out-of-range ``blob_id`` / unreferenced upload) (422).
        """
        # Blob reference integrity — pure pre-state validation at the single
        # entry point, before any project/DB/Redis state is touched.
        uploaded = uploaded_blobs or []
        referenced_ids: set[int] = set()
        for msg in messages:
            for meta in msg.blobs:
                if meta.blob_id >= len(uploaded):
                    raise ValidationError(
                        f"blob_id {meta.blob_id} out of range: "
                        f"only {len(uploaded)} files uploaded"
                    )
                referenced_ids.add(meta.blob_id)
        for i in range(len(uploaded)):
            if i not in referenced_ids:
                raise ValidationError(
                    f"Uploaded file blob_{i} is not referenced by any message"
                )

        # ── Step 0: Block ingests to archived projects ───────────────────
        project = await self._project_repo.get_by_id(user_id, project_id)
        if project is None:
            raise NotFoundError(
                message=f"Project {project_id} not found",
                detail={"project_id": str(project_id)},
            )

        # ── Step 0b: Resolve enrichment toggles ─────────────────────────
        # No system layer at ingest: org stored override < per-ingest param,
        # unset keys all-ON. Unknown keys/non-bool toggles 422 before any
        # state (never claims/inserts/enqueues); one platform-config read
        # shared by toggles + gate.
        from core.platform_config import get_platform_config

        user_cfg = await get_platform_config(user_id, redis=self._redis, db=self._db)

        from core.enrichment_config import (
            GATE_DEFAULT_MODEL,
            GATE_DEFAULT_THRESHOLD,
            EnrichmentGateConfig,
            resolve_enrichment,
        )

        effective_enrichments = resolve_enrichment(
            None, user_cfg.enrichment, enrichments
        )
        gate = user_cfg.enrichment_gate
        enrichment_gate: EnrichmentGateConfig = {
            "enabled": gate.enabled if gate is not None else False,
            "threshold": gate.threshold if gate is not None else GATE_DEFAULT_THRESHOLD,
            "model": GATE_DEFAULT_MODEL,
        }

        # ── Steps 1–2: Idempotency check + session resolve ───────────────
        if idempotency_key is not None:
            replay = await self._check_idempotency_key(
                idempotency_key, body_hash or "", user_id, project_id
            )
            if replay is not None:
                return replay
        session = await self._resolve_session(
            user_id=user_id,
            project_id=project_id,
            session_external_id=session_external_id,
        )
        session_id = session.id
        logger.debug(
            "memory.session_resolved",
            extra={
                "session_id": str(session_id),
                "external_id": session.external_id,
                "project_id": str(project_id),
                "created_by": str(created_by),
            },
        )

        # ── Steps 3–4: Canonical msgs + atomic claim ─────────────────────
        msgs = [m.model_dump() for m in messages]
        job_id, replay = await self._claim_batch(
            user_id, created_by, session_id, msgs, project_id
        )
        if replay is not None:
            return replay

        # A won claim is held from here on — any failure below must
        # release it (fail-open) so a retry re-claims instead of
        # replaying this attempt's job_id. The ingest_dedup row stays
        # the arbiter either way.
        # ``uploaded_keys`` tracks S3 objects written by this attempt so a
        # pre-commit failure can compensate them (see except handlers).
        uploaded_keys: list[str] = []
        try:
            # ── Step 5: Build dicts, redact, lock + insert ───────────────
            episode_dicts = [
                {
                    "role": msg.role,
                    "content": msg.content,
                    "metadata": msg.metadata,
                    "created_at": msg.created_at,
                }
                for msg in messages
            ]
            await self._redact_episodes(user_id, episode_dicts, job_id)
            episodes = await self._lock_and_insert(
                user_id, project_id, session_id, created_by, episode_dicts
            )

            # ── Step 6: Blobs (same transaction) ─────────────────────────
            blob_count = 0
            blob_records: list[Any] = []
            if uploaded_blobs:
                blob_count, blob_records = await self._process_blobs(
                    user_id=user_id,
                    project_id=project_id,
                    episodes=episodes,
                    messages=messages,
                    uploaded_blobs=uploaded_blobs,
                )
                uploaded_keys = [b.storage_key for b in blob_records if b.storage_key]

            # ── Commit so workers see episodes + blobs before tasks ──────
            # The error-handling block ends HERE. Everything below runs
            # post-commit: failures must never roll back, compensate blob
            # files, or release the content-hash claim for committed rows.
            await self._db.commit()
        except asyncio.CancelledError:
            await self._db.rollback()
            await self._compensate_blob_uploads(user_id, uploaded_keys)
            await self._idem.release_content_hash(str(user_id), str(session_id), msgs)
            raise
        except Exception:
            await self._db.rollback()
            await self._compensate_blob_uploads(user_id, uploaded_keys)
            await self._idem.release_content_hash(str(user_id), str(session_id), msgs)
            raise

        # ── Steps 7–8: Post-commit fan-out (best-effort) ─────────────────
        return await self._finalize_ingest(
            job_id=job_id,
            user_id=user_id,
            project_id=project_id,
            session_id=session_id,
            episodes=episodes,
            blob_records=blob_records,
            blob_count=blob_count,
            idempotency_key=idempotency_key,
            body_hash=body_hash,
            enrichments=effective_enrichments,
            enrichment_gate=enrichment_gate,
        )

    async def _resolve_session(
        self,
        user_id: UUID,
        project_id: UUID,
        session_external_id: str,
    ) -> Session:
        """Resolve an existing session by its external ID.

        Look up the existing session and raise ``NotFoundError`` if it
        does not exist.  Sessions are NOT auto-created from arbitrary
        IDs — the SDK must call ``POST /sessions`` first.

        Args:
            user_id: The user UUID.
            project_id: The project UUID.
            session_external_id: The caller-defined session identifier.

        Returns:
            A ``Session`` ORM instance.

        Raises:
            NotFoundError: If no session with the given identifier exists.
        """
        # Try by external_id first (the canonical lookup).
        session = await self._session_repo.get_by_external_id(
            user_id=user_id,
            project_id=project_id,
            external_id=session_external_id,
        )
        if session is None:
            # Fallback: try resolving as a raw UUID — the caller may
            # have passed the session's internal UUID rather than its
            # user-facing external_id.
            with suppress(ValueError):
                session = await self._session_repo.get_by_uuid(
                    user_id=user_id,
                    session_id=UUID(session_external_id),
                    project_id=project_id,
                )
        if session is None:
            raise NotFoundError(
                f"Session '{session_external_id}' not found in project {project_id}"
            )
        return session
