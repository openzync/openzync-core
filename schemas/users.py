"""Pydantic schemas for the User domain.

All request/response models for user CRUD endpoints live here.
Response models use ``from_attributes = True`` for ORM-to-schema conversion.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.rbac import ALL_PERMISSIONS


def _normalize_permissions(v: list[str]) -> list[str]:
    """Validate, dedupe, and sort a permission list (fail-closed).

    Args:
        v: Raw permission strings from the request/ORM.

    Returns:
        Deduplicated, sorted permission strings.

    Raises:
        ValueError: If any string is not in ``ALL_PERMISSIONS``.
    """
    unknown = [p for p in v if p not in ALL_PERMISSIONS]
    if unknown:
        raise ValueError(f"Unknown permissions: {sorted(unknown)}")
    return sorted(set(v))


class CreateUserRequest(BaseModel):
    """Request body for ``POST /v1/users``.

    Attributes:
        external_id: Caller-defined unique user identifier. Must be unique
            within the user's scope.
        name: Optional human-readable display name.
        email: Optional email address (validated to contain ``@``).
        metadata: Arbitrary JSON metadata for the user. Deep-merged on update.
        role: Dashboard role — always ``member`` (``admin`` promotion is
            frozen; the schema rejects ``admin`` with 422). Default ``member``.
    """

    external_id: str = Field(
        ...,
        description="Caller-defined unique user identifier. Must be unique within the user's scope.",
        min_length=1,
        max_length=255,
        examples=["user_abc123", "alice@example.com", "usr_8f3a2c"],
    )
    name: str | None = Field(
        default=None,
        description="Human-readable display name for the user.",
        max_length=512,
        examples=["Alice Johnson"],
    )
    email: str | None = Field(
        default=None,
        description="Email address for the user.",
        max_length=320,
        examples=["alice@example.com"],
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary JSON metadata for the user. Deep-merged on update.",
        examples=[{"plan": "pro", "region": "us-east", "onboarded_at": "2026-01-15"}],
    )
    # ⚠️ BREAKING: ``admin`` rejected at schema — promotion is frozen,
    # grant permissions instead. POST /v1/users {role: "admin"} → 422.
    role: Literal["member"] = Field(
        default="member",
        description="Dashboard role — always 'member'. 'admin' is rejected with 422.",
        examples=["member"],
    )
    permissions: list[str] = Field(
        default_factory=list,
        description=(
            "Explicit permission strings. Empty = wildcard via role "
            "(admin) or no permissions (member). Member defaults are "
            "seeded by the service layer, not here."
        ),
        examples=[["project:read", "project:write"]],
    )

    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, v: list[str]) -> list[str]:
        """Reject unknown permission strings; dedupe and sort."""
        return _normalize_permissions(v)

    @field_validator("email")
    @classmethod
    def validate_email_format(cls, v: str | None) -> str | None:
        """Validate that email contains an ``@`` sign if provided."""
        if v is not None and "@" not in v:
            raise ValueError("Email must contain '@'")
        return v

    @field_validator("external_id")
    @classmethod
    def validate_external_id(cls, v: str) -> str:
        """Validate external_id does not exceed 255 bytes when UTF-8 encoded."""
        if len(v.encode("utf-8")) > 255:
            raise ValueError("external_id exceeds 255 bytes when encoded as UTF-8")
        return v.strip()


class UpdateUserRequest(BaseModel):
    """Request body for ``PATCH /v1/users/{user_id}``.

    All fields are optional. Only provided fields are updated.
    ``metadata`` is **deep-merged** into existing metadata, not replaced.

    Attributes:
        name: New display name. Set to ``null`` to clear.
        email: New email address. Set to ``null`` to clear.
        metadata: Metadata keys to merge into existing metadata.
            Set a key to ``null`` to remove it. Does **not** replace the
            full metadata dict.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        default=None,
        description="New display name. Set to null to clear.",
        max_length=512,
    )
    email: str | None = Field(
        default=None,
        description="New email address. Set to null to clear.",
        max_length=320,
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Metadata keys to merge into existing metadata. "
            "Set a key to null to remove it. Does NOT replace the full metadata dict."
        ),
    )
    # ⚠️ BREAKING: ``role`` field removed — role changes are disabled
    # (the service raises 422 for any ``role`` key); grant ``permissions``
    # instead.
    permissions: list[str] | None = Field(
        default=None,
        description=(
            "Explicit permission strings to replace the current set. "
            "Absent = no change. Empty list = no permissions (member) or "
            "wildcard (admin)."
        ),
        examples=[["project:read", "project:write"]],
    )

    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, v: list[str] | None) -> list[str] | None:
        """Reject unknown permission strings; dedupe and sort."""
        if v is None:
            return None
        return _normalize_permissions(v)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str | None) -> str | None:
        """Validate that email contains an ``@`` sign if provided."""
        if v is not None and "@" not in v:
            raise ValueError("Email must contain '@'")
        return v


class UserResponse(BaseModel):
    """Response body for single-user endpoints.

    Attributes:
        id: Internal OpenZync user UUID.
        external_id: Caller-defined user identifier.
        name: Display name.
        email: Email address.
        metadata: User metadata JSON.
        role: Dashboard role — ``admin`` or ``member`` (from the
            ``users.role`` column).
        user_id: Owner user UUID (self in the user-owned model).
        created_at: User creation timestamp (UTC).
        updated_at: Last update timestamp (UTC).
        is_deleted: Soft-delete flag. ``True`` during the 30-day GDPR grace period.
        invited_by_id: UUID of the user who invited this user via the
            invite flow, or ``None`` for self-registered / root /
            pre-existing users.
    """

    id: UUID = Field(..., description="Internal OpenZync user UUID.")
    external_id: str = Field(..., description="Caller-defined user identifier.")
    name: str | None = Field(default=None, description="Display name.")
    email: str | None = Field(default=None, description="Email address.")
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="User metadata JSON.",
    )
    role: str = Field(
        default="member",
        description="Dashboard role — 'admin' or 'member'.",
        examples=["member"],
    )
    permissions: list[str] = Field(
        default_factory=list,
        description=(
            "Explicit permission strings. Empty = wildcard via role "
            "(admin)."
        ),
        examples=[["project:read", "project:write"]],
    )
    user_id: UUID = Field(..., description="Owner user UUID (self-ID).")
    created_at: datetime = Field(..., description="User creation timestamp (UTC).")
    updated_at: datetime = Field(..., description="Last update timestamp (UTC).")
    is_deleted: bool = Field(
        default=False,
        description="Soft-delete flag. True during the 30-day GDPR grace period.",
    )
    is_pending_invite: bool = Field(
        default=False,
        description=(
            "True while the user has a pending admin invite "
            "(``invite_token_hash`` is not NULL) — the user cannot log in "
            "until the invite is accepted."
        ),
    )
    invited_by_id: UUID | None = Field(
        default=None,
        description=(
            "UUID of the user who invited this user via the invite flow. "
            "Null for self-registered, root, and pre-existing users."
        ),
    )

    @field_validator("permissions")
    @classmethod
    def validate_permissions(cls, v: list[str]) -> list[str]:
        """Reject unknown permission strings; dedupe and sort."""
        return _normalize_permissions(v)

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class UserResponseWithStats(UserResponse):
    """Extended user response with aggregate statistics.

    Inherits all fields from :class:`UserResponse` and adds summary
    counts for ingested messages, extracted facts, and sessions.

    Attributes:
        message_count: Total number of ingested messages (episodes).
        fact_count: Total number of extracted facts for this user.
        session_count: Total number of sessions (including closed).
        invited_by_name: Display name of the inviting user, resolved on
            the detail read.  ``None`` when the inviter row is missing
            or has no name.
        invited_by_email: Email of the inviting user, resolved on the
            detail read.  Independently of ``invited_by_name``:
            ``None`` when the inviter row is missing or has no email.
    """

    message_count: int = Field(
        default=0,
        description="Total number of ingested messages (episodes).",
    )
    fact_count: int = Field(
        default=0,
        description="Total number of extracted facts for this user.",
    )
    session_count: int = Field(
        default=0,
        description="Total number of sessions (including closed).",
    )
    invited_by_name: str | None = Field(
        default=None,
        description=(
            "Display name of the inviting user (detail read only). Null "
            "when there is no inviter or the inviter row no longer exists."
        ),
    )
    invited_by_email: str | None = Field(
        default=None,
        description=(
            "Email of the inviting user (detail read only). Null when "
            "there is no inviter or the inviter row no longer exists."
        ),
    )


class UserListResponse(BaseModel):
    """Paginated response for ``GET /v1/users``.

    Attributes:
        data: List of users for the current page.
        next_cursor: Cursor to pass as ``?cursor=`` in the next request.
            ``None`` if no more results.
        has_more: ``True`` if there are additional pages beyond this one.
    """

    data: list[UserResponse] = Field(..., description="List of users for the current page.")
    next_cursor: str | None = Field(
        default=None,
        description="Cursor to pass as ?cursor= in the next request. Null if no more results.",
    )
    has_more: bool = Field(
        default=False,
        description="True if there are additional pages beyond this one.",
    )
