"""Parse local plans without ever converting malformed metadata into public queries."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from .conversation import TurnIntent

_REASONS = frozenset({
    "changing", "explicit", "specialized", "uncertain", "recommendation",
    "stable", "local", "ambiguous", "private", "unspecified",
})
_BULLET = re.compile(r"^(?:[-*•]|\d+[.)])\s+")
_LABEL = re.compile(r"research\s*:\s*(yes|no|true|false)\s*[.!]?", re.I)
_METADATA = re.compile(r"^(?:research|queries|context|reason|goal)\s*:", re.I)
# A short subject label followed by prose is unambiguous. Everything
# else starting like JSON must pass the structured parser, even edits.
_SUBJECT_LABEL = re.compile(
    r'^\[(?!(?:false|true|null)\])[^\W\d_][\w .+#/-]{0,63}\][ \t]+[^\s{}\[\]"]',
    re.I,
)


def _metadata_prefix(text: str) -> bool:
    return text.startswith("{") or (text.startswith("[") and not _SUBJECT_LABEL.match(text))


@dataclass(frozen=True)
class Proposal:
    intent: TurnIntent
    decision: Literal["must", "may", "none", "invalid"]
    queries: tuple[str, ...] = ()
    reason: str = "unspecified"
    local_assessment: bool = False

    @property
    def positive(self) -> bool:
        return self.decision in {"must", "may"}


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _structured(text: str, intent: TurnIntent, *, editable: bool) -> Proposal:
    try:
        data = json.loads(text, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return Proposal(intent, "invalid")
    if editable and isinstance(data, list):
        data = {"research": True, "queries": data}
    if not isinstance(data, dict):
        return Proposal(intent, "invalid")
    decision = data.get("research")
    if editable and set(data) == {"queries"}:
        decision = True
    if isinstance(decision, str):
        decision = decision.strip().casefold()
    declined = decision is False or decision in ("false", "no", "none")
    reason = data.get("reason", "unspecified")
    if isinstance(reason, str):
        reason = reason.strip().casefold()
    if not isinstance(reason, str) or reason not in _REASONS:
        # Unrecognized metadata cannot turn an explicit refusal into a
        # repairable positive proposal or a list of editable search terms.
        return Proposal(intent, "none", reason="local") if declined else Proposal(intent, "invalid")
    # A positive decision with a local reason, residual terms, or redaction
    # is a final scope restriction. An ordinary, clean negative can be a
    # mistaken assessment of whether a public question needs current facts.
    if reason in {"private", "local", "ambiguous"} or declined:
        local_assessment = (
            reason == "local" and declined and data.get("queries", []) == []
            and set(data) <= {"research", "reason", "goal", "context", "queries"}
        )
        return Proposal(intent.refined(data), "none", reason=reason, local_assessment=local_assessment)
    if decision is True or (editable and decision in ("true", "yes")):
        decision = "may"
    queries = data.get("queries")
    if decision not in ("must", "may") or not isinstance(queries, list):
        return Proposal(intent, "invalid")
    if not all(isinstance(term, str) for term in queries):
        return Proposal(intent, "invalid")
    clean = tuple(term.strip() for term in queries if term.strip())
    if not clean or any("\n" in term or "\r" in term for term in clean):
        return Proposal(intent, "invalid")
    return Proposal(intent.refined(data), decision, clean, reason)


def parse_proposal(value: str, intent: TurnIntent, *, editable: bool = False) -> Proposal:
    """Auto requires structured output or a labelled list. Edits can use plain lines."""
    text = value.strip()
    if text.startswith("```"):
        if not text.endswith("```") or "\n" not in text:
            return Proposal(intent, "invalid")
        header, _, body = text.partition("\n")
        if header[3:].strip().casefold() not in {"", "json", "text", "plaintext", "md", "markdown"}:
            return Proposal(intent, "invalid")
        text = body[:-3].strip()
    if not text or len(text) > 20_000:
        return Proposal(intent, "invalid")
    if _metadata_prefix(text):
        return _structured(text, intent, editable=editable)
    positive = negative = invalid = False
    queries: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        query = _BULLET.sub("", line).strip()
        control = re.sub(r"[*_`]", "", query).lstrip("#> ").strip()
        if re.fullmatch(r"no (?:web )?research (?:is )?(?:needed|required)[.!]?", control, re.I):
            negative = True
            continue
        if positive and not queries and re.fullmatch(r"queries\s*:", control, re.I):
            continue
        label = _LABEL.fullmatch(control)
        if label:
            if label[1].casefold() in {"no", "false"}:
                negative = True
            else:
                positive = True
            continue
        # Redaction can replace an entire bullet. Preserve that marker so
        # QueryScreen can count and drop it without losing public siblings.
        redacted = query.casefold() == "[redacted]"
        if (_METADATA.match(control) or (not redacted and _metadata_prefix(query))
                or (not editable and (not positive or not _BULLET.match(line)))):
            invalid = True
        if query not in {"", "-", "*", "•"}:
            queries.append(query)
    # A negative label wins over any residual queries and conflicting labels.
    if negative:
        return Proposal(intent, "none")
    if invalid or not queries:
        return Proposal(intent, "invalid")
    return Proposal(intent, "may", tuple(queries))
