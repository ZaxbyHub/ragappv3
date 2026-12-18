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

Numeric safeguards (N-03/N-04): every text is canonicalized before matching —
zero-width characters are stripped (they cannot hide a negation), minus and
accounting-negative numerals keep their sign in the covered spellings (the
disclosed residuals are listed in the 1341 release note's Known limitations),
thousands separators are
normalized only for 3-digit groups (a 2-digit comma group is a decimal
separator), and scale suffixes (k/m/bn/thousand/million/billion/trillion) are
folded into the numeral. A numeral beyond the certifiable magnitude carries no
numeric label at all, so it can never match a shorter numeral and float() is
never run on it (normalization stays linear on adversarial digit runs). A
contrastive value phrase ("640 instead of 700") binds the ORDER of the asserted
and contrast values: the inverted paraphrase orientation is refused for
contrastive spans and, for the covered numeral forms, a different order is not
support (the disclosed residuals aside).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from app.services.citation_validator import (
    PROMPT_REFUSAL_SENTENCE,
    _split_sentences,
)

SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
UNEVALUATED = "unevaluated"
UNVERIFIABLE_CITATION = "unverifiable_citation"

#: A numeral with more significant digits than this is not certifiable: it
#: gets no numeric label (so it can never match a shorter numeral through the
#: numeric or assignment paths) and float() is never parsed from it, which
#: keeps normalization linear on adversarially long digit strings.
_MAX_CERTIFIABLE_DIGITS = 18

#: Skipped-sentence echoes in the score_support result are truncated here so a
#: pathological answer cannot inflate the response surface.
_SKIPPED_ECHO_LIMIT = 160

#: The route accepts at most 20,000 answer characters and 50 context chunks of
#: 20,000 characters each. Keep preprocessing acceptance at that existing
#: maximum rather than introducing a lower request-size limit.
_MAX_REQUEST_INPUT_CHARS = 1_020_000

#: Provisional deterministic ceiling on actual claim/segment comparisons per
#: request. It bounds worst-case cross-products while leaving ordinary answers
#: with ample comparison headroom; this is a conservative initial value, not a
#: measured optimum.
_MAX_REQUEST_COMPARISONS = 4096

_WORK_BUDGET_EXHAUSTED_REASON = "request work budget exhausted"

# Unicode-aware on purpose: an ASCII-only class silently dropped a non-ASCII
# letter, so a unit written "5 \u00b5g" (micrograms) and "5 g" read as the same
# literal. Underscore stays a separator, as before.
_TOKEN_RE = re.compile(r"[^\W_]+(?:-[^\W_]+)*")
_CITATION_RE = re.compile(r"\[S(\d+)\]")
# No surrounding ``\s*``: a leading ``\s*`` is retried at every position of a
# delimiter-free whitespace run (quadratic on a 20,000-space context).
# ``_clause_segments`` strips every piece, so the split result is unchanged.
_CLAUSE_RE = re.compile(r"[,;]|\b(?:while|and|but|whereas|though|although)\b", re.IGNORECASE)
_ASSIGNMENT_RE = re.compile(r"\b(?:is|are|was|were)\b|\bas\b", re.IGNORECASE)
_NUMBER_RE = re.compile(
    r"(?<![\w.])(?:\$\s*)?(?:USD\s*)?\d[\d,]*(?:\.\d+)?\s*%?",
    re.IGNORECASE,
)
# Currency identity (critic ruling FB-047). A closed marker list; "$" and "USD"
# are the same currency. A marker ADJACENT to a numeral is recorded per text so
# a claim in one currency is not supported by evidence that names a different
# one ("USD 640" vs "EUR 640"). Still RECORDed (not fixed): a claim with a
# currency against evidence carrying a bare number, currency codes outside this
# list, and "$" standing for a non-USD dollar.
_CURRENCY_BY_MARKER = {
    "$": "USD",
    "USD": "USD",
    "EUR": "EUR",
    "\u20ac": "EUR",
    "GBP": "GBP",
    "\u00a3": "GBP",
    "JPY": "JPY",
    "\u00a5": "JPY",
}
_CURRENCY_MARKER = r"(?:(?<![A-Za-z])(?:USD|EUR|GBP|JPY)(?![A-Za-z])|[$\u20ac\u00a3\u00a5])"
# A marker is bound to ONE numeral by looking just before and just after it,
# never by a free-running scan: ``_marker_before`` skips only the whitespace
# immediately preceding the numeral (those runs are disjoint across numerals, so
# the total work stays linear) and then inspects at most three characters; the
# suffix marker is matched with a leading whitespace stretch at a fixed position.
_CURRENCY_AFTER_RE = re.compile(rf"\s*({_CURRENCY_MARKER})", re.IGNORECASE)
_CURRENCY_END_RE = re.compile(rf"(?:{_CURRENCY_MARKER})$", re.IGNORECASE)
_CURRENCY_MARKER_FIND_RE = re.compile(_CURRENCY_MARKER, re.IGNORECASE)
_SCALE_SUFFIX_RE = re.compile(
    r"\s*(?:k|m|bn|thousand|million|billion|trillion)(?![a-z0-9])",
    re.IGNORECASE,
)
_SCALE_EXPONENTS = {
    "k": 3,
    "m": 6,
    "bn": 9,
    "thousand": 3,
    "million": 6,
    "billion": 9,
    "trillion": 12,
}
_CONTRAST_RE = re.compile(r"\b(?:instead\s+of|rather\s+than)\b", re.IGNORECASE)
_ASSIGNMENT_VALUE_RE = re.compile(
    r"\b(?:is|are|was|were|as)\s+(.{1,200}?)(?:[.!?]|$)", re.IGNORECASE
)
_CODE_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_]*(?:[-_/][A-Za-z0-9_]+)+\b")
_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|without|cannot|can't|isn't|aren't|wasn't|weren't|doesn't|don't|didn't)\b",
    re.IGNORECASE,
)
# Canonicalization: zero-width characters cannot be allowed to split or hide
# tokens ("n\u200bot 640" must read as a negation; the soft hyphen and the
# other invisible format characters are stripped too); U+2212, the hyphen and
# dash variants (U+2010-U+2014, U+02D7, U+2796, U+FE58, U+FE63, U+FF0D) are minus signs;
# "(640)" is the accounting-negative form of -640.
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad\u034f\u180e\u2061-\u2064]")
_DASH_TRANSLATIONS = {
    char: "-"
    for char in "\u02d7\u2010\u2011\u2012\u2013\u2014\u2212\u2796\ufe58\ufe63\uff0d"
}
# The optional ``%`` keeps "(5%)" an accounting-negative percentage; without it
# the parentheses were dropped by the tokenizer and "(5%) instead of 5%" read
# identically to "5% instead of (5%)".
#
# A currency marker may sit inside the parentheses ("(\u20ac640)"): every marker
# the currency guard knows is accepted, so a separated accounting negative keeps
# its sign whichever currency it names (a parenthesis written directly against a
# preceding letter or digit is not an accounting spelling: the minus it would
# create reads as a hyphen; a disclosed residual, see the 1341 release note).
# The whitespace around the numeral stays outside
# the captured group so the replacement reads "-\u20ac640", with the minus directly
# attached to the marker.
#
# A scale or a SUFFIX currency marker may also sit inside the parentheses
# ("(640 million)", "(640 EUR)", "(640 million EUR)"): without them the numeral
# layer read the scaled/suffixed amount as positive and "(640 million)" was
# certified by "640 million". The one-letter scales "k"/"m" are accepted ONLY
# next to a recognized currency marker ("($5m)", "(5 k EUR)"): "(5 m)" or "(5 k)"
# alone is far more often a unit (meters, kilo), so it is left unsigned. That
# residual ("(5m)" as a bare financial negative) is disclosed in the release
# fragment and awaits an owner decision (see the PR body table).
# Every whitespace stretch is separated from the next by a required token, so a
# failed match scans each run once (no adjacent optional stretches).
_ACC_NUM = r"\d[\d,]*(?:\.\d+)?"
_ACC_CUR = _CURRENCY_MARKER
_ACC_CUR_PRE = rf"(?:{_ACC_CUR}\s*)"
_ACC_SCALE_WORD = r"(?:thousand|million|billion|trillion|bn)(?![a-z0-9])"
_ACC_SCALE_LETTER = r"[km](?![a-z0-9])"
_ACCOUNTING_NEGATIVE_RE = re.compile(
    r"\(\s*("
    rf"{_ACC_CUR_PRE}?{_ACC_NUM}(?:\s*%)?"
    rf"|{_ACC_CUR_PRE}?{_ACC_NUM}\s*{_ACC_SCALE_WORD}(?:\s*{_ACC_CUR})?"
    rf"|{_ACC_CUR_PRE}{_ACC_NUM}\s*{_ACC_SCALE_LETTER}(?:\s*{_ACC_CUR})?"
    rf"|{_ACC_NUM}\s*{_ACC_SCALE_LETTER}\s*{_ACC_CUR}"
    rf"|{_ACC_NUM}\s*{_ACC_CUR}"
    r")\s*\)",
    re.IGNORECASE,
)
# A currency marker just OUTSIDE the parentheses also makes a one-letter scale an
# accounting negative: "$(5m)" and "(5m) $" are the same financial negative as
# "($5m)" and "(5m $)", unlike the bare "(5m)" (see above). Every whitespace
# stretch is again separated from the next by a required token.
_ACCOUNTING_OUTER_CUR_RE = re.compile(
    rf"({_ACC_CUR})\s*\(\s*({_ACC_NUM}\s*{_ACC_SCALE_LETTER})\s*\)",
    re.IGNORECASE,
)
_ACCOUNTING_TRAILING_CUR_RE = re.compile(
    rf"\(\s*({_ACC_NUM}\s*{_ACC_SCALE_LETTER})\s*\)\s*({_ACC_CUR})",
    re.IGNORECASE,
)
_THOUSANDS_RE = re.compile(r"\b\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!\d)")
# Indian (lakh/crore) grouping "64,00,000" has 2-digit groups before the final
# 3-digit group; without this rule the 2-digit group read as a decimal comma
# and "64,00,000" labelled as 64. A whole comma-separated digit run is matched
# once, greedily (a malformed run is never rescanned from each group, so the
# work is linear) and only then checked against the grouping shape.
_COMMA_RUN_RE = re.compile(r"\b\d+(?:,\d+)+(?:\.\d+)?")
_DECIMAL_COMMA_RE = re.compile(r"(?<=\d),(?=\d)")
_EDGE_DIGITS_RE = re.compile(r"(?<=[._])\d[\d,]*(?:\.\d+)?")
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
_MAX_ASSIGNMENT_PARTIAL_TOKEN_CHARS = 256

#: Refusal recognition is EXACT-SENTENCE ONLY: the default prompt instructs
#: the model to answer with exactly PROMPT_REFUSAL_SENTENCE, so only that
#: wording is a contractual refusal. Four review rounds (R3/R5/R6/R8) each
#: found a factual sentence misclassified by refusal-substring matching
#: ("the retrieved documents show...", "no relevant evidence...", "I don't
#: have enough money to pay the invoice."), so no substring rule can remain:
#: any other sentence - including paraphrased refusals - is scored as an
#: ordinary claim or reported as skipped. A paraphrased refusal is usually
#: unsupported, but it CAN be judged supported when the same sentence also
#: appears verbatim in the retrieved contexts, so this module makes no
#: "deflate only" guarantee for it. Paraphrased refusal detection stays with
#: citation_validator's own contract; this module's refusal state covers the
#: instructed wording.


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


@dataclass
class _WorkBudget:
    """Deterministic per-request limits for source input and pair comparisons."""

    max_input_chars: int = _MAX_REQUEST_INPUT_CHARS
    max_comparisons: int = _MAX_REQUEST_COMPARISONS
    comparisons: int = 0
    exhausted: bool = False

    def accept_input(self, char_count: int) -> bool:
        if char_count > self.max_input_chars:
            self.exhausted = True
            return False
        return True

    def consume_comparison(self, count: int = 1) -> bool:
        if count > self.max_comparisons - self.comparisons:
            self.exhausted = True
            return False
        self.comparisons += count
        return True


@dataclass(frozen=True)
class _PreparedClaim:
    text: str
    negated: bool
    currencies: frozenset[str]
    currency_amounts: dict[str, tuple[frozenset[str], ...]]
    numbers: frozenset[str]
    uncertifiable_numbers: tuple[str, ...]
    codes: frozenset[str]
    literal: str
    assignment: tuple[set[str], set[str], bool, str] | None


@dataclass(frozen=True)
class _PreparedSegment:
    text: str
    negated: bool
    currencies: frozenset[str]
    currency_amounts: dict[str, tuple[frozenset[str], ...]]
    numbers: frozenset[str]
    uncertifiable_numbers: tuple[str, ...]
    codes: frozenset[str]
    literal: str
    assignments: tuple[tuple[set[str], set[str], bool, str], ...]
    conflict_values: tuple[tuple[set[str], set[str]], ...]


# Every dollar sign is spelled "USD" too, wherever it sits ("$640", "640 $"): the
# literal path drops a bare "$" while a spelled "USD" keeps its code word, so the
# two spellings of one amount compared unequal in either position.
_CURRENCY_SYMBOL_RE = re.compile(r"[\u20ac\u00a3\u00a5$]")


def _spell_currency_symbol(match: re.Match[str]) -> str:
    """Spell a euro/pound/yen symbol or a "$" as its code word, in place.

    The tokenizer drops the symbols (they are not letters or digits), so "\u20ac640" or "640 \u20ac" would read
    "640" while "EUR 640" keeps its code word; spelling every symbol as its
    code up front makes every downstream path (sign lookup, accounting
    parentheses, the currency map, the literal and the assignment values) see
    one form for one currency, in prefix and suffix position alike. "$" is
    spelled "USD" for the same reason: "640 USD" keeps its code word while
    "$640" would lose its symbol, so the two compared unequal. A space is
    inserted BEFORE the code word only after an alphanumeric neighbour, and
    AFTER it only before an alphanumeric neighbour, an attached minus or an
    accounting parenthesis, so a minus directly in front of the symbol
    ("-\u20ac640" -> "-EUR 640") stays attached to it and the digit, minus and
    parenthesis boundaries after it are kept apart ("$-640" -> "USD -640").
    """
    text, start, end = match.string, match.start(), match.end()
    before = " " if start > 0 and text[start - 1].isalnum() else ""
    # A "-" or "(" directly after the symbol starts an attached minus ("$-640")
    # or an accounting negative ("$(640)"): keep it separated from the code word
    # ("USD -640", "USD (640)" which the accounting rule turns into "USD -640"),
    # otherwise the minus would read as a hyphen after a letter ("USD-640") and
    # the sign would be lost.
    after = " " if end < len(text) and (text[end].isalnum() or text[end] in "-(") else ""
    return before + _CURRENCY_BY_MARKER[match.group(0)] + after


def _canonicalize(text: str) -> str:
    """Normalize the textual noise that must never change a verdict.

    Zero-width characters are removed (a hidden negation stays a negation),
    Unicode minus/dash variants become "-", euro/pound/yen symbols become
    their code words, accounting negatives "(640)" become "-640", thousands
    separators are removed only from 3-digit comma groups, and any remaining
    digit,digit comma is a decimal separator. The transform is idempotent.
    """
    if not text:
        return text
    text = _ZERO_WIDTH_RE.sub("", text)
    for dash, hyphen in _DASH_TRANSLATIONS.items():
        text = text.replace(dash, hyphen)
    text = _CURRENCY_SYMBOL_RE.sub(_spell_currency_symbol, text)
    # The TRAILING rule runs first: a marker shared by two parenthesized amounts
    # ("(5m) USD (5m)") then signs the one before it too, instead of being
    # consumed by the outer rule for the one after it.
    text = _ACCOUNTING_TRAILING_CUR_RE.sub(r"-\1 \2", text)
    text = _ACCOUNTING_OUTER_CUR_RE.sub(r"-\1 \2", text)
    text = _ACCOUNTING_NEGATIVE_RE.sub(r"-\1", text)
    text = _COMMA_RUN_RE.sub(_normalize_indian_grouping, text)
    text = _THOUSANDS_RE.sub(lambda m: m.group(0).replace(",", ""), text)
    text = _DECIMAL_COMMA_RE.sub(".", text)
    return text


def _normalize_indian_grouping(match: re.Match[str]) -> str:
    run = match.group(0)
    head, dot, fraction = run.partition(".")
    groups = head.split(",")
    if (
        len(groups) >= 3
        and len(groups[0]) <= 2
        and all(len(group) == 2 for group in groups[1:-1])
        and len(groups[-1]) == 3
    ):
        return head.replace(",", "") + dot + fraction
    return run


def _tokens(text: str) -> list[str]:
    return [token.casefold() for token in _TOKEN_RE.findall(text)]


def _is_plain_number(token: str) -> bool:
    # Only a plain ASCII digit run is a number the numeric guard already
    # handles. A token such as "5\u00b2" (superscript) or a run of non-ASCII
    # digits stays a content token, so two different exponents or numerals are
    # not collapsed by the assignment subset checks.
    return token.isascii() and token.isdigit()


def _content_tokens(text: str) -> set[str]:
    return {token for token in _tokens(text) if token not in _STOPWORDS and not _is_plain_number(token)}


def _subject_tokens(text: str) -> set[str]:
    """Identity anchors for an assignment subject: every non-digit token is
    preserved (stopwords included), so distinct entities that share a generic
    word ("Invoice A" vs "Invoice B") do not collapse into one subject."""
    return {token for token in _tokens(text) if not _is_plain_number(token)}


def _marker_before(
    text: str, start: int, *, through_minus: bool = False
) -> tuple[int, str] | None:
    """``(index, marker)`` of a recognized currency marker before ``start``.

    Only whitespace may separate the marker from the numeral (any amount of it:
    "EUR        640" is still "EUR 640"); with ``through_minus`` one "-" may also
    sit between them ("EUR -640"). Those whitespace runs belong to exactly one
    numeral each, so scanning back over them is linear over a whole text.
    """
    end = start
    while end > 0 and text[end - 1].isspace():
        end -= 1
    if through_minus and end > 0 and text[end - 1] == "-":
        end -= 1
        while end > 0 and text[end - 1].isspace():
            end -= 1
    found = _CURRENCY_END_RE.search(text, max(0, end - 3), end)
    return (found.start(), found.group(0)) if found else None


def _sign_index(text: str, start: int) -> int | None:
    """Index of the minus sign attached to the numeral at ``start``, if any.

    Only a "-" directly attached to the numeral counts, and only when it is
    not itself part of a hyphenated compound ("39-640" is a range, not -640).
    A currency marker sitting between the minus and the numeral ("-\u20ac640",
    "-EUR 640") is skipped, because ``_NUMBER_RE`` only absorbs a leading
    "$"/"USD"; without this the sign of a euro/pound/yen amount was lost.
    """
    anchor = start
    marker = _marker_before(text, start)
    if marker:
        anchor = marker[0]
    if anchor <= 0 or text[anchor - 1] != "-":
        return None
    if anchor - 1 == 0:
        return anchor - 1
    before = text[anchor - 2]
    if before.isalnum() or before in "._":
        return None
    return anchor - 1


def _signed(text: str, start: int) -> bool:
    """Whether the numeral at ``start`` carries a minus sign."""
    return _sign_index(text, start) is not None


def _canonical_number_string(raw: str) -> str:
    """Exact canonical label for a validated decimal string (no float).

    Binary floating point cannot represent every 17-18 digit decimal
    distinctly, so numeric labels are built with string arithmetic only:
    leading zeros are stripped from the integer part, trailing zeros from
    the fraction ("0640.50" -> "640.5", "640.0" -> "640"). Two distinct
    decimal literals within the certifiable magnitude therefore always
    receive distinct labels.
    """
    if "." in raw:
        int_part, _, frac_part = raw.partition(".")
    else:
        int_part, frac_part = raw, ""
    int_part = int_part.lstrip("0") or "0"
    frac_part = frac_part.rstrip("0")
    if frac_part:
        return f"{int_part}.{frac_part}"
    return int_part


def _apply_scale(label: str, exponent: int) -> str:
    """Shift a canonical decimal label's point right by ``exponent`` places.

    Pure string arithmetic keeps the label exact ("1.5" k -> "1500",
    "640" million -> "640000000"); no float rounding can collapse distinct
    scaled amounts.
    """
    if "." in label:
        int_part, frac_part = label.split(".", 1)
    else:
        int_part, frac_part = label, ""
    digits = int_part + frac_part
    point = len(int_part) + exponent
    if point >= len(digits):
        digits = digits + "0" * (point - len(digits))
        int_part, frac_part = digits, ""
    else:
        int_part, frac_part = digits[:point], digits[point:]
    int_part = int_part.lstrip("0") or "0"
    frac_part = frac_part.rstrip("0")
    if frac_part:
        return f"{int_part}.{frac_part}"
    return int_part


def _number_label(match: re.Match[str], text: str) -> tuple[str | None, int]:
    """Canonical numeric label for one _NUMBER_RE match.

    Returns ``(label, end)`` where ``end`` is the offset after the label's
    consumed span (the scale suffix, when one applies). ``(None, end)`` means
    the numeral is not certifiable: attached unknown letters ("640kitten") or
    a magnitude beyond :data:`_MAX_CERTIFIABLE_DIGITS`. Uncertifiable numerals
    keep their raw text everywhere, so identical literals still match through
    containment and nothing can certify a shorter numeral against them.
    Labels are exact canonical strings — float parsing is never used, so no
    two distinct in-range decimals can share a label.
    """
    matched = match.group(0)
    # The match may swallow trailing whitespace (\s* before the optional %);
    # attachment is measured from the last non-space character, so a letter
    # that only follows a space is a separate word, not a scale suffix.
    stripped = matched.rstrip()
    attached_end = match.start() + len(stripped)
    raw = stripped.strip()
    end = attached_end
    is_pct = raw.endswith("%")
    if is_pct:
        raw = raw[:-1].rstrip()
    raw = re.sub(r"^(?:USD\s*|\$\s*)", "", raw, flags=re.IGNORECASE)
    digits = raw.replace(",", "").replace(".", "")
    # Only SIGNIFICANT digits count against the limit: leading zeros
    # ("0000000000000000001", "0.0000000000000000000001") carry no magnitude and
    # are stripped by the exact label construction below.
    if not digits or len(digits.lstrip("0")) > _MAX_CERTIFIABLE_DIGITS:
        return None, end
    negative = _signed(text, match.start())
    scale_match = None if is_pct else _SCALE_SUFFIX_RE.match(text, end)
    if scale_match:
        word = scale_match.group(0).strip().lower()
        exponent = _SCALE_EXPONENTS.get(word)
        if exponent is None:
            return None, end
        end = scale_match.end()
    else:
        following = text[end:end + 1]
        if not is_pct and following.isalnum():
            # An attached non-scale word ("640kitten") or a glued superscript or
            # fraction ("5\u00b2", "5\u00bd") is not a plain numeral.
            return None, end
        if not is_pct and following in (".", "\u066b") and text[end + 1:end + 2].isdigit():
            # A second decimal point ("4.2.1", "1.000.000", "64.00.000") or an
            # Arabic decimal separator is not a plain numeral either.
            return None, end
    label = _canonical_number_string(raw.replace(",", ""))
    if scale_match and exponent is not None:
        label = _apply_scale(label, exponent)
    if is_pct:
        label += "%"
    if negative:
        label = "-" + label
    return label, end


def _uncertifiable_numbers(text: str) -> tuple[str, ...]:
    """Keep uncertifiable numeric spans visible to the support guard.

    Dropping an out-of-range numeral from the certifiable-number set is
    fail-closed only if the lexical assignment path cannot then match the
    remaining unit token (for example, ``dollars``). Such spans may support
    only an identical normalized literal, never a different relation/value.
    """
    # A leading "$"/"USD" is the same currency spelled two ways, so it is not
    # part of the span's identity ("$9999..." equals "USD 9999..."); currency
    # identity itself is compared separately through ``_currency_amounts``.
    spans: list[tuple[int, str]] = []
    covered: list[tuple[int, int]] = []
    for match in _NUMBER_RE.finditer(text):
        covered.append((match.start(), match.end()))
        if _number_label(match, text)[0] is None:
            spans.append((match.start(), _strip_usd_prefix(match.group(0).strip())))
    # A digit run right after "." or "_" that no numeral match covers
    # ("No.640", "Clause A.12", "Fig.3", "Item _640", "Q1.2024") is an
    # identifier the numeric guard cannot see; keeping it as an uncertifiable
    # span means only an identical literal can match it. Both lists are in text
    # order, so one forward pass keeps this linear.
    index = 0
    for match in _EDGE_DIGITS_RE.finditer(text):
        start = match.start()
        while index < len(covered) and covered[index][1] <= start:
            index += 1
        if index < len(covered) and covered[index][0] <= start:
            continue
        spans.append((start, match.group(0)))
    spans.sort()
    return tuple(span for _, span in spans)


def _currency_code(marker: str) -> str | None:
    return _CURRENCY_BY_MARKER.get(marker.upper() if marker.isalpha() else marker)


def _strip_usd_prefix(raw: str) -> str:
    """Drop a leading "$"/"USD" so equivalent spellings of one amount compare equal."""
    return re.sub(r"^(?:USD\s*|\$\s*)", "", raw, flags=re.IGNORECASE)


def _currency_amounts(text: str) -> dict[str, tuple[frozenset[str], ...]]:
    """Per-numeral currency identity: ``{amount key: (codes per occurrence, ...)}``.

    A marker is bound to the numeral it is adjacent to: one inside the numeral
    match itself ("$"/"USD" are absorbed by ``_NUMBER_RE``), one directly before
    it (possibly after a minus), or one directly after it - after the scale word
    when the amount has one ("640 million \u20ac"). Only numerals with an
    explicit marker appear in the result. The marker before a numeral is found
    by ``_marker_before`` (it skips only the whitespace run that belongs to that
    numeral, then inspects at most three characters), and the marker after it
    by one fixed-position match. The key is the numeral's canonical label, or
    its raw digits when it is not certifiable. Each occurrence is kept in order, so two
    equal amounts in different currencies keep their position: "USD 640 for
    EUR 640" differs from "EUR 640 for USD 640". Binding the marker to its own
    amount also stops "USD 640 for EUR 310" matching "EUR 640 for USD 310".
    """
    found: dict[str, list[frozenset[str]]] = {}
    for match in _NUMBER_RE.finditer(text):
        raw = match.group(0).strip()
        codes = {
            code
            for marker in _CURRENCY_MARKER_FIND_RE.findall(raw)
            if (code := _currency_code(marker))
        }
        before = _marker_before(text, match.start(), through_minus=True)
        if before and (code := _currency_code(before[1])):
            codes.add(code)
        label, scale_end = _number_label(match, text)
        after = _CURRENCY_AFTER_RE.match(text, max(match.end(), scale_end))
        if after and (code := _currency_code(after.group(1))):
            codes.add(code)
        if not codes:
            continue
        key = label if label is not None else _strip_usd_prefix(raw)
        found.setdefault(key, []).append(frozenset(codes))
    return {key: tuple(occurrences) for key, occurrences in found.items()}


def _occurrences_contained(
    claim_occurrences: Sequence[frozenset[str]],
    evidence_occurrences: Sequence[frozenset[str]],
) -> bool:
    """Whether the claim's per-occurrence currencies appear, in order, in the
    evidence's. Evidence may repeat a matching amount ("USD 640 for USD 640"
    still contains the claim "USD 640"), but a reversed binding ("USD 640 for
    EUR 640" against "EUR 640 for USD 640") has no in-order embedding."""
    position = 0
    for codes in claim_occurrences:
        while position < len(evidence_occurrences) and not (
            codes <= evidence_occurrences[position]
        ):
            position += 1
        if position == len(evidence_occurrences):
            return False
        position += 1
    return True


def _currencies(text: str) -> frozenset[str]:
    """Normalized codes of every currency marker bound to a numeral in ``text``."""
    return frozenset(
        code
        for occurrences in _currency_amounts(text).values()
        for codes in occurrences
        for code in codes
    )


def _numbers_canonical(text: str) -> set[str]:
    values: set[str] = set()
    for match in _NUMBER_RE.finditer(text):
        label, _end = _number_label(match, text)
        if label is not None:
            values.add(label)
    return values


def _numbers(text: str) -> set[str]:
    return _numbers_canonical(_canonicalize(text))


def _contrastive(text: str) -> bool:
    return bool(_CONTRAST_RE.search(text))


def _contrast_literal(text: str) -> str:
    """Canonical token sequence of a value span with contrast markers folded
    to one token, so "640 instead of 700" and "640 rather than 700" compare
    equal while any reordering ("700 instead of 640"), value change, or unit
    token that canonicalization retains differs (R1). A one-letter scale
    suffix ("5 m") is folded into its magnitude before this comparison, a
    disclosed residual (see the 1341 release note's Known limitations)."""
    return _normalized_literal_canonical(_CONTRAST_RE.sub(" contrastop ", text))


def _splice_number_labels(text: str) -> str:
    """Replace every certifiable numeral with its canonical label.

    Percent labels become "<n> pct" so the percent survives tokenization;
    uncertifiable numerals keep their raw text. The numeric guard in
    ``_has_support`` already blocks the sign/scale mismatches it recognizes
    (the residuals are listed in the 1341 release note's Known limitations), so
    containment over the spliced literal only ever runs on numerals the guard
    certified equal.
    """
    out: list[str] = []
    last = 0
    for match in _NUMBER_RE.finditer(text):
        label, end = _number_label(match, text)
        out.append(text[last:match.start()])
        if label is None:
            if _signed(text, match.start()):
                # _TOKEN_RE intentionally discards punctuation, so retain an
                # explicit sign token for exact-literal checks on uncertifiable
                # magnitudes (where no numeric label can preserve polarity).
                out.append("negnum ")
            out.append(match.group(0))
            if match.group(0).rstrip().endswith("%"):
                # The tokenizer also discards the percent sign. Preserve it
                # for exact-literal comparisons when the numeric label is out
                # of range and cannot carry the unit distinction itself.
                out.append(" pct ")
        else:
            if label.startswith("-"):
                # _TOKEN_RE drops a bare minus, so a certified negative must
                # carry an explicit sign token or "-640 instead of 640" and
                # "640 instead of -640" would normalize to the same literal.
                out.append("negnum ")
                label = label[1:]
            if label.endswith("%"):
                out.append(label[:-1] + " pct")
            else:
                out.append(label)
        last = end
    out.append(text[last:])
    return "".join(out)


def _normalized_literal_canonical(text: str) -> str:
    text = _CITATION_RE.sub("", text).casefold().replace("$", "")
    text = re.sub(r"\busd\s+(?=\d)", "", text)
    # (Euro/pound/yen symbols were already spelled as code words by
    # ``_canonicalize``, in prefix and suffix position alike.)
    text = _splice_number_labels(text)
    return " ".join(_tokens(text)).casefold()


def _normalized_literal(text: str) -> str:
    return _normalized_literal_canonical(_canonicalize(text))


def _codes(text: str) -> set[str]:
    return {match.casefold() for match in _CODE_RE.findall(text)}


def _negated(text: str) -> bool:
    return bool(_NEGATION_RE.search(_canonicalize(text)))


def _clause_segments(text: str) -> list[str]:
    return [segment.strip() for segment in _CLAUSE_RE.split(text) if segment.strip()]


def _bounded_content_span(tokens: Sequence[str], *, take_last: bool) -> str:
    if take_last:
        tokens = tokens[-12:]
    else:
        tokens = tokens[:12]
        for index, token in enumerate(tokens):
            if token in _ASSIGNMENT_STOP:
                tokens = tokens[:index]
                break
    return " ".join(tokens)


def _bounded_assignment_fragment(
    text: str, start: int, end: int, *, leading: bool
) -> str | None:
    if end - start > _MAX_ASSIGNMENT_PARTIAL_TOKEN_CHARS:
        return None
    fragment = text[start:end].casefold()
    return fragment.lstrip("-") if leading else fragment.rstrip("-")


def _relation_value_tokens(text: str) -> set[str]:
    return _subject_tokens(text) | _numbers(text) | _codes(text)


def _mark_negative_numerals(text: str) -> str:
    """Replace the minus sign of each negative numeral with a ``negnum`` token.

    ``_TOKEN_RE`` drops a bare "-", so the assignment extractor would otherwise
    see ``-640 instead of 640`` and ``640 instead of -640`` as the same value
    sequence. Only a sign ``_signed`` treats as a minus (not a hyphenated
    compound) is rewritten.
    """
    out: list[str] = []
    last = 0
    for match in _NUMBER_RE.finditer(text):
        sign = _sign_index(text, match.start())
        if sign is not None and sign >= last:
            out.append(text[last:sign])
            out.append(" negnum ")
            last = sign + 1
    out.append(text[last:])
    return "".join(out)


def _assignments(
    text: str,
) -> list[tuple[set[str], set[str], bool, str]]:
    """Extracted ``(subject, value, contrastive, canonical value sequence)``
    relations for every assignment verb in ``text``."""
    found = []
    text = _mark_negative_numerals(text)
    token_matches = list(_TOKEN_RE.finditer(text))
    token_starts = [token.start() for token in token_matches]
    tokens = [token.group(0).casefold() for token in token_matches]
    subject_cursor = 0
    value_cursor = 0
    for match in _ASSIGNMENT_RE.finditer(text):
        while subject_cursor < len(tokens) and token_starts[subject_cursor] < match.start():
            subject_cursor += 1
        subject_end = subject_cursor
        subject_start = max(0, subject_end - 12)
        if (
            subject_end
            and token_matches[subject_end - 1].end() > match.start()
        ):
            partial_start = token_starts[subject_end - 1]
            partial_subject = _bounded_assignment_fragment(
                text, partial_start, match.start(), leading=False
            )
            if partial_subject is None:
                continue
            subject_start = max(0, subject_end - 12)
            subject_tokens_in_order = tokens[subject_start:subject_end - 1]
            if partial_subject:
                subject_tokens_in_order.append(partial_subject)
        else:
            subject_tokens_in_order = tokens[subject_start:subject_end]
        subject = _bounded_content_span(subject_tokens_in_order, take_last=True)

        while value_cursor < len(tokens) and token_starts[value_cursor] < match.end():
            value_cursor += 1
        value_start = value_cursor
        value_tokens_in_order = tokens[value_start:value_start + 12]
        if (
            value_start
            and token_starts[value_start - 1] < match.end()
            and token_matches[value_start - 1].end() > match.end()
        ):
            partial_end = token_matches[value_start - 1].end()
            partial_value = _bounded_assignment_fragment(
                text, match.end(), partial_end, leading=True
            )
            if partial_value is None:
                continue
            value_tokens_in_order = tokens[value_start:value_start + 11]
            if partial_value:
                value_tokens_in_order.insert(0, partial_value)
        value = _bounded_content_span(value_tokens_in_order, take_last=False)
        subject_tokens = {token for token in subject.split() if not _is_plain_number(token)}
        value_tokens = _relation_value_tokens(value)
        if subject_tokens and value_tokens:
            found.append(
                (
                    subject_tokens,
                    value_tokens,
                    _contrastive(value),
                    _contrast_literal(value),
                )
            )
    return found


def _claim_assignment_canonical(
    claim: str,
) -> tuple[set[str], set[str], bool, str] | None:
    clean = _CITATION_RE.sub("", claim)
    assignments = _assignments(clean)
    if assignments:
        return assignments[0]
    nominal = re.search(
        r"\b([A-Za-z0-9_-]{1,64})\s+as\s+(.{1,200}?)(?:[.!?]|$)", clean, re.IGNORECASE
    )
    if nominal:
        return (
            _subject_tokens(nominal.group(2)),
            _relation_value_tokens(nominal.group(1)),
            _contrastive(nominal.group(1)),
            _contrast_literal(nominal.group(1)),
        )
    return None


def _claim_assignment(
    claim: str,
) -> tuple[set[str], set[str], bool, str] | None:
    return _claim_assignment_canonical(_canonicalize(claim))


def _assignment_matches(
    claim_pair: tuple[set[str], set[str], bool, str],
    evidence_pair: tuple[set[str], set[str], bool, str],
) -> bool:
    claim_subject, claim_value, claim_contrast, claim_literal = claim_pair
    evidence_subject, evidence_value, evidence_contrast, evidence_literal = evidence_pair
    if claim_contrast or evidence_contrast:
        # N-03/R1: a contrastive value phrase binds the ORDER and the VALUES
        # of the asserted and contrast spans ("640 instead of 700" asserts a
        # different relation than "700 instead of 640"). The inverted
        # paraphrase orientation is refused for contrastive spans, and the
        # canonical value sequences must agree with contrast markers folded,
        # so reordering, nonnumeric value changes, and unit tokens that
        # canonicalization retains do not certify each other either (a
        # one-letter scale suffix is folded into its magnitude first: a
        # disclosed residual, see the 1341 release note).
        return bool(
            claim_subject
            and claim_subject <= evidence_subject
            and claim_literal == evidence_literal
        )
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


def _prepare_claim(claim: str, *, canonical: bool = False) -> _PreparedClaim:
    text = (
        _CITATION_RE.sub("", claim)
        if canonical
        else _canonicalize(_CITATION_RE.sub("", claim))
    ).strip()
    amounts = _currency_amounts(text)
    return _PreparedClaim(
        text=text,
        negated=_negated(text),
        currencies=frozenset(
            code
            for occurrences in amounts.values()
            for codes in occurrences
            for code in codes
        ),
        currency_amounts=amounts,
        numbers=frozenset(_numbers_canonical(text)),
        uncertifiable_numbers=_uncertifiable_numbers(text),
        codes=frozenset(_codes(text)),
        literal=_normalized_literal_canonical(text),
        assignment=_claim_assignment_canonical(text),
    )


def _prepare_segment(segment: str, *, canonical: bool = False) -> _PreparedSegment:
    text = segment if canonical else _canonicalize(segment)
    conflict_values = []
    for value_match in _ASSIGNMENT_VALUE_RE.finditer(text):
        scoped_value = _relation_value_tokens(value_match.group(1))
        hint_start = max(0, value_match.start() - 80)
        subject_hint = _content_tokens(text[hint_start:value_match.start()].casefold())
        conflict_values.append((subject_hint, scoped_value))
    amounts = _currency_amounts(text)
    return _PreparedSegment(
        text=text,
        negated=_negated(text),
        currencies=frozenset(
            code
            for occurrences in amounts.values()
            for codes in occurrences
            for code in codes
        ),
        currency_amounts=amounts,
        numbers=frozenset(_numbers_canonical(text)),
        uncertifiable_numbers=_uncertifiable_numbers(text),
        codes=frozenset(_codes(text)),
        literal=_normalized_literal_canonical(text),
        assignments=tuple(_assignments(text)),
        conflict_values=tuple(conflict_values),
    )


def _has_support_prepared(
    claim: _PreparedClaim,
    segment: _PreparedSegment,
    budget: _WorkBudget | None = None,
) -> bool | None:
    # Safeguards apply to EVERY affirmative path (IR-1): polarity, numeric
    # and identifier contradictions block support before any containment or
    # relation check, and containment itself is token-boundary aware so a
    # claim numeral that is a prefix of the evidence numeral (USD 640 in
    # "USD 6400") cannot match.
    if claim.negated != segment.negated:
        return False
    if claim.currencies and segment.currencies:
        if not claim.currencies <= segment.currencies:
            # Both sides name a currency and they differ ("USD 640" vs "EUR 640").
            return False
        # Currency is bound to its own amount: when the same amount carries an
        # explicit marker on both sides, the markers must agree, so swapped
        # bindings ("USD 640 for EUR 310" vs "EUR 640 for USD 310") do not match.
        # An amount that occurs more than once on either side keeps its
        # occurrence order ("USD 640 for EUR 640" vs "EUR 640 for USD 640").
        for amount, claim_occurrences in claim.currency_amounts.items():
            evidence_occurrences = segment.currency_amounts.get(amount)
            if evidence_occurrences and not _occurrences_contained(
                claim_occurrences, evidence_occurrences
            ):
                return False
    if claim.uncertifiable_numbers or segment.uncertifiable_numbers:
        # An out-of-range or malformed numeral cannot be safely compared via
        # assignment-token subsets (which could otherwise match only a shared
        # unit such as "dollars"). Preserve exact identical literal support,
        # but reject containment or relation matching when either side has an
        # uncertifiable numeric span.
        # The literal alone is not a reliable identity for an over-limit
        # numeral (its digits may be non-ASCII, e.g. Arabic-Indic), so the
        # exact numeral spans must also be identical.
        return bool(
            claim.literal
            and claim.literal == segment.literal
            and claim.uncertifiable_numbers == segment.uncertifiable_numbers
        )
    if not claim.numbers <= segment.numbers:
        return False
    if not claim.codes <= segment.codes:
        return False
    if claim.literal and f" {claim.literal} " in f" {segment.literal} ":
        return True
    if claim.assignment:
        for evidence_pair in segment.assignments:
            if budget is not None and not budget.consume_comparison():
                return None
            if _assignment_matches(claim.assignment, evidence_pair):
                return True
    return False


def _has_conflict_prepared(
    claim: _PreparedClaim,
    segment: _PreparedSegment,
    budget: _WorkBudget | None = None,
) -> bool | None:
    claim_pair = claim.assignment
    if not claim_pair:
        return False
    claim_subject, claim_value, _claim_contrast, _claim_literal = claim_pair
    for evidence_pair in segment.assignments:
        if budget is not None and not budget.consume_comparison():
            return None
        evidence_subject, evidence_value, _contrast, _evidence_literal = evidence_pair
        if claim_subject & evidence_subject and evidence_value != claim_value:
            if not _assignment_matches(claim_pair, evidence_pair):
                return True
    for subject_hint, scoped_value in segment.conflict_values:
        if budget is not None and not budget.consume_comparison():
            return None
        if (
            claim_subject & subject_hint
            and scoped_value != claim_value
            and not (claim_value & scoped_value)
        ):
            return True
    return False


def _has_support(claim: str, segment: str) -> bool:
    return _has_support_prepared(_prepare_claim(claim), _prepare_segment(segment))


def _has_conflict(claim: str, segment: str) -> bool:
    return _has_conflict_prepared(_prepare_claim(claim), _prepare_segment(segment))


def _prepare_evidence(
    evidence: Sequence[str], *, canonical: bool = False
) -> list[_PreparedSegment]:
    sentence_units = [
        sentence
        for element in evidence
        for sentence in _split_sentences(
            _CITATION_RE.sub("", element if canonical else _canonicalize(element))
        )
    ]
    return [
        _prepare_segment(segment, canonical=canonical)
        for segment in _segments(sentence_units)
    ]


def _iter_evidence_segments(
    evidence_segments: Sequence[Sequence[_PreparedSegment]],
):
    for segments in evidence_segments:
        yield from segments


def _verdict_for_prepared(
    claim_text: str,
    claim: _PreparedClaim,
    evidence_segments: Sequence[Sequence[_PreparedSegment]],
    budget: _WorkBudget,
) -> tuple[ClaimVerdict, bool]:
    for segment in _iter_evidence_segments(evidence_segments):
        if not budget.consume_comparison():
            return ClaimVerdict(
                claim_text, UNEVALUATED, _WORK_BUDGET_EXHAUSTED_REASON
            ), False
        support = _has_support_prepared(claim, segment, budget)
        if support is None:
            return ClaimVerdict(
                claim_text, UNEVALUATED, _WORK_BUDGET_EXHAUSTED_REASON
            ), False
        if support:
            return ClaimVerdict(claim_text, SUPPORTED), True
    for segment in _iter_evidence_segments(evidence_segments):
        if not budget.consume_comparison():
            return ClaimVerdict(
                claim_text, UNEVALUATED, _WORK_BUDGET_EXHAUSTED_REASON
            ), False
        conflict = _has_conflict_prepared(claim, segment, budget)
        if conflict is None:
            return ClaimVerdict(
                claim_text, UNEVALUATED, _WORK_BUDGET_EXHAUSTED_REASON
            ), False
        if conflict:
            return ClaimVerdict(
                claim_text, UNSUPPORTED, "conflicting assignment in evidence"
            ), True
    return (
        ClaimVerdict(claim_text, UNSUPPORTED, "no affirmative support in evidence"),
        True,
    )


def verdict_for_claim(
    claim: str,
    evidence: Sequence[str],
    *,
    _budget: _WorkBudget | None = None,
    _prepared: tuple[_PreparedClaim, Sequence[Sequence[_PreparedSegment]]] | None = None,
    _canonical: bool = False,
    _check_input: bool = True,
) -> ClaimVerdict:
    """Score one claim against supplied evidence sentences, failing closed.

    Each evidence element may itself hold several sentences (an uncited
    claim's evidence is the full context), so every element is split into
    sentences before clause segmentation - support must come from one clause
    of one sentence, never from tokens pooled across sentences.
    """
    claim_text = claim if _canonical else _canonicalize(claim)
    budget = _budget or _WorkBudget()
    # The input ceiling is measured on the RAW lengths: canonicalization may
    # expand the text (a symbol is spelled as a code word), which must never
    # push an in-cap input over the ceiling.
    if _check_input and not budget.accept_input(len(claim) + sum(map(len, evidence))):
        return ClaimVerdict(claim_text, UNEVALUATED, _WORK_BUDGET_EXHAUSTED_REASON)
    if _prepared is None:
        prepared_claim = _prepare_claim(claim_text, canonical=_canonical)
        segments = [_prepare_evidence(evidence, canonical=_canonical)]
    else:
        prepared_claim, segments = _prepared
    verdict, _completed = _verdict_for_prepared(
        claim_text, prepared_claim, segments, budget
    )
    return verdict


def _segments(sentence_units: Sequence[str]) -> list[str]:
    return [
        segment
        for sentence in sentence_units
        for segment in _clause_segments(sentence)
    ]


def _sentence_is_refusal_like(sentence: str, *, canonical: bool = False) -> bool:
    if not canonical:
        sentence = _canonicalize(sentence)
    if _CITATION_RE.search(sentence) or _numbers_canonical(sentence):
        # A sentence carrying a citation label or a number is checkable
        # evidence material.
        return False
    # N-02/R3/R5/R6/R8: refusal recognition is exact-sentence only (see the
    # module note above the constants). Substring matching against refusal
    # fragments misclassified four different kinds of factual sentences
    # across four review rounds; any sentence that is not the exact
    # instructed refusal wording is checkable material, and a paraphrased
    # refusal is ordinary material: scored as a claim (usually unsupported, but
    # it can be supported if the same sentence also appears in the contexts), or
    # reported as skipped when it is too short to check.
    return sentence.strip().casefold() == PROMPT_REFUSAL_SENTENCE.casefold()


def _is_refusal_sentences(sentences: Sequence[str], *, canonical: bool = False) -> bool:
    return bool(sentences) and all(
        _sentence_is_refusal_like(sentence, canonical=canonical)
        for sentence in sentences
    )


def is_refusal(answer: str) -> bool:
    """Return whether an answer consists solely of a recognized refusal."""
    return _is_refusal_sentences(_split_sentences(answer))


def _classify_canonical_sentences(
    sentences: Sequence[str],
) -> tuple[list[str], list[str]]:
    claims: list[str] = []
    skipped: list[str] = []
    for sentence in sentences:
        if _sentence_is_refusal_like(sentence, canonical=True):
            skipped.append(sentence[:_SKIPPED_ECHO_LIMIT])
            continue
        if _CITATION_RE.search(sentence) or _numbers_canonical(sentence):
            claims.append(sentence)
            continue
        content = _content_tokens(_CITATION_RE.sub("", sentence))
        if len(content) >= 4:
            claims.append(sentence)
        else:
            skipped.append(sentence[:_SKIPPED_ECHO_LIMIT])
    return claims, skipped


def _classify_sentences(answer: str) -> tuple[list[str], list[str]]:
    """Split ``answer`` into checkable claims and skipped sentences."""
    sentences = [_canonicalize(sentence) for sentence in _split_sentences(answer)]
    return _classify_canonical_sentences(sentences)


def extract_claims(answer: str) -> list[str]:
    """Extract checkable sentences, excluding pure refusal sentences."""
    return _classify_sentences(answer)[0]


def _resolve_evidence(claim: str, contexts: Sequence[str]) -> tuple[Sequence[str], bool]:
    maximum = str(len(contexts))
    evidence = []
    seen_indices = set()
    found_label = False
    # Scan labels in place: repeated citations are deduplicated without first
    # allocating a label list, while preserving the first-seen evidence order.
    for match in _CITATION_RE.finditer(claim):
        found_label = True
        label = match.group(1)
        normalized = label.lstrip("0") or "0"
        # The length bound keeps int() on at most len(maximum) digits (no
        # unbounded conversion); the numeric comparison is then correct for every
        # Unicode decimal digit the citation pattern accepts.
        if len(normalized) > len(maximum):
            return [], False
        index = int(normalized)
        if index < 1 or index > len(contexts):
            return [], False
        if index not in seen_indices:
            seen_indices.add(index)
            evidence.append(contexts[index - 1])
    return (evidence if found_label else contexts), True


def _support_state(
    verdicts: Sequence[ClaimVerdict], skipped: Sequence[str]
) -> str:
    evaluated = [
        item
        for item in verdicts
        if item.verdict not in (UNVERIFIABLE_CITATION, UNEVALUATED)
    ]
    unevaluated_count = sum(item.verdict == UNEVALUATED for item in verdicts)
    if not evaluated:
        return "partial" if unevaluated_count else "unscored"
    supported_count = sum(item.verdict == SUPPORTED for item in evaluated)
    if supported_count == len(evaluated):
        state = "supported"
    elif supported_count:
        state = "partial"
    else:
        state = "unsupported"
    if state == "supported" and (skipped or unevaluated_count or len(evaluated) != len(verdicts)):
        state = "partial"
    return state


def score_support_with_budget(
    answer: str,
    contexts: Sequence[str],
    *,
    max_input_chars: int | None = None,
    max_comparisons: int | None = None,
) -> tuple[list[ClaimVerdict], int, str, list[str], bool]:
    """Score claims and report evaluated count plus budget exhaustion."""
    budget = _WorkBudget(
        max_input_chars=(
            _MAX_REQUEST_INPUT_CHARS if max_input_chars is None else max_input_chars
        ),
        max_comparisons=(
            _MAX_REQUEST_COMPARISONS if max_comparisons is None else max_comparisons
        ),
    )
    raw_sentences = _split_sentences(answer)
    if _is_refusal_sentences(raw_sentences):
        return [], 0, "refused", [], False
    if not budget.accept_input(len(answer) + sum(map(len, contexts))):
        claims, skipped = _classify_sentences(answer)
        verdicts = []
        checked = 0
        for claim in claims:
            _evidence, resolvable = _resolve_evidence(claim, contexts)
            if resolvable:
                verdicts.append(ClaimVerdict(claim, UNEVALUATED, _WORK_BUDGET_EXHAUSTED_REASON))
            else:
                verdicts.append(ClaimVerdict(claim, UNVERIFIABLE_CITATION, "citation does not resolve"))
        unevaluated = sum(item.verdict == UNEVALUATED for item in verdicts)
        budget_exhausted = unevaluated > 0
        state = _support_state(verdicts, skipped)
        return verdicts, 0, state, skipped, budget_exhausted

    answer_sentences = [_canonicalize(sentence) for sentence in raw_sentences]
    claims, skipped = _classify_canonical_sentences(answer_sentences)
    canonical_contexts = [_canonicalize(context) for context in contexts]
    claim_evidence = []
    evidence_items = []
    seen_evidence = set()
    for claim in claims:
        evidence, resolvable = _resolve_evidence(claim, canonical_contexts)
        claim_evidence.append((evidence, resolvable))
        if resolvable:
            for item in evidence:
                if item not in seen_evidence:
                    seen_evidence.add(item)
                    evidence_items.append(item)
    prepared_evidence = {
        item: _prepare_evidence([item], canonical=True) for item in evidence_items
    }
    prepared_claims = [_prepare_claim(claim, canonical=True) for claim in claims]

    verdicts: list[ClaimVerdict] = []
    checked = 0
    for index, (claim, prepared_claim, (evidence, resolvable)) in enumerate(
        zip(claims, prepared_claims, claim_evidence)
    ):
        if not resolvable:
            verdicts.append(ClaimVerdict(claim, UNVERIFIABLE_CITATION, "citation does not resolve"))
            continue
        evidence_segments = [prepared_evidence[item] for item in evidence]
        verdict = verdict_for_claim(
            claim,
            evidence,
            _budget=budget,
            _prepared=(prepared_claim, evidence_segments),
            _canonical=True,
            _check_input=False,
        )
        complete = verdict.reason != _WORK_BUDGET_EXHAUSTED_REASON
        verdicts.append(verdict)
        if complete:
            checked += 1
        if not complete:
            for remaining_claim, (_evidence, remaining_resolvable) in zip(
                claims[index + 1:], claim_evidence[index + 1:]
            ):
                if remaining_resolvable:
                    verdicts.append(ClaimVerdict(
                        remaining_claim, UNEVALUATED, _WORK_BUDGET_EXHAUSTED_REASON
                    ))
                else:
                    verdicts.append(ClaimVerdict(
                        remaining_claim, UNVERIFIABLE_CITATION, "citation does not resolve"
                    ))
            break

    unevaluated_count = sum(item.verdict == UNEVALUATED for item in verdicts)
    claim_support_state = _support_state(verdicts, skipped)
    budget_exhausted = unevaluated_count > 0
    return verdicts, checked, claim_support_state, skipped, budget_exhausted


def score_support(
    answer: str, contexts: Sequence[str]
) -> tuple[list[ClaimVerdict], int, str, list[str]]:
    """Compatibility wrapper returning verdicts, the CHECKED-claim count, state and skips.

    The second value counts evaluated claims only. The faithfulness denominator
    also includes claims left unevaluated by the request work budget (see
    :func:`score_support_with_budget`, which exposes that exhaustion flag).
    """
    verdicts, checked, state, skipped, _exhausted = score_support_with_budget(
        answer, contexts
    )
    return verdicts, checked, state, skipped


__all__ = [
    "ClaimVerdict",
    "SUPPORTED",
    "UNSUPPORTED",
    "UNEVALUATED",
    "UNVERIFIABLE_CITATION",
    "extract_claims",
    "is_refusal",
    "score_support",
    "score_support_with_budget",
    "verdict_for_claim",
]
