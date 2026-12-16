"""Unit tests for ``normalize_edge_type`` — predicate → safe edge type.

Contract under test (packages/graph_backend/interface.py):
- Already-valid ``[A-Za-z_][A-Za-z0-9_]*`` names with non-underscore
  content pass through byte-identical (case, repeated/trailing
  underscores, and length over the cap all preserved).
- Everything else is lowercased and slugified: runs of non
  ``[A-Za-z0-9_]`` collapse to one ``_``, repeated underscores collapse,
  edges are stripped, digit-led results get a ``rel_`` prefix, and the
  result is capped at ``EDGE_TYPE_MAX_LENGTH`` (trailing ``_`` trimmed).
- Names with no usable characters raise ``ValueError``.
"""

from __future__ import annotations

import re

import pytest

from packages.graph_backend.interface import (
    EDGE_TYPE_MAX_LENGTH,
    normalize_edge_type,
)

pytestmark = pytest.mark.unit

_SAFE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class TestNormalizeEdgeTypeTable:
    """Multi-word / hyphenated / mixed-case predicates become snake_case."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("fixed on", "fixed_on"),
            ("fixed-on", "fixed_on"),
            ("Fixed on", "fixed_on"),
            ("FIXED ON", "fixed_on"),
            ("added idempotency-key check to", "added_idempotency_key_check_to"),
            ("added regression test for", "added_regression_test_for"),
            ("fixed--on", "fixed_on"),
            ("  spaced  out  ", "spaced_out"),
            ("a/b\\c:d.e", "a_b_c_d_e"),
            ("runs_on", "runs_on"),
            # Unicode is not in [A-Za-z0-9_]: the run collapses to '_'.
            ("Tomás", "tom_s"),
            ("tomás", "tom_s"),
            ("éabc", "abc"),
        ],
    )
    def test_snake_case(self, raw: str, expected: str) -> None:
        assert normalize_edge_type(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("123 backlog", "rel_123_backlog"),
            ("123abc", "rel_123abc"),
            ("9lives", "rel_9lives"),
            ("1; SELECT *", "rel_1_select"),
        ],
    )
    def test_digit_led_gets_rel_prefix(self, raw: str, expected: str) -> None:
        assert normalize_edge_type(raw) == expected

    @pytest.mark.parametrize("raw", ["", "!!!", "_", "__", "é", "   ", "---"])
    def test_no_usable_characters_raises(self, raw: str) -> None:
        with pytest.raises(ValueError, match="has no usable characters"):
            normalize_edge_type(raw)


class TestNormalizeEdgeTypeIdentity:
    """Already-valid names are returned byte-identical (legacy reachability)."""

    @pytest.mark.parametrize(
        "raw",
        [
            "likes",
            "has_role_123",
            "_private",
            "a__b",
            "trailing_",
            "FixedOn",
            "REL_123",
            "a" * 150,  # over the cap: identity path preserves length
            "Ab_" * 60,
        ],
    )
    def test_identity(self, raw: str) -> None:
        assert normalize_edge_type(raw) == raw


class TestNormalizeEdgeTypeCap:
    """Non-identity results are capped at 100 chars, trailing '_' trimmed."""

    def test_long_multiword_capped(self) -> None:
        result = normalize_edge_type("word " * 40)
        assert len(result) <= EDGE_TYPE_MAX_LENGTH
        assert not result.endswith("_")

    def test_cap_landing_on_underscore_trims_it(self) -> None:
        # Normalized form is 'a'*99 + '_bbbb'; the 100-char cut lands on
        # the underscore, which must be trimmed (result is 99 chars).
        result = normalize_edge_type("a" * 99 + " bbbb")
        assert result == "a" * 99

    def test_digit_led_prefix_counts_toward_cap(self) -> None:
        result = normalize_edge_type("123 " + "x" * 200)
        assert result.startswith("rel_123_")
        assert len(result) == EDGE_TYPE_MAX_LENGTH


class TestNormalizeEdgeTypeHostileProperty:
    """Property: hostile input either raises or yields a safe token."""

    @pytest.mark.parametrize(
        "raw",
        [
            "DROP TABLE users;--",
            "'; DELETE FROM users; --",
            "x]-(n) DETACH DELETE n//",
            "a/b\\c:d.e",
            "multi word hyphen-thing",
            "9lives",
            "éabc",
            "σ complete",
            "a\nb\tc",
            "!!!abc!!!",
            "a" * 200 + " b",
            "1; SELECT *",
            "fixed on",
            "Tomás",
        ],
    )
    def test_charset_and_length(self, raw: str) -> None:
        result = normalize_edge_type(raw)
        assert _SAFE_RE.fullmatch(result), result
        assert len(result) <= EDGE_TYPE_MAX_LENGTH, result
        assert not result.endswith("_"), result
        assert result.strip("_"), result
