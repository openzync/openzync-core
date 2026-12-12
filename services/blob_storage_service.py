"""Blob storage orchestration — upload, download, delete, text extraction.

Sits between ``MemoryService`` (business logic) and ``BlobStorage`` (S3 client).
Handles org config resolution, blob-key construction, file validation,
and DB record creation.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog
from fastapi import UploadFile

from core.blob_storage import BlobStorage, BlobStorageConfig, S3StorageError
from core.config import get_settings
from core.exceptions import ValidationError
from services.blob_upload_validation import (
    MAX_BLOB_FILES,
    MAX_BLOB_TOTAL_BYTES,
    _is_allowed_upload_mime,
    _normalize_upload_mime,
    _stream_upload_capped,
    read_upload_bounded,
    validate_upload_batch,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from models.episode_blob import EpisodeBlob
    from repositories.episode_blob_repository import EpisodeBlobRepository
    from schemas.memory import BlobMetadata

logger = structlog.get_logger(__name__)

__all__ = [
    "MAX_BLOB_FILES",
    "MAX_BLOB_TOTAL_BYTES",
    "BlobStorageService",
    "read_upload_bounded",
    "validate_upload_batch",
]

_PRESIGNED_URL_TTL_SEC = 300
"""Cache TTL for presigned download URLs — matches the default expires_in."""

_PRESIGNED_URL_CACHE_MAX = 1024
"""Cap on cached presigned URLs; overflow purges expired entries only."""

_presigned_url_cache: dict[tuple[str, str, str, int], tuple[str, float]] = {}
"""In-memory presigned-URL cache.

Keyed by ``(endpoint, bucket, key, expires_in)`` → ``(url, cached_at)``.
Presigned URLs are pure signer output (no revocation on regenerate), so
caching them for their own TTL is safe — context assembly calls this once
per blob per request and would otherwise re-sign every time.
Per-process only: each worker/replica signs independently (harmless
redundant signer calls, no revocation semantics, 300s signer output only).
"""


class BlobStorageService:
    """Orchestrates blob upload with S3 storage and DB record creation.

    Usage::

        service = BlobStorageService(db, blob_repo)
        blob_records = await service.upload_blobs(
            user_id=...,
            project_id=...,
            episode_id=...,
            uploaded_files=[UploadFile(...), ...],
            blob_metadatas=[BlobMetadata(...), ...],
        )
    """

    def __init__(
        self,
        db: AsyncSession,
        blob_repo: EpisodeBlobRepository,
    ) -> None:
        self._db = db
        self._blob_repo = blob_repo

    # ── Upload ──────────────────────────────────────────────────────────────

    async def upload_blobs(
        self,
        user_id: UUID,
        project_id: UUID,
        episode_id: UUID,
        uploaded_files: Sequence[UploadFile | bytes],
        blob_metadatas: Sequence[BlobMetadata],
        storage: BlobStorage | None = None,
    ) -> list[EpisodeBlob]:
        """Upload blobs to S3 and persist metadata in the DB.

        Reads file bytes, hashes them (SHA-256), uploads to S3, then
        batch-inserts metadata records.  If any single upload fails the
        entire operation is aborted — no partial DB records are created.

        Args:
            user_id: User UUID used for S3 key scoping.
            project_id: Project UUID used for S3 key scoping.
            episode_id: Episode UUID these blobs belong to.
            uploaded_files: The ``UploadFile`` objects from the multipart
                request, or pre-read bytes (one entry per file — bytes
                avoid re-reading the one-shot upload stream).
            blob_metadatas: List of dicts with ``blob_id``, ``file_name``,
                ``mime_type`` keys from the request's ``BlobMetadata``
                schemas.  The ``blob_id`` indexes into ``uploaded_files``.
            storage: Pre-built S3 client (batch callers build one per
                ingest, not per episode).  Built from the global
                ``Settings`` when omitted.

        Returns:
            List of created ``EpisodeBlob`` ORM instances.

        Raises:
            ValidationError: If blob metadata references are out of range, the
                total blob count exceeds ``MAX_BLOBS_PER_REQUEST``, or a
                blob's MIME type is not in the allowlist.
            PayloadTooLargeError: If any blob exceeds the size limit.
            S3StorageError: If the S3 upload fails.
        """
        # Reuse the caller's client when provided (batch callers build one
        # per ingest, not per episode) — otherwise build from the global
        # Settings (fail-fast at startup, never per-user).
        if storage is None:
            storage = BlobStorage(BlobStorageConfig.from_settings(get_settings()))
        max_bytes = storage.max_blob_bytes
        settings = get_settings()

        if len(blob_metadatas) > settings.MAX_BLOBS_PER_REQUEST:
            raise ValidationError(
                f"Too many blobs: {len(blob_metadatas)} exceeds "
                f"limit of {settings.MAX_BLOBS_PER_REQUEST}"
            )

        blob_dicts: list[dict[str, Any]] = []

        for meta in blob_metadatas:
            if meta.blob_id >= len(uploaded_files):
                raise ValidationError(
                    f"blob_id {meta.blob_id} out of range: "
                    f"only {len(uploaded_files)} files uploaded"
                )

            upload_file = uploaded_files[meta.blob_id]
            if isinstance(upload_file, bytes):
                file_name = meta.file_name or "unnamed"
                fallback_mime = "application/octet-stream"
            else:
                file_name = meta.file_name or upload_file.filename or "unnamed"
                fallback_mime = upload_file.content_type or "application/octet-stream"
            # Single normalized value — drives the allowlist check, the S3
            # ContentType, and the DB record so they can never disagree.
            mime_type = _normalize_upload_mime(meta.mime_type or fallback_mime)
            # Reject before reading any bytes — unsupported types never
            # reach S3 or the extraction queue.
            if not _is_allowed_upload_mime(mime_type):
                raise ValidationError(
                    f"Unsupported MIME type {mime_type!r} for blob {file_name}"
                )

            blob_index = meta.blob_id  # use blob_id as index

            key = storage.build_key(
                user_id=str(user_id),
                project_id=str(project_id),
                episode_id=str(episode_id),
                blob_index=blob_index,
                file_name=file_name,
            )

            if isinstance(upload_file, bytes):
                data = await read_upload_bounded(upload_file, max_bytes, file_name)
                content_hash = hashlib.sha256(data).hexdigest()
                await storage.upload(
                    key=key,
                    data=data,
                    mime_type=mime_type,
                )
                file_size = len(data)
            else:
                # One-shot stream — peak memory is one part, not the file.
                content_hash, file_size = await _stream_upload_capped(
                    upload_file, max_bytes, file_name, storage, key, mime_type
                )

            blob_dicts.append(
                {
                    "id": str(uuid.uuid4()),
                    "storage_backend": "s3",
                    "storage_key": key,
                    "file_name": file_name,
                    "mime_type": mime_type,
                    "file_size": file_size,
                    "content_hash": content_hash,
                    "width": None,  # TODO(me): detect image dimensions in phase 2
                    "height": None,
                    "blob_index": blob_index,
                }
            )

        if not blob_dicts:
            return []

        return await self._blob_repo.batch_create(
            episode_id=episode_id,
            blobs=blob_dicts,
        )

    # ── Delete ────────────────────────────────────────────────────────────────

    async def delete_blobs(
        self,
        blob_records: Sequence[EpisodeBlob],
        storage: BlobStorage | None = None,
    ) -> None:
        """Delete blobs from S3 storage.

        Fail-loud: an S3 failure raises ``S3StorageError`` so callers can
        retry instead of silently leaking objects (or deleting DB rows
        for bytes that still exist).

        Args:
            blob_records: List of EpisodeBlob ORM instances to delete.
            storage: Pre-built S3 client (batch callers build one per
                sweep, not per page).  Built from the global
                ``Settings`` when omitted.

        Raises:
            S3StorageError: If any S3 delete fails.
        """
        if not blob_records:
            return

        if storage is None:
            storage = BlobStorage(BlobStorageConfig.from_settings(get_settings()))

        # Bound concurrency: one S3 delete per blob, max 10 in flight —
        # an episode with hundreds of blobs must not fan out unbounded
        # connections. Fail-loud is preserved: the first S3StorageError
        # propagates so callers keep DB rows for retry instead of
        # leaking objects.
        _delete_semaphore = asyncio.Semaphore(10)

        async def _delete_one(blob: EpisodeBlob) -> None:
            async with _delete_semaphore:
                await storage.delete(blob.storage_key)

        try:
            await asyncio.gather(*(_delete_one(b) for b in blob_records))
        except S3StorageError:
            logger.warning(
                "blob_storage_service.delete_failed",
                blob_count=len(blob_records),
            )
            raise
        logger.info(
            "blob_storage_service.delete_success",
            blob_count=len(blob_records),
        )

    # ── Presigned URL ───────────────────────────────────────────────────────

    @staticmethod
    async def generate_download_url(
        storage_key: str,
        expires_in: int = 300,
    ) -> str:
        """Generate a presigned download URL for a blob (cached).

        Results are cached in-memory keyed by
        ``(endpoint, bucket, key, expires_in)`` for
        ``min(expires_in, 300)`` seconds — a cached URL is never served
        past its own signature expiry. Context assembly fans this out once
        per blob per request, so the cache turns repeat views of the same
        episode into zero S3 signer calls.

        Args:
            storage_key: S3 object key.
            expires_in: URL TTL in seconds (default 5 minutes).

        Returns:
            The presigned URL string.

        Raises:
            S3StorageError: If URL generation fails — propagated to the
                caller so the failure is loud and alertable (no silent
                ``None`` that callers could mistake for success).
        """
        settings = get_settings()
        cache_key = (
            settings.S3_ENDPOINT_URL,
            settings.S3_BUCKET_NAME,
            storage_key,
            expires_in,
        )
        now = time.monotonic()
        if (hit := _presigned_url_cache.get(cache_key)) is not None:
            url, cached_at = hit
            if now - cached_at < min(expires_in, _PRESIGNED_URL_TTL_SEC):
                return url
        if len(_presigned_url_cache) >= _PRESIGNED_URL_CACHE_MAX:
            # shortcut: purge expired entries only (amortized — runs on
            # overflow, not per call); a full cache of live entries simply
            # skips caching until entries age out.
            for k, (_, ts) in list(_presigned_url_cache.items()):
                if now - ts >= min(k[3], _PRESIGNED_URL_TTL_SEC):
                    del _presigned_url_cache[k]
        storage = BlobStorage(BlobStorageConfig.from_settings(settings))
        url = await storage.get_presigned_url(storage_key, expires_in=expires_in)
        _presigned_url_cache[cache_key] = (url, now)
        return url
