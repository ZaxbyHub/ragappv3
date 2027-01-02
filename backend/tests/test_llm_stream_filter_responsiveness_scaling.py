"""Large-size cost of the streamed think filter on an unclosed-opener flood (issue #1305).

``test_llm_stream_filter_responsiveness.py`` holds one ``feed`` of the real
``_ThinkStreamFilter`` to a budget at 7,000 and 28,000 characters. Those
budgets cannot separate a linear opener search from one that stays
quadratic but is cheap at those sizes: a search that rescans the rest of the
buffer once per candidate opener passes them (about 0.7 ms at 7,000
characters against a 10.5 ms budget) while costing 725 ms at 448,000.

This spec drives the REAL ``_ThinkStreamFilter`` imported from the tree under
test on the same flood at 448,000 and 3,580,000 characters (8x apart) and
holds it to two things:

* a budget of 0.0001 ms per character, 15x tighter than the smaller spec's
  allowance, and
* a growth bound between the two sizes (linear grows 8x; the bound is 20x).

It does not repeat the plain-text control: a correct fix that walks the
buffer in Python would exceed a tight control multiple, and the smaller
spec's control term only ever loosens its budget, so it does not hold the
flood to the control's cost either. The sizes run in ascending order and each
is asserted before the next runs, so a quadratic filter fails at the small
size instead of paying the large one.

Two more shapes are held to a per-character budget or a growth bound. A
search that gives up only for a literal space, or that looks for the closing
``>`` before deciding whether a head is an opener, passes everything above
and stays quadratic on a tab-headed flood and on a flood of ``<think`` heads
followed by a word character. The tab-headed flood is held to the
per-character budget at 448,000 characters; the non-opener-head flood is
held to a growth bound between 224,000 and 896,000 characters.
"""

import time
from pathlib import Path

from app.services import llm_client as llm_client_module
from app.services.llm_client import _ThinkStreamFilter

_BACKEND_DIR = Path(__file__).resolve().parents[1]

_SMALL_SIZE = 448_000
_LARGE_SIZE = 3_580_000

# Per-character allowance for one ``feed`` on the flood. A linear search of
# the buffer costs well under 0.001 us per character in C and about 50 ns
# per character as a Python loop over every character, so 0.1 us per
# character leaves about 2x of headroom for such a loop on this host, and
# far more for the C-level scan the tree uses.
_PER_CHAR_BUDGET_MS = 0.0001

# The input grows 8x; a linear implementation grows ~8x. 20x allows 2.5x of
# headroom. A search that rescans the rest of the buffer once per candidate
# opener grows about 60x over the same step.
_MAX_GROWTH_FACTOR = 20.0

# For the non-opener-head flood (4x the size): a linear implementation grows
# ~4x; a search that rescans the rest of the buffer at every head grows about
# 14x. Against a linear implementation the bound leaves 2x of headroom (1.75x
# against the rescan); measured ratios for a linear search vary more than
# that step suggests (2.3x to 6x was observed), so this gate has no absolute
# slack and is the tighter of the two here.
_MAX_GROWTH_FACTOR_NON_OPENER = 8.0

_REPEATS = 5


def _flood(size: int) -> str:
    """The issue's input shape, as in the smaller spec: unclosed ``<think `` openers."""
    head = "<think " * (size // 7)
    return head + "x" * (size - len(head))


def _measure(payload: str) -> tuple[float, str]:
    """Best-of-N wall-clock milliseconds for one ``feed``, plus its output.

    The filter is first given a short answer so it is in content mode.
    """
    best = float("inf")
    output = ""
    for _ in range(_REPEATS):
        flt = _ThinkStreamFilter()
        flt.feed("Answer:\n")
        start = time.perf_counter()
        out = flt.feed(payload)
        elapsed = (time.perf_counter() - start) * 1000.0
        if elapsed < best:
            best = elapsed
            output = out
    return best, output


def test_filter_module_comes_from_the_tree_under_test() -> None:
    """The filter under test must be the tree's copy, not an installed one."""
    module_path = Path(llm_client_module.__file__).resolve()
    assert module_path.is_relative_to(_BACKEND_DIR), (
        f"app.services.llm_client was imported from {module_path}, "
        f"not from the tree under test ({_BACKEND_DIR})"
    )


def test_feed_stays_linear_on_a_large_unclosed_opener_flood() -> None:
    """One ``feed`` on a large unclosed-opener flood must stay linear.

    Each size is checked for content first, then against its budget, before
    the next size is measured; the growth bound is checked last.
    """
    readings: dict[int, float] = {}
    for size in (_SMALL_SIZE, _LARGE_SIZE):
        payload = _flood(size)
        elapsed_ms, output = _measure(payload)
        assert output == payload, (
            f"feed returned {len(output)} of the {len(payload)} characters of "
            "an opener-free flood; ordinary content must pass through the "
            "filter unchanged"
        )
        budget_ms = _PER_CHAR_BUDGET_MS * size
        assert elapsed_ms <= budget_ms, (
            f"feed on a {size}-character unclosed-opener flood took "
            f"{elapsed_ms:.3f} ms, over its {budget_ms:.1f} ms budget"
        )
        readings[size] = elapsed_ms

    small_ms, large_ms = readings[_SMALL_SIZE], readings[_LARGE_SIZE]
    assert large_ms <= _MAX_GROWTH_FACTOR * small_ms, (
        f"feed cost on an unclosed-opener flood grew faster than linearly "
        f"with the buffer: {small_ms:.3f} ms at {_SMALL_SIZE} characters, "
        f"{large_ms:.3f} ms at {_LARGE_SIZE} characters ({large_ms / small_ms:.1f}x "
        f"for {_LARGE_SIZE // _SMALL_SIZE}x the size, bound {_MAX_GROWTH_FACTOR:.0f}x)"
    )


def test_feed_stays_within_budget_on_a_tab_headed_unclosed_opener_flood() -> None:
    """The same bound holds when the openers are headed by a tab.

    A search that stops at the first candidate only for a literal space, and
    rescans the rest of the buffer for every other whitespace character,
    passes the space-headed flood above.
    """
    size = 448_000
    payload = "<think\t" * (size // 7)
    elapsed_ms, output = _measure(payload)
    assert output == payload, (
        "a tab-headed opener-free flood was not passed through unchanged"
    )
    budget_ms = _PER_CHAR_BUDGET_MS * len(payload)
    assert elapsed_ms <= budget_ms, (
        f"feed on a {len(payload)}-character tab-headed unclosed-opener flood "
        f"took {elapsed_ms:.3f} ms, over its {budget_ms:.1f} ms budget"
    )


def test_fragmented_prefix_whitespace_stays_fast() -> None:
    """One-character leading whitespace feeds must not scan the hold in Python."""
    from app.services.llm_client import _PREFIX_HOLD_LIMIT

    flt = _ThinkStreamFilter()
    start = time.perf_counter()
    for _ in range(_PREFIX_HOLD_LIMIT):
        assert flt.feed(" ") == ""
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert elapsed_ms < 750.0, (
        f"{_PREFIX_HOLD_LIMIT} one-space feeds took {elapsed_ms:.1f} ms; "
        "prefix whitespace handling rescanned the held buffer in Python"
    )
    assert flt.finish() == " " * _PREFIX_HOLD_LIMIT


def test_feed_stays_linear_on_a_non_opener_head_flood() -> None:
    """``<think`` followed by a word character is not an opener, but is still a head.

    A search that looks for the closing ``>`` before deciding whether the head
    is an opener rescans the rest of the buffer at every one of these. Each
    head costs a Python step here, so the cost is held to its growth between
    two sizes (4x apart; linear grows 4x) rather than to a per-character
    budget.
    """
    readings: dict[int, float] = {}
    for size in (224_000, 896_000):
        payload = "<thinkx" * (size // 7)
        elapsed_ms, output = _measure(payload)
        assert output == payload, (
            "a non-opener-head flood was not passed through unchanged"
        )
        readings[len(payload)] = elapsed_ms

    small_ms, large_ms = readings.values()
    assert large_ms <= _MAX_GROWTH_FACTOR_NON_OPENER * small_ms, (
        f"feed cost on a non-opener-head flood grew faster than linearly with "
        f"the buffer: {small_ms:.3f} ms and {large_ms:.3f} ms for 4x the size "
        f"({large_ms / small_ms:.1f}x, bound {_MAX_GROWTH_FACTOR_NON_OPENER:.0f}x)"
    )
