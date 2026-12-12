"""Pydantic schemas for per-user config overrides.

Canonical paths: ``GET`` / ``PATCH /v1/me/config`` (routers/me.py).
The former ``/v1/auth/me/config`` alias was removed (BREAKING) — no
compat shims are kept.

A user override is a partial config dict layered over the platform
system config — user keys win. Only keys present in the override apply; the
effective config is resolved by
``services.user_config_service.get_effective_config``.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from schemas.platform_config import UpdatePlatformConfigRequest


class UserConfigUpdate(BaseModel):
    """Request body for ``PATCH /v1/me/config``.

    ``config`` is typed as the partial ``UpdatePlatformConfigRequest``
    schema, so nested values are validated at write time instead of being
    stored raw and failing on read-back.  The router dumps it with
    ``model_dump(exclude_unset=True)``: unset fields are untouched, while
    explicit ``null`` values survive the dump and act as removals in the
    merge — a top-level ``null`` removes that top-level key, and a nested
    ``null`` inside a first-level nested dict (e.g.
    ``{"enrichment": {"facts": null}}``) removes that nested key, restoring
    its default (see ``UserRepository.merge_config_override`` in
    ``repositories/user_repository.py``; an earlier version of this
    docstring wrongly claimed a nested ``None`` replaces the nested value).

    ⚠️ BREAKING: (a) ``llm_backend`` must ship its required credentials in
    the same PATCH or the request 422s — backend switches are
    self-contained, stored credentials are not consulted.
    ⚠️ BREAKING: (b) unknown keys are now rejected by ``extra="forbid"``
    on the nested model — the error message is generic ("Extra inputs are
    not permitted") with the offending field name in the error ``loc``,
    not in ``msg``; the global 422 handler sanitizes echoed inputs so
    secret values never leak.  Null-valued unknown keys are rejected too,
    so stored stragglers are scrubbed by migration, never by a null patch.
    ⚠️ BREAKING: (c) nested invalid values (e.g. enrichment-gate
    ``threshold`` out of range, non-bool enrichment toggles) now 422 at
    write instead of being stored and failing on read.
    """

    model_config = ConfigDict(extra="forbid")

    config: UpdatePlatformConfigRequest = Field(
        ...,
        description="Partial config keys to merge into the user's override.",
    )


class UserConfigResponse(BaseModel):
    """Response body for ``GET /v1/me/config``.

    Attributes:
        override: Only the keys the user explicitly set.
        effective: The merged ``user ⊕ system`` view actually applied.
    """

    override: dict[str, Any] = Field(
        default_factory=dict,
        description="Keys the user explicitly set (empty when none).",
    )
    effective: dict[str, Any] = Field(
        default_factory=dict,
        description="Merged user ⊕ system config actually applied.",
    )
