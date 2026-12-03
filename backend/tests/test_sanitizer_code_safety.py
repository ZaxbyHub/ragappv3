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


# Review follow-up: protected spans are decided on the text without the blocks
# being removed, block passes settle before the tail pass, and back-to-back
# legacy blocks go in one call.


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "<think>User typed a stray ` char.</think>Here is part one. "
            "<think>Now the ` is unmatched; continue.</think>Here is part two.",
            "Here is part one. Here is part two.",
        ),
        ("<think>a\n```\nb</think>Mid\n<think>second</think>Final", "Mid\nFinal"),
        ("<think>the ` char</think>Mid <think>sec ` x</think>Final", "Mid Final"),
        # A later pass's removal unprotects an earlier pass's block.
        (
            "Thinking Process: the ` char</think>Answer <think>r ` x</think> done",
            "Answer  done",
        ),
        ("_lhsthe ` char_rhsAnswer <think>r ` x</think> done", "Answer  done"),
    ],
)
def test_backticks_inside_removed_reasoning_do_not_cost_the_answer(text, expected):
    assert sanitize_assistant_content(text) == expected


def test_inline_code_span_does_not_cross_a_blank_line():
    # The stray backtick cannot pair across the paragraph break with the
    # first backtick of `x`, so the reasoning block is not protected.
    assert (
        sanitize_assistant_content(
            "A stray ` here.\n\n<think>reasoning</think>Answer with `x`"
        )
        == "A stray ` here.\n\nAnswer with `x`"
    )


def test_back_to_back_legacy_blocks_are_removed_in_one_call():
    assert sanitize_assistant_content("_lhsa_rhs_lhsb_rhsAnswer") == "Answer"
    assert (
        sanitize_assistant_content("_lhsplan_rhs_lhsmore plan_rhs\nFinal answer.")
        == "Final answer."
    )


def test_leading_whitespace_does_not_hide_a_thinking_process_line():
    assert sanitize_assistant_content("\n\nThinking Process: plan\nAnswer") == "Answer"


_IDEMPOTENCY_CORPUS = [
    _IDENTIFIER_CODE,
    _IDENTIFIER_PROSE,
    "_lhsa_rhs_lhsb_rhsAnswer",
    "Use `<think>` tags.\n<think>leaked reasoning",
    "<think>the ` char</think>Mid <think>sec ` x</think>Final",
    "Thinking Process: the ` char</think>Answer <think>r ` x</think> done",
    "\n\nThinking Process: plan\nAnswer",
    # A removal exposes a block an earlier pass had to keep.
    "Thinking Process:\n\n- ~~~</think>_lhs_rhs<THINK a=1>",
    # Trimming the indent turns the first line into a fence opener.
    "    ```\r\n```\n\n\\`Thinking Process:_rhs    <THINK a=1>\\````",
    # Removing the block creates a fence whose info string covers the cut.
    "```_lhs`\\`- \\`- - - ```````_rhs ",
    "``<answer>- - \\`<THINK a=1><answer>`</answer>``</answer>",
]


@pytest.mark.parametrize("text", _IDEMPOTENCY_CORPUS)
def test_sanitizer_is_idempotent(text):
    once = sanitize_assistant_content(text)
    assert sanitize_assistant_content(once) == once
