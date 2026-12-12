"""Unit tests for the enrichment gate feature (public-contract only).

Hermetic: no Hub network, no live model download.  Controllable scoring
is injected by stubbing the two load/infer seams (``_ensure_model`` /
``_infer``); load-failure paths stub ``_load_pair`` so the real fail-open
handling in ``should_skip`` / ``score`` still runs.  No test asserts on
gate internals (no ``_GATE_CACHE``, lock, or call-count assertions) —
outcomes only, so the concurrent refactor (score/skip dedup, cache,
lock reorder) cannot break these.

Gate-config validation lives in ``schemas/platform_config.py``
(``EnrichmentGatePlatformConfig``); section (4) below covers that schema
contract.

A belt-and-braces guard replaces ``urllib.request.urlopen`` with a bomb
in every test class that must stay offline: any real network attempt
fails the test loudly instead of hanging on a connection timeout.
"""

from __future__ import annotations

import math
import urllib.request
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from core.enrichment_config import GATE_DEFAULT_MODEL, GATE_DEFAULT_THRESHOLD
from schemas.platform_config import (
    EnrichmentGatePlatformConfig,
    PlatformConfigBase,
    UpdatePlatformConfigRequest,
)

pytestmark = pytest.mark.unit


def _sigmoid(x: float) -> float:
    """Reference sigmoid for expected-score assertions."""
    return 1.0 / (1.0 + math.exp(-x))


def _stub_scorer(
    monkeypatch: pytest.MonkeyPatch,
    *,
    logit: float = 0.0,
    load_ok: bool = True,
    infer_exc: Exception | None = None,
) -> None:
    """Stub the gate load/infer seams with a deterministic signal.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
        logit: Logit returned by the stubbed infer (sigmoided by the gate).
        load_ok: When ``False``, the stubbed load returns ``None``
            (unusable model → fail-open path).
        infer_exc: When set, the stubbed infer raises it (infer-failure
            fail-open path).
    """

    async def _fake_ensure_model(model_name: str) -> Any | None:
        if not load_ok:
            return None
        return (object(), object())

    def _fake_infer(tokenizer: Any, model: Any, text: str) -> float:
        if infer_exc is not None:
            raise infer_exc
        return logit

    monkeypatch.setattr("core.enrichment_gate._ensure_model", _fake_ensure_model)
    monkeypatch.setattr("core.enrichment_gate._infer", _fake_infer)


def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace ``urlopen`` with a bomb — any real HTTP attempt fails loudly."""

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access attempted in hermetic unit test")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)


# ═══════════════════════════════════════════════════════════════════════════════
# (1) should_skip semantics
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
class TestShouldSkipSemantics:
    """High score enriches, low score skips, boundary is strict ``<``."""

    async def test_high_score_enriches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Logit +5 (≈0.993) → ``(False, ~1.0)``."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=5.0)
        from core.enrichment_gate import should_skip

        skip, score = await should_skip("a rich, detailed trip report")
        assert skip is False
        assert score == pytest.approx(_sigmoid(5.0))
        assert score > 0.99

    async def test_low_score_skips(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Logit −5 (≈0.007) → ``(True, ~0.0)``."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=-5.0)
        from core.enrichment_gate import should_skip

        skip, score = await should_skip("ok")
        assert skip is True
        assert score == pytest.approx(_sigmoid(-5.0))
        assert score < 0.01

    async def test_boundary_is_strict_less_than(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Score exactly at threshold does NOT skip (``<``, not ``<=``)."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=0.0)  # sigmoid(0) == 0.5 exactly
        from core.enrichment_gate import should_skip

        skip, score = await should_skip("boundary text", threshold=0.5)
        assert score == pytest.approx(0.5)
        assert skip is False

    async def test_default_threshold_is_half(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Omitting ``threshold`` behaves like ``threshold=0.5``."""
        import inspect

        import core.enrichment_gate as gate

        assert (
            inspect.signature(gate.should_skip).parameters["threshold"].default == 0.5
        )
        assert gate.DEFAULT_THRESHOLD == 0.5
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=-5.0)
        skip, _ = await gate.should_skip("low-signal text")
        assert skip is True
        _stub_scorer(monkeypatch, logit=5.0)
        skip, _ = await gate.should_skip("high-signal text")
        assert skip is False


# ═══════════════════════════════════════════════════════════════════════════════
# (2) Explicit fail-open
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
class TestFailOpen:
    """Load/infer failures enrich (never skip); blank text skips."""

    async def test_bogus_model_load_failure_enriches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bogus model id (load raises) → ``(False, 0.0)`` via real handling."""
        _no_network(monkeypatch)

        def _broken_load(model_name: str, token: Any | None) -> Any:
            raise OSError(f"no such model: {model_name}")

        monkeypatch.setattr("core.enrichment_gate._load_pair", _broken_load)
        from core.enrichment_gate import should_skip

        skip, score = await should_skip(
            "some episode text", model="bogus/gate-does-not-exist-xyz"
        )
        assert (skip, score) == (False, 0.0)

    async def test_load_failure_enriches_even_above_threshold(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail-open returns ``False`` explicitly — even where 0.0 < threshold."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, load_ok=False)
        from core.enrichment_gate import should_skip

        skip, score = await should_skip("some episode text", threshold=0.99)
        assert (skip, score) == (False, 0.0)

    async def test_infer_exception_enriches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Infer raising → ``(False, 0.0)``, even at a high threshold."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=5.0, infer_exc=RuntimeError("cuda oom"))
        from core.enrichment_gate import should_skip

        skip, score = await should_skip("some episode text", threshold=0.99)
        assert (skip, score) == (False, 0.0)

    async def test_score_returns_zero_on_load_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``score()`` degrades to ``0.0`` (fail-open signal) on load failure."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, load_ok=False)
        from core.enrichment_gate import score

        assert await score("some episode text") == 0.0

    @pytest.mark.parametrize("text", ["", "   ", "\n\t  "])
    async def test_blank_text_skips_with_zero(
        self, monkeypatch: pytest.MonkeyPatch, text: str
    ) -> None:
        """Blank/whitespace text → ``(True, 0.0)`` at the default threshold."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=5.0)  # must not be consulted
        from core.enrichment_gate import should_skip

        assert await should_skip(text) == (True, 0.0)


# ═══════════════════════════════════════════════════════════════════════════════
# (3) Threshold edges
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
class TestThresholdEdges:
    """``0.0`` skips nothing; ``1.0`` skips everything scorable."""

    async def test_zero_threshold_skips_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``score < 0.0`` is never true — even near-zero scores enrich."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=-5.0)
        from core.enrichment_gate import should_skip

        skip, score = await should_skip("ok", threshold=0.0)
        assert skip is False
        assert score < 0.01

    async def test_zero_threshold_blank_text_enriches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Blank text scores ``0.0`` which is not ``< 0.0`` → no skip."""
        _no_network(monkeypatch)
        from core.enrichment_gate import should_skip

        assert await should_skip("   ", threshold=0.0) == (False, 0.0)

    @pytest.mark.parametrize("logit", [-5.0, 0.0, 5.0])
    async def test_one_threshold_skips_everything_scorable(
        self, monkeypatch: pytest.MonkeyPatch, logit: float
    ) -> None:
        """Sigmoid never reaches ``1.0``, so every real score skips."""
        _no_network(monkeypatch)
        _stub_scorer(monkeypatch, logit=logit)
        from core.enrichment_gate import should_skip

        skip, _ = await should_skip("any text", threshold=1.0)
        assert skip is True


# ═══════════════════════════════════════════════════════════════════════════════
# (4) EnrichmentGatePlatformConfig schema validation
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveEnrichmentGate:
    """Gate config validated by ``EnrichmentGatePlatformConfig`` schemas.

    Validation moved here from the deleted core gate resolver: the
    parent schemas (``PlatformConfigBase`` /
    ``UpdatePlatformConfigRequest``) coerce legacy bool/dict shapes and
    strip a legacy ``model`` subkey; malformed shapes 422 (pydantic
    ``ValidationError``).  When the stored gate is absent/``None``,
    ingest's inline defaults apply: disabled, threshold
    ``GATE_DEFAULT_THRESHOLD`` (0.5), model ``GATE_DEFAULT_MODEL``.
    """

    @pytest.mark.parametrize("cls", [PlatformConfigBase, UpdatePlatformConfigRequest])
    def test_absent_and_none_stay_none(self, cls: Any) -> None:
        """Absent or explicit ``None`` gate → ``enrichment_gate is None``."""
        assert cls().enrichment_gate is None
        assert cls(enrichment_gate=None).enrichment_gate is None
        assert GATE_DEFAULT_THRESHOLD == 0.5
        assert GATE_DEFAULT_MODEL == "OpenZync/enrichment-gating-v1"

    @pytest.mark.parametrize("cls", [PlatformConfigBase, UpdatePlatformConfigRequest])
    @pytest.mark.parametrize(
        ("raw", "enabled", "threshold"),
        [
            (True, True, 0.5),
            (False, False, 0.5),
            ({"enabled": True}, True, 0.5),
            ({"enabled": False}, False, 0.5),
            ({"enabled": True, "threshold": 0.8}, True, 0.8),
        ],
    )
    def test_legacy_shapes_coerce_to_gate_object(
        self, cls: Any, raw: Any, enabled: bool, threshold: float
    ) -> None:
        """Legacy bool/dict shapes coerce to the gate object."""
        assert cls(enrichment_gate=raw).enrichment_gate == (
            EnrichmentGatePlatformConfig(enabled=enabled, threshold=threshold)
        )

    @pytest.mark.parametrize("cls", [PlatformConfigBase, UpdatePlatformConfigRequest])
    def test_model_subkey_stripped_via_parent_schema(self, cls: Any) -> None:
        """A ``model`` subkey via a parent schema is stripped, never honored."""
        assert cls(
            enrichment_gate={"enabled": True, "model": "other/model"}
        ).enrichment_gate == EnrichmentGatePlatformConfig(enabled=True, threshold=0.5)

    def test_direct_model_subkey_rejected(self) -> None:
        """Constructing the gate model directly with ``model=`` 422s
        (``extra="forbid"``) — stripping only happens via a parent."""
        with pytest.raises(PydanticValidationError):
            EnrichmentGatePlatformConfig(model="x/y")  # type: ignore[call-arg]

    @pytest.mark.parametrize("cls", [PlatformConfigBase, UpdatePlatformConfigRequest])
    @pytest.mark.parametrize(
        "raw",
        [
            {"enabled": "yes"},
            {"enabled": 1},
            {"enabled": True, "threshold": "high"},
            {"enabled": True, "threshold": True},
            {"enabled": True, "threshold": 1.5},
            {"enabled": True, "threshold": -0.1},
            {"enabled": True, "threshold": float("nan")},
            {"enabled": True, "bogus": 1},
        ],
    )
    def test_malformed_gate_raises(self, cls: Any, raw: Any) -> None:
        """Non-boolean enabled, non-numeric/out-of-range/NaN threshold,
        and unknown keys raise pydantic ``ValidationError``."""
        with pytest.raises(PydanticValidationError):
            cls(enrichment_gate=raw)


# ═══════════════════════════════════════════════════════════════════════════════
# (5) Legacy coercion validators
# ═══════════════════════════════════════════════════════════════════════════════


class TestLegacyCoercion:
    """Legacy bool/dict gate shapes coerce to the gate object."""

    @pytest.mark.parametrize("cls", [PlatformConfigBase, UpdatePlatformConfigRequest])
    @pytest.mark.parametrize(
        ("raw", "enabled"),
        [({"enabled": True}, True), ({"enabled": False}, False), ({}, False)],
    )
    def test_dict_shapes_coerce_to_object(
        self,
        cls: Any,
        raw: dict,
        enabled: bool,
    ) -> None:
        """``{"enabled": …}`` → gate object, ``{}`` → disabled object."""
        assert cls(enrichment_gate=raw).enrichment_gate == (
            EnrichmentGatePlatformConfig(enabled=enabled, threshold=0.5)
        )

    @pytest.mark.parametrize("value", [True, False, None])
    def test_bool_and_none_passthrough(self, value: bool | None) -> None:
        """Booleans coerce to the gate object; ``None`` passes through
        untouched (both schemas)."""
        for cls in (PlatformConfigBase, UpdatePlatformConfigRequest):
            gate = cls(enrichment_gate=value).enrichment_gate
            if value is None:
                assert gate is None
            else:
                assert gate == EnrichmentGatePlatformConfig(
                    enabled=value, threshold=0.5
                )

    def test_list_shape_still_raises(self) -> None:
        """``[True]`` is not a legacy block and not a bool → 422."""
        from pydantic import ValidationError as PydanticValidationError

        with pytest.raises(PydanticValidationError):
            PlatformConfigBase(enrichment_gate=[True])

    def test_yes_string_raises(self) -> None:
        """``"yes"`` is not coerced — non-bool/non-dict shapes 422."""
        from pydantic import ValidationError as PydanticValidationError

        with pytest.raises(PydanticValidationError):
            PlatformConfigBase(enrichment_gate="yes")
