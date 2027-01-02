"""Preserve literal Markdown while validating streamed prose references."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .grounding import GroundingFilter

# Do not grow a buffer indefinitely if a provider never ends a line or fence.
_MAX_HELD_CHARS = 200_000
_FENCE = re.compile(
    r"(?P<quotes>(?: {0,3}>)*)"
    r"(?P<list> {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]{1,4})?"
    r" {0,3}(?P<marker>`{3,}|~{3,})(?P<info>[^\r\n]*)\r?\n?\Z"
)
_CLOSING = re.compile(r"((?: {0,3}>)*)([ \t]*)(`{3,}|~{3,})[ \t]*\r?\n?\Z")
_CONTAINER = re.compile(r" {0,3}(?:>|[-+*]|\d{1,9}(?:[.)]|$))")
_POSSIBLE_FENCE = re.compile(r" {0,3}(?:`{0,2}|~{0,2})\Z")
_EXECUTION_CLAIM = re.compile(
    r"(?:^|(?<=[.!?])\s+)[\t *#-]{0,12}(?:"
    r"(?:i|we)(?:['’]ve| have)? (?:just |successfully )?"
    r"(?:ran(?! into\b)|executed|tested|compiled|launched)\b|"
    r"(?:all |\d+ (?:of \d+ )?)?(?:unit |integration )?tests? (?:have )?passed\b|"
    r"(?:test results?|execution status|build status)\s*:\s*\**(?:passed|success)\b"
    r")[^.!?\n]{0,512}(?:[.!?]|$)",
    re.IGNORECASE,
)


def _inline_spans(text: str) -> Iterator[tuple[int, int]]:
    start = width = 0
    for run in re.finditer(r"\\.|`+", text):
        if run[0][0] != "`":
            continue
        if not width:
            start, width = run.start(), len(run[0])
        elif len(run[0]) == width:
            yield start, run.end()
            width = 0


def without_inline_code(text: str, *, keep_terms: bool = False, placeholder: str = " [code omitted] ") -> str:
    """Project prose for routing. Let the local planner resolve package names."""
    if "`" not in text:
        return text
    copied = 0
    result: list[str] = []
    for start, end in _inline_spans(text):
        literal = text[start:end].strip("`")
        if keep_terms and re.fullmatch(r"[\w+@#./-]{1,80}", literal):
            continue
        result.extend((text[copied:start], placeholder))
        copied = end
    result.append(text[copied:])
    return "".join(result)


def _review_prose(text: str) -> str:
    """Check only narrative claims. Preserve quoted literals and examples."""
    copied = 0
    result: list[str] = []
    for start, end in _inline_spans(text):
        result.append(_EXECUTION_CLAIM.sub(" ", text[copied:start]))
        result.append(text[start:end])
        copied = end
    result.append(_EXECUTION_CLAIM.sub(" ", text[copied:]))
    return "".join(result)


@dataclass(frozen=True, slots=True)
class AnswerPart:
    kind: Literal["prose", "code", "incomplete"]
    text: str


class MarkdownBlocks:
    """Stream prose immediately and code line by line, independent of chunk cuts.

    For answers subject to grounding, only a *closed* code block can be a
    separate work product. An unclosed block still needs ordinary claim checks.
    """

    def __init__(self, *, require_closed: bool = False, whole_lines: bool = False) -> None:
        self._require_closed = require_closed
        self._whole_lines = whole_lines
        self._fence = ""
        self._quote_depth = 0
        self._closing_indent = 3
        self._prose = False
        self._line: list[str] = []
        self._block: list[str] = []
        self._held = 0

    def feed(self, text: str, *, final: bool = False) -> Iterator[AnswerPart]:
        # Split on LF only. In particular, keep CRLF, tabs and Unicode payloads.
        start = 0
        while start < len(text):
            end = text.find("\n", start)
            stop = end + 1 if end >= 0 else len(text)
            fragment = text[start:stop]
            start = stop
            if self._prose:
                yield AnswerPart("prose", fragment)
                self._prose = end < 0
                continue
            self._line.append(fragment)
            self._held += len(fragment)
            if self._held > _MAX_HELD_CHARS:
                raise ValueError("Markdown block exceeded the answer limit")
            if end >= 0:
                yield from self._finish_line()
            elif not self._fence and not self._whole_lines:
                # Look at no more than the maximum ambiguous line prefix.
                prefix = "".join(self._line[:14])[:14]
                if not (_POSSIBLE_FENCE.fullmatch(prefix) or
                        _CONTAINER.match(prefix) or
                        prefix.lstrip(" ").startswith(("```", "~~~")) or
                        prefix.startswith(("    ", "\t"))):
                    line = self._take_line()
                    self._prose = True
                    yield AnswerPart("prose", line)
        if final:
            if self._line:
                yield from self._finish_line()
            if self._block:
                yield AnswerPart("incomplete", "".join(self._block))
                self._block.clear()
                self._held = 0

    def _take_line(self) -> str:
        line = "".join(self._line)
        self._line.clear()
        self._held -= len(line)
        return line

    def _finish_line(self) -> Iterator[AnswerPart]:
        line = self._take_line()
        if self._fence:
            end = _CLOSING.fullmatch(line)
            closing = bool(
                end and end[1].count(">") == self._quote_depth
                and len(end[2].expandtabs(4)) <= self._closing_indent
                and end[3].startswith(self._fence)
            )
            if closing:
                self._fence = ""
        elif (match := _FENCE.fullmatch(line)) and (
            match["marker"][0] != "`" or "`" not in match["info"]
        ):
            self._fence = match["marker"]
            self._quote_depth = match["quotes"].count(">")
            self._closing_indent = 3 + len((match["list"] or "").expandtabs(4))
            closing = False
        else:
            # An indented line may also belong to a Markdown list. Preserve its
            # punctuation, but don't exempt it from public factual checks.
            kind = "incomplete" if line.startswith(("    ", "\t")) else "prose"
            yield AnswerPart(kind, line)
            return
        if self._require_closed:
            self._block.append(line)
            self._held += len(line)
            if not closing:
                return
            line = "".join(self._block)
            self._block.clear()
            self._held = 0
        yield AnswerPart("code", line)


class CitationFilter:
    """Validate only prose citations. Never remove an index from program text."""

    def __init__(
        self, allowed: set[int], *, grounding: GroundingFilter | None = None,
        allow_code: bool = False, code_review: bool = False,
    ) -> None:
        self._allowed = allowed
        self._grounding = grounding
        self._allow_code = allow_code
        self._code_review = code_review
        self._blocks = MarkdownBlocks(
            require_closed=bool(grounding and allow_code), whole_lines=code_review,
        )
        self._ticks = 0
        self._inline = 0
        self._escaped = False
        self._previous = ""
        self._nonspace = ""
        self._marker = ""

    def _finish_marker(self, following: str) -> str:
        marker, self._marker = self._marker, ""
        if not marker.endswith("]") or following in ("(", ":"):
            return marker  # incomplete syntax, a link label or a definition
        return marker if int(marker[1:-1]) in self._allowed else ""

    def _prose(self, text: str) -> str:
        output: list[str] = []
        for char in text:
            if self._marker:
                if char in "0123456789" and len(self._marker) <= 4 and self._marker[-1] != "]":
                    self._marker += char
                    continue
                if char == "]" and self._marker[-1].isdigit():
                    self._marker += char
                    continue
                output.append(self._finish_marker(char))
            escaped = self._escaped
            self._escaped = char == "\\" and not escaped and not self._inline
            if char == "`" and not escaped:
                self._ticks += 1
            elif self._ticks:
                if not self._inline:
                    self._inline = self._ticks
                elif self._inline == self._ticks:
                    self._inline = 0
                self._ticks = 0
            # Numeric bracket suffixes, escaped brackets and array literals
            # have program meaning even outside a Markdown code span.
            if (char == "[" and not escaped and not self._inline
                    and self._nonspace and self._nonspace not in "([{=,+-*/\\"
                    and (self._previous.isspace() or self._previous in ".,;:!?")):
                self._marker = "["
                continue
            output.append(char)
            self._previous = char
            if char == "\n":
                self._nonspace = ""
            elif not char.isspace():
                self._nonspace = char
        return "".join(output)

    def feed(self, chunk: str, *, final: bool = False) -> str:
        result: list[str] = []
        for part in self._blocks.feed(chunk, final=final):
            if part.kind == "prose":
                # Review has no execution tool. Withhold explicit first-person
                # run reports before streaming them, without rewriting a program.
                text = part.text
                if self._code_review:
                    text = _review_prose(text)
                if self._allow_code and not self._allowed and self._grounding is None:
                    # With no public references, a literal work product can
                    # contain meaningful numeric markers anywhere, including
                    # comments, data rows and unfenced examples.
                    result.append(text)
                    continue
                prose = self._prose(text)
                result.append(self._grounding.feed(prose) if self._grounding else prose)
                continue
            self._inline = self._ticks = 0
            self._previous = self._nonspace = ""
            self._escaped = False
            if self._grounding and not (self._allow_code and part.kind == "code"):
                result.append(self._grounding.feed(part.text))
            else:
                if self._grounding:
                    result.append(self._grounding.feed("", final=True))
                result.append(part.text)
        if final:
            tail = self._finish_marker("") if self._marker else ""
            result.append(self._grounding.feed(tail, final=True) if self._grounding else tail)
        return "".join(result)
