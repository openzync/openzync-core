"""Memory ingestion and management endpoints — HTTP adapter layer only.

Provides two endpoints:
- ``POST /v1/projects/{project_id}/memory`` — ingest messages with optional
  file attachments via multipart form-data.  Returns 202 with a ``Location``
  header pointing to the job status endpoint.
- ``DELETE /v1/projects/{project_id}/memory`` — wipe all memory for a
  project (soft-delete episodes + facts). Returns 204.

Every handler is a thin adapter that:
1. Extracts input from the request (path params, headers, form fields, files).
2. Calls the service layer.
3. Returns a Pydantic response with appropriate HTTP status code.

No business logic. No database queries.
"""

from __future__ import annotations

import logging
from typing import Annotated
from uuid import UUID

import orjson
from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    Header,
    Response,
    UploadFile,
    status,
)
from pydantic import ValidationError

from core.audit import audit_action
from core.exceptions import (
    ValidationError as DomainValidationError,
)
from core.exceptions import (
    sanitize_validation_errors,
)
from dependencies.auth import require_permission
from dependencies.project_auth import require_project_membership
from dependencies.request import get_current_user_id, get_project_id
from dependencies.services import get_memory_service
from schemas.memory import (
    DeleteMemoryConfirm,
    IngestMemoryRequest,
    IngestMemoryResponse,
)
from services.blob_storage_service import validate_upload_batch
from services.idempotency_service import IdempotencyService
from services.memory_service import MemoryService

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/projects/{project_id}/memory",
    tags=["Memory"],
)

# ── POST: Ingest messages with optional blobs ────────────────────────────────


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=IngestMemoryResponse,
    summary="Ingest messages into project memory",
    description="Ingest conversation messages for a project. Messages are "
    "persisted as episodes in PostgreSQL and enrichment tasks are enqueued "
    "asynchronously.  Supports optional file attachments (images, PDFs, "
    "documents) via multipart form-data.  Returns 202 immediately with a "
    "Location header for job status tracking.",
    responses={
        202: {"description": "Accepted — messages queued for processing."},
        401: {"description": "Missing or invalid authentication."},
        403: {"description": "Not a member of this project."},
        413: {"description": "Upload exceeds message, file, count, or total caps."},
        422: {
            "description": "Validation error (e.g., empty messages list, "
            "invalid blob refs)."
        },
    },
)
@audit_action("memory.ingest", "episode", "Messages ingested")
async def ingest_messages(
    response: Response,
    data: Annotated[str, Form(description="JSON payload: IngestMemoryRequest")],
    service: Annotated[MemoryService, Depends(get_memory_service)],
    _: Annotated[None, Depends(require_project_membership)],
    _perm: Annotated[str, Depends(require_permission("project:write"))],
    user_id: Annotated[UUID, Depends(get_current_user_id)],
    project_id: Annotated[UUID, Depends(get_project_id)],
    blobs: Annotated[
        list[UploadFile],
        File(
            description="Binary file attachments; send every file part "
            "under the field name 'blobs'"
        ),
    ] = [],  # noqa: B006 — FastAPI file-list default, never mutated
    # ⚠️ BREAKING (body shape only): oversized keys now get FastAPI-default 422
    # {detail:[...]} string_too_long — core.exceptions handler strips `input`,
    # then delegates; not RFC7807 validation_error. Status unchanged.
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=255)
    ] = None,
) -> IngestMemoryResponse:
    """Ingest messages into a project's memory.

    The request must be ``multipart/form-data`` (even for text-only calls).

    Form fields:
    - ``data``: A JSON-encoded ``IngestMemoryRequest`` containing
      ``session_id`` and ``messages`` array.  Each message can optionally
      include a ``blobs`` array referencing uploaded files by index.
    - ``blobs``: Binary file parts. Send every file under the field name
      ``blobs`` (repeat the name per file); files are matched to ``blob_id``
      refs by positional index. Parts under any other field name are ignored.

    Example::

        --boundary
        Content-Disposition: form-data; name="data"
        Content-Type: application/json

        {"session_id": "abc", "messages": [{"role": "user",
            "content": "See attached", "blobs": [{"blob_id": 0,
            "mime_type": "image/png", "file_name": "shot.png"}]}]}
        --boundary
        Content-Disposition: form-data; name="blobs"; filename="shot.png"
        Content-Type: image/png

        <binary>
        --boundary--

    Returns HTTP 202 with a ``Location`` header pointing to the job status
    endpoint: ``/v1/projects/{project_id}/memory/jobs/{job_id}``.  (A replay
    that lost its content-hash claim AND its prior job id — expired dedup
    row — returns 202 with the ingest committed but no ``Location``; the
    next identical ingest replays normally with a header.)
    """
    # Parse the JSON payload from the multipart form
    try:
        payload = IngestMemoryRequest.model_validate_json(data)
    except ValidationError as exc:
        # note: sanitize strips "input" (may hold secrets) and str()s
        # ctx["error"] exception instances (not JSON serializable — would 500).
        errors = sanitize_validation_errors(exc.errors())
        raise DomainValidationError(
            "Invalid request payload",
            detail={"errors": errors},
        ) from exc

    # note: payload validation intentionally precedes upload validation —
    # joint-invalid requests surface the payload 422 first.
    await validate_upload_batch(blobs)

    # Validate blob reference integrity
    referenced_ids: set[int] = set()
    for msg in payload.messages:
        for bm in msg.blobs:
            referenced_ids.add(bm.blob_id)

    if blobs:
        # Every referenced blob must have a corresponding uploaded file
        max_allowed = len(blobs) - 1
        if any(bid > max_allowed for bid in referenced_ids):
            raise DomainValidationError(
                f"blob_id out of range: max is {max_allowed} "
                f"but referenced IDs include {referenced_ids}",
            )

        # Every uploaded file must be referenced by at least one message
        for i, _ in enumerate(blobs):
            if i not in referenced_ids:
                raise DomainValidationError(
                    f"Uploaded file blob_{i} is not referenced by any message",
                )

    # Canonical body hash — only needed when an Idempotency-Key is present.
    # The RAW form string is hashed, not the validated model: Pydantic
    # applies defaults, so two equivalent-but-differently-shaped bodies
    # would hash differently after validation and break the 409 contract.
    # The double JSON parse (validation + hashing) is intentional.
    body_hash = (
        IdempotencyService.hash_request_body(orjson.loads(data))
        if idempotency_key
        else None
    )

    result = await service.ingest(
        user_id=user_id,
        project_id=project_id,
        created_by=user_id,
        session_external_id=payload.session_id,
        messages=payload.messages,
        uploaded_blobs=blobs,
        idempotency_key=idempotency_key,
        body_hash=body_hash,
        enrichments=payload.enrichments,
    )

    # Set Location header for job status tracking
    if result.job_id is not None:
        response.headers["Location"] = (
            f"/v1/projects/{project_id}/memory/jobs/{result.job_id}"
        )

    return result


# ── DELETE: Wipe project memory ──────────────────────────────────────────────


@router.delete(
    "",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete all project memory",
    description="Soft-delete all episodes and facts for a project. Requires "
    'a JSON body ``{"confirm": "<project_id>"}`` matching the path '
    "project — any other value is rejected with 422. This is "
    "the data wipe operation — all sessions are preserved, but all message "
    "history and extracted facts are invalidated.",
    responses={
        204: {"description": "Memory deleted (no content)."},
        401: {"description": "Missing or invalid authentication."},
        403: {"description": "Not a member of this project."},
        422: {"description": "Confirm body missing or not matching the project ID."},
    },
)
@audit_action("memory.wipe", "memory", "Memory wiped")
async def delete_project_memory(
    body: Annotated[DeleteMemoryConfirm, Body(...)],
    service: Annotated[MemoryService, Depends(get_memory_service)],
    _: Annotated[None, Depends(require_project_membership)],
    _perm: Annotated[str, Depends(require_permission("project:write"))],
    actor: Annotated[UUID, Depends(get_current_user_id)],
    project_id: Annotated[UUID, Depends(get_project_id)],
) -> Response:
    """Delete all memory for a project.

    Soft-deletes all episodes (messages) and facts for the given project.
    Sessions remain intact. This operation is **not** reversible — deleted
    data is marked as inactive but preserved for a 30-day GDPR grace period
    before hard-purge. The ``confirm`` body must echo the path project ID.

    Always returns 204 (SDK contract): a partial post-commit S3 sweep is
    signaled via the ``X-Wipe-Failed: true`` response header, a loud
    ``memory.wipe_partial`` log, and the destructive-action audit entry —
    never a 200 body.
    """
    # note: explicit empty Response on the 204 — implicit None makes FastAPI
    # serialize a JSON `null` body on the 204, which uvicorn rejects and
    # rolls back the wipe in get_db teardown after 204 headers flush.
    (
        episodes_deleted,
        facts_deleted,
        blobs_deleted,
        failed,
    ) = await service.delete_project_memory(
        user_id=actor,
        project_id=project_id,
        confirm=body.confirm,
        actor_id=actor,
    )
    if failed:
        # Degraded, not fatal: rows are committed, leftovers stay
        # GC-visible via their soft-deleted blob rows for the orphan-blob
        # GC worker to retry.
        logger.warning(
            "memory.wipe_partial",
            extra={
                "user_id": str(actor),
                "project_id": str(project_id),
                "episodes_deleted": episodes_deleted,
                "facts_deleted": facts_deleted,
                "blobs_deleted": blobs_deleted,
            },
        )
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={"X-Wipe-Failed": "true"},
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
