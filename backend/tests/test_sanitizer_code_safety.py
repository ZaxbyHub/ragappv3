"""Issue #1248: the canonical sanitizer removes reasoning without destroying
answer text — ``_lhs``/``_rhs`` identifiers and code-quoted ``<think>`` survive.
"""

import time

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


# Review follow-up: code is tracked on the text being kept, so code inside a
# removed reasoning block (of any kind) never protects a later block, which
# the unterminated-tail pass would then cut together with the answer.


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
        # Code inside a block of another kind.
        (
            "Thinking Process: the ` char</think>Answer <think>r ` x</think> done",
            "Answer  done",
        ),
        ("_lhsthe ` char_rhsAnswer <think>r ` x</think> done", "Answer  done"),
        # A later block that starts with "Thinking Process:" keeps its closer.
        (
            "<think>a ` b</think>Mid <think>Thinking Process: c ` d</think>Final",
            "Mid Final",
        ),
        (
            "<think>plan with a ` tick</think>\n"
            "<think>Thinking Process: more ` steps</think>\nThe answer is 42.",
            "The answer is 42.",
        ),
        ("<think>\n```\ncode\n</think><think>Thinking Process: x</think>Answer", "Answer"),
        ("_lhsa ` b_rhsMid <think>Thinking Process: c ` d</think>Final", "Mid Final"),
        # No bound on how many blocks in a row carry a stray backtick.
        ("<think>a ` b</think>" * 20 + "Final", "Final"),
        (
            " ".join(f"<think>a ` b</think>w{i}" for i in range(20)) + " Final",
            " ".join(f"w{i}" for i in range(20)) + " Final",
        ),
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
    assert sanitize_assistant_content("_lhsa_rhs" * 9 + "Answer") == "Answer"
    assert (
        sanitize_assistant_content("_lhsplan_rhs_lhsmore plan_rhs\nFinal answer.")
        == "Final answer."
    )


def test_legacy_block_right_after_a_removed_block_is_a_marker():
    # The identifier rule looks at the kept text: a removal point is a boundary.
    assert sanitize_assistant_content("x<think>r</think>_lhsplan_rhs Answer") == "x Answer"


def test_quoted_tags_with_a_real_closer_later_are_kept():
    text = "Use `<think>` tags and `</think>` closes."
    assert sanitize_assistant_content(text) == text


def test_leading_unicode_whitespace_does_not_hide_a_fence():
    assert (
        sanitize_assistant_content("\xa0```\nfoo\n```\n<think>r</think>Answer")
        == "```\nfoo\n```\nAnswer"
    )


_IDEMPOTENCY_CORPUS = [
    _IDENTIFIER_CODE,
    _IDENTIFIER_PROSE,
    "_lhsa_rhs_lhsb_rhsAnswer",
    "Use `<think>` tags.\n<think>leaked reasoning",
    "<think>the ` char</think>Mid <think>sec ` x</think>Final",
    "Thinking Process: the ` char</think>Answer <think>r ` x</think> done",
    "<think>a ` b</think>Mid <think>Thinking Process: c ` d</think>Final",
    "_lhsa_rhs" * 5 + "Answer",
    "\xa0```\nfoo\n```\n<think>r</think>Answer",
    "Thinking Process:\n\n- ~~~</think>_lhs_rhs<THINK a=1>",
    # Trimming the indent turns the first line into a fence opener.
    "    ```\r\n```\n\n\\`Thinking Process:_rhs    <THINK a=1>\\````",
    # Removing the block creates a fence whose info string covers the cut.
    "```_lhs`\\`- \\`- - - ```````_rhs ",
]


@pytest.mark.parametrize("text", _IDEMPOTENCY_CORPUS)
def test_sanitizer_is_idempotent(text):
    once = sanitize_assistant_content(text)
    assert sanitize_assistant_content(once) == once


def test_quoted_opener_on_the_same_line_does_not_stop_the_scan():
    assert (
        sanitize_assistant_content("Use `<think>` tags. <think>leaked reasoning")
        == "Use `<think>` tags."
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A complete <think> block inside a Thinking Process block is skipped,
        # so the block ends at its own closer.
        ("Thinking Process: a <think>b</think> c</think>Ans", "Ans"),
        # Same for a legacy block inside it.
        ("Thinking Process: _lhs x </think> _rhs </think>Ans", "Ans"),
        # A complete <think> block inside a legacy block is skipped too.
        ("_lhs <think>x _rhs y</think> z", "_lhs  z"),
    ],
)
def test_nested_blocks_keep_the_former_pass_precedence(text, expected):
    assert sanitize_assistant_content(text) == expected


def test_fence_on_a_line_joined_by_a_removal_protects_code():
    text = "<think>r</think>```\n<think>x</think>\n```\nA"
    assert sanitize_assistant_content(text) == "```\n<think>x</think>\n```\nA"


def test_fence_info_string_is_code():
    text = "```<think>\nbody\n```\nAnswer"
    assert sanitize_assistant_content(text) == text


_SCALE = 50_000
_CHAIN = 10_000


@pytest.mark.parametrize(
    "text, expected",
    [
        # One distant _rhs after many nested <think> blocks.
        ("Answer. _lhs" + "<think>x</think>" * _SCALE + "_rhs", "Answer."),
        # Many nested _lhs candidates inside one Thinking Process block.
        (
            "Thinking Process: " + " _lhs <think>" * _SCALE + "</think>",
            "Thinking Process:  _lhs",
        ),
        (
            "Thinking Process: " + " _lhs<think>a</think>" * _SCALE + "</think> _rhs",
            "Thinking Process:",
        ),
        # Many _lhs openers whose only _rhs lies inside a later <think> block.
        ("_lhs " * _SCALE + "<think>_rhs</think>", ("_lhs " * _SCALE).strip()),
        # Many unclosed <think> openers.
        ("Answer." + "<think>" * _SCALE, "Answer."),
        # Many openers that each fail after walking one shared nested chain.
        ("_lhs<think>_rhs</think>" * _CHAIN, "_lhs" * _CHAIN),
        (
            "Thinking Process: " * _CHAIN + " _lhs" * _CHAIN + "<think>a</think>",
            ("Thinking Process: " * _CHAIN + " _lhs" * _CHAIN).strip(),
        ),
        (
            "Thinking Process: " * _CHAIN + "<think>a</think>" * _CHAIN,
            ("Thinking Process: " * _CHAIN).strip(),
        ),
        # One long line of list markers, parsed as a container prefix.
        ("<think>\n" + "- " * 250_000, ""),
    ],
    ids=[
        "lhs-nested-think",
        "tp-lhs-think",
        "tp-lhs-think-rhs",
        "lhs-far-rhs",
        "think-unclosed",
        "lhs-shared-chain",
        "tp-shared-lhs-candidates",
        "tp-shared-think-chain",
        "list-marker-run",
    ],
)
def test_block_matching_is_linear_on_many_openers(text, expected):
    """Each opener's block end is a bisect over marker positions found once;
    searching forward from every opener took tens of seconds on these."""
    start = time.perf_counter()
    result = sanitize_assistant_content(text)
    duration = time.perf_counter() - start
    assert result == expected
    assert duration < 2.0, (
        "sanitize_assistant_content took %.1fs on a %d-char input; block "
        "matching must not rescan the text from every opener" % (duration, len(text))
    )


def test_thinking_process_block_consumes_whitespace_after_its_closer():
    assert (
        sanitize_assistant_content("Intro. Thinking Process: plan</think>\n\nAnswer.")
        == "Intro. Answer."
    )
    assert sanitize_assistant_content("A<think>x</think>B") == "AB"


@pytest.mark.parametrize(
    "text, expected",
    [
        # A closing run must not reopen a span: reasoning between inline
        # code spans of the same length is removed.
        ("Use `x` then <think>r</think>and `y`.", "Use `x` then and `y`."),
        ("Call `a` or `b`. <think>plan</think>Then `c`.", "Call `a` or `b`. Then `c`."),
        # Backticks inside a fence do not pair with a stray run before it.
        ("Stray ` x <think>r</think>Ans\n```\nfoo ` \n```", "Stray ` x Ans\n```\nfoo ` \n```"),
        ("Note ` here <think>r</think>Ok\n```\n` code\n```", "Note ` here Ok\n```\n` code\n```"),
    ],
)
def test_reasoning_between_inline_spans_and_fences_is_removed(text, expected):
    assert sanitize_assistant_content(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        # Backtick runs either side of a removed block do not fuse into code
        # that protects a later unterminated block ...
        ("See ``<think>a</think>`<think>SECRET ```", "See ```"),
        # ... nor stop protecting a code-quoted <think> in the answer.
        ("`<think>`<think>SECRET</think>``x``", "`<think>```x``"),
    ],
)
def test_runs_around_a_removed_block_do_not_change_code_for_a_later_one(text, expected):
    assert sanitize_assistant_content(text) == expected
