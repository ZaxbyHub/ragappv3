"""Conservative lexical checks on streamed public research answers.

Matching a literal is necessary for some claims but does not prove entailment.
Never assign new citations on the strength of a keyword match.
"""

from __future__ import annotations

import re
import unicodedata

from .answer_text import without_inline_code
from .research import FetchedPage

_MAX_BUFFER = 4096
_MARKER = re.compile(r"\[(\d{1,4})\]")
_SECTION_LABELS = frozenset(
    {
        "summary", "executive summary", "overview", "key findings", "findings",
        "evidence", "conflicting evidence", "limitations", "open questions", "conclusion",
        "sources", "references", "further reading",
    }
)
_TABLE_LABELS = _SECTION_LABELS | {
    "api", "launch date", "publication date", "release date", "confidence level", "source link",
}
_NUMBER = re.compile(r"(?<![\w.,])[-+]?\d+(?:[.,]\d+)*(?!\w|[.,]\d)(?:[ \t]*%)?")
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
_INITIAL_NAME = re.compile(
    r"\b(?:"
    r"[A-Z][a-z]+(?:['’]s)?(?:[ \t-]+[A-Z]\.)+(?:[ \t-]+[A-Z][a-z]+)*|"
    r"(?:[A-Z]\.[ \t-]+){2,}[A-Z][a-z]+(?:[ \t-]+[A-Z][a-z]+)*|"
    r"[A-Z]\.[ \t-]+[A-Z][a-z]+(?:[ \t-]+[A-Z][a-z]+)+"
    r")(?=$|[^A-Za-z])"
)
_ACRONYM = re.compile(r"\b[A-Z]{3,}\b")
_ABBREVIATION = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|e\.g|i\.e|U\.S|U\.K|[ap]\.m|No|Fig|Inc|Ltd)\.",
    re.I,
)
# Wait for a possible post-period citation, even across provider chunks.
_BOUNDARY = re.compile(r"\n|[.!?](?:[ \t]*\[\d{1,4}\])*(?=[ \t]+[^\s\[])")
_UNVERIFIED = "I couldn’t verify that detail in the available sources."
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_COPULA = re.compile(
    r"(?P<subject>(?:the|a|an) [a-z]+(?: [a-z]+){0,3}) "
    r"(?P<verb>is|are|was|were) (?P<neg>not )?(?P<predicate>[a-z]+(?: [a-z]+){0,3})",
    re.I,
)


def _direct_contradiction(claim: str, passages: list[str]) -> bool:
    """Detect simple complete copular opposites, not semantic entailment.

    Qualifiers, synonyms and context need interpretation outside this check.
    Conflicting evidence is left alone rather than choosing which source is true.
    """
    clean = re.sub(r"\[\d{1,4}\]", "", claim).strip(" \t.!?*_|#")
    match = _COPULA.fullmatch(clean)
    if not match:
        return False
    subject, verb, neg, predicate = (
        match.group(key).casefold() if match.group(key) else ""
        for key in ("subject", "verb", "neg", "predicate")
    )
    same = opposite = False
    for passage in passages:
        for clause in re.split(r"[.!?\n]", passage):
            evidence = _COPULA.fullmatch(clause.strip())
            if not evidence:
                continue
            other_subject, other_verb, other_neg, other_predicate = (
                evidence.group(key).casefold() if evidence.group(key) else ""
                for key in ("subject", "verb", "neg", "predicate")
            )
            if (subject, verb) != (other_subject, other_verb):
                continue
            if predicate == other_predicate:
                same |= bool(neg) == bool(other_neg)
                opposite |= bool(neg) != bool(other_neg)
            elif not neg and not other_neg and {predicate, other_predicate} == {"open", "closed"}:
                opposite = True
    return opposite and not same


def _withheld(sentence: str, stripped: str) -> str:
    """Keep the container of a rejected Markdown line intact."""
    if stripped.startswith("|"):
        cells = stripped.split("|")
        replacement = "| " + _UNVERIFIED + " |" + " |" * max(0, len(cells) - 3)
    elif heading := re.match(r"^(#{1,6}\s+)", stripped):
        replacement = heading.group(1) + _UNVERIFIED
    elif stripped.startswith("**") and stripped.rstrip(":").endswith("**"):
        replacement = "**" + _UNVERIFIED + "**" + (":" if stripped.endswith(":") else "")
    elif stripped.startswith("__") and stripped.rstrip(":").endswith("__"):
        replacement = "__" + _UNVERIFIED + "__" + (":" if stripped.endswith(":") else "")
    else:
        replacement = _UNVERIFIED
    return sentence.replace(stripped, replacement, 1)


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


def _numeric_literals(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", text).replace("\u2212", "-")
    return {literal.replace(" ", "").replace("\t", "") for literal in _NUMBER.findall(normalized)}


def _details(sentence: str):
    for date in _DATE.finditer(sentence):
        yield _words(date.group())
    for acronym in _ACRONYM.finditer(sentence):
        if acronym.group() not in {"AND", "NOT", "THE", "UTC", "GMT", "URL", "PDF"}:
            yield _words(acronym.group())
    initialized_names = list(_INITIAL_NAME.finditer(sentence))
    for name in initialized_names:
        yield _words(name.group())
    for name in _NAME.finditer(sentence):
        segments = [(name.start(), name.end())]
        for initialized_name in initialized_names:
            remaining = []
            for start, end in segments:
                if initialized_name.end() <= start or initialized_name.start() >= end:
                    remaining.append((start, end))
                    continue
                if start < initialized_name.start():
                    remaining.append((start, initialized_name.start()))
                if initialized_name.end() < end:
                    remaining.append((initialized_name.end(), end))
            segments = remaining
        for start, end in segments:
            words = sentence[start:end].split()
            if words and words[0] in {"The", "A", "An", "On", "In", "At", "By", "From", "For"}:
                words = words[1:]
            if len(words) > 1 or "-" in sentence[start:end]:
                yield _words(" ".join(words))


def _next_boundary(text: str) -> re.Match[str] | None:
    # A Markdown row is one unit even when a cell contains a full sentence.
    if text.lstrip(" \t").startswith("|"):
        return re.search(r"\n", text)
    protected_periods = [
        match.span()
        for pattern in (_DATE, _INITIAL_NAME, _ABBREVIATION)
        for match in pattern.finditer(text)
    ]
    for boundary in _BOUNDARY.finditer(text):
        if text[boundary.start()] == "." and any(
            start <= boundary.start() < end for start, end in protected_periods
        ):
            continue
        return boundary
    return None


class GroundingFilter:
    """Hold one sentence while its trailing inline citations arrive."""

    def __init__(self, sources: list[tuple[int, FetchedPage]], *, local_evidence: list[str] | None = None) -> None:
        self._passages = {i: _words(page.text) for i, page in sources}
        self._local = [_words(text) for text in local_evidence or []]
        self._raw_passages = {i: page.text for i, page in sources}
        self._raw_local = local_evidence or []
        self._pending_parts: list[str] = []
        self._pending_len = 0
        self._pending_plain = True
        self._discarding = False

    def _check(self, sentence: str) -> str:
        stripped = sentence.strip()
        if re.fullmatch(r"(?:`{3,}|~{3,})[ \t]*(?:[a-zA-Z0-9_+.-]+)?[ \t]*", stripped):
            return sentence
        if not stripped:
            return sentence
        if re.fullmatch(r"\|[\s:|\-]+\|?", stripped):
            return sentence
        # An index such as `rows[1]` must not select the first source as
        # evidence. Keep validating the surrounding claim, including its dates.
        cited = {int(i) for i in _MARKER.findall(without_inline_code(sentence))}
        passages = [self._passages[i] for i in cited if i in self._passages]
        raw_passages = [self._raw_passages[i] for i in cited if i in self._raw_passages]
        if not cited:
            # Files may explain uncited details, never a numbered web citation.
            passages = [*self._passages.values(), *self._local]
            raw_passages = [*self._raw_passages.values(), *self._raw_local]
        claim = stripped.replace("*", "").replace("__", "")
        prefix = re.match(r"^(?:[-+]\s+)?([A-Za-z ]{1,40}):\s+", claim)
        if prefix and prefix[1].strip().casefold() in _TABLE_LABELS:
            claim = claim[prefix.end():]
        if _direct_contradiction(claim, raw_passages):
            return _withheld(sentence, stripped)
        safe_claim = claim.replace("[REDACTED]", " ")
        if not cited:
            heading = re.fullmatch(r"#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?", stripped)
            bold = re.fullmatch(r"(\*\*|__)(.+?)\1:?", stripped)
            label = heading[1] if heading else bold[2] if bold else ""
            if label.removesuffix(":").rstrip().casefold() in _SECTION_LABELS:
                return sentence
            if stripped.startswith("|"):
                # Ignore exact column labels while checking names in data cells.
                safe_claim = "|".join(
                    cell for cell in safe_claim.split("|")
                    if cell.strip().casefold() not in _TABLE_LABELS
                )
        for detail in _details(safe_claim):
            if not any(detail in passage for passage in passages):
                return _withheld(sentence, stripped)
        if stripped.startswith("|"):
            # Bare table values need checking too; citation markers are not data.
            table_claim = _MARKER.sub("", _DATE.sub("", claim))
            table_numbers = _numeric_literals(table_claim)
            if table_numbers:
                supported = {number for passage in raw_passages for number in _numeric_literals(passage)}
                if not table_numbers <= supported:
                    return _withheld(sentence, stripped)
        return sentence

    def feed(self, text: str, final: bool = False) -> str:
        plain_text = not any(char in text for char in ".!?\n")
        if not final and self._pending_plain and plain_text:
            total = self._pending_len + len(text)
            if total > _MAX_BUFFER:
                result = "" if self._discarding else _UNVERIFIED
                self._discarding = True
                last = text[-1] if text else (
                    self._pending_parts[-1][-1] if self._pending_parts and self._pending_parts[-1] else ""
                )
                self._pending_parts = [last] if last else []
                self._pending_len = len(last)
                self._pending_plain = True
                return result
            if text:
                self._pending_parts.append(text)
                self._pending_len = total
            return ""
        pending = "".join(self._pending_parts) + text
        out = []
        protected: list[tuple[int, int]] | None = None
        protected_index = 0
        pos = 0
        while pos < len(pending):
            row_start = pos
            while row_start < len(pending) and pending[row_start] in " \t":
                row_start += 1
            boundary_end = None
            if pending.startswith("|", row_start):
                newline = pending.find("\n", pos)
                if newline >= 0:
                    boundary_end = newline + 1
            else:
                boundary = _BOUNDARY.search(pending, pos)
                while boundary and pending[boundary.start()] == ".":
                    if protected is None:
                        protected = sorted(
                            span
                            for pattern in (_DATE, _INITIAL_NAME, _ABBREVIATION)
                            for match in pattern.finditer(pending)
                            for span in (match.span(),)
                        )
                    while (protected_index < len(protected)
                           and (protected[protected_index][1] <= boundary.start()
                                or protected[protected_index][0] < pos)):
                        protected_index += 1
                    if (protected_index < len(protected)
                            and protected[protected_index][0] <= boundary.start() < protected[protected_index][1]):
                        boundary = _BOUNDARY.search(pending, boundary.end())
                    else:
                        break
                if boundary:
                    boundary_end = boundary.end()
            if boundary_end is not None:
                end = boundary_end
            elif len(pending) - pos > _MAX_BUFFER:
                if not self._discarding:
                    out.append(_UNVERIFIED)
                self._discarding = True
                pos = len(pending) - 1
                break
            elif final:
                end = len(pending)
            else:
                break
            sentence = pending[pos:end]
            if not self._discarding:
                out.append(self._check(sentence))
            self._discarding = False
            pos = end
        remaining = pending[pos:]
        self._pending_parts = [remaining] if remaining else []
        self._pending_len = len(remaining)
        self._pending_plain = not any(char in remaining for char in ".!?\n")
        return "".join(out)
