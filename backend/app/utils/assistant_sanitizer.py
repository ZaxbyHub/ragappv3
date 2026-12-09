"""Centralized sanitizer for user-visible assistant content.

This module is the single source of truth for stripping model thinking /
reasoning traces from any assistant text that may be shown to users or
persisted in chat history. It handles four distinct patterns:

1. ``_lhs ... _rhs`` thinking blocks (legacy Qwen tag style).
2. ``Thinking Process: ... </think>`` prefix style (qwen3.5-122b).
3. Standard ``<think>...</think>`` thinking blocks (gpt-oss-120b and others).
4. ``Thinking Process:`` followed by a ``</think>`` close even without an
   opening tag (defensive — fragmented streams may emit just the close).
5. ``<answer>`` / ``</answer>`` wrapper TAGS (content preserved — the inner
   text is the answer; issue #1153 AC1).

Calling a function twice on ordinary assistant text returns the same result
as calling it once; contrived mixes of overlapping markers and code, and a
``Thinking Process:`` first line after leading whitespace, can still change on
a second call.

The streaming code path additionally needs incremental, chunk-aware
sanitization which lives in ``LLMClient.chat_completion_stream`` and uses
:func:`is_thinking_open_marker`/:func:`is_thinking_close_marker` for guidance.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

# Module-level constants — each is a literal regex pattern.
# Use ``re.DOTALL`` so ``.`` spans newlines.
# Defensive: orphan "Thinking Process:" prefix at start with no close tag —
# strip the leading line up to a blank line if present.
_THINKING_PROCESS_PREFIX_RE = re.compile(r"^Thinking Process:[^\n]*\n", re.IGNORECASE)
# Opening markers of the reasoning blocks. A block is removed only when its
# opening marker lies outside fenced and inline code (issue #1248 A1-05); the
# block ends are found by the ``_BlockIndex`` methods: ``_lhs ... _rhs`` (legacy
# Qwen; the ``_lhs`` must not be the tail of an identifier such as
# ``expr_lhs``, issue #1248 A1-04) and ``Thinking Process: ... </think>``
# plus trailing whitespace (qwen3.5-122b style). A ``<think ...>`` opener is
# the tag head plus everything up to the next ``>``; see :func:`_tag_spans`.
_THINK_OPEN_HEAD_RE = re.compile(r"<think\b", re.IGNORECASE)
_LHS_OPEN_RE = re.compile(r"_lhs")
_THINKING_PROCESS_OPEN_RE = re.compile(r"Thinking Process:", re.IGNORECASE)
_BACKTICK_RUN_RE = re.compile(r"`+")
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\r?\n")
# Answer wrapper TAGS (issue #1153 AC1): some models wrap the final answer in
# ``<answer>...</answer>`` elements. Unlike thinking blocks (removed with their
# content), only the TAGS are stripped — the inner text IS the answer. Matches
# openers with attributes and any casing (the head plus everything up to the
# next ``>``, see :func:`_tag_spans`); the pair need not be balanced on this
# pass (a lone closer is equally stripped), and the pass is idempotent.
_ANSWER_WRAPPER_OPEN_HEAD_RE = re.compile(r"<answer\b", re.IGNORECASE)
_ANSWER_WRAPPER_CLOSE_RE = re.compile(r"</answer\s*>", re.IGNORECASE)

_OPEN_FENCE_RE = re.compile(r"(`{3,}|~{3,})")


def _tag_spans(head_re: re.Pattern, text: str) -> List[Tuple[int, int]]:
    """Spans of the non-overlapping ``<head\\b[^>]*>`` tags in ``text``.

    The same spans, in the same order, as ``re.finditer`` over the pattern
    ``head_re.pattern + r"[^>]*>"`` (a tag runs to the first ``>`` after its
    head), but in linear time (issue #1215). The regex retries ``[^>]*`` from
    every head, so a text of heads with no ``>`` after them (``'<think ' * N``)
    costs N scans to the end of the text, all in one GIL-held call. Here each
    character is scanned once: heads inside a found tag are skipped exactly
    as ``finditer`` skips them, and once no ``>`` follows a head none follows
    any later head either.
    """
    spans: List[Tuple[int, int]] = []
    resume = 0
    for head in head_re.finditer(text):
        start = head.start()
        if start < resume:
            continue  # inside the previous tag
        gt = text.find(">", head.end())
        if gt < 0:
            break
        resume = gt + 1
        spans.append((start, resume))
    return spans


def _remove_spans(text: str, spans: List[Tuple[int, int]]) -> str:
    if not spans:
        return text
    out: List[str] = []
    last = 0
    for start, end in spans:
        out.append(text[last:start])
        last = end
    out.append(text[last:])
    return "".join(out)


def _strip_answer_tags(text: str) -> str:
    """Remove ``<answer>``/``</answer>`` wrapper tags from a run of text.

    Applied to the WHOLE run (not line-by-line) so a wrapper tag that spans
    lines is still removed. Openers are removed first, then closers.
    """
    without_openers = _remove_spans(text, _tag_spans(_ANSWER_WRAPPER_OPEN_HEAD_RE, text))
    return _ANSWER_WRAPPER_CLOSE_RE.sub("", without_openers)


_QUOTE_PREFIX_RE = re.compile(r">(?:[ \t]?>[ \t]?)*[ \t]?")
_LIST_PREFIX_RE = re.compile(r"(?:[-*+]|\d{1,9}[.)])[ \t]+")
_WRAPPER_PREFIX_RE = re.compile(r"(?:<answer\b[^>]*>|</answer\s*>)+", re.IGNORECASE)


def _skip_blanks(text: str, pos: int, n: int) -> int:
    while pos < n and text[pos] in " \t":
        pos += 1
    return pos


def _container_line(core: str):
    """Parse one line into `(rest, quoted, listed, bare_indent, prefix_len, marked)`.

    Wrapper tags and container markers may be interleaved in either order. `rest`
    is what remains after all of them and the whitespace are stripped, so the
    fence marker can be matched uniformly; `marked` says a wrapper or container
    was consumed (a plain indent is not marked). `prefix_len` locates the marker
    inside `core`, which lets the span start at the marker when a wrapper tag
    shares the opener line.
    """
    # Advance an index rather than re-slicing: a long run of markers on one
    # line (``- - - ...``) would otherwise be quadratic.
    n = len(core)
    pos = _skip_blanks(core, 0, n)
    bare_indent = pos
    quoted = listed = marked = False
    while True:
        match = _WRAPPER_PREFIX_RE.match(core, pos)
        if match:
            # A wrapper tag may be separated from the container/fence marker
            # by spaces or tabs (e.g. `<answer> ``` `); consume them too.
            pos = _skip_blanks(core, match.end(), n)
            marked = True
            continue
        match = _QUOTE_PREFIX_RE.match(core, pos)
        if match:
            pos = _skip_blanks(core, match.end(), n)
            quoted = marked = True
            continue
        match = _LIST_PREFIX_RE.match(core, pos)
        if match:
            pos = _skip_blanks(core, match.end(), n)
            listed = marked = True
            continue
        break
    return core[pos:], quoted, listed, bare_indent, pos, marked


class _Fence(NamedTuple):
    """An open fenced code block: marker, container context, marker offset."""

    char: str
    length: int
    quoted: bool
    listed: bool
    offset: int  # marker offset in the opener line when a prefix is marked


def _fence_opener(core: str) -> Optional[_Fence]:
    """Return the fence ``core`` (one line, no newline) opens, if any."""
    if "```" not in core and "~~~" not in core:
        return None  # no fence marker: skip the prefix parse (issue #1215)
    rest, quoted, listed, bare_indent, prefix_len, marked = _container_line(core)
    if bare_indent > 3:
        return None
    open_match = _OPEN_FENCE_RE.match(rest)
    if not open_match:
        return None
    marker = open_match.group(1)
    if marker[0] == "`" and "`" in rest[len(marker) :]:
        return None  # invalid backtick opener — not a fence
    return _Fence(marker[0], len(marker), quoted, listed, prefix_len if marked else 0)


def _fence_closes(core: str, fence: _Fence) -> bool:
    """Return True when ``core`` closes ``fence``."""
    if fence.char * 3 not in core:
        return False  # no closing marker: skip the prefix parse (issue #1215)
    rest, quoted, listed, bare_indent, _prefix_len, marked = _container_line(core)
    closer = (
        bool(rest)
        and re.fullmatch(rf"{re.escape(fence.char)}{{{fence.length},}}[ \t]*", rest)
        is not None
    )
    if fence.quoted:
        context_ok = quoted
    elif fence.listed:
        context_ok = listed or bare_indent > 0
    else:
        # A plain fence closes only on a genuinely plain closer: a `>` or list
        # marker on the line is fenced content, not a closer.
        context_ok = bare_indent <= 3 and not marked
    return closer and context_ok


def _find_code_fence_spans(text: str) -> List[Tuple[int, int]]:
    """Return the ``(start, end)`` char offsets of fenced code blocks.

    A fence may sit in a block quote (nested quotes, indentation after the
    marker, CRLF) or in a list item, and a wrapper tag may sit before or after
    the container markers on the opener line. A quoted fence closes only on a
    quoted line and a list fence only inside the item; when in doubt the fence
    stays open, protecting rather than stripping. Plain fences keep the original
    CommonMark rules: 3+ backticks/tildes, at most three spaces of indentation, a
    bare closer of the same marker and at least the opener's length, an invalid
    backtick info string, and an unterminated fence running to the end of the
    text. A trailing ``\r`` from CRLF is ignored for detection but kept in the
    returned offsets.

    Remaining limitation: nested list containers with lazy continuation lines,
    and a wrapper tag sitting on the closing fence line.
    """
    spans: List[Tuple[int, int]] = []
    pos = 0
    fence: Optional[_Fence] = None
    fence_start = 0
    for line in text.split("\n"):
        line_start = pos
        core = line.rstrip("\r")  # CRLF: drop the CR, keep everything else
        if fence is None:
            fence = _fence_opener(core)
            if fence is not None:
                fence_start = line_start + fence.offset
        elif _fence_closes(core, fence):
            spans.append((fence_start, line_start + len(core)))
            fence = None
        pos = line_start + len(line) + 1
    if fence is not None:
        spans.append((fence_start, len(text)))
    return spans


def _strip_answer_wrappers_outside_code_fences(text: str) -> str:
    """Strip ``<answer>``/``</answer>`` wrapper tags only in non-fenced text.

    A literal ``<answer>`` inside a fenced code block (an XML/HTML example, a
    documentation snippet) is real content and must survive — both at runtime
    and in the startup re-sanitize migration, which would otherwise
    permanently rewrite historical messages. Only the wrapper tags outside
    fences are removed (issue #1153 AC1).

    Block quotes and list items are handled by the fence scanner; remaining
    limitation: nested list containers with lazy continuation lines, and a
    wrapper tag sitting on the closing fence line.
    """
    spans = _find_code_fence_spans(text)
    if not spans:
        return _strip_answer_tags(text)
    out: List[str] = []
    last = 0
    for start, end in spans:
        out.append(_strip_answer_tags(text[last:start]))
        out.append(text[start:end])  # fenced block: verbatim
        last = end
    out.append(_strip_answer_tags(text[last:]))
    return "".join(out)


def _inline_run_closers(text: str) -> Tuple[List[Tuple[int, int]], List[int]]:
    """Return backtick runs outside fences and, per run, its closing run.

    CommonMark inline code: a run of length N opens a span closed by the next
    run of exactly length N in the same paragraph (a span does not cross a
    blank line or a fence); an opener without such a closer is literal.
    ``closers[i]`` is the index of the run that would close run ``i``, or -1.
    Linear: each run is visited twice.
    """
    runs: List[Tuple[int, int]] = []
    closers: List[int] = []

    def add_segment(seg_start: int, seg_end: int) -> None:
        para_start = seg_start
        breaks = [m.start() for m in _BLANK_LINE_RE.finditer(text, seg_start, seg_end)]
        for para_end in breaks + [seg_end]:
            para = [
                (m.start(), m.end())
                for m in _BACKTICK_RUN_RE.finditer(text, para_start, para_end)
            ]
            offset = len(runs)
            nxt = [-1] * len(para)
            last_seen: Dict[int, int] = {}
            for i in range(len(para) - 1, -1, -1):
                length = para[i][1] - para[i][0]
                nxt[i] = last_seen.get(length, -1)
                last_seen[length] = i
            runs.extend(para)
            closers.extend(offset + j if j >= 0 else -1 for j in nxt)
            para_start = para_end

    last = 0
    for fence_start, fence_end in _find_code_fence_spans(text):
        add_segment(last, fence_start)
        last = fence_end
    add_segment(last, len(text))
    return runs, closers


# A container prefix (quote/list markers, wrapper tags, indentation) longer
# than this is not tracked across a cut, and a line whose first this-many
# characters do not reach a fence marker is not re-checked in full; such a
# prefix cannot precede a fence marker in any realistic answer.
_CONTAINER_PREFIX_MAX = 64
_WORD_CHAR_RE = re.compile(r"\w")


_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)
_RHS_RE = re.compile(r"_rhs")
_TAG_END_RE = re.compile(r">")
_TRAILING_WS_RE = re.compile(r"\s*")


def _starts(pattern: re.Pattern, text: str) -> List[int]:
    return [m.start() for m in pattern.finditer(text)]


def _think_open_starts(text: str) -> List[int]:
    return [start for start, _end in _tag_spans(_THINK_OPEN_HEAD_RE, text)]


def _lhs_open_starts(text: str) -> List[int]:
    return _starts(_LHS_OPEN_RE, text)


def _standalone_lhs_starts(text: str) -> List[int]:
    """Starts of ``_lhs`` not preceded by a word character.

    The same offsets as ``finditer`` over ``(?<!\\w)_lhs`` (``_lhs`` cannot
    overlap itself), but the literal scan is about 20x faster than the
    lookbehind pattern, which defeats the engine's literal search: on a
    2 MB answer that one call held the GIL for about 37 ms (issue #1215).
    """
    return [
        pos
        for pos in _lhs_open_starts(text)
        if pos == 0 or not _WORD_CHAR_RE.match(text[pos - 1])
    ]


def _thinking_process_open_starts(text: str) -> List[int]:
    return _starts(_THINKING_PROCESS_OPEN_RE, text)


class _BlockIndex:
    """Marker positions of one text, so each block lookup is a bisect.

    Searching forward from every candidate opener is quadratic when many
    openers share one distant closer. Every marker below is found once;
    ``<think`` openers may overlap (``<think<think>``), so each one's tag end
    (the first ``>`` after it) is resolved by bisect instead of a regex scan.
    Results are memoized per loop state, so chains of nested blocks that
    several openers share are walked once.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.closers = _starts(_THINK_CLOSE_RE, text)
        self.rhs = _starts(_RHS_RE, text)
        self.nested_lhs = _standalone_lhs_starts(text)
        tag_ends = _starts(_TAG_END_RE, text)
        self.open_starts: List[int] = []
        self.open_ends: List[int] = []
        for m in _THINK_OPEN_HEAD_RE.finditer(text):
            k = bisect_left(tag_ends, m.end())
            if k == len(tag_ends):
                break
            self.open_starts.append(m.start())
            self.open_ends.append(tag_ends[k] + 1)
        self._lhs_memo: Dict[int, Optional[int]] = {}
        self._tp_memo: Dict[int, Optional[int]] = {}
        self._lhs_next_ok: Dict[int, int] = {}

    @staticmethod
    def _next(positions: List[int], i: int) -> int:
        k = bisect_left(positions, i)
        return positions[k] if k < len(positions) else -1

    def _think_end_from_tag(self, tag_end: int) -> Optional[int]:
        close = self._next(self.closers, tag_end)
        return None if close < 0 else close + len("</think>")

    def think(self, pos: int) -> Optional[int]:
        """End of the ``<think>...</think>`` block opening at ``pos``, if any."""
        # Every scanner opener is an indexed ``<think`` start.
        return self._think_end_from_tag(self.open_ends[bisect_left(self.open_starts, pos)])

    def _first_opener(self, i: int, endpos: int) -> int:
        """Start of the first ``<think>`` tag at or after ``i`` that ends by
        ``endpos``, or -1 (tag ends grow with starts, so the first decides)."""
        k = bisect_left(self.open_starts, i)
        if k < len(self.open_starts) and self.open_ends[k] <= endpos:
            return k
        return -1

    def lhs(self, pos: int) -> Optional[int]:
        """End of the ``_lhs ... _rhs`` block opening at ``pos``, if any.

        A complete ``<think>`` block inside it is skipped (as content),
        matching the precedence of removing every ``<think>`` block first.
        """
        i = pos + len("_lhs")
        path: List[int] = []
        while True:
            if i in self._lhs_memo:
                result = self._lhs_memo[i]
                break
            path.append(i)
            close = self._next(self.rhs, i)
            if close < 0:
                result = None
                break
            k = self._first_opener(i, close)
            nested_end = None if k < 0 else self._think_end_from_tag(self.open_ends[k])
            if nested_end is None:
                result = close + len("_rhs")
                break
            i = nested_end
        for state in path:
            self._lhs_memo[state] = result
        return result

    def _first_complete_lhs(self, i: int, limit: int) -> int:
        """Index in ``nested_lhs`` of the first candidate in ``[i, limit)``
        that opens a complete block, or -1."""
        k = bisect_left(self.nested_lhs, i)
        path: List[int] = []
        while k < len(self.nested_lhs):
            if k in self._lhs_next_ok:
                k = self._lhs_next_ok[k]
                break
            path.append(k)
            if self.lhs(self.nested_lhs[k]) is not None:
                break
            k += 1
        for state in path:
            self._lhs_next_ok[state] = k
        if k < len(self.nested_lhs) and self.nested_lhs[k] < limit:
            return k
        return -1

    def thinking_process(self, pos: int) -> Optional[int]:
        """End of the ``Thinking Process: ... </think>`` block at ``pos``, if any.

        Complete ``<think>`` and ``_lhs`` blocks inside it are skipped (as
        content), matching the precedence of removing those kinds first;
        trailing whitespace after the closer is consumed.
        """
        i = pos + len("Thinking Process:")
        path: List[int] = []
        while True:
            if i in self._tp_memo:
                result = self._tp_memo[i]
                break
            path.append(i)
            close = self._next(self.closers, i)
            if close < 0:
                result = None
                break
            k = self._first_opener(i, close)
            # A nested <think> tag that ends by ``close`` is always complete;
            # an ``_lhs`` cannot overlap ``close``, so ``close`` bounds it.
            limit = close if k < 0 else self.open_starts[k]
            j = self._first_complete_lhs(i, limit)
            if j >= 0:
                i = self.lhs(self.nested_lhs[j])
            elif k >= 0:
                i = self._think_end_from_tag(self.open_ends[k])
            else:
                result = _TRAILING_WS_RE.match(self.text, close + len("</think>")).end()
                break
        for state in path:
            self._tp_memo[state] = result
        return result

    def think_or_tail(self, pos: int) -> int:
        """End of the ``<think>`` block at ``pos``; an unterminated one runs to
        the end of the text (a half-streamed block persisted after the fact)."""
        end = self.think(pos)
        return len(self.text) if end is None else end


_COMPLETE_BLOCK_KINDS = (
    (_think_open_starts, _BlockIndex.think_or_tail, False),
    (_lhs_open_starts, _BlockIndex.lhs, True),
    (_thinking_process_open_starts, _BlockIndex.thinking_process, False),
)


def _at_word_boundary(text: str, pos: int, seg: int) -> bool:
    """True when the kept text has no word character right before ``pos``,
    or ``pos`` sits right after a removal (``pos == seg`` only there or at 0)."""
    if pos == seg:
        return True
    return not _WORD_CHAR_RE.match(text[pos - 1])


def _strip_outside_code(
    text: str,
    kinds: Tuple[
        Tuple[
            Callable[[str], List[int]],
            Callable[[_BlockIndex, int], Optional[int]],
            bool,
        ],
        ...,
    ],
) -> str:
    """Remove reasoning blocks whose opener is outside code; one pass.

    ``kinds`` lists ``(open_starts, matcher, word_boundary)``: ``open_starts``
    returns the candidate openers' start offsets, ``matcher(index, pos)`` returns the block's end or None,
    and ``word_boundary`` requires a non-word character (or a removal point)
    before the opener in the kept text.

    Scans left to right in one pass. A block is removed when its opener is
    outside code; the code-quoted openers are skipped and the scan continues,
    so an unterminated-tail cut cannot start inside quoted code and swallow a
    later, real opener. A block whose opener is outside code is removed whole
    even when it contains code, and the scan resumes after it, so fences and
    backtick runs inside a removed block never open code in the kept text.

    Fences are tracked line by line on the kept text and re-detected on a line
    that a removal joins (a container prefix longer than
    ``_CONTAINER_PREFIX_MAX`` is not tracked across a cut). Inline spans pair
    backtick runs of the original text (CommonMark: a run closed by the next
    run of the same length in the paragraph, outside original-text fences),
    and an inline span opens only when its closer exists. Limitations: a
    closing run whose opener lay inside a removed block is unpaired in the
    kept text and can pair with a later run, and an unclosed fence protects
    everything after it, including later reasoning.
    """
    found = sorted(
        (start, kind)
        for kind, (open_starts, _matcher, _boundary) in enumerate(kinds)
        for start in open_starts(text)
    )
    if not found:
        return text
    openers = [pos for pos, _kind in found]
    opener_kinds = [kind for _pos, kind in found]
    runs, closers = _inline_run_closers(text)
    index = _BlockIndex(text)
    n = len(text)
    out: List[str] = []
    removed = False
    seg = 0  # start of the kept raw segment not yet copied to ``out``
    oi = ri = 0
    fence: Optional[_Fence] = None
    span_end = -1  # raw end of the open inline span
    cur = 0  # raw position the current (possibly joined) line resumes at
    prefix: Optional[str] = ""  # kept line text before ``cur``; None: not a container prefix
    line_end = -1
    while True:
        if cur > line_end:  # a resume inside the same line keeps its end
            line_end = text.find("\n", cur)
            if line_end < 0:
                line_end = n
        protect_line = False
        if cur >= span_end:
            if fence is not None:
                if _fence_closes(text[cur:line_end].rstrip("\r"), fence):
                    fence = None
                protect_line = True
            elif prefix is not None:
                # Bounded look first: re-checking whole joined lines after
                # every removal would be quadratic on one long line.
                head = prefix + text[cur : min(line_end, cur + _CONTAINER_PREFIX_MAX)]
                if _OPEN_FENCE_RE.match(_container_line(head)[0]):
                    fence = _fence_opener((prefix + text[cur:line_end]).rstrip("\r"))
                    protect_line = fence is not None
        resumed = False
        if protect_line:
            while oi < len(openers) and openers[oi] < line_end:
                oi += 1
            while ri < len(runs) and runs[ri][0] < line_end:
                ri += 1
        else:
            while True:
                next_open = openers[oi] if oi < len(openers) and openers[oi] < line_end else n
                next_run = runs[ri][0] if ri < len(runs) and runs[ri][0] < line_end else n
                if next_open == n and next_run == n:
                    break
                if next_run < next_open:
                    if next_run >= span_end and closers[ri] >= 0:
                        span_end = runs[closers[ri]][1]
                    ri += 1
                    continue
                pos = next_open
                _open_starts, matcher, word_boundary = kinds[opener_kinds[oi]]
                oi += 1
                if pos < span_end:
                    continue  # opener quoted inside code
                if word_boundary and not _at_word_boundary(text, pos, seg):
                    continue
                block_end = matcher(index, pos)
                if block_end is None:
                    continue
                if prefix is not None:
                    prefix += text[cur:pos]
                    if len(prefix) > _CONTAINER_PREFIX_MAX or _container_line(prefix)[0]:
                        prefix = None
                if pos > seg:
                    out.append(text[seg:pos])
                removed = True
                seg = cur = block_end
                while oi < len(openers) and openers[oi] < seg:
                    oi += 1
                while ri < len(runs) and runs[ri][0] < seg:
                    ri += 1
                resumed = True
                break
        if resumed:
            continue  # re-scan the line the removal joined, from ``cur``
        if line_end >= n:
            break
        cur = line_end + 1
        prefix = ""
    if not removed:
        return text
    if seg < n:
        out.append(text[seg:])
    return "".join(out)


def sanitize_assistant_content(content: str) -> str:
    """Return ``content`` with all known thinking-content patterns stripped.

    Safe to call on partial or fully-sanitized strings.

    Strips:
    - ``<think>...</think>`` blocks (any case, any attributes)
    - ``_lhs ... _rhs`` blocks whose ``_lhs`` is not preceded by a word
      character (``expr_lhs`` is an identifier, not a marker)
    - ``Thinking Process: ... </think>`` blocks
    - Unterminated trailing ``<think>...`` tail (defensive)

    A match whose opening marker lies inside a fenced code block or an inline
    code span is kept verbatim (issue #1248); a fence or backtick run inside a
    removed block does not open code in the kept text. Remaining limitations:
    a stray, unbalanced backtick run (including a backslash-escaped one, which
    is not special-cased, and a closing run whose opener lay inside a removed
    block) before a real reasoning block can pair with a later run in the same
    paragraph and protect that block; an unclosed fence protects everything
    after it, including later reasoning.

    Args:
        content: Raw assistant text that may contain thinking traces.

    Returns:
        The sanitized text. Whitespace is trimmed at both ends.
    """
    if not content:
        return ""
    # Code is detected on the text as it will be returned (trimmed), so a
    # second call sees the same fences: a first line indented four columns is
    # not a fence opener until trimmed. The leading whitespace is restored for
    # the answer-wrapper pass, whose fence rules are unchanged.
    body = content.lstrip()
    leading = content[: len(content) - len(body)]
    out = body

    # Every reasoning pass skips a match whose opening marker sits inside
    # fenced or inline code of the kept text (issue #1248): an answer that
    # quotes ``<think>`` keeps its text.
    # 1-4. Reasoning blocks, in one left-to-right scan so that code inside a
    #      block of one kind cannot protect a block of another, and code is
    #      decided once (a second scan over the kept text would see backtick
    #      runs fused across a removal): <think> blocks, an unterminated one
    #      running to the end of the text (a half-streamed block persisted
    #      after the fact); ``_lhs ... _rhs`` blocks whose ``_lhs`` is not the
    #      tail of an identifier; "Thinking Process: ... </think>" blocks. A
    #      block skips complete blocks of the earlier kinds nested in it,
    #      keeping the precedence of the former one-kind-per-pass order.
    out = _strip_outside_code(out, _COMPLETE_BLOCK_KINDS)
    out = leading + out
    # 5. Leading "Thinking Process:" line without a close — defensive last pass
    out = _THINKING_PROCESS_PREFIX_RE.sub("", out)
    # 6. Answer wrapper TAGS — strip the delimiters, keep the inner answer
    #    (issue #1153 AC1: the tags reached persisted/returned content on a
    #    deployed build). Fenced-code-aware so a literal ``<answer>`` inside a
    #    code example is not corrupted (review F-07); idempotent.
    out = _strip_answer_wrappers_outside_code_fences(out)

    return out.strip()


def sanitize_chat_messages_content(content: str) -> str:
    """Sanitize a chat_messages.content value before persistence.

    Equivalent to :func:`sanitize_assistant_content`. Kept as a separate
    name so callers can grep for "what runs at the persistence boundary"
    independent of LLM-time stripping.
    """
    return sanitize_assistant_content(content)


def cleanup_existing_chat_messages_rows(rows: Iterable[tuple]) -> List[tuple]:
    """Cleanup helper for already-persisted rows (idempotent for ordinary
    text; see :func:`sanitize_assistant_content` for the exceptions).

    Accepts an iterable of ``(id, content)`` tuples and returns a list of
    ``(id, sanitized_content)`` tuples for rows whose content actually
    changes after sanitization. Rows whose content is unchanged are
    omitted so callers can do a no-op fast path.
    """
    out: List[tuple] = []
    for row in rows:
        if not row or len(row) < 2:
            continue
        row_id, content = row[0], row[1]
        if not isinstance(content, str):
            continue
        cleaned = sanitize_assistant_content(content)
        if cleaned != content:
            out.append((row_id, cleaned))
    return out


# Constants exposed for streaming sanitizer use ----------------------------------

# Substrings that, when present in a stream buffer, indicate the start of a
# thinking block. The streaming sanitizer uses these as discrete tokens.
THINKING_OPEN_MARKERS = ("<think>", "_lhs", "Thinking Process:")
# Substrings indicating end of a thinking block.
THINKING_CLOSE_MARKERS = ("</think>", "_rhs")


def is_thinking_open_marker(buf: str) -> bool:
    """Return True if ``buf`` contains an unambiguous thinking-open marker."""
    return any(m in buf for m in THINKING_OPEN_MARKERS)


def is_thinking_close_marker(buf: str) -> bool:
    """Return True if ``buf`` contains an unambiguous thinking-close marker."""
    return any(m in buf for m in THINKING_CLOSE_MARKERS)
