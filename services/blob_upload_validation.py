"""Blob upload-boundary validation and bounded reading.

Owns the upload MIME allowlist, the per-ingest batch caps, and capped
upload reading/streaming. Extracted from ``services.blob_storage_service``,
which re-exports the public names as a façade for existing callers.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence

from fastapi import UploadFile

from core.blob_storage import BlobStorage
from core.exceptions import PayloadTooLargeError, ValidationError

# ⚠️ BREAKING: svg/html/xml are rejected at the upload boundary — stored
# blobs are served back to browsers and active content (scripts, external
# entities) executes in the app origin. Only blob types the extractor
# supports AND that are inert when rendered are accepted.
_ALLOWED_UPLOAD_MIME_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
        "image/png",
        "image/jpeg",
        "text/plain",
    }
)

_DENIED_UPLOAD_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/svg+xml",
        "text/html",
        "application/xhtml+xml",
        "text/xml",
        "application/xml",
    }
)
"""Active-content types — never stored, even though some parse as text."""

MAX_BLOB_FILES = 10
"""Max files per ingest — mirrors the dashboard playground cap."""

MAX_BLOB_TOTAL_BYTES = 200 * 1024 * 1024
"""Max combined upload bytes per ingest — mirrors the dashboard cap."""

_UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB


def _normalize_upload_mime(mime_type: str) -> str:
    """Strip MIME parameters and lowercase for matching and storage.

    Clients may send ``"TEXT/PDF; charset=binary"`` — the allowlist and the
    stored S3 ContentType / DB value must agree on the bare lowercase type.

    Args:
        mime_type: Raw content type from metadata or the upload.

    Returns:
        The bare lowercase media type (e.g. ``application/pdf``).
    """
    return mime_type.split(";")[0].strip().lower()


def _is_allowed_upload_mime(mime_type: str) -> bool:
    """Return whether a MIME type is accepted at the blob upload boundary.

    Args:
        mime_type: Normalized (parameter-stripped, lowercase) content type.

    Returns:
        ``True`` if ``extract_blob_text`` supports the type.
    """
    if mime_type in _DENIED_UPLOAD_MIME_TYPES or mime_type.endswith("+xml"):
        return False
    return mime_type in _ALLOWED_UPLOAD_MIME_TYPES


def _measure_spooled_size(upload: UploadFile) -> int:
    """Return the size of an upload without consuming its stream.

    Runs in a worker thread — a disk-spooled temp file seek must not block
    the event loop.  The position is reset to 0 so downstream reads start
    from the beginning.
    """
    upload.file.seek(0, 2)
    size = upload.file.tell()
    upload.file.seek(0)
    return size


async def validate_upload_batch(blobs: Sequence[UploadFile]) -> None:
    """Validate an uploaded file batch against the ingest boundary caps.

    Enforces the per-ingest file-count and total-bytes caps and the
    upload MIME allowlist before any bytes are read, sanitizing each
    client-supplied filename in place.  Checks run sequentially so the
    first violation encountered is the one reported.

    Args:
        blobs: Uploaded files from the multipart request, in order.

    Returns:
        None — valid batches return implicitly; ``blob.filename`` is
        sanitized in place as a side effect.

    Raises:
        PayloadTooLargeError: If the file count or combined size exceeds
            the per-ingest caps.
        ValidationError: If a file's MIME type is not on the upload
            allowlist.
    """
    # Server-side upload caps (mirror the dashboard playground constants):
    # per-file 50MB is enforced again in upload_blobs via read_upload_bounded.
    if len(blobs) > MAX_BLOB_FILES:
        raise PayloadTooLargeError(
            f"Too many files: {len(blobs)} uploaded, "
            f"maximum is {MAX_BLOB_FILES} per ingest",
        )
    total_bytes = 0
    for blob in blobs:
        # Boundary validation before any bytes are read: reject unsupported
        # types with 422 and sanitize the client-supplied filename so
        # nothing downstream sees a path traversal or NUL byte.  Reuses
        # this module's blob-storage allowlist — never duplicated.
        blob.filename = BlobStorage.sanitize_file_name(blob.filename or "unnamed")
        mime_type = _normalize_upload_mime(
            blob.content_type or "application/octet-stream"
        )
        if not _is_allowed_upload_mime(mime_type):
            raise ValidationError(
                f"Unsupported upload MIME type {mime_type!r} "
                f"for file {blob.filename!r}",
            )
        size = blob.size
        if size is None:
            size = await asyncio.to_thread(_measure_spooled_size, blob)
        total_bytes += size
    if total_bytes > MAX_BLOB_TOTAL_BYTES:
        raise PayloadTooLargeError(
            f"Attachments total {total_bytes} bytes, exceeding the "
            f"{MAX_BLOB_TOTAL_BYTES}-byte limit per ingest",
        )


async def read_upload_bounded(
    upload_file: UploadFile | bytes,
    max_bytes: int,
    file_name: str,
) -> bytes:
    """Read an upload in 1 MiB chunks, aborting as soon as the cap is exceeded.

    Accepts pre-read bytes (fast-path) — callers that already consumed the
    one-shot ``UploadFile`` stream pass bytes to avoid a 0-byte second read.

    Args:
        upload_file: Multipart upload to read from, or pre-read bytes.
        max_bytes: Maximum allowed total size in bytes.
        file_name: Original file name, used in the error message.

    Returns:
        The complete file bytes when under *max_bytes*.

    Raises:
        PayloadTooLargeError: Once the running total exceeds *max_bytes* —
            remaining chunks are never read.
    """
    if isinstance(upload_file, bytes):
        if len(upload_file) > max_bytes:
            raise PayloadTooLargeError(
                f"Blob {file_name} exceeds limit of {max_bytes} bytes"
            )
        return upload_file
    buffer = bytearray()
    while chunk := await upload_file.read(_UPLOAD_CHUNK_BYTES):
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise PayloadTooLargeError(
                f"Blob {file_name} exceeds limit of {max_bytes} bytes"
            )
    return bytes(buffer)


async def _stream_upload_capped(
    upload_file: UploadFile,
    max_bytes: int,
    file_name: str,
    storage: BlobStorage,
    key: str,
    mime_type: str,
) -> tuple[str, int]:
    """Stream an ``UploadFile`` to S3 with incremental SHA-256 and size cap.

    Peak memory is one part, not the whole file.  Exceeding *max_bytes*
    aborts the multipart upload — no partial object is left behind.

    Args:
        upload_file: Multipart upload to stream from (one-shot stream).
        max_bytes: Maximum allowed total size in bytes.
        file_name: Original file name, used in the error message.
        storage: The S3 storage client.
        key: Destination S3 object key.
        mime_type: Content type for the stored object.

    Returns:
        Tuple of ``(sha256_hex, total_bytes)``.

    Raises:
        PayloadTooLargeError: Once the running total exceeds *max_bytes*.
        S3StorageError: If the S3 upload fails.
    """
    hasher = hashlib.sha256()
    total = 0

    async def _chunks():  # type: ignore[no-untyped-def]
        nonlocal total
        while True:
            chunk = await upload_file.read(_UPLOAD_CHUNK_BYTES)
            if not chunk:
                return
            total += len(chunk)
            if total > max_bytes:
                raise PayloadTooLargeError(
                    f"Blob {file_name} exceeds limit of {max_bytes} bytes"
                )
            hasher.update(chunk)
            yield chunk

    await storage.upload_stream(key=key, chunks=_chunks(), mime_type=mime_type)
    return hasher.hexdigest(), total
