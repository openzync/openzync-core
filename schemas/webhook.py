"""Pydantic schemas for webhook endpoint CRUD and event types."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl, field_validator

from core.webhook_security import assert_webhook_url_safe


def _reject_unsafe_url(value: HttpUrl | None) -> HttpUrl | None:
    """Enforce https + SSRF blocklist (shared by create/update validators)."""
    if value is None:
        return None
    try:
        assert_webhook_url_safe(str(value))
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return value


class CreateWebhookRequest(BaseModel):
    """Request body for creating a new webhook endpoint."""

    # ⚠️ BREAKING: plain-http endpoints are rejected (SSRF + credential
    # leakage over cleartext) — previously only "recommended".
    # ⚠️ BREAKING: explicit ports other than 443 are rejected (443-only,
    # via assert_webhook_url_safe).

    name: str = Field(
        ..., min_length=1, max_length=255, description="Human-readable label"
    )
    url: HttpUrl = Field(
        ..., description="Endpoint URL for webhook delivery (HTTPS only)"
    )
    events: list[str] = Field(
        default_factory=list,
        description="List of event types to subscribe to (empty = all events)",
    )

    @field_validator("url")
    @classmethod
    def _url_must_be_safe(cls, value: HttpUrl) -> HttpUrl:
        """Reject non-https and private-network targets (SSRF guard)."""
        result = _reject_unsafe_url(value)
        assert result is not None
        return result


class UpdateWebhookRequest(BaseModel):
    """Request body for updating a webhook endpoint.

    All fields are optional — only provided fields are updated.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    url: HttpUrl | None = None
    events: list[str] | None = None
    is_active: bool | None = None

    @field_validator("url")
    @classmethod
    def _url_must_be_safe(cls, value: HttpUrl | None) -> HttpUrl | None:
        """Reject non-https and private-network targets (SSRF guard)."""
        return _reject_unsafe_url(value)


class WebhookSecretResponse(BaseModel):
    """Response returned once after creating a webhook endpoint.

    The ``secret`` field is the endpoint's **own** raw signing secret,
    generated per endpoint and shown exactly once — the client must save
    it immediately.  It is never returned by subsequent reads.
    """

    id: UUID
    name: str
    url: str
    secret: str
    message: str = (
        "This is this endpoint's own webhook signing secret. "
        "Use it to verify HMAC-SHA256 signatures on webhooks received for "
        "this endpoint. It is shown only once — store it immediately. "
        "Rotate via the API if it is ever compromised."
    )
