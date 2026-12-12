"""Regression cases for the parity scanner's RHS cutter.

The helper lives in the frozen ``test_frontend_settings_defaults_parity``
module (C12/C13); these unfrozen cases pin the boundary semantics the
fail-closed scan depends on — quoted delimiters, nested brackets, comments
(feedback F-002/F-012, Stage B R6).
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))

from test_frontend_settings_defaults_parity import _fallback_rhs  # noqa: E402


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
