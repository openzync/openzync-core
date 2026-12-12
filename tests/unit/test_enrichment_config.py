"""Unit tests for enrichment toggle resolution.

Covers the user-dictated list A (config resolution):

A. resolve_enrichment contract — all-None/empty defaults, layer precedence,
   unknown-key and non-bool rejection (core + every schema), key-set parity,
   3-arg signature.

No I/O: pure function + Pydantic validation only.
"""

from __future__ import annotations

import inspect

import pytest
from pydantic import ValidationError as PydanticValidationError

from core.enrichment_config import ENRICHMENT_KEYS, resolve_enrichment
from core.exceptions import ValidationError

pytestmark = pytest.mark.unit


def _all_on() -> dict[str, bool]:
    """Fresh all-True enrichment map."""
    return {key: True for key in ENRICHMENT_KEYS}


# ═══════════════════════════════════════════════════════════════════════════════
# A(1). all-None / all-empty resolve to all 9 True
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveDefaults:
    """Missing layers default every toggle to ``True``."""

    def test_all_none_resolves_all_true(self) -> None:
        """``resolve_enrichment(None, None, None)`` → all 9 ``True``."""
        resolved = resolve_enrichment(None, None, None)
        assert resolved == _all_on()
        assert len(resolved) == 9

    def test_all_empty_dicts_resolve_all_true(self) -> None:
        """``resolve_enrichment({}, {}, {})`` → all 9 ``True``."""
        resolved = resolve_enrichment({}, {}, {})
        assert resolved == _all_on()

    def test_mixed_none_and_empty_resolve_all_true(self) -> None:
        """Any mix of ``None`` / ``{}`` layers → all 9 ``True``."""
        resolved = resolve_enrichment(None, {}, None)
        assert resolved == _all_on()


# ═══════════════════════════════════════════════════════════════════════════════
# A(2). Precedence: system < user < per-request, per-layer win
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolvePrecedence:
    """Each layer wins over every layer below it."""

    def test_system_layer_applies(self) -> None:
        """A system-only override is honoured."""
        resolved = resolve_enrichment({"facts": False}, None, None)
        assert resolved["facts"] is False
        assert resolved["entities"] is True

    def test_org_overrides_system(self) -> None:
        """User stored override wins over the system default."""
        resolved = resolve_enrichment({"facts": False}, {"facts": True}, None)
        assert resolved["facts"] is True

    def test_request_overrides_org_and_system(self) -> None:
        """Per-request param wins over user and system."""
        resolved = resolve_enrichment(
            {"facts": False, "entities": False},
            {"facts": True, "entities": False},
            {"entities": True},
        )
        assert resolved["facts"] is True
        assert resolved["entities"] is True

    def test_request_can_disable_org_enabled(self) -> None:
        """Precedence works in the disable direction too."""
        resolved = resolve_enrichment(None, {"facts": True}, {"facts": False})
        assert resolved["facts"] is False


# ═══════════════════════════════════════════════════════════════════════════════
# A(3). Unknown keys → ValidationError in core + each schema (→ 422)
# ═══════════════════════════════════════════════════════════════════════════════


class TestUnknownKeys:
    """Unknown toggle keys are loud everywhere (client/schema skew)."""

    def test_core_rejects_unknown_key(self) -> None:
        """``resolve_enrichment`` raises on an unknown key."""
        with pytest.raises(ValidationError, match="Unknown enrichment keys"):
            resolve_enrichment(None, None, {"bogus_key": True})  # type: ignore[dict-item]

    @pytest.mark.parametrize("layer", ["system", "user", "request_param"])
    def test_core_rejects_unknown_key_in_every_layer(self, layer: str) -> None:
        """No layer absorbs a skew key — system, user, and request alike."""
        kwargs: dict[str, dict[str, bool] | None] = {
            "system": None,
            "user": None,
            "request_param": None,
        }
        kwargs[layer] = {"bogus_key": True}  # type: ignore[dict-item]
        with pytest.raises(ValidationError, match="Unknown enrichment keys"):
            resolve_enrichment(**kwargs)  # type: ignore[arg-type]

    def test_memory_schema_rejects_unknown_key(self) -> None:
        """``IngestMemoryRequest`` unknown key → pydantic error (→ 422)."""
        from schemas.memory import IngestMemoryRequest

        with pytest.raises(PydanticValidationError, match="Unknown enrichment keys"):
            IngestMemoryRequest(
                session_id="s",
                messages=[{"role": "user", "content": "hi"}],
                enrichments={"bogus_key": True},  # type: ignore[dict-item]
            )

    def test_org_base_schema_rejects_unknown_key(self) -> None:
        """``PlatformConfigBase`` unknown key → pydantic error (→ 422)."""
        from schemas.platform_config import PlatformConfigBase

        with pytest.raises(PydanticValidationError, match="Unknown enrichment keys"):
            PlatformConfigBase(enrichment={"bogus_key": True})  # type: ignore[dict-item]

    def test_org_update_schema_rejects_unknown_key(self) -> None:
        """``UpdatePlatformConfigRequest`` unknown key → pydantic error (→ 422)."""
        from schemas.platform_config import UpdatePlatformConfigRequest

        with pytest.raises(PydanticValidationError, match="Unknown enrichment keys"):
            UpdatePlatformConfigRequest(enrichment={"bogus_key": True})  # type: ignore[dict-item]


# ═══════════════════════════════════════════════════════════════════════════════
# A(4). Non-bool values → ValidationError (never coerce truthy strings)
# ═══════════════════════════════════════════════════════════════════════════════


class TestNonBoolValues:
    """``bool("false")`` is ``True`` — only real booleans pass."""

    @pytest.mark.parametrize("bad", ["false", "true", 0, 1, 0.0, [], None])
    def test_core_rejects_non_bool(self, bad: object) -> None:
        """``resolve_enrichment`` raises for truthy/falsy non-booleans."""
        with pytest.raises(ValidationError, match="must be a boolean"):
            resolve_enrichment(None, None, {"facts": bad})  # type: ignore[dict-item]

    @pytest.mark.parametrize("bad", ["false", 0, 1])
    def test_memory_schema_rejects_non_bool(self, bad: object) -> None:
        """``IngestMemoryRequest`` non-bool toggle → pydantic error (→ 422)."""
        from schemas.memory import IngestMemoryRequest

        with pytest.raises(PydanticValidationError, match="must be a boolean"):
            IngestMemoryRequest(
                session_id="s",
                messages=[{"role": "user", "content": "hi"}],
                enrichments={"facts": bad},  # type: ignore[dict-item]
            )

    @pytest.mark.parametrize("bad", ["false", 0, 1])
    def test_org_base_schema_rejects_non_bool(self, bad: object) -> None:
        """``PlatformConfigBase`` non-bool toggle → pydantic error (→ 422)."""
        from schemas.platform_config import PlatformConfigBase

        with pytest.raises(PydanticValidationError):
            PlatformConfigBase(enrichment={"facts": bad})  # type: ignore[dict-item]

    @pytest.mark.parametrize("bad", ["false", 0, 1])
    def test_org_update_schema_rejects_non_bool(self, bad: object) -> None:
        """``UpdatePlatformConfigRequest`` non-bool toggle → pydantic error.

        (``None`` stays legal here — it is a staged null-reset, not a
        value; see the org-config null-reset tests.)
        """
        from schemas.platform_config import UpdatePlatformConfigRequest

        with pytest.raises(PydanticValidationError):
            UpdatePlatformConfigRequest(enrichment={"facts": bad})  # type: ignore[dict-item]


# ═══════════════════════════════════════════════════════════════════════════════
# A(5). Key-set parity: bits == memory == org == system
# ═══════════════════════════════════════════════════════════════════════════════


class TestKeySetParity:
    """Every toggle-key copy matches the canonical registry."""

    def test_all_key_sets_match_canonical(self) -> None:
        """bits, memory, and org key sets are identical (system is fieldless)."""
        from schemas.memory import ENRICHMENT_KEYS as MEMORY_KEYS
        from schemas.platform_config import ENRICHMENT_KEYS as ORG_KEYS

        canonical = set(ENRICHMENT_KEYS)
        assert set(MEMORY_KEYS) == canonical
        assert set(ORG_KEYS) == canonical
        assert len(canonical) == 9


# ═══════════════════════════════════════════════════════════════════════════════
# A(6). resolve_enrichment is 3-arg (system, user, request_param)
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveSignature:
    """The 3-layer contract — the dead 4th ``override`` arg stays removed."""

    def test_resolve_enrichment_is_three_arg(self) -> None:
        """Exactly ``(system, user, request_param)`` — no more, no less."""
        params = list(inspect.signature(resolve_enrichment).parameters)
        assert params == ["system", "user", "request_param"]
