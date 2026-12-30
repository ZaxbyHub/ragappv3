"""Choose whole, pre-screened public proposals for an automatic lookup.

The local planner can resolve a public reference. Matching words across the
whole thread is not authority to combine names from unrelated parts of it.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from .research import query_terms

_WORD = re.compile(r"[^\W_]+")
# Source types, dates and request verbs may refine a match but cannot establish
# that two queries refer to the same subject.
_REFINEMENTS = frozenset(
    "latest current today recent new news public updates status official sources "
    "documentation docs api release notes stable version effective date history".split()
)
_INSTRUCTIONS = frozenset(
    "give tell me find search research verify check cite online look up attached file document".split()
)
_REFERENCE = re.compile(r"\b(it|its|that|this|they|their|those|them|these|previous|same|again)\b", re.I)


def _words(text: str) -> list[str]:
    return _WORD.findall(unicodedata.normalize("NFKC", text))


def _aliases(words: list[str], candidates: list[str]) -> set[str]:
    """Recognize literal substrings in unspaced scripts and attested initials."""
    text = " ".join(words).casefold()
    initials = "".join(word[0] for word in words).casefold()
    result: set[str] = set()
    for word in _words(" ".join(candidates)):
        key = word.casefold()
        if (2 <= len(word) <= 8 and word.isalpha() and word.isupper() and key in initials) or (
            len(word) >= 2 and key in text and any(unicodedata.east_asian_width(c) in "WF" for c in word)
        ):
            result.add(key)
    return result


def _coherent_subject(
    query: str, inherited: set[str], topic: set[str], sources: list[str],
) -> bool:
    # Only one leading subject, attested together in one turn or one selected
    # file. Joining names on different sides of "and" is not a supported span.
    parts: list[str] = []
    seen_topic = False
    for word in _words(query.casefold()):
        if word in topic:
            seen_topic = True
        elif word in inherited:
            if seen_topic:
                return False
            parts.append(word)
    phrase = " " + " ".join(parts) + " "
    if parts and any(phrase in source for source in sources):
        return True
    # A date-only correction can restate the complete preceding lookup in
    # keyword order. Never pool multiple sources or combine referred tasks.
    return not topic and any(
        not re.search(r"\b(?:and|or|also)\b", source)
        and inherited == query_terms(source) - _INSTRUCTIONS - _REFINEMENTS
        for source in sources
    )


def rank_auto_queries(
    safe: list[str],
    message: str,
    context: list[str],
    *,
    local_texts: list[str],
    file_reference: bool,
    cutoff: datetime | None,
) -> list[str]:
    """Order bounded candidates without copying any words into a query."""
    if not safe:
        return []
    words = _words(message)
    current = query_terms(message) - _INSTRUCTIONS
    refinements = _REFINEMENTS
    if cutoff is not None:
        refinements = (
            refinements | query_terms(cutoff.strftime("%Y-%m-%d %B %b"))
            | {f"{cutoff.day}{suffix}" for suffix in ("", "st", "nd", "rd", "th")}
        )
    aliases = _aliases(words, safe)
    topic = (current | aliases) - refinements
    anchors = {
        word.casefold() for word in words
        if len(word) > 1 and any(char.isupper() for char in word[1:])
    } & topic
    # Preserve a distinct proper name even when the query and request share
    # task words such as "timetable". Multiple ordinary title-case words may
    # instead be a title, heading or a description of the requested work.
    names = {word.casefold() for word in words[1:] if word.istitle()} & topic
    if not anchors and len(names) == 1:
        anchors = names
    if aliases:
        anchors.update(aliases)

    # Only retain potential matches from the capped proposals, never a second
    # vocabulary of all the files in the conversation.
    proposed = query_terms(" ".join(safe)) - current - refinements
    local: set[str] = set()
    for part in local_texts:
        if local == proposed:
            break
        local.update(
            word for match in _WORD.finditer(part)
            if (word := match.group().casefold()) in proposed
        )
    sources = [" " + " ".join(_words(part[:4000].casefold())) + " " for part in context]
    reference = file_reference or not topic or bool(_REFERENCE.search(message))
    ranked: list[tuple[tuple[int, int, int], str, frozenset[str]]] = []
    for query in safe:
        terms = query_terms(query) - _INSTRUCTIONS
        subjects = terms - refinements
        if anchors and not subjects.intersection(anchors):
            continue
        extra = subjects - topic
        inherited = extra & local
        if inherited and (anchors or not _coherent_subject(query, inherited, topic, sources)):
            continue
        if not subjects.intersection(topic) and not (reference and inherited):
            continue
        # Leave room for one qualifier such as an issuer. Additional unasked
        # details require a narrower local plan before any network request.
        if len(extra - inherited) > 1:
            continue
        score = len(terms & anchors), len(terms & current), -len(extra)
        ranked.append((score, query, frozenset(inherited)))

    # An extra suggestion cannot silently introduce a different subject from
    # history. A retry can narrow the plan when two resolutions compete.
    resolutions = {subject for _, _, subject in ranked}
    if len(resolutions) > 1:
        ranked = [entry for entry in ranked if not entry[2]]
    return [query for _, query, _ in sorted(ranked, key=lambda row: row[0], reverse=True)]
