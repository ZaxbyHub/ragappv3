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

All functions are idempotent: calling them twice on already-sanitized text
returns the same result.

The streaming code path additionally needs incremental, chunk-aware
sanitization which lives in ``LLMClient.chat_completion_stream`` and uses
:func:`is_thinking_open_marker`/:func:`is_thinking_close_marker` for guidance.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Tuple

# Module-level constants — each is a literal regex pattern.
# Use ``re.DOTALL`` so ``.`` spans newlines.
_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.DOTALL | re.IGNORECASE)
# A legacy marker opens only where it is not the tail of an identifier
# (``expr_lhs``/``node_lhs`` are code, not reasoning; issue #1248 A1-04).
_LHS_RHS_RE = re.compile(r"(?<!\w)_lhs.*?_rhs", re.DOTALL)
# Match unterminated <think> from a stripped close tag (e.g. partial chunk leak)
_UNTERMINATED_THINK_TAIL_RE = re.compile(
    r"<think\b[^>]*>.*\Z", re.DOTALL | re.IGNORECASE
)
# Thinking Process: ... </think>  (qwen3.5-122b style)
_THINKING_PROCESS_BLOCK_RE = re.compile(
    r"Thinking Process:.*?</think>\s*", re.DOTALL | re.IGNORECASE
)
# Defensive: orphan "Thinking Process:" prefix at start with no close tag —
# strip the leading line up to a blank line if present.
# Leading whitespace is skipped: the result is trimmed anyway, so a second call
# would otherwise strip the line the first call kept (idempotency, #1248).
_THINKING_PROCESS_PREFIX_RE = re.compile(r"^\s*Thinking Process:[^\n]*\n", re.IGNORECASE)
# Opening markers of each reasoning pass. A pass removes a match only when its
# opening marker lies outside every protected code span (issue #1248 A1-05).
_THINK_OPEN_RE = re.compile(r"<think\b[^>]*>", re.IGNORECASE)
_LHS_OPEN_RE = re.compile(r"_lhs")  # boundary enforced by _LHS_RHS_RE
_THINKING_PROCESS_OPEN_RE = re.compile(r"Thinking Process:", re.IGNORECASE)
_BACKTICK_RUN_RE = re.compile(r"`+")
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\r?\n")
# Answer wrapper TAGS (issue #1153 AC1): some models wrap the final answer in
# ``<answer>...</answer>`` elements. Unlike thinking blocks (removed with their
# content), only the TAGS are stripped — the inner text IS the answer. Matches
# openers with attributes and any casing; the pair need not be balanced on this
# pass (a lone closer is equally stripped), and the pass is idempotent.
_ANSWER_WRAPPER_OPEN_RE = re.compile(r"<answer\b[^>]*>", re.IGNORECASE)
_ANSWER_WRAPPER_CLOSE_RE = re.compile(r"</answer\s*>", re.IGNORECASE)

_OPEN_FENCE_RE = re.compile(r"(`{3,}|~{3,})")


def _strip_answer_tags(text: str) -> str:
    """Remove ``<answer>``/``</answer>`` wrapper tags from a run of text.

    Applied to the WHOLE run (not line-by-line) so a wrapper tag that spans
    lines is still removed.
    """
    return _ANSWER_WRAPPER_CLOSE_RE.sub("", _ANSWER_WRAPPER_OPEN_RE.sub("", text))


_QUOTE_PREFIX_RE = re.compile(r">(?:[ \t]?>[ \t]?)*[ \t]?")
_LIST_PREFIX_RE = re.compile(r"(?:[-*+]|\d{1,9}[.)])[ \t]+")
_WRAPPER_PREFIX_RE = re.compile(r"(?:<answer\b[^>]*>|</answer\s*>)+", re.IGNORECASE)


def _container_line(core: str):
    """Parse one line into `(rest, quoted, listed, bare_indent, prefix_len, marked)`.

    Wrapper tags and container markers may be interleaved in either order. `rest`
    is what remains after all of them and the whitespace are stripped, so the
    fence marker can be matched uniformly; `marked` says a wrapper or container
    was consumed (a plain indent is not marked). `prefix_len` locates the marker
    inside `core`, which lets the span start at the marker when a wrapper tag
    shares the opener line.
    """
    stripped = core.lstrip(" \t")
    bare_indent = len(core) - len(stripped)
    quoted = listed = marked = False
    while True:
        match = _WRAPPER_PREFIX_RE.match(stripped)
        if match:
            # A wrapper tag may be separated from the container/fence marker
            # by spaces or tabs (e.g. `<answer> ``` `); consume them too.
            stripped = stripped[match.end() :].lstrip(" \t")
            marked = True
            continue
        match = _QUOTE_PREFIX_RE.match(stripped)
        if match:
            stripped = stripped[match.end() :].lstrip(" \t")
            quoted = marked = True
            continue
        match = _LIST_PREFIX_RE.match(stripped)
        if match:
            stripped = stripped[match.end() :].lstrip(" \t")
            listed = marked = True
            continue
        break
    return stripped, quoted, listed, bare_indent, len(core) - len(stripped), marked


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
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_start = 0
    fence_quoted = False
    fence_listed = False
    for line in text.split("\n"):
        line_start = pos
        core = line.rstrip("\r")  # CRLF: drop the CR, keep everything else
        rest, quoted, listed, bare_indent, prefix_len, marked = _container_line(core)
        if not in_fence:
            if bare_indent > 3:
                pos = line_start + len(line) + 1
                continue
            open_match = _OPEN_FENCE_RE.match(rest)
            if open_match:
                marker = open_match.group(1)
                info = rest[len(marker) :]
                if marker[0] == "`" and "`" in info:
                    pass  # invalid backtick opener — not a fence
                else:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    fence_start = line_start + (prefix_len if marked else 0)
                    fence_quoted = quoted
                    fence_listed = listed
        else:
            closer = (
                bool(rest)
                and re.fullmatch(
                    rf"{re.escape(fence_char)}{{{fence_len},}}[ \t]*", rest
                )
                is not None
            )
            if fence_quoted:
                context_ok = quoted
            elif fence_listed:
                context_ok = listed or bare_indent > 0
            else:
                # A plain fence closes only on a genuinely plain closer: a `>`
                # or list marker on the line is fenced content, not a closer.
                context_ok = bare_indent <= 3 and not marked
            if closer and context_ok:
                spans.append((fence_start, line_start + len(core)))
                in_fence = False
        pos = line_start + len(line) + 1
    if in_fence:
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


def _inline_code_spans(text: str, start: int, end: int) -> List[Tuple[int, int]]:
    """Return CommonMark inline code spans inside ``text[start:end]``.

    A backtick run of length N opens a span closed by the next run of exactly
    length N; an opener without such a closer is literal. A span does not
    cross a blank line (paragraph boundary). Linear: each run is visited once.
    """
    spans: List[Tuple[int, int]] = []
    para_start = start
    breaks = [m.start() for m in _BLANK_LINE_RE.finditer(text, start, end)]
    for para_end in breaks + [end]:
        runs = [
            (m.start(), m.end())
            for m in _BACKTICK_RUN_RE.finditer(text, para_start, para_end)
        ]
        # next_same[i]: index of the next run with the same length as run i.
        next_same: List[int] = [-1] * len(runs)
        last_seen: Dict[int, int] = {}
        for i in range(len(runs) - 1, -1, -1):
            length = runs[i][1] - runs[i][0]
            next_same[i] = last_seen.get(length, -1)
            last_seen[length] = i
        i = 0
        while i < len(runs):
            j = next_same[i]
            if j == -1:
                i += 1
                continue
            spans.append((runs[i][0], runs[j][1]))
            i = j + 1
        para_start = para_end
    return spans


def _protected_spans(text: str) -> List[Tuple[int, int]]:
    """Return sorted ``(start, end)`` offsets of fenced and inline code."""
    fences = _find_code_fence_spans(text)
    spans: List[Tuple[int, int]] = []
    last = 0
    for f_start, f_end in fences:
        spans.extend(_inline_code_spans(text, last, f_start))
        spans.append((f_start, f_end))
        last = f_end
    spans.extend(_inline_code_spans(text, last, len(text)))
    return spans


def _strip_outside_code(text: str, open_re: re.Pattern, block_re: re.Pattern) -> str:
    """Remove ``block_re`` matches whose opening marker is outside code spans.

    Candidate openers come from ``open_re``; a protected opener is skipped and
    the scan continues, so a greedy tail pattern cannot start inside quoted
    code and swallow a later, real opener. A block whose opener is outside
    code is removed whole even when it contains a fence or a backtick.
    """
    spans = _protected_spans(text)
    out: List[str] = []
    cursor = 0
    span_idx = 0
    for open_match in open_re.finditer(text):
        pos = open_match.start()
        if pos < cursor:
            continue
        while span_idx < len(spans) and spans[span_idx][1] <= pos:
            span_idx += 1
        if span_idx < len(spans) and spans[span_idx][0] <= pos:
            continue  # opener quoted inside code
        block = block_re.match(text, pos)
        if block is None:
            continue
        out.append(text[cursor:pos])
        cursor = block.end()
    if not out:
        return text
    out.append(text[cursor:])
    return "".join(out)


def sanitize_assistant_content(content: str) -> str:
    """Return ``content`` with all known thinking-content patterns stripped.

    Idempotent and safe to call on partial or fully-sanitized strings.

    Strips:
    - ``<think>...</think>`` blocks (any case, any attributes)
    - ``_lhs ... _rhs`` blocks whose ``_lhs`` is not preceded by a word
      character (``expr_lhs`` is an identifier, not a marker)
    - ``Thinking Process: ... </think>`` blocks
    - Unterminated trailing ``<think>...`` tail (defensive)

    A match whose opening marker lies inside a fenced code block or an inline
    code span is kept verbatim (issue #1248). Remaining limitation: a stray,
    unbalanced backtick run (including a backslash-escaped one, which is not
    special-cased) before a real reasoning block can pair with a later run in
    the same paragraph and protect that block.

    Args:
        content: Raw assistant text that may contain thinking traces.

    Returns:
        The sanitized text. Whitespace is trimmed at both ends.
    """
    if not content:
        return ""
    # A removal in one pass can expose a match to an earlier pass (a removed
    # block held the backtick or fence that protected another block), so the
    # pipeline runs to a fixpoint. Bounded: each round costs one pass over the
    # text. A round that only trimmed edge whitespace ends the loop, so clean
    # text pays for one round, unless the trim removed first-line indentation
    # deep enough to matter (a fence indented four or more columns is not an
    # opener until trimmed; ``_find_code_fence_spans`` allows up to three).
    out = content
    for _ in range(_MAX_PIPELINE_ROUNDS):
        cleaned = _sanitize_round(out)
        if cleaned == out:
            return cleaned
        if cleaned == out.strip():
            leading = out[: len(out) - len(out.lstrip())]
            if len(leading.rsplit("\n", 1)[-1]) <= 3:
                return cleaned
        out = cleaned
    return out


# Bound on whole-pipeline rounds in :func:`sanitize_assistant_content`.
_MAX_PIPELINE_ROUNDS = 4


def _sanitize_round(content: str) -> str:
    """Run every sanitizer pass once over ``content``."""
    out = content

    # Order matters: handle complete blocks first, then unterminated trailers.
    # Every reasoning pass skips a match whose opening marker sits inside
    # fenced or inline code (issue #1248): an answer that quotes ``<think>``
    # keeps its text. Spans are recomputed per pass because each pass shifts
    # offsets.
    # Passes 1-3 remove complete blocks and repeat until none applies. A
    # removed block's backtick or fence can have protected a later block
    # (spans are computed on the text before the removal); left alone, the
    # greedy tail pass 4 would cut that block together with the answer after
    # it.
    for _ in range(_MAX_PIPELINE_ROUNDS):
        before = out
        # 1. Standard <think>...</think>
        out = _strip_outside_code(out, _THINK_OPEN_RE, _THINK_BLOCK_RE)
        # 2. _lhs ... _rhs (not after a word character: identifiers survive)
        out = _strip_outside_code(out, _LHS_OPEN_RE, _LHS_RHS_RE)
        # 3. "Thinking Process: ... </think>"
        out = _strip_outside_code(
            out, _THINKING_PROCESS_OPEN_RE, _THINKING_PROCESS_BLOCK_RE
        )
        # Without code markers no span protected anything, so nothing new can
        # match and the pre-existing regex cost (#1215) is paid once.
        if out == before or not ("`" in before or "~" in before):
            break
    # 4. Trailing unterminated <think>... — strip everything from the first
    #    unquoted open tag onward. This guards against persistence of a
    #    half-streamed thinking block when sanitization is applied
    #    after-the-fact.
    out = _strip_outside_code(out, _THINK_OPEN_RE, _UNTERMINATED_THINK_TAIL_RE)
    # 5. Leading "Thinking Process:" line without a close — defensive last
    #    pass; anchored at offset 0, which no code span can precede.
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
    """Idempotent cleanup helper for already-persisted rows.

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
