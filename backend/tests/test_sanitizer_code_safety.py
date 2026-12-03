"""Issue #1248: the canonical sanitizer removes reasoning without destroying
answer text — ``_lhs``/``_rhs`` identifiers and code-quoted ``<think>`` survive.
"""

import pytest

from app.utils.assistant_sanitizer import sanitize_assistant_content

_IDENTIFIER_CODE = (
    "```python\ndef split(expr_lhs, expr_rhs):\n    return expr_lhs + expr_rhs\n```"
)
_IDENTIFIER_PROSE = "Use node_lhs for the left side and node_rhs for the right side."


def test_lhs_rhs_identifiers_in_code_and_prose_survive():
    assert sanitize_assistant_content(_IDENTIFIER_CODE) == _IDENTIFIER_CODE
    assert sanitize_assistant_content(_IDENTIFIER_PROSE) == _IDENTIFIER_PROSE
    # Leading and whitespace-preceded legacy marker blocks are still removed.
    assert sanitize_assistant_content("_lhsdrop_rhsalso visible") == "also visible"
    assert (
        sanitize_assistant_content("before _lhsthinking_rhs after") == "before  after"
    )


@pytest.mark.parametrize(
    "text",
    [
        "To hide reasoning, models emit:\n```\n<think>\n```\n"
        "Then the final answer follows. Step 2: configure X.",
        "Example:\n```\n<think>reasoning</think>\n```\nThat's the format.",
        "The `<think>` tag marks reasoning. Remaining important answer text.",
    ],
)
def test_think_tags_inside_fenced_or_inline_code_survive(text):
    assert sanitize_assistant_content(text) == text


def test_real_reasoning_outside_code_spans_is_still_removed():
    assert sanitize_assistant_content("<think>\n```py\nx = 1\n```\n</think>Answer") == (
        "Answer"
    )
    # The quoted opener is skipped; the later, real unterminated block is
    # still cut (a scan that stops at the first, protected match leaks it).
    assert (
        sanitize_assistant_content("Use `<think>` tags.\n<think>leaked reasoning")
        == "Use `<think>` tags."
    )
