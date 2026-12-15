"""Regression cases for the parity scanner's RHS cutter and resolvers.

The helper lives in the frozen ``test_frontend_settings_defaults_parity``
module (C12/C13); these unfrozen cases pin the boundary semantics the
fail-closed scan depends on — quoted delimiters, nested brackets, comments
(feedback F-002/F-012, Stage B R6), JavaScript-safe arithmetic rejection
(r2 UI-001/UI-002) and occurrence-shape widening (r2 UNCL-004/UI-004).
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))

from test_frontend_settings_defaults_parity import (  # noqa: E402
    _DIRECT_STRING_SHAPE,
    _INLINE_BRACKET_SHAPE,
    _INLINE_FALLBACK_SHAPE,
    _fallback_rhs,
    _resolve_arithmetic,
    _resolve_seed_value,
)


def test_quoted_comma_is_not_a_delimiter() -> None:
    assert _fallback_rhs(' "a,b", ') == '"a,b"'


def test_quoted_semicolon_and_brackets_are_not_delimiters() -> None:
    assert _fallback_rhs(" 'x;y] z', ") == "'x;y] z'"


def test_escaped_quote_stays_inside_string() -> None:
    assert _fallback_rhs(r" 'it\'s, fine', ") == r"'it\'s, fine'"


def test_parenthesized_expression_kept_whole() -> None:
    assert _fallback_rhs(" (0.5), ") == "(0.5)"


def test_call_arguments_kept_whole() -> None:
    assert _fallback_rhs(" fn(a, b), ") == "fn(a, b)"


def test_depth_zero_close_paren_cuts() -> None:
    assert _fallback_rhs(" 0.5) trailing") == "0.5"


def test_line_comment_ends_the_expression() -> None:
    assert _fallback_rhs(" 5 // note") == "5"


def test_http_url_comment_marker_inside_quotes_survives() -> None:
    assert _fallback_rhs(' "https://x", ') == '"https://x"'


def test_plain_product_still_resolves() -> None:
    assert _resolve_arithmetic("10 * 1024 * 1024") == 10485760


def test_modulo_is_rejected_as_js_divergent() -> None:
    # Python % takes the divisor's sign; JS % takes the dividend's — an
    # expression using it can equal the backend default under Python while
    # the frontend evaluates something else (r2 UI-002).
    assert _resolve_arithmetic("7 % 3") is None
    assert _resolve_arithmetic("-7 % 3") is None


def test_floor_division_is_rejected_as_js_divergent() -> None:
    assert _resolve_arithmetic("7 // 2") is None


def test_integers_beyond_float64_safe_range_are_rejected() -> None:
    # 2**60 is exact in Python but rounds in JS Number (r2 UI-002).
    assert _resolve_arithmetic("2 ** 60") is None


def test_huge_exponent_fails_closed_without_exhausting_memory() -> None:
    # 10 ** 10 ** 10 must be rejected by the exponent pre-bound before it
    # is computed (r2 UI-001).
    assert _resolve_arithmetic("10 ** 10 ** 10") is None


def test_unsafe_operands_rejected_even_when_result_cancels_safe() -> None:
    # Stage B R3: 2**53+1 - 2**53 is 1 in Python but 0 in JS (the operand
    # rounds first) — a result-only bound would let this pass.
    assert _resolve_arithmetic("9007199254740993 - 9007199254740992") is None
    assert _resolve_arithmetic("9007199254740993 - 9007199254740993") is None
    # Bare oversized literal with NO enclosing BinOp: pins the leaf Constant
    # guard itself (the cancellation cases above are also caught by the
    # per-op operand guards, so without this case a deleted leaf guard would
    # be masked — Stage B test-engineer r2).
    assert _resolve_arithmetic("9007199254740993") is None
    # In-range operands that cancel to an in-range result stay comparable.
    assert _resolve_arithmetic("2000 - 1000") == 1000


def test_direct_string_shape_counts_any_rhs() -> None:
    # Raw occurrence counting accepts any right-hand side so an unresolved
    # identifier fallback still lands in the fail-closed count check
    # (r2 UNCL-004).
    assert _DIRECT_STRING_SHAPE.search('settings.foo ?? "x"')
    assert _DIRECT_STRING_SHAPE.search("settings.foo ?? 'x'")
    assert _DIRECT_STRING_SHAPE.search("settings.foo ?? SOME_CONST")


def test_inline_shape_matches_optional_chain_and_bracket_literal() -> None:
    # r2 UI-004: optional chaining and bracket-literal access are scanned;
    # Stage B R2: the combined optional-bracket spelling has its own shape.
    m = _INLINE_FALLBACK_SHAPE.search("formData?.retrieval_top_k ?? 20")
    assert m is not None and m.group("field") == "retrieval_top_k"
    m = _INLINE_FALLBACK_SHAPE.search("formData.retrieval_top_k ?? 20")
    assert m is not None and m.group("field") == "retrieval_top_k"
    m = _INLINE_BRACKET_SHAPE.search('formData["retrieval_top_k"] ?? 20')
    assert m is not None and m.group("field") == "retrieval_top_k"
    m = _INLINE_BRACKET_SHAPE.search('formData?.["retrieval_top_k"] ?? 20')
    assert m is not None and m.group("field") == "retrieval_top_k"
    # Dynamic access carries no literal field name and stays out of scope.
    assert _INLINE_FALLBACK_SHAPE.search("formData[k] ?? 20") is None
    assert _INLINE_BRACKET_SHAPE.search("formData[k] ?? 20") is None


def test_seed_values_beyond_float64_range_are_rejected() -> None:
    # Stage B R1: the seed product/int fallback paths apply the same
    # JavaScript-safe integer bound as _resolve_arithmetic.
    assert _resolve_seed_value("10 * 1024 * 1024", {}) == 10485760
    assert (
        _resolve_seed_value("99999999999999999999 * 99999999999999999999", {})
        is None
    )
    assert _resolve_seed_value("99999999999999999999", {}) is None


def test_frontend_sources_covers_all_js_ts_extensions(monkeypatch, tmp_path) -> None:
    # r2 UI-005: source enumeration includes js/jsx/mts/cts and excludes
    # test/spec-infix names. On the current tree no such production files
    # exist, so pin the behavior against a synthetic root (Stage B
    # test-engineer r2: a nonempty assertion alone cannot discriminate).
    import test_frontend_settings_defaults_parity as parity

    root = tmp_path / "frontend-src"
    root.mkdir()
    for name in (
        "a.ts",
        "b.tsx",
        "c.js",
        "d.jsx",
        "e.mts",
        "f.cts",
        "g.test.ts",
        "h.spec.tsx",
        "i.test.js",
        "j.spec.mts",
    ):
        (root / name).write_text("export {};\n", encoding="utf-8")
    monkeypatch.setattr(parity, "FRONTEND_SRC", root)

    found = [p.name for p in parity._frontend_sources()]
    assert found == ["a.ts", "b.tsx", "c.js", "d.jsx", "e.mts", "f.cts"]
