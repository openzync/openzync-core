"""Unit tests for BlobStorageService — blob upload, delete, and validation.

All external dependencies (S3 BlobStorage, DB repository) are mocked.
FastAPI's ``UploadFile`` is replaced with a seekable, async-read fake.
"""
from __future__ import annotations

import io
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from core.blob_storage import S3StorageError
from core.exceptions import PayloadTooLargeError, ValidationError
from schemas.memory import BlobMetadata
from services.blob_storage_service import BlobStorageService

_PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
"""Default fixture content — carries real ``%PDF`` magic bytes."""

_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
"""Minimal PNG header — enough for magic-byte sniffing."""


class _FakeUploadFile:
    """Seekable ``UploadFile`` stand-in backed by ``io.BytesIO``.

    ``upload_blobs`` sniffs magic bytes with ``read(4096)``, rewinds with
    ``seek(0)`` and only then reads the payload in chunks, so ``read`` must
    behave like a real seekable stream — a fixed side_effect list cannot.

    ``read``/``seek`` stay ``AsyncMock``s so tests can still assert
    ``await_count`` / ``assert_not_awaited``.
    """

    def __init__(self, filename: str, content: bytes, content_type: str | None) -> None:
        self.filename = filename
        self.content_type = content_type
        self._buffer = io.BytesIO(content)
        self.read = AsyncMock(side_effect=self._buffer.read)
        self.seek = AsyncMock(side_effect=self._buffer.seek)

    def tell(self) -> int:
        """Return the current stream position."""
        return self._buffer.tell()


@pytest.mark.unit
class TestBlobStorageService:
    """Unit tests for ``BlobStorageService`` — upload orchestration and validation."""

    ORG_ID = UUID("00000000-0000-0000-0000-000000000001")
    PROJECT_ID = UUID("00000000-0000-0000-0000-000000000002")
    EPISODE_ID = UUID("00000000-0000-0000-0000-000000000003")
    SESSION_ID = UUID("00000000-0000-0000-0000-000000000004")
    USER_ID = UUID("00000000-0000-0000-0000-000000000005")

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _make_service(self) -> tuple[BlobStorageService, AsyncMock, AsyncMock]:
        """Create a BlobStorageService with mocked DB + blob repo."""
        mock_db = AsyncMock()
        mock_blob_repo = AsyncMock()
        service = BlobStorageService(db=mock_db, blob_repo=mock_blob_repo)
        return service, mock_db, mock_blob_repo

    def _make_upload_file(
        self, filename: str = "test.pdf", content: bytes = _PDF_BYTES,
        content_type: str | None = "application/pdf",
    ) -> _FakeUploadFile:
        """Build a seekable ``UploadFile`` stand-in.

        ``upload_blobs`` sniffs magic bytes with ``read(4096)``, rewinds
        with ``seek(0)`` and only then reads the payload in chunks — so a
        two-step ``read`` side_effect (payload, then ``b""``) cannot work.
        """
        return _FakeUploadFile(filename, content, content_type)

    def _make_storage(self, max_blob_bytes: int = 50 * 1024 * 1024) -> AsyncMock:
        """Build a mock S3 client (global backend — per-org config removed)."""
        storage = AsyncMock()
        storage.max_blob_bytes = max_blob_bytes
        return storage

    # ── upload_blobs ────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_upload_blobs_successtest_upload_blobs_success(self) -> None:
        """``upload_blobs`` uploads to S3 and batch-creates DB records."""
        service, _mock_db, mock_blob_repo = self._make_service()

        upload_file = self._make_upload_file()

        mock_blob = MagicMock()
        mock_blob.id = uuid4()
        mock_blob.file_name = "test.pdf"
        mock_blob_repo.batch_create.return_value = [mock_blob]

        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.upload_stream.return_value = "org/proj/ep/blobs/0/test.pdf"
            mock_storage.max_blob_bytes = 50 * 1024 * 1024
            mock_storage_cls.return_value = mock_storage

            result = await service.upload_blobs(
                user_id=self.ORG_ID,
                project_id=self.PROJECT_ID,
                episode_id=self.EPISODE_ID,
                session_id=self.SESSION_ID,
                created_by=self.USER_ID,
                uploaded_files=[upload_file],
                blob_metadatas=[
                    BlobMetadata(blob_id=0, mime_type="application/pdf", file_name="test.pdf"),
                ],
                storage=mock_storage,
            )

        assert len(result) == 1
        assert result[0].id == mock_blob.id
        # Prod streams UploadFiles via upload_stream (not upload).
        mock_storage.upload_stream.assert_awaited_once()
        _, kwargs = mock_storage.upload_stream.await_args
        assert kwargs["mime_type"] == "application/pdf"
        mock_blob_repo.batch_create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_upload_too_many_blobs_raises_validation_errortest_upload_too_many_blobs_raises_validation_error(self) -> None:
        """``upload_blobs`` raises ValidationError when exceeding MAX_BLOBS_PER_REQUEST."""
        service, _mock_db, _mock_blob_repo = self._make_service()

        # Create more blobs than the limit (default 50)
        metadatas = [
            BlobMetadata(blob_id=i, mime_type="text/plain", file_name=f"f{i}.txt")
            for i in range(51)
        ]

        with pytest.raises(ValidationError, match="Too many blobs"):
            await service.upload_blobs(
                user_id=self.ORG_ID,
                project_id=self.PROJECT_ID,
                episode_id=self.EPISODE_ID,
                session_id=self.SESSION_ID,
                created_by=self.USER_ID,
                uploaded_files=[],
                blob_metadatas=metadatas,
                storage=self._make_storage(),
            )

    @pytest.mark.asyncio
    async def test_upload_blob_id_out_of_range_raises_validation_errortest_upload_blob_id_out_of_range_raises_validation_error(self) -> None:
        """``upload_blobs`` raises ValidationError when blob_id indexes beyond uploaded_files."""
        service, _mock_db, _mock_blob_repo = self._make_service()

        upload_file = self._make_upload_file()

        with pytest.raises(ValidationError, match="blob_id.*out of range"):
            await service.upload_blobs(
                user_id=self.ORG_ID,
                project_id=self.PROJECT_ID,
                episode_id=self.EPISODE_ID,
                session_id=self.SESSION_ID,
                created_by=self.USER_ID,
                uploaded_files=[upload_file],  # only 1 file
                blob_metadatas=[
                    BlobMetadata(blob_id=3, mime_type="text/plain", file_name="ghost.txt"),
                ],
                storage=self._make_storage(),
            )

    @pytest.mark.asyncio
    async def test_upload_payload_too_large_raises_errortest_upload_payload_too_large_raises_error(self) -> None:
        """``upload_blobs`` raises PayloadTooLargeError when blob exceeds size limit."""
        service, _mock_db, _mock_blob_repo = self._make_service()

        # Create a 60MB blob (exceeds 50MB limit)
        big_content = _PDF_BYTES + b"x" * (51 * 1024 * 1024)
        upload_file = self._make_upload_file(content=big_content)

        async def _drain(*args: Any, **kwargs: Any) -> str:
            async for _ in kwargs["chunks"]:
                pass
            return "org/proj/ep/blobs/0/big.pdf"

        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.upload_stream.side_effect = _drain
            mock_storage.max_blob_bytes = 50 * 1024 * 1024
            mock_storage_cls.return_value = mock_storage

            with pytest.raises(PayloadTooLargeError, match="exceeds limit"):
                await service.upload_blobs(
                    user_id=self.ORG_ID,
                    project_id=self.PROJECT_ID,
                    episode_id=self.EPISODE_ID,
                    session_id=self.SESSION_ID,
                    created_by=self.USER_ID,
                    uploaded_files=[upload_file],
                    blob_metadatas=[
                        BlobMetadata(blob_id=0, mime_type="application/pdf", file_name="big.pdf"),
                    ],
                    storage=mock_storage,
                )

    @pytest.mark.asyncio
    async def test_upload_oversized_stops_reading_mid_streamtest_upload_oversized_stops_reading_mid_stream(self) -> None:
        """Chunked read aborts as soon as the cap is exceeded — rest unread."""
        service, _mock_db, _mock_blob_repo = self._make_service()

        # 3 MiB of pdf-prefixed content against a 1 MiB cap: the 4 KiB
        # sniff read plus two 1 MiB chunks bust the cap, so the final
        # third of the stream must never be pulled.
        chunk = b"x" * (1024 * 1024)
        content = _PDF_BYTES + chunk * 3
        upload_file = self._make_upload_file(content=content)

        async def _drain(*args: Any, **kwargs: Any) -> str:
            async for _ in kwargs["chunks"]:
                pass
            return "org/proj/ep/blobs/0/big.pdf"

        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.upload_stream.side_effect = _drain
            mock_storage.max_blob_bytes = 1024 * 1024
            mock_storage_cls.return_value = mock_storage

            with pytest.raises(PayloadTooLargeError, match="exceeds limit"):
                await service.upload_blobs(
                    user_id=self.ORG_ID,
                    project_id=self.PROJECT_ID,
                    episode_id=self.EPISODE_ID,
                    session_id=self.SESSION_ID,
                    created_by=self.USER_ID,
                    uploaded_files=[upload_file],
                    blob_metadatas=[
                        BlobMetadata(blob_id=0, mime_type="application/pdf", file_name="big.pdf"),
                    ],
                    storage=mock_storage,
                )

        # Mid-stream abort: the tail never leaves the upload stream.
        assert upload_file.tell() < len(content)

    @pytest.mark.asyncio
    async def test_upload_unsupported_mime_rejected_before_readtest_upload_unsupported_mime_rejected_before_read(self) -> None:
        """Disallowed declared MIME → ValidationError; payload never read."""
        service, _mock_db, mock_blob_repo = self._make_service()

        upload_file = self._make_upload_file(content_type="application/x-msdownload")

        with pytest.raises(
            ValidationError,
            match="declared 'application/x-msdownload'",
        ):
            await service.upload_blobs(
                user_id=self.ORG_ID,
                project_id=self.PROJECT_ID,
                episode_id=self.EPISODE_ID,
                session_id=self.SESSION_ID,
                created_by=self.USER_ID,
                uploaded_files=[upload_file],
                blob_metadatas=[
                    BlobMetadata(
                        blob_id=0,
                        mime_type="application/x-msdownload",
                        file_name="payload.exe",
                    ),
                ],
                storage=self._make_storage(),
            )

        # Only the 4 KiB sniff read — the payload is never streamed to S3.
        assert upload_file.read.await_count == 1
        mock_blob_repo.batch_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_normalizes_param_mime_typetest_upload_normalizes_param_mime_type(self) -> None:
        """Uppercase/param'd MIME is normalized once — S3 + DB agree on bare type."""
        service, _mock_db, mock_blob_repo = self._make_service()

        upload_file = self._make_upload_file(content_type="Application/PDF; charset=x")
        mock_blob_repo.batch_create.return_value = [MagicMock(id=uuid4())]

        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.upload_stream.return_value = "org/proj/ep/blobs/0/test.pdf"
            mock_storage.max_blob_bytes = 50 * 1024 * 1024
            mock_storage_cls.return_value = mock_storage

            await service.upload_blobs(
                user_id=self.ORG_ID,
                project_id=self.PROJECT_ID,
                episode_id=self.EPISODE_ID,
                session_id=self.SESSION_ID,
                created_by=self.USER_ID,
                uploaded_files=[upload_file],
                blob_metadatas=[
                    BlobMetadata(
                        blob_id=0,
                        mime_type="Application/PDF; charset=x",
                        file_name="test.pdf",
                    ),
                ],
                storage=mock_storage,
            )

        # S3 ContentType and DB record agree on the bare lowercase type.
        _, kwargs = mock_storage.upload_stream.await_args
        assert kwargs["mime_type"] == "application/pdf"
        stored = mock_blob_repo.batch_create.await_args.kwargs["blobs"][0]
        assert stored["mime_type"] == "application/pdf"

    @pytest.mark.asyncio
    async def test_upload_empty_blobs_returns_empty_listtest_upload_empty_blobs_returns_empty_list(self) -> None:
        """``upload_blobs`` returns empty list when no blob metadatas are provided."""
        service, _mock_db, mock_blob_repo = self._make_service()

        with patch("services.blob_storage_service.BlobStorage"):
            result = await service.upload_blobs(
                user_id=self.ORG_ID,
                project_id=self.PROJECT_ID,
                episode_id=self.EPISODE_ID,
                session_id=self.SESSION_ID,
                created_by=self.USER_ID,
                uploaded_files=[],
                blob_metadatas=[],
                storage=self._make_storage(),
            )

        assert result == []
        mock_blob_repo.batch_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_fallback_mime_typetest_upload_fallback_mime_type(self) -> None:
        """Typeless uploads are stored under the sniffed type, not octet-stream."""
        service, _mock_db, mock_blob_repo = self._make_service()

        upload_file = self._make_upload_file(
            filename="file.png", content=_PNG_BYTES, content_type=None
        )
        mock_blob_repo.batch_create.return_value = [MagicMock(id=uuid4())]

        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.max_blob_bytes = 50 * 1024 * 1024
            mock_storage.upload_stream.return_value = "org/proj/ep/blobs/0/file.png"
            mock_storage_cls.return_value = mock_storage

            result = await service.upload_blobs(
                user_id=self.ORG_ID,
                project_id=self.PROJECT_ID,
                episode_id=self.EPISODE_ID,
                session_id=self.SESSION_ID,
                created_by=self.USER_ID,
                uploaded_files=[upload_file],
                blob_metadatas=[
                    BlobMetadata(blob_id=0, mime_type="application/octet-stream", file_name="file.png"),
                ],
                storage=mock_storage,
            )

        assert len(result) == 1
        _, kwargs = mock_storage.upload_stream.await_args
        assert kwargs["mime_type"] == "image/png"
        stored = mock_blob_repo.batch_create.await_args.kwargs["blobs"][0]
        assert stored["mime_type"] == "image/png"

    # ── delete_blobs ────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_delete_blobs_deletes_from_storagetest_delete_blobs_deletes_from_storage(self) -> None:
        """``delete_blobs`` calls storage.delete for each blob record."""
        service, _mock_db, _mock_blob_repo = self._make_service()

        blob_record = MagicMock()
        blob_record.id = uuid4()
        blob_record.storage_key = "org/proj/ep/blobs/0/test.pdf"

        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.max_blob_bytes = 50 * 1024 * 1024
            mock_storage_cls.return_value = mock_storage

            await service.delete_blobs(
                blob_records=[blob_record],
                storage=mock_storage,
            )

        mock_storage.delete.assert_awaited_once_with(blob_record.storage_key)

    @pytest.mark.asyncio
    async def test_delete_blobs_empty_is_nooptest_delete_blobs_empty_is_noop(self) -> None:
        """``delete_blobs`` is a no-op when blob_records is empty."""
        service, _mock_db, _mock_blob_repo = self._make_service()

        with patch("services.blob_storage_service.BlobStorage") as mock_storage_cls:
            await service.delete_blobs(
                blob_records=[],
                storage=self._make_storage(),
            )

        mock_storage_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_blobs_s3_error_raisestest_delete_blobs_s3_error_raises(self) -> None:
        """``delete_blobs`` re-raises S3StorageError so callers can retry."""
        service, _mock_db, _mock_blob_repo = self._make_service()

        blob_record = MagicMock()
        blob_record.id = uuid4()
        blob_record.storage_key = "some/key"

        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.max_blob_bytes = 50 * 1024 * 1024
            mock_storage.delete.side_effect = S3StorageError("S3 error")
            mock_storage_cls.return_value = mock_storage

            with pytest.raises(S3StorageError, match="S3 error"):
                await service.delete_blobs(
                    blob_records=[blob_record],
                    storage=mock_storage,
                )

    # ── validate_blob_metadata_count ────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_generate_download_url_returns_urltest_generate_download_url_returns_url(self) -> None:
        """``generate_download_url`` returns a presigned URL on success."""
        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.get_presigned_url.return_value = "https://minio/test-bucket/key?X-Amz=..."
            mock_storage_cls.return_value = mock_storage

            url = await BlobStorageService.generate_download_url(
                storage_key="some/key",
                expires_in=300,
            )

        assert url == "https://minio/test-bucket/key?X-Amz=..."

    @pytest.mark.asyncio
    async def test_generate_download_url_raises_on_failuretest_generate_download_url_raises_on_failure(self) -> None:
        """``generate_download_url`` raises S3StorageError on S3 error."""
        from services import blob_storage_service as bss

        bss._presigned_url_cache.clear()
        with patch(
            "services.blob_storage_service.BlobStorage",
        ) as mock_storage_cls:
            mock_storage = AsyncMock()
            mock_storage.get_presigned_url.side_effect = S3StorageError("S3 unreachable")
            mock_storage_cls.return_value = mock_storage

            with pytest.raises(S3StorageError, match="S3 unreachable"):
                await BlobStorageService.generate_download_url(
                    storage_key="some/key",
                )
