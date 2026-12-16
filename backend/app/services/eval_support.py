"""Conservative lexical claim-support verdicts for heuristic evaluation.

Token recall is never evidence of affirmative support. A claim is supported
only by literal containment or a matching extracted assignment relation in one
clause segment, in either orientation: claim subject to evidence subject and
claim value to evidence value, or the inverted paraphrase with those spans
reversed. Evidence sentences are split on commas, semicolons and coordinating
conjunctions before matching, so separate clauses cannot pool entities and
values. This deterministic lexical layer is intentionally conservative: heavy
paraphrases whose relation spans share no content token, and conflicts the
bounded assignment extractor cannot identify, remain unsupported rather than
being promoted by overlap.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from app.services.citation_validator import (
    PROMPT_REFUSAL_SENTENCE,
    REFUSAL_PHRASES,
    _split_sentences,
)

SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
UNVERIFIABLE_CITATION = "unverifiable_citation"

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.IGNORECASE)
_CITATION_RE = re.compile(r"\[S(\d+)\]")
_CLAUSE_RE = re.compile(
    r"\s*(?:,|;|\b(?:while|and|but|whereas|though|although)\b)\s*", re.IGNORECASE
)
_ASSIGNMENT_RE = re.compile(r"\b(?:is|are|was|were)\b|\bas\b", re.IGNORECASE)
_NUMBER_RE = re.compile(
    r"(?<![\w.])(?:\$\s*)?(?:USD\s*)?\d[\d,]*(?:\.\d+)?\s*%?",
    re.IGNORECASE,
)
_ASSIGNMENT_VALUE_RE = re.compile(
    r"\b(?:is|are|was|were|as)\s+(.+?)(?:[.!?]|$)", re.IGNORECASE
)
_CODE_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_]*(?:[-_/][A-Za-z0-9_]+)+\b")
_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|without|cannot|can't|isn't|aren't|wasn't|weren't|doesn't|don't|didn't)\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset(
    {
        "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
        "of", "and", "or", "but", "if", "because", "so", "than", "to", "from",
        "in", "on", "at", "by", "for", "with", "about", "as", "into", "through",
        "while", "whereas", "though", "although", "it", "this", "that", "these",
        "those", "which", "who", "what", "when", "where", "according", "per",
    }
)
_ASSIGNMENT_STOP = frozenset(
    {"per", "with", "according", "because", "although", "though", "whereas", "while"}
)


@dataclass(frozen=True)
class ClaimVerdict:
    """The verdict and optional reason for one extracted answer claim."""

    claim: str
    verdict: str
    reason: str | None = None

    def as_dict(self) -> dict[str, str]:
        result = {"claim": self.claim, "verdict": self.verdict}
        if self.reason:
            result["reason"] = self.reason
        return result


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in _TOKEN_RE.findall(text)]


def _content_tokens(text: str) -> set[str]:
    return {token for token in _tokens(text) if token not in _STOPWORDS and not token.isdigit()}


def _subject_tokens(text: str) -> set[str]:
    """Identity anchors for an assignment subject: every non-digit token is
    preserved (stopwords included), so distinct entities that share a generic
    word ("Invoice A" vs "Invoice B") do not collapse into one subject."""
    return {token for token in _tokens(text) if not token.isdigit()}


def _normalized_literal(text: str) -> str:
    text = _CITATION_RE.sub("", text).casefold().replace("$", "")
    text = re.sub(r"\busd\s+(?=\d)", "", text)

    def _normalize_number_str(raw: str) -> str:
        raw = raw.replace(",", "")
        try:
            number = float(raw)
        except (ValueError, OverflowError):
            return raw
        import math
        if not math.isfinite(number):
            return raw
        return str(int(number)) if number.is_integer() else format(number, "g")

    def normalize_number(match: re.Match[str]) -> str:
        return _normalize_number_str(match.group(0))

    text = re.sub(r"(\d[\d,]*(?:\.\d+)?)\s*%",
                  lambda pct_match: _normalize_number_str(pct_match.group(1)) + " pct", text)
    text = re.sub(r"\d[\d,]*(?:\.\d+)?", normalize_number, text)
    return " ".join(_tokens(text)).casefold()


def _numbers(text: str) -> set[str]:
    values = set()
    for match in _NUMBER_RE.finditer(text):
        raw = match.group(0).strip().replace("$", "").replace(",", "")
        raw = re.sub(r"^USD\s*", "", raw, flags=re.IGNORECASE).strip()
        raw = raw.removesuffix("%").strip()
        try:
            number = float(raw)
        except ValueError:
            continue
        label = str(int(number)) if number.is_integer() else format(number, "g")
        if match.group(0).strip().endswith("%"):
            label += "%"
        values.add(label)
    return values


def _codes(text: str) -> set[str]:
    return {match.casefold() for match in _CODE_RE.findall(text)}


def _negated(text: str) -> bool:
    return bool(_NEGATION_RE.search(text))


def _clause_segments(text: str) -> list[str]:
    return [segment.strip() for segment in _CLAUSE_RE.split(text) if segment.strip()]


def _bounded_content_span(text: str, *, take_last: bool) -> str:
    tokens = _tokens(text)
    if take_last:
        tokens = tokens[-12:]
    else:
        tokens = tokens[:12]
        for index, token in enumerate(tokens):
            if token in _ASSIGNMENT_STOP:
                tokens = tokens[:index]
                break
    return " ".join(tokens)


def _relation_value_tokens(text: str) -> set[str]:
    return _subject_tokens(text) | _numbers(text) | _codes(text)


def _assignments(text: str) -> list[tuple[set[str], set[str]]]:
    found = []
    for match in _ASSIGNMENT_RE.finditer(text):
        subject = _bounded_content_span(text[:match.start()], take_last=True)
        value = _bounded_content_span(text[match.end():], take_last=False)
        subject_tokens = _subject_tokens(subject)
        value_tokens = _relation_value_tokens(value)
        if subject_tokens and value_tokens:
            found.append((subject_tokens, value_tokens))
    return found


def _claim_assignment(claim: str) -> tuple[set[str], set[str]] | None:
    clean = _CITATION_RE.sub("", claim)
    assignments = _assignments(clean)
    if assignments:
        return assignments[0]
    nominal = re.search(r"\b([A-Za-z0-9_-]+)\s+as\s+(.+?)(?:[.!?]|$)", clean, re.IGNORECASE)
    if nominal:
        return (
            _subject_tokens(nominal.group(2)),
            _relation_value_tokens(nominal.group(1)),
        )
    return None


def _assignment_matches(
    claim_pair: tuple[set[str], set[str]],
    evidence_pair: tuple[set[str], set[str]],
) -> bool:
    claim_subject, claim_value = claim_pair
    evidence_subject, evidence_value = evidence_pair
    direct = (
        claim_subject
        and claim_subject <= evidence_subject
        and claim_value <= evidence_value
        and bool(claim_value & evidence_value)
    )
    inverted = (
        claim_subject
        and claim_subject <= evidence_value
        and claim_value <= evidence_subject
        and bool(claim_value & evidence_subject)
    )
    return direct or inverted


def _has_support(claim: str, segment: str) -> bool:
    claim_text = _CITATION_RE.sub("", claim).strip()
    # Safeguards apply to EVERY affirmative path (IR-1): polarity, numeric
    # and identifier contradictions block support before any containment or
    # relation check, and containment itself is token-boundary aware so a
    # claim numeral that is a prefix of the evidence numeral (USD 640 in
    # "USD 6400") cannot match.
    if _negated(claim_text) != _negated(segment):
        return False
    if not _numbers(claim_text) <= _numbers(segment):
        return False
    if not _codes(claim_text) <= _codes(segment):
        return False
    claim_norm = _normalized_literal(claim_text)
    if claim_norm and f" {claim_norm} " in f" {_normalized_literal(segment)} ":
        return True

    claim_pair = _claim_assignment(claim_text)
    if claim_pair:
        for evidence_pair in _assignments(segment):
            if _assignment_matches(claim_pair, evidence_pair):
                return True
    return False


def _has_conflict(claim: str, segment: str) -> bool:
    claim_pair = _claim_assignment(_CITATION_RE.sub("", claim))
    if not claim_pair:
        return False
    claim_subject, claim_value = claim_pair
    for evidence_pair in _assignments(segment):
        evidence_subject, evidence_value = evidence_pair
        if claim_subject & evidence_subject and evidence_value != claim_value:
            if not _assignment_matches(claim_pair, evidence_pair):
                return True
    for value_match in _ASSIGNMENT_VALUE_RE.finditer(segment):
        scoped_value = _relation_value_tokens(value_match.group(1))
        before_relation = segment[:value_match.start()].casefold()
        subject_hint = _content_tokens(before_relation[-80:])
        if (
            claim_subject & subject_hint
            and scoped_value != claim_value
            and not (claim_value & scoped_value)
        ):
            return True
    return False


def verdict_for_claim(claim: str, evidence: Sequence[str]) -> ClaimVerdict:
    """Score one claim against supplied evidence sentences, failing closed.

    Each evidence element may itself hold several sentences (an uncited
    claim's evidence is the full context), so every element is split into
    sentences before clause segmentation - support must come from one clause
    of one sentence, never from tokens pooled across sentences.
    """
    sentence_units = [
        sentence
        for element in evidence
        for sentence in _split_sentences(_CITATION_RE.sub("", element))
    ]
    for segment in _segments(sentence_units):
        if _has_support(claim, segment):
            return ClaimVerdict(claim, SUPPORTED)
    for segment in _segments(sentence_units):
        if _has_conflict(claim, segment):
            return ClaimVerdict(claim, UNSUPPORTED, "conflicting assignment in evidence")
    return ClaimVerdict(claim, UNSUPPORTED, "no affirmative support in evidence")


def _segments(sentence_units: Sequence[str]) -> list[str]:
    return [
        segment
        for sentence in sentence_units
        for segment in _clause_segments(sentence)
    ]


def _sentence_is_refusal_like(sentence: str) -> bool:
    lowered = sentence.casefold()
    if _CITATION_RE.search(sentence) or _numbers(sentence):
        # A sentence carrying a citation label or a number is checkable
        # evidence material, not refusal language (refusal substrings such as
        # "the retrieved documents" also occur in factual sentences).
        return False
    return lowered == PROMPT_REFUSAL_SENTENCE.casefold() or any(
        phrase in lowered for phrase in REFUSAL_PHRASES
    )


def is_refusal(answer: str) -> bool:
    """Return whether an answer consists solely of a recognized refusal."""
    nonempty = _split_sentences(answer)
    if not nonempty:
        return False
    return all(_sentence_is_refusal_like(sentence) for sentence in nonempty)


def extract_claims(answer: str) -> list[str]:
    """Extract checkable sentences, excluding pure refusal sentences."""
    claims = []
    for sentence in _split_sentences(answer):
        if _sentence_is_refusal_like(sentence):
            continue
        if _CITATION_RE.search(sentence) or _numbers(sentence):
            claims.append(sentence)
            continue
        content = _content_tokens(_CITATION_RE.sub("", sentence))
        if len(content) >= 4:
            claims.append(sentence)
    return claims


def _resolve_evidence(claim: str, contexts: Sequence[str]) -> tuple[list[str], bool]:
    labels = [int(value) for value in _CITATION_RE.findall(claim)]
    if not labels:
        return list(contexts), True
    if any(index < 1 or index > len(contexts) for index in labels):
        return [], False
    return [contexts[index - 1] for index in labels], True


def score_support(
    answer: str, contexts: Sequence[str]
) -> tuple[list[ClaimVerdict], int, str]:
    """Return per-claim verdicts, resolvable denominator, and answer state."""
    if is_refusal(answer):
        return [], 0, "refused"

    verdicts: list[ClaimVerdict] = []
    checked = 0
    for claim in extract_claims(answer):
        evidence, resolvable = _resolve_evidence(claim, contexts)
        if not resolvable:
            verdicts.append(ClaimVerdict(claim, UNVERIFIABLE_CITATION, "citation does not resolve"))
            continue
        checked += 1
        verdicts.append(verdict_for_claim(claim, evidence))

    resolvable_verdicts = [item for item in verdicts if item.verdict != UNVERIFIABLE_CITATION]
    if not resolvable_verdicts:
        state = "unscored"
    else:
        supported_count = sum(item.verdict == SUPPORTED for item in resolvable_verdicts)
        if supported_count == len(resolvable_verdicts):
            state = "supported"
        elif supported_count:
            state = "partial"
        else:
            state = "unsupported"
    return verdicts, checked, state


__all__ = [
    "ClaimVerdict",
    "SUPPORTED",
    "UNSUPPORTED",
    "UNVERIFIABLE_CITATION",
    "extract_claims",
    "is_refusal",
    "score_support",
    "verdict_for_claim",
]







