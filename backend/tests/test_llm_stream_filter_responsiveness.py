"""Wall-clock responsiveness of the streamed think filter (issue #1305).

``_ThinkStreamFilter.feed`` runs on the event loop: the streaming path
calls it for every provider delta. At the base commit the filter looks for
a ``<think>`` opener with a pattern whose tail is an unbounded run up to a
required ``>`` (``<think(?:\\s[^>]*)?>``). Every candidate opener therefore
rescans the rest of the buffer, so a buffer holding many *unclosed*
``<think `` prefixes costs (candidates x buffer length) with the GIL held.
Measured on the base commit (CPython 3.11): 38 ms at 7,000 characters and
605 ms at 28,000, against a plain-text control of 0.007 ms and 0.017 ms for
the same sizes.

This spec drives the REAL ``_ThinkStreamFilter`` imported from the tree
under test and holds it to two things:

* a fixed wall-clock budget per input size for one ``feed`` on the flood,
  derived from a generous per-character allowance (the same-size plain-text
  control can only raise that budget on a slow host, never lower it), and
* a growth bound between the two sizes. Its slack term means it bounds
  growth only once the small-size cost is above a few milliseconds: a cost
  that grows with the square of the input but stays well under a millisecond
  at the small size is separated by
  ``test_llm_stream_filter_responsiveness_scaling.py``, at 448,000 and
  3,580,000 characters.

The flood carries no ``>``, so it holds no opener: the filter must pass it
through unchanged. That is checked separately, so a "fix" that buys its
time by dropping the provider's content cannot pass this spec.

RED at base, GREEN after the fix.
"""

import time
from pathlib import Path

from app.services import llm_client as llm_client_module
from app.services.llm_client import _ThinkStreamFilter

# The backend package root, resolved from this file's own location (never a
# hardcoded absolute path): the spec must run against the tree it lives in.
_BACKEND_DIR = Path(__file__).resolve().parents[1]

# The two input sizes, as in the issue's measurement (7,000 and 28,000).
# They differ by 4x, which is what makes the growth bound meaningful: a
# linear implementation grows ~4x, a quadratic one grows ~16x.
_SMALL_SIZE = 7_000
_LARGE_SIZE = 28_000

# Readings are taken best-of-N: the minimum is the least contaminated
# sample of the intrinsic cost of one call, so a loaded CI runner can only
# make the measured cost larger, never smaller than the real work.
_REPEATS = 5

# Per-character allowance for the flood feed.
#
# The base spends ~5.5 us per character at 7,000 characters and ~21.6 us
# per character at 28,000 (the quadratic shape). A linear scan of the same
# buffer costs well under 0.1 us per character, so 1.5 us per character
# leaves more than 10x of headroom for a correct implementation (including
# a plain Python loop over the buffer) while staying ~3.5x below the base's
# small-size cost. CI runs on a loaded shared runner: the allowance is
# scaled by the input size, so a slower machine (which multiplies the
# measured time of BOTH the flood and the fix) keeps its headroom.
_PER_CHAR_BUDGET_MS = 0.0015

# The per-character allowance is the gate. This multiple of the plain-text
# control of the same size can only LOOSEN the budget (on a slow host the
# control reading rises with the flood reading), so this spec does not
# assert that the flood costs about what ordinary content costs: at the
# documented controls the allowance is 30x to 50x above this control term,
# and far more above the plain-text reading itself.
_CONTROL_MULTIPLE = 50.0

# ... but a noisy control reading (a machine hiccup during the control
# measurement) may not loosen the gate beyond this ceiling.
_HARD_CAP_MS = 100.0

# Growth bound between the two sizes. The input grows 4x, so a linear
# implementation grows ~4x; 8x allows 2x of headroom over that. The
# absolute slack absorbs timer noise when both readings are sub-millisecond
# (it is far below the base's measured 605 ms at 28,000 characters, so it
# cannot turn the quadratic shape into a pass).
_MAX_GROWTH_FACTOR = 8.0
_GROWTH_SLACK_MS = 5.0

# The plain-text control must itself be fast. It costs ~0.02 ms at the
# base; 100 ms is a ceiling, not a target: a reading above it means the
# host is too noisy for the comparison to mean anything.
_CONTROL_CEILING_MS = 100.0


def _flood(size: int) -> str:
    """The issue's input shape: many unclosed ``<think `` openers.

    No ``>`` follows any of them, so the buffer holds no complete opener.
    """
    head = "<think " * (size // 7)
    return head + "x" * (size - len(head))


def _plain(size: int) -> str:
    """A same-size control: ordinary content with no marker at all."""
    return "y" * size


def _measure(payload: str) -> "tuple[float, str]":
    """Best-of-N wall-clock milliseconds for one ``feed``, plus its output.

    The filter is first given a short answer so it has left the prefix
    region (content mode) -- the mode the streaming path uses once any
    answer text has been fed.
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


def _budget_ms(size: int, control_ms: float) -> float:
    """The wall-clock budget for one ``feed`` of ``size`` characters."""
    return min(
        max(_PER_CHAR_BUDGET_MS * size, _CONTROL_MULTIPLE * control_ms),
        _HARD_CAP_MS,
    )


def test_filter_module_comes_from_the_tree_under_test() -> None:
    """The filter under test must be the tree's copy, not an installed one."""
    module_path = Path(llm_client_module.__file__).resolve()
    assert module_path.is_relative_to(_BACKEND_DIR), (
        f"app.services.llm_client was imported from {module_path}, "
        f"not from the tree under test ({_BACKEND_DIR})"
    )


def test_feed_stays_within_budget_on_unclosed_opener_flood() -> None:
    """One ``feed`` on an unclosed-opener flood must stay inside its budget.

    Measured at two input sizes against plain-text controls of the same
    sizes, with a growth bound between them.
    """
    small_flood_ms, _ = _measure(_flood(_SMALL_SIZE))
    large_flood_ms, _ = _measure(_flood(_LARGE_SIZE))
    small_control_ms, _ = _measure(_plain(_SMALL_SIZE))
    large_control_ms, _ = _measure(_plain(_LARGE_SIZE))

    small_budget = _budget_ms(_SMALL_SIZE, small_control_ms)
    large_budget = _budget_ms(_LARGE_SIZE, large_control_ms)

    report = (
        f"unclosed-opener flood: {_SMALL_SIZE} chars took {small_flood_ms:.3f} ms "
        f"(plain-text control {small_control_ms:.4f} ms, budget {small_budget:.3f} ms); "
        f"{_LARGE_SIZE} chars took {large_flood_ms:.3f} ms "
        f"(plain-text control {large_control_ms:.4f} ms, budget {large_budget:.3f} ms)"
    )

    assert small_control_ms <= _CONTROL_CEILING_MS, (
        "the plain-text control was not fast enough for the comparison to "
        f"mean anything: {report}"
    )
    assert large_control_ms <= _CONTROL_CEILING_MS, (
        "the plain-text control was not fast enough for the comparison to "
        f"mean anything: {report}"
    )
    assert small_flood_ms <= small_budget, (
        f"feed on an unclosed-opener flood exceeded its wall-clock budget: {report}"
    )
    assert large_flood_ms <= large_budget, (
        f"feed on an unclosed-opener flood exceeded its wall-clock budget: {report}"
    )
    assert large_flood_ms <= _MAX_GROWTH_FACTOR * small_flood_ms + _GROWTH_SLACK_MS, (
        f"feed cost on an unclosed-opener flood grew faster than linearly "
        f"with the buffer: {report}"
    )


def test_flood_content_is_not_dropped_to_buy_time() -> None:
    """The flood holds no opener, so the filter must pass it through whole.

    Without this, a "fix" that made ``feed`` fast by discarding (or
    deferring) the provider's content would satisfy the budget above.
    """
    for size in (_SMALL_SIZE, _LARGE_SIZE):
        payload = _flood(size)
        _, output = _measure(payload)
        assert output == payload, (
            f"feed returned {len(output)} of the {len(payload)} characters of "
            "an opener-free flood; ordinary content must pass through the "
            "filter unchanged"
        )
