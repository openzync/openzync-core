"""Pydantic schemas for project-scoped API key management.

Used by project settings for listing, creating, and revoking API keys
scoped to a specific project.  The raw key value is returned exactly
once at creation time.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.rbac import PROJECT_PERMISSIONS


def _normalize_project_permissions(v: list[str]) -> list[str]:
    """Validate, dedupe, and sort a project-scoped permission list.

    API keys are project-scoped (``api_keys.project_id`` NOT NULL), so
    only the ``project:*`` subset of the vocabulary is accepted.

    Args:
        v: Raw permission strings from the request.

    Returns:
        Deduplicated, sorted project permission strings.

    Raises:
        ValueError: If any string is not in ``PROJECT_PERMISSIONS``.
    """
    unknown = [p for p in v if p not in PROJECT_PERMISSIONS]
    if unknown:
        raise ValueError(
            f"Unknown permissions: {sorted(unknown)} — API keys only "
            f"accept project:* permissions."
        )
    return sorted(set(v))


class CreateApiKeyRequest(BaseModel):
    """Request body for ``POST /v1/projects/{project_id}/api-keys``.

    Permissions are project-scoped: only ``project:*`` permissions are
    accepted, and at least one is required.  The empty-list default
    seeding (``project:read`` + ``project:write``) was removed —
    ``permissions`` must now be non-empty; omitted or empty is a 422.
    """

    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable label for the new API key.",
        examples=["Production Key", "CI/CD Key"],
    )
    # ⚠️ BREAKING: ``permissions`` is now required with ``min_length=1``.
    # An omitted field or an empty list is a 422 — the old silent seeding
    # of ``project:read`` + ``project:write`` is removed (zero-fallback
    # rule).  Both ``[]`` and omission fail here at the schema boundary;
    # no DB access is needed for this check.
    permissions: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "Explicit project-scoped permission strings. At least one "
            "``project:*`` permission is required — omitted or empty is "
            "a 422 (the service no longer seeds ``project:read`` + "
            "``project:write`` defaults). Non-project permissions are "
            "rejected."
        ),
        examples=[["project:read", "project:write"]],
    )

    # ⚠️ BREAKING: API keys now accept project:* permissions only — a
    # non-project permission is a 422 instead of being silently dropped.
    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, v: list[str]) -> list[str]:
        """Reject non-project permission strings; dedupe and sort."""
        return _normalize_project_permissions(v)


class ApiKeyResponse(BaseModel):
    """Response body for a single API key.

    The ``raw_key`` field is only populated on creation and is
    ``None`` in list/get responses.
    """

    id: UUID = Field(..., description="API key UUID.")
    name: str = Field(..., description="Human-readable label.")
    prefix: str = Field(..., description="Key prefix (e.g. ``oz_live_``).")
    project_id: UUID = Field(
        ..., description="Project UUID this key is scoped to."
    )
    created_by: UUID = Field(
        ...,
        description="UUID of the owning user — the key's RLS owner, tenant "
        "scope, and request identity.",
    )
    permissions: list[str] = Field(
        ...,
        description="Permission strings.",
        examples=[["project:read", "project:write"]],
    )
    is_revoked: bool = Field(
        ..., description="Whether the key has been revoked."
    )
    last_used_at: datetime | None = Field(
        default=None, description="Last usage timestamp."
    )
    created_at: datetime = Field(
        ..., description="Key creation timestamp (UTC)."
    )
    raw_key: str | None = Field(
        default=None,
        description="Full API key string — only populated on creation.",
    )

    # note: stays on the full ALL_PERMISSIONS vocabulary — pre-migration-0050
    # API-key rows may still carry legacy non-project permissions (the 0050
    # backfill mapped the legacy `admin` scope to configuration:* / members:*),
    # so tightening this RESPONSE validator would turn a legacy row into a 500
    # response-validation error on GET/list.
    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, v: list[str]) -> list[str]:
        """Reject unknown permission strings; dedupe and sort."""
        return _normalize_project_permissions(v)

    model_config = ConfigDict(from_attributes=True)


class ApiKeyCreatedResponse(ApiKeyResponse):
    """Response for key creation — includes the raw key (shown once).

    Attributes:
        raw_key: The full API key string. **Shown only once** — not
            retrievable later.
        message: Warning to save the key.
    """

    raw_key: str = Field(
        ..., description="Full API key string — save this, it won't be shown again."
    )
    message: str = Field(
        default="Save this API key — it will not be shown again.",
        description="Warning that the key will not be retrievable later.",
    )


class ApiKeyListResponse(BaseModel):
    """Paginated response for ``GET /v1/projects/{project_id}/api-keys``."""

    data: list[ApiKeyResponse] = Field(
        ..., description="List of API keys."
    )
    total: int = Field(..., description="Total number of keys (excluding revoked).")
