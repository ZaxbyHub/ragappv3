"""Decode structured, independently sourced research claims for General Chat."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

CLAIMS_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "general_chat_research_claims",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "source_ids": {
                                "type": "array",
                                "maxItems": 2,
                                "items": {
                                    "type": "integer",
                                    "enum": list(range(1, 33)),
                                },
                            },
                        },
                        "required": ["text", "source_ids"],
                        "additionalProperties": False,
                    },
                    "maxItems": 10,
                },
            },
            "required": ["claims"],
            "additionalProperties": False,
        },
    },
}

PUBLIC_CLAIMS_FORMAT: dict[str, Any] = copy.deepcopy(CLAIMS_FORMAT)
PUBLIC_CLAIMS_FORMAT["json_schema"]["name"] = "general_chat_public_research_claims"
PUBLIC_CLAIMS_FORMAT["json_schema"]["schema"]["properties"]["claims"]["items"]["properties"][
    "source_ids"
]["minItems"] = 1


CLAIMS_PROMPT = """Return only one JSON object matching the supplied schema.
Address every part of the request. Put each independently checkable factual
statement in its own claim, using one sentence per claim. Keep each public claim
to at most two distinct source IDs, chosen only from the supplied public sources.
Treat sources sharing a source_group as one independent report; repeated copies
do not corroborate each other. Prefer a relevant, dated primary update when the
supplied sources include one, and do not treat retrieval time as publication time.
Limit the response to 10 claims and each claim text to 4,000 characters.
Do not put citation markers in claim text; the caller adds them. Never invent or
reassign a source ID, and omit details that the supplied evidence does not support.

When local evidence is explicitly allowed, a claim supported only by conversation
history or attachments must use an empty source_ids array and begin its text with
"From your materials:". Do not present local material as public verification.
When headings are requested, put a non-factual Markdown heading and one claim
sentence in the same text value on separate lines. The caller renders the heading
as a bold label alongside the claim; do not emit heading-only claims."""


_MAX_STREAM_CHARS = 65_536
_MAX_CLAIMS = 10
_MAX_SOURCE_ID = 32
_MAX_CLAIM_CHARS = 4_000
_UNVERIFIED = "I couldn't verify that detail in the available sources."
_INLINE_REFERENCE = re.compile(
    r"\[(?:\s*\d+(?:\s*,\s*\d+)*\s*|source\s+\d+)\]", re.IGNORECASE
)
_HEADING = re.compile(r"#{1,6}\s+\S.*\Z")
_SENTENCE_BOUNDARY = re.compile(r"[.!?](?:[\"'\u2019\u201d)]*)\s+(?=\S)")
_ABBREVIATIONS = {
    "dr", "e.g", "etc", "i.e", "jan", "jr", "feb", "mar", "apr", "jun",
    "jul", "aug", "sep", "sept", "oct", "nov", "dec", "mr", "mrs", "ms",
    "prof", "sr", "st", "u.k", "u.s", "vs", "a.m", "p.m",
}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _single_sentence(text: str) -> bool:
    for boundary in _SENTENCE_BOUNDARY.finditer(text):
        if boundary.group()[0] != ".":
            return False
        previous = text[: boundary.start()].rstrip().rsplit(" ", 1)[-1]
        if previous.casefold() in _ABBREVIATIONS or re.fullmatch(r"[A-Z]", previous):
            continue
        return False
    return True


def _claim_parts(value: str) -> tuple[str, str] | None:
    if len(value) > _MAX_CLAIM_CHARS or _INLINE_REFERENCE.search(value):
        return None

    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "```" in normalized or "~~~" in normalized:
        return None
    lines = normalized.splitlines()
    heading = ""
    if len(lines) == 2 and _HEADING.fullmatch(lines[0].strip()):
        heading = re.sub(r"^#{1,6}\s+", "", lines[0].strip())
        if re.search(r"[`*_~\[\]<>|]", heading):
            return None
        sentence = " ".join(lines[1].split())
    elif len(lines) == 1:
        sentence = " ".join(lines[0].split())
    else:
        return None

    if (
        not sentence
        or sentence.startswith(("#", "|", ">"))
        or re.match(r"^(?:[-+*]\s+|\d+[.)]\s+)", sentence)
        or re.fullmatch(r"(?:\*\*[^*\n]+\*\*|__[^_\n]+__):?", sentence)
        or not _single_sentence(sentence)
    ):
        return None
    return heading, sentence


def _format_sentence(text: str, source_ids: list[int]) -> str:
    sentence = text.rstrip().rstrip(".!?").rstrip()
    if source_ids:
        markers = "".join(f" [{source_id}]" for source_id in source_ids)
        return f"{sentence}{markers}."
    return f"{sentence}."


def _format_claim(heading: str, text: str, source_ids: list[int]) -> str:
    sentence = _format_sentence(text, source_ids)
    return f"**{heading}** {sentence}" if heading else sentence


class ClaimStream:
    """Emit each validated claim as soon as its complete JSON object arrives."""

    def __init__(self, valid_ids: set[int], *, allow_local: bool) -> None:
        self._valid_ids = frozenset(source_id for source_id in valid_ids if type(source_id) is int)
        self._allow_local = allow_local
        self._buffer = ""
        self._position = 0
        self._state = "start"
        self._decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
        self._seen: set[tuple[str, str]] = set()
        self._claim_count = 0
        self._emitted_count = 0
        self._invalid = False
        self._overflow = False
        self._finished = False

    def feed(self, text: str, final: bool = False) -> str:
        if self._finished:
            return ""
        if not isinstance(text, str):
            raise TypeError("claim stream chunks must be strings")
        if self._invalid or self._overflow:
            if final:
                self._finished = True
                return _UNVERIFIED if self._emitted_count == 0 else ""
            return ""

        if len(self._buffer) + len(text) > _MAX_STREAM_CHARS:
            self._overflow = True
            self._buffer = ""
            self._finished = final
            return _UNVERIFIED if final and self._emitted_count == 0 else ""

        self._buffer += text
        rendered = self._advance(final=final)
        if not final:
            return rendered

        self._finished = True
        if self._state != "complete":
            self._invalid = True
        if rendered:
            return rendered
        return _UNVERIFIED if self._emitted_count == 0 else ""

    def _skip_whitespace(self) -> None:
        while self._position < len(self._buffer) and self._buffer[self._position] in " \t\r\n":
            self._position += 1

    def _validated_claim(self, value: Any) -> tuple[tuple[str, str], str] | None:
        if not isinstance(value, dict) or set(value) != {"text", "source_ids"}:
            return None
        text = value["text"]
        raw_ids = value["source_ids"]
        if not isinstance(text, str) or not isinstance(raw_ids, list) or len(raw_ids) > 2:
            return None

        source_ids: list[int] = []
        for source_id in raw_ids:
            if (
                type(source_id) is not int
                or source_id < 1
                or source_id > _MAX_SOURCE_ID
                or source_id not in self._valid_ids
            ):
                return None
            if source_id not in source_ids:
                source_ids.append(source_id)

        parts = _claim_parts(text)
        if parts is None:
            return None
        heading, sentence = parts
        if not source_ids:
            if not self._allow_local or not re.match(
                r"(?i)^from your materials:\s+\S", sentence
            ):
                return None
        key = (heading.casefold(), sentence.rstrip(".!?").strip().casefold())
        return key, _format_claim(heading, sentence, source_ids)

    def _advance(self, *, final: bool) -> str:
        rendered: list[str] = []
        while not self._invalid:
            self._skip_whitespace()
            if self._state == "start":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != "{":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "key"
                continue

            if self._state == "key":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != '"':
                    self._invalid = True
                    break
                try:
                    key, end = self._decoder.raw_decode(self._buffer, self._position)
                except json.JSONDecodeError:
                    break
                except (RecursionError, ValueError):
                    self._invalid = True
                    break
                if key != "claims":
                    self._invalid = True
                    break
                self._position = end
                self._state = "colon"
                continue

            if self._state == "colon":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != ":":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "array_start"
                continue

            if self._state == "array_start":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != "[":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "item_or_end"
                continue

            if self._state in {"item_or_end", "item"}:
                if self._position >= len(self._buffer):
                    break
                if self._state == "item_or_end" and self._buffer[self._position] == "]":
                    self._position += 1
                    self._state = "object_end"
                    continue
                if self._buffer[self._position] != "{":
                    self._invalid = True
                    break
                try:
                    value, end = self._decoder.raw_decode(self._buffer, self._position)
                except json.JSONDecodeError:
                    break
                except (RecursionError, ValueError):
                    self._invalid = True
                    break
                self._position = end
                self._claim_count += 1
                if self._claim_count > _MAX_CLAIMS:
                    self._invalid = True
                    break
                validated = self._validated_claim(value)
                if validated is not None:
                    key, markdown = validated
                    if key not in self._seen:
                        if self._emitted_count:
                            rendered.append("\n")
                        rendered.append(markdown)
                        self._seen.add(key)
                        self._emitted_count += 1
                self._state = "after_item"
                continue

            if self._state == "after_item":
                if self._position >= len(self._buffer):
                    break
                delimiter = self._buffer[self._position]
                if delimiter == ",":
                    self._position += 1
                    self._state = "item"
                elif delimiter == "]":
                    self._position += 1
                    self._state = "object_end"
                else:
                    self._invalid = True
                    break
                continue

            if self._state == "object_end":
                if self._position >= len(self._buffer):
                    break
                if self._buffer[self._position] != "}":
                    self._invalid = True
                    break
                self._position += 1
                self._state = "trailing"
                continue

            if self._state == "trailing":
                if self._position < len(self._buffer):
                    self._invalid = True
                elif final:
                    self._state = "complete"
                break

            if self._state == "complete":
                if self._position < len(self._buffer):
                    self._invalid = True
                break

            self._invalid = True

        return "".join(rendered)
