"""Conservative lexical checks on streamed public research answers.

Matching a literal is necessary for some claims but does not prove entailment.
Never assign new citations on the strength of a keyword match.
"""

from __future__ import annotations

import re
import unicodedata

from .research import FetchedPage

_MAX_BUFFER = 4096
_MARKER = re.compile(r"\[(\d{1,4})\]")
_MONTH = (
    r"(?:January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.?"
)
_DATE = re.compile(
    rf"\b(?:{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}|\d{{1,2}}\s+{_MONTH}\s+\d{{4}}|"
    r"\d{4}-\d{2}-\d{2})\b", re.I,
)
_NAME = re.compile(
    r"\b(?:[A-Z][a-z]+(?:['’]s)?(?:[ \t-]+[A-Z][a-z]+)+|"
    r"[A-Z]{2,}[ \t-]+\d{2,}[a-zA-Z]?)\b"
)
_ACRONYM = re.compile(r"\b[A-Z]{3,}\b")
# Wait for a possible post-period citation, even across provider chunks.
_BOUNDARY = re.compile(r"\n|[.!?](?:[ \t]*\[\d{1,4}\])*(?=[ \t]+[^\s\[])")
_UNVERIFIED = "I couldn’t verify that detail in the available sources."
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _canonical_date(match: re.Match[str]) -> str:
    parts = re.findall(r"[a-zA-Z]+|\d+", match.group(), re.I)
    if parts[0].isalpha():
        month, day, year = parts
    elif parts[1].isalpha():
        day, month, year = parts
    else:
        return match.group()
    short = month[:3].casefold()
    if short not in _MONTHS:
        return match.group()
    return f"{year}-{_MONTHS.index(short) + 1:02d}-{int(day):02d}"


def _words(text: str) -> str:
    normalized = _DATE.sub(_canonical_date, unicodedata.normalize("NFKC", text))
    return " " + " ".join(re.findall(r"[^\W_]+", normalized.casefold())) + " "


def _details(sentence: str):
    for date in _DATE.finditer(sentence):
        yield _words(date.group())
    for acronym in _ACRONYM.finditer(sentence):
        if acronym.group() not in {"AND", "NOT", "THE", "UTC", "GMT", "URL", "PDF"}:
            yield _words(acronym.group())
    for name in _NAME.finditer(sentence):
        words = name.group().split()
        if words[0] in {"The", "A", "An", "On", "In", "At", "By", "From", "For"}:
            words = words[1:]
        if len(words) > 1 or "-" in name.group():
            yield _words(" ".join(words))


class GroundingFilter:
    """Hold one sentence while its trailing inline citations arrive."""

    def __init__(self, sources: list[tuple[int, FetchedPage]], *, local_evidence: list[str] | None = None) -> None:
        self._passages = {i: _words(page.text) for i, page in sources}
        self._local = [_words(text) for text in local_evidence or []]
        self._pending = ""
        self._discarding = False
        self._in_code = False

    def _check(self, sentence: str) -> str:
        stripped = sentence.strip()
        if stripped.startswith(("\x60\x60\x60", "~~~")):
            self._in_code = not self._in_code
            return sentence
        if self._in_code or stripped.startswith(("#", "|")) or not stripped:
            return sentence
        if re.fullmatch(r"(?:\*\*[^*\n]+\*\*|__[^_\n]+__):?", stripped):
            return sentence
        cited = {int(i) for i in _MARKER.findall(sentence)}
        passages = [self._passages[i] for i in cited if i in self._passages]
        if not cited:
            # Files may explain uncited details, never a numbered web citation.
            passages = [*self._passages.values(), *self._local]
        claim = re.sub(r"^(?:[-+*]\s+)?[A-Za-z ]{1,40}:\s+", "", stripped.replace("*", ""))
        for detail in _details(claim):
            if not any(detail in passage for passage in passages):
                return sentence.replace(stripped, _UNVERIFIED, 1)
        return sentence

    def feed(self, text: str, final: bool = False) -> str:
        self._pending += text
        out = []
        while self._pending:
            boundary = _BOUNDARY.search(self._pending)
            if boundary:
                end = boundary.end()
            elif len(self._pending) > _MAX_BUFFER:
                if not self._discarding:
                    out.append(_UNVERIFIED)
                self._discarding = True
                self._pending = self._pending[-1:]
                break
            elif final:
                end = len(self._pending)
            else:
                break
            sentence, self._pending = self._pending[:end], self._pending[end:]
            if not self._discarding:
                out.append(self._check(sentence))
            self._discarding = False
        return "".join(out)
