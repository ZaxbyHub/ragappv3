"""Characterization corpus for the assistant sanitizer (issue #1215 AC2).

The #1215 hardening replaces the regex scans that were quadratic on unclosed
tag prefixes (``<think `` / ``<think<`` / ``<answer `` with no ``>``). Output
must not change: every entry of
``tests/fixtures/sanitizer_characterization_1215.json`` pairs an input with the
output the sanitizer produced BEFORE the change (generated once from the
unmodified ``app/utils/assistant_sanitizer.py`` at base 5d88380 and frozen
as literals). Never regenerate the expected values from the current code:
that would turn the corpus into a tautology.

The corpus holds hand-written cases (benign prose, markdown, unicode, closed
and unclosed ``<think>`` blocks, attributes and casing, ``_lhs/_rhs``,
``Thinking Process:`` blocks and prefixes, ``<answer>`` wrappers, fenced and
inline code, block quotes, list fences, CRLF, nested and mixed markers, and
the adversarial shapes truncated small) plus 400 seeded random concatenations
of the sanitizer's marker tokens, which exercise the boundaries between the
markers that the rewritten scans must reproduce exactly.
"""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.utils.assistant_sanitizer import (  # noqa: E402
    sanitize_assistant_content,
    sanitize_chat_messages_content,
)

CORPUS_PATH = Path(__file__).parent / "fixtures" / "sanitizer_characterization_1215.json"
CORPUS = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


def test_corpus_is_not_vacuous():
    """The corpus must cover the shapes the change touches, and most entries
    must actually be rewritten by the sanitizer (an identity corpus would pass
    any implementation that returns its input)."""
    names = {entry["name"] for entry in CORPUS}
    for required in (
        "think_closed",
        "think_unclosed_tail",
        "think_no_gt",
        "answer_wrapped",
        "answer_unclosed_prefix",
        "fence_with_think",
        "thinking_process_block",
        "nested_mixed",
        "unicode_prose",
        "adv_think_space",
        "adv_think_lt",
        "adv_answer_space",
        "adv_blank_lines",
    ):
        assert required in names, required
    assert len(CORPUS) >= 400
    changed = sum(entry["input"] != entry["expected"] for entry in CORPUS)
    assert changed >= len(CORPUS) // 2, changed


@pytest.mark.parametrize("entry", CORPUS, ids=[entry["name"] for entry in CORPUS])
def test_output_is_byte_identical_to_pre_change(entry):
    got = sanitize_assistant_content(entry["input"])
    assert got.encode("utf-8") == entry["expected"].encode("utf-8")
    # The persistence-boundary alias must stay the same function.
    assert sanitize_chat_messages_content(entry["input"]) == got


# ``_lhs`` nested in a ``Thinking Process: ... </think>`` block opens a skipped
# inner block only when no word character precedes it (``x_lhs`` is an
# identifier). A word-preceded ``_lhs`` must NOT be treated as an inner block:
# the outer block then ends at the first ``</think>``. Expected values were
# taken from the unmodified sanitizer at base 5d88380, not from the current
# code. The word-character test is Unicode-aware (``\w``), hence the Latin-1,
# CJK and digit variants; the standalone and punctuation-prefixed cases are
# the controls, where the inner ``_lhs ... _rhs`` block IS skipped.
NESTED_LHS_WORD_BOUNDARY_CASES = [
    ("ascii_word_char", "Thinking Process: a x_lhs b </think> c _rhs d", "c _rhs d"),
    ("latin_word_char", "Thinking Process: a é_lhs b </think> c _rhs d", "c _rhs d"),
    ("cjk_word_char", "Thinking Process: a 中_lhs b </think> c _rhs d", "c _rhs d"),
    ("digit_word_char", "Thinking Process: a 9_lhs b </think> c _rhs d", "c _rhs d"),
    (
        "standalone_control",
        "Thinking Process: a _lhs b </think> c _rhs d",
        "Thinking Process: a  d",
    ),
    (
        "punctuation_control",
        "Thinking Process: a (_lhs b </think> c _rhs d",
        "Thinking Process: a ( d",
    ),
    ("top_level_word_char", "é_lhs x _rhs y", "é_lhs x _rhs y"),
]


@pytest.mark.parametrize(
    "raw,expected",
    [pytest.param(raw, expected, id=name) for name, raw, expected in NESTED_LHS_WORD_BOUNDARY_CASES],
)
def test_nested_lhs_respects_word_boundary(raw, expected):
    assert sanitize_assistant_content(raw).encode("utf-8") == expected.encode("utf-8")
