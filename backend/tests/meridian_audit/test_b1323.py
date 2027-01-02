"""Acceptance checks for ragappv3 issue #1423.

Keep thought-stream filtering linear across long and split blocks.

Target: ``app.services.llm_client._ThinkStreamFilter`` (imported below).

Check classes:

* ``test_b1323_ac01`` - DISCRIMINATING. Closed-block flood.
  RED at base (quadratic growth), GREEN after the fix (linear growth).
* ``test_b1323_ac02`` - DISCRIMINATING. Unclosed-delta flood.
  RED at base (quadratic growth), GREEN after the fix (linear growth).
* ``test_b1323_ac03`` - PRESERVING. Byte-identical output contract.
  GREEN at base and GREEN after the fix.
* ``test_b1323_ac04`` - PRESERVING. Split closing tag at the resumed-search
  boundary. GREEN at base and GREEN after the fix.

Tag constants use ``\\x`` escapes so literal angle brackets cannot be mangled:
OPEN is ``<think>``, CLOSE is ``</think>``. Real close tags are case-insensitive.
lhs mode uses ``_lhs`` as opener and ``_rhs`` as close. The 1 MiB single-feed
guard lives in the caller, not in the filter, so no check here feeds >= 1 MiB.
"""

import time

from app.services.llm_client import _ThinkStreamFilter

# Escaped tags: OPEN == "<think>", CLOSE == "</think>".
OPEN = "\x3cthink\x3e"
CLOSE = "\x3c/think\x3e"

# ---------------------------------------------------------------------------
# AC01 constants - closed-block flood, one feed of (OPEN + "a" + CLOSE) * k.
#
# Per block: len(OPEN) + 1 + len(CLOSE) = 7 + 1 + 8 = 16 chars.
#   k = 2_000 -> 32_000 chars (small), k = 8_000 -> 128_000 chars (large),
#   a 4x size ratio.
#
# Expected scaling:
#   * linear fix -> large ~= 4x small (both tens of ms on the authoring host)
#   * quadratic base -> large ~= 16x small. Observed on the authoring host:
#     k=4000 ~0.7-0.8 s, k=16000 ~13-14 s (~16-18x for 4x), so k=2000
#     ~0.18 s and k=8000 ~3.2 s. Local/CI speed varies by 2-3x; the bounds
#     below are ratio-based plus an absolute per-char ceiling, so a slower or
#     faster host still separates quadratic from linear.
#
# Bounds:
#   * growth bound: large_ms <= 6.0 * small_ms + 250.0 ms slack.
#     Linear ratio 4x passes with wide margin; quadratic ratio ~16x fails
#     unless the host is implausibly >10x faster than observed.
#   * per-char budget: 0.005 ms/char (5 us/char) over the large payload =
#     640 ms at 128_000 chars. Quadratic base costs ~25 us/char at k=8000;
#     a linear implementation costs well under 0.5 us/char (>=10x headroom).
# ---------------------------------------------------------------------------
AC01_SMALL_K = 2_000
AC01_LARGE_K = 8_000
AC01_BEST_OF = 3
AC01_GROWTH_FACTOR = 6.0
AC01_GROWTH_SLACK_MS = 250.0
AC01_PER_CHAR_MS = 0.005

# ---------------------------------------------------------------------------
# AC02 constants - unclosed-delta flood: one OPEN feed, then n feeds of
# AC02_DELTA_LEN chars, timed on the delta loop only.
#
#   n = 5_000 -> 80_000 buffered chars (small),
#   n = 20_000 -> 320_000 buffered chars (large), a 4x ratio.
#   Both stay under the 512 KiB trim threshold (524_288), so the buffer
#   length assertion (n * 16) is stable.
#
# Expected scaling:
#   * linear fix -> large ~= 4x small (tens of ms).
#   * quadratic base (full-buffer rescan per feed) -> large ~= 16x small.
#     Observed on the authoring host: n=5000 ~0.33 s, n=20000 ~4.7-6.1 s.
#     Both regex rescan and repeated string concat are quadratic; the bound
#     must fail either way.
#
# Bounds:
#   * growth bound: large_ms <= 6.0 * small_ms + 500.0 ms slack.
#     Fails at base for any host up to ~6x faster than observed.
#   * per-char budget: 0.003 ms/char (3 us/char) over 320_000 chars =
#     960 ms. Quadratic base costs ~15 us/char; linear costs <0.5 us/char.
# ---------------------------------------------------------------------------
AC02_SMALL_N = 5_000
AC02_LARGE_N = 20_000
AC02_BEST_OF = 2
AC02_DELTA_LEN = 16
AC02_GROWTH_FACTOR = 6.0
AC02_GROWTH_SLACK_MS = 500.0
AC02_PER_CHAR_MS = 0.003
AC02_DELTA = "r" * AC02_DELTA_LEN

# ---------------------------------------------------------------------------
# AC03 corpus - byte-identical output contract.
#
# Each row: (name, input, expected visible+finish output, split_invariant).
# split_invariant means every two-part split of the input must produce the
# same total output as the single feed. Rows with a think tag AFTER answer
# text has streamed are marked False: per the spec, once answer text streams,
# later think tags are only recognized when complete within one feed, so a
# split can legitimately change those rows. They are asserted single-chunk
# only (plus the dedicated close-tag split case below).
# ---------------------------------------------------------------------------
_AC03_CORPUS = (
    ("closed_then_answer", OPEN + "reasoning" + CLOSE + "Answer", "Answer", True),
    ("mixed_case_close", OPEN + "t" + "\x3c/Think\x3e" + "Answer", "Answer", True),
    (
        "mixed_case_open",
        "\x3cTHINK\x3e" + "t" + "\x3c/Think\x3e" + "Answer",
        "Answer",
        True,
    ),
    (
        "opener_attributes",
        "\x3cthink data-x=\"1\"\x3e" + "t" + CLOSE + "Answer",
        "Answer",
        True,
    ),
    ("answer_before_block", "Hi" + OPEN + "t" + CLOSE + "there", "Hithere", False),
    (
        "answer_then_complete_block",
        "Answer" + OPEN + "x" + CLOSE + "!",
        "Answer!",
        False,
    ),
    (
        "multiple_blocks",
        OPEN + "a" + CLOSE + OPEN + "b" + CLOSE + "Answer",
        "Answer",
        True,
    ),
    (
        "thinking_process_marker",
        "Thinking Process:\n" + OPEN + "t" + CLOSE + "Answer",
        "Answer",
        True,
    ),
    (
        "leading_whitespace",
        "  \n" + OPEN + "t" + CLOSE + "Answer",
        "  \nAnswer",
        True,
    ),
    ("leading_whitespace_only", "   ", "   ", True),
    (
        "lhs_tokens_untouched",
        OPEN + "t" + CLOSE + "keep _lhs and _rhs",
        "keep _lhs and _rhs",
        True,
    ),
    ("unterminated_block", OPEN + "t", "", True),
    ("partial_opener_hold", "\x3cthi", "\x3cthi", True),
)

# AC04 probe sizes: short reasoning prefix plus doc-size prefixes.
_AC04_PREFIXES = ("reasoning", "r" * 100, "r" * 1000)
# AC04 close-tag variants: ordinary close tag plus mixed case.
_AC04_CLOSES = (CLOSE, "\x3c/THINK\x3e", "\x3c/Think\x3e")
_AC04_ANSWER = "Answer"


def _best_ms(trials, run):
    """Run ``run`` ``trials`` times; return (min_elapsed_ms, all_outputs)."""
    best = None
    outputs = []
    for _ in range(trials):
        t0 = time.perf_counter()
        output = run()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        outputs.append(output)
        if best is None or elapsed_ms < best:
            best = elapsed_ms
    return best, outputs


def _total_single(text):
    """Visible output of one feed plus finish() for a fresh filter."""
    flt = _ThinkStreamFilter()
    return flt.feed(text) + flt.finish()


def _total_split(text, cut):
    """Visible output of two feeds (cut) plus finish() for a fresh filter."""
    flt = _ThinkStreamFilter()
    return flt.feed(text[:cut]) + flt.feed(text[cut:]) + flt.finish()


def test_b1323_ac01():
    """AC01: closed-block flood stays linear. RED at base, GREEN after the fix.

    Feeds (OPEN + "a" + CLOSE) * k in ONE call to a fresh real filter for two
    k sizes 4x apart, best-of-3 timing. Asserts no visible output, empty
    finish, a growth bound and a per-character budget so a quadratic base
    fails while a linear fix passes.
    """
    payload_small = (OPEN + "a" + CLOSE) * AC01_SMALL_K
    payload_large = (OPEN + "a" + CLOSE) * AC01_LARGE_K

    def run(payload):
        flt = _ThinkStreamFilter()
        visible = flt.feed(payload)
        finished = flt.finish()
        return visible, finished

    small_ms, small_out = _best_ms(AC01_BEST_OF, lambda: run(payload_small))
    large_ms, large_out = _best_ms(AC01_BEST_OF, lambda: run(payload_large))

    for label, outputs in (("small", small_out), ("large", large_out)):
        for visible, finished in outputs:
            assert visible == "", (
                "test_b1323_ac01 [%s]: complete think blocks must produce no "
                "visible output, got %r" % (label, visible)
            )
            assert finished == "", (
                "test_b1323_ac01 [%s]: finish() must return empty string "
                "inside/after think blocks, got %r" % (label, finished)
            )

    growth_limit = AC01_GROWTH_FACTOR * small_ms + AC01_GROWTH_SLACK_MS
    assert large_ms <= growth_limit, (
        "test_b1323_ac01: growth bound exceeded (quadratic base): "
        "large=%.1fms small=%.1fms limit=%.1fms "
        "(4x input must stay within 6x time + slack)"
        % (large_ms, small_ms, growth_limit)
    )

    per_char_limit = AC01_PER_CHAR_MS * len(payload_large)
    assert large_ms <= per_char_limit, (
        "test_b1323_ac01: per-character budget exceeded (quadratic base): "
        "large=%.1fms budget=%.1fms chars=%d"
        % (large_ms, per_char_limit, len(payload_large))
    )


def _ac02_trial(n):
    """One AC02 trial: OPEN feed, timed delta loop, then state checks.

    Returns (loop_ms, opened_visible, all_deltas_empty, buffer_len, finished).
    """
    flt = _ThinkStreamFilter()
    opened = flt.feed(OPEN)
    all_empty = True
    t0 = time.perf_counter()
    for _ in range(n):
        if flt.feed(AC02_DELTA) != "":
            all_empty = False
    loop_ms = (time.perf_counter() - t0) * 1000.0
    buffer_len = len(flt.buffer)
    finished = flt.finish()
    return loop_ms, opened, all_empty, buffer_len, finished


def test_b1323_ac02():
    """AC02: unclosed-delta flood stays linear. RED at base, GREEN after the fix.

    Fresh filter, feed OPEN once, then feed n deltas of 16 chars for two n
    sizes 4x apart. Times only the delta loop, best-of-2. Asserts every delta
    feed is invisible, buffer length equals n*16 before finish, finish() is
    empty (still inside thinking), plus per-delta/per-char budget and growth
    bound so the quadratic base (regex rescan and/or string concat) fails.
    """
    small_trials = [_ac02_trial(AC02_SMALL_N) for _ in range(AC02_BEST_OF)]
    large_trials = [_ac02_trial(AC02_LARGE_N) for _ in range(AC02_BEST_OF)]

    small_ms = min(t[0] for t in small_trials)
    large_ms = min(t[0] for t in large_trials)

    for n, trials in (
        (AC02_SMALL_N, small_trials),
        (AC02_LARGE_N, large_trials),
    ):
        expected_buf = n * AC02_DELTA_LEN
        for loop_ms, opened, all_empty, buffer_len, finished in trials:
            assert opened == "", (
                "test_b1323_ac02: OPEN feed must be invisible, got %r"
                % (opened,)
            )
            assert all_empty, (
                "test_b1323_ac02 [n=%d]: every unclosed delta feed must be "
                "invisible" % n
            )
            assert buffer_len == expected_buf, (
                "test_b1323_ac02 [n=%d]: buffer length before finish must "
                "equal n*16=%d, got %d" % (n, expected_buf, buffer_len)
            )
            assert finished == "", (
                "test_b1323_ac02 [n=%d]: finish() inside thinking must be "
                "empty, got %r" % (n, finished)
            )

    growth_limit = AC02_GROWTH_FACTOR * small_ms + AC02_GROWTH_SLACK_MS
    assert large_ms <= growth_limit, (
        "test_b1323_ac02: growth bound exceeded (quadratic base): "
        "large=%.1fms small=%.1fms limit=%.1fms "
        "(4x input must stay within 6x time + slack)"
        % (large_ms, small_ms, growth_limit)
    )

    large_chars = AC02_LARGE_N * AC02_DELTA_LEN
    per_char_limit = AC02_PER_CHAR_MS * large_chars
    assert large_ms <= per_char_limit, (
        "test_b1323_ac02: per-character budget exceeded (quadratic base): "
        "large=%.1fms budget=%.1fms chars=%d"
        % (large_ms, per_char_limit, large_chars)
    )


def test_b1323_ac03():
    """AC03: byte-identical output contract. GREEN at base and after the fix.

    Directed inputs: single-chunk run must equal the expected total
    (visible + finish). For split-invariant rows, every two-part split must
    equal the same total. A directed close-tag-split case splits every
    position inside CLOSE and asserts equality with the unsplit result.
    """
    for name, text, expected, split_invariant in _AC03_CORPUS:
        total = _total_single(text)
        assert total == expected, (
            "test_b1323_ac03 [%s]: single-chunk total must be %r, got %r"
            % (name, expected, total)
        )
        if not split_invariant:
            continue
        for cut in range(1, len(text)):
            split_total = _total_split(text, cut)
            assert split_total == expected, (
                "test_b1323_ac03 [%s]: split at %d/%d must equal single-chunk "
                "total %r, got %r" % (name, cut, len(text), expected, split_total)
            )

    # Directed close-tag-split case: split every position inside CLOSE.
    close_split_inputs = (
        OPEN + "reasoning" + CLOSE + "Answer",
        OPEN + "a" + CLOSE + OPEN + "b" + CLOSE + "Answer",
    )
    for text in close_split_inputs:
        unsplit = _total_single(text)
        start = text.index(CLOSE)
        for cut in range(1, len(CLOSE) + 1):
            split_total = _total_split(text, start + cut)
            assert split_total == unsplit, (
                "test_b1323_ac03 [close_split]: split at %d/%d inside CLOSE "
                "must equal unsplit %r, got %r"
                % (cut, len(CLOSE), unsplit, split_total)
            )


def test_b1323_ac04():
    """AC04: split closing tag at resumed-search boundary.

    GREEN at base and after the fix. Feeds OPEN + reasoning-prefix + partial
    close, then the close remainder + "Answer", for the ordinary close tag
    and mixed case, at every split point 1..len(CLOSE), across short and
    doc-size reasoning prefixes. Total visible + finish must be "Answer".
    """
    for prefix in _AC04_PREFIXES:
        for close in _AC04_CLOSES:
            unsplit = _total_single(OPEN + prefix + close + _AC04_ANSWER)
            assert unsplit == _AC04_ANSWER, (
                "test_b1323_ac04: unsplit input (prefix=%d, close=%r) must "
                "total %r, got %r"
                % (len(prefix), close, _AC04_ANSWER, unsplit)
            )
            for cut in range(1, len(close) + 1):
                part1 = OPEN + prefix + close[:cut]
                part2 = close[cut:] + _AC04_ANSWER
                flt = _ThinkStreamFilter()
                total = flt.feed(part1) + flt.feed(part2) + flt.finish()
                assert total == _AC04_ANSWER, (
                    "test_b1323_ac04: close split %d/%d (prefix=%d, close=%r) "
                    "must total %r, got %r"
                    % (cut, len(close), len(prefix), close, _AC04_ANSWER, total)
                )
