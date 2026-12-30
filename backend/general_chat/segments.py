"""Build a bounded, durable index of typed answer spans and source links.

The index stores offsets and stable IDs only. Message text and source passages
remain in their existing columns and are never copied into this structure.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .answer_text import MarkdownBlocks

SEGMENT_VERSION = 1
MAX_SEGMENT_BYTES = 256 * 1024
MAX_SEGMENTS = 4096
MAX_CLAIMS = 512
MAX_REFERENCES = 512
MAX_INDEXED_CHARS = 200_000

_STABLE_SOURCE_ID = re.compile(r"src_[0-9a-f]{24}\Z")
_MESSAGE_KEY = re.compile(r"[0-9a-f]{32}\Z")
_MARKER = re.compile(r"\[(?P<number>[1-9][0-9]{0,3})\]")
_TERMINAL_SUFFIX = re.compile(r"(?P<terminal>[.!?][\"')\u2019\u201d]*)(?P<gap>[ \t]+)\Z")
_TERMINAL_PREFIX = re.compile(r"\A(?P<terminal>[.!?][\"')\u2019\u201d]*)")
_SENTENCE_BOUNDARY = re.compile(r"[.!?][\"')\u2019\u201d]*[ \t]+")
_LIST_PREFIX = re.compile(r"^[ \t]*(?:[-+*]|[0-9]{1,9}[.)])[ \t]+")


def stable_source_id(source: dict[str, Any]) -> str | None:
    """Return a deterministic identity for a retrieved source, never its index."""
    raw_url = source.get("url")
    if not isinstance(raw_url, str) or not raw_url or len(raw_url) > 4096:
        return None
    try:
        parsed = urlsplit(raw_url)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password:
        return None
    try:
        host = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is not None and not (scheme == "http" and port == 80) and not (scheme == "https" and port == 443):
        host = f"{host}:{port}"
    canonical_url = urlunsplit((scheme, host, parsed.path or "/", parsed.query, ""))

    def bounded_text(name: str, limit: int) -> str:
        value = source.get(name)
        return value[:limit] if isinstance(value, str) else ""

    identity = {
        "url": canonical_url,
        "digest": bounded_text("content_digest", 128),
        "location": bounded_text("location", 256),
        "title": bounded_text("title", 256),
        "published_at": bounded_text("published_at", 64),
    }
    payload = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return "src_" + hashlib.sha256(payload.encode("ascii")).hexdigest()[:24]


def prepare_sources(sources: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Copy source records and add the stable identity without changing display IDs."""
    prepared: list[dict[str, Any]] = []
    for source in sources or ():
        if not isinstance(source, dict):
            continue
        item = dict(source)
        item.pop("stable_id", None)
        stable_id = stable_source_id(item)
        if stable_id is not None:
            item["stable_id"] = stable_id
        prepared.append(item)
    return prepared


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


def _offset_map(text: str, offsets: set[int]) -> dict[int, int]:
    """Map selected Python offsets to UTF-16 units in one pass."""
    result: dict[int, int] = {}
    ordered = sorted(offsets)
    cursor = units = 0
    for target in ordered:
        if target < cursor or target > len(text):
            raise ValueError("segment offset is outside content")
        while cursor < target:
            units += 2 if ord(text[cursor]) > 0xFFFF else 1
            cursor += 1
        result[target] = units
    return result


def _python_offset_map(text: str, offsets: set[int]) -> dict[int, int] | None:
    """Map UTF-16 boundaries back to Python offsets, rejecting mid-surrogate ranges."""
    result: dict[int, int] = {}
    ordered = sorted(offsets)
    cursor = units = 0
    for target in ordered:
        if target < units:
            return None
        while units < target and cursor < len(text):
            next_units = units + (2 if ord(text[cursor]) > 0xFFFF else 1)
            if next_units > target:
                return None
            units = next_units
            cursor += 1
        if units != target:
            return None
        result[target] = cursor
    return result


def _inline_code_ranges(text: str) -> list[tuple[int, int]]:
    """Find paired backtick spans; treat an unclosed opener as opaque to EOF."""
    ranges: list[tuple[int, int]] = []
    opener: tuple[int, int] | None = None
    for match in re.finditer(r"\\.|`+", text):
        token = match.group(0)
        if token[0] != "`":
            continue
        width = len(token)
        if opener is None:
            opener = (match.start(), width)
        elif width == opener[1]:
            ranges.append((opener[0], match.end()))
            opener = None
    if opener is not None:
        ranges.append((opener[0], len(text)))
    return ranges


def _base_spans(content: str) -> list[tuple[str, int, int]]:
    parts = list(MarkdownBlocks(whole_lines=True).feed(content, final=True))
    if "".join(part.text for part in parts) != content:
        return [("mixed", 0, len(content))] if content else []
    spans: list[tuple[str, int, int]] = []
    cursor = 0
    for part in parts:
        end = cursor + len(part.text)
        if end > cursor:
            kind = "prose" if part.kind == "prose" else "code"
            if spans and spans[-1][0] == kind and spans[-1][2] == cursor:
                spans[-1] = (kind, spans[-1][1], end)
            else:
                spans.append((kind, cursor, end))
        cursor = end
    if cursor != len(content):
        return [("mixed", 0, len(content))] if content else []

    split: list[tuple[str, int, int]] = []
    for kind, start, end in spans:
        if kind != "prose":
            split.append((kind, start, end))
            continue
        local = content[start:end]
        codes = _inline_code_ranges(local)
        cursor = 0
        for code_start, code_end in codes:
            if code_start > cursor:
                split.append(("prose", start + cursor, start + code_start))
            if code_end > code_start:
                split.append(("code", start + code_start, start + code_end))
            cursor = code_end
        if cursor < len(local):
            split.append(("prose", start + cursor, end))
    merged: list[tuple[str, int, int]] = []
    for kind, start, end in split:
        if merged and merged[-1][0] == kind and merged[-1][2] == start:
            merged[-1] = (kind, merged[-1][1], end)
        else:
            merged.append((kind, start, end))
    return merged


def _prose_references(
    content: str,
    spans: list[tuple[str, int, int]],
    source_ids: dict[int, str],
) -> list[tuple[int, int, int, int, str]]:
    """Return marker and claim ranges only for conservative plain prose endings."""
    found: list[tuple[int, int, int, int, str]] = []
    for kind, start, end in spans:
        if kind != "prose":
            continue
        cursor = start
        while cursor < end:
            newline = content.find("\n", cursor, end)
            line_end = end if newline < 0 else newline
            raw_end = line_end - 1 if line_end > cursor and content[line_end - 1] == "\r" else line_end
            line = content[cursor:raw_end]
            markers = list(_MARKER.finditer(line))
            index = 0
            while index < len(markers):
                group = [markers[index]]
                index += 1
                while index < len(markers) and not line[group[-1].end() : markers[index].start()].strip():
                    group.append(markers[index])
                    index += 1
                group_start = group[0].start()
                group_end = group[-1].end()
                before = line[:group_start]
                after = line[group_end:]
                if group_start and line[group_start - 1] == "!":
                    continue
                before_char = line[group_start - 1] if group_start else ""
                if before_char and (before_char.isalnum() or before_char in "$?[]"):
                    continue
                after_trimmed = after.lstrip(" \t")
                after_char = after_trimmed[:1]
                if after_char and (after_char.isalnum() or after_char in "$[(:"):
                    continue

                after_terminal = _TERMINAL_SUFFIX.search(before)
                if after_terminal is not None:
                    sentence_prefix = before[: after_terminal.start()]
                    boundaries = list(_SENTENCE_BOUNDARY.finditer(sentence_prefix))
                    claim_start_local = boundaries[-1].end() if boundaries else 0
                    claim_end_local = after_terminal.start("terminal") + len(after_terminal["terminal"])
                else:
                    before_terminal = _TERMINAL_PREFIX.match(after)
                    if before_terminal is None:
                        continue
                    boundaries = list(_SENTENCE_BOUNDARY.finditer(before))
                    claim_start_local = boundaries[-1].end() if boundaries else 0
                    claim_end_local = group_start

                list_prefix = _LIST_PREFIX.match(line[claim_start_local:group_start])
                if list_prefix:
                    claim_start_local += list_prefix.end()
                claim_text = line[claim_start_local:claim_end_local]
                # Brackets, raw HTML and headings make the claim/link role ambiguous.
                if not claim_text.strip() or any(char in claim_text for char in "[]<>`"):
                    continue
                if claim_text.lstrip().startswith(("#", "|")) or not any(char.isalnum() for char in claim_text):
                    continue
                claim_start = cursor + claim_start_local
                claim_end = cursor + claim_end_local
                for marker in group:
                    source_id = source_ids.get(int(marker["number"]))
                    if source_id is None:
                        continue
                    marker_start = cursor + marker.start()
                    marker_end = cursor + marker.end()
                    found.append((marker_start, marker_end, claim_start, claim_end, source_id))
                    if len(found) >= MAX_REFERENCES:
                        return found
            if newline < 0:
                break
            cursor = newline + 1
    return found


def _bounded_fallback(message_key: str, content: str) -> dict[str, Any]:
    end = _utf16_length(content)
    spans = [] if not content else [{"id": f"seg_{message_key}_0", "kind": "mixed", "start": 0, "end": end}]
    return {"version": SEGMENT_VERSION, "message_id": message_key, "spans": spans, "claims": [], "references": []}


def build_message_segments(
    content: str,
    sources: Iterable[dict[str, Any]] | None,
    *,
    message_key: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Create a bounded v1 ordered span index without modifying answer text."""
    message_key = message_key if isinstance(message_key, str) and _MESSAGE_KEY.fullmatch(message_key) else uuid.uuid4().hex
    prepared = prepare_sources(sources)
    if len(content) > MAX_INDEXED_CHARS:
        return prepared, _bounded_fallback(message_key, content)

    base = _base_spans(content)
    source_ids = {
        source["id"]: source["stable_id"]
        for source in prepared
        if type(source.get("id")) is int and isinstance(source.get("stable_id"), str)
    }
    candidates = _prose_references(content, base, source_ids)
    raw_refs = sorted(candidates, key=lambda item: item[0])
    claim_records: dict[tuple[int, int], dict[str, Any]] = {}
    refs: list[dict[str, Any]] = []
    for start, end, claim_start, claim_end, source_id in raw_refs:
        claim_range = (claim_start, claim_end)
        claim = claim_records.get(claim_range)
        if claim is None:
            claim = {"id": f"claim_{message_key}_{claim_start}_{claim_end}", "range": claim_range, "source_ids": []}
            claim_records[claim_range] = claim
        if source_id not in claim["source_ids"]:
            claim["source_ids"].append(source_id)
        refs.append({
            "id": f"ref_{message_key}_{start}",
            "claim_id": claim["id"],
            "source_id": source_id,
            "range": (start, end),
        })

    if len(base) > MAX_SEGMENTS or len(refs) > MAX_REFERENCES or len(claim_records) > MAX_CLAIMS:
        return prepared, _bounded_fallback(message_key, content)

    refs_by_start = {item["range"][0]: item for item in refs}
    spans: list[dict[str, Any]] = []
    cursor = 0
    for kind, start, end in base:
        if start != cursor:
            return prepared, _bounded_fallback(message_key, content)
        if kind != "prose":
            spans.append({"id": f"seg_{message_key}_{len(spans)}", "kind": kind, "range": (start, end)})
            cursor = end
            continue
        local_cursor = start
        for ref_start in sorted(value for value in refs_by_start if start <= value < end):
            ref = refs_by_start[ref_start]
            ref_end = ref["range"][1]
            if ref_start < local_cursor or ref_end > end:
                return prepared, _bounded_fallback(message_key, content)
            if ref_start > local_cursor:
                spans.append({"id": f"seg_{message_key}_{len(spans)}", "kind": "prose", "range": (local_cursor, ref_start)})
            spans.append({
                "id": f"seg_{message_key}_{len(spans)}", "kind": "citation", "range": (ref_start, ref_end),
                "reference_id": ref["id"],
            })
            local_cursor = ref_end
        if local_cursor < end:
            spans.append({"id": f"seg_{message_key}_{len(spans)}", "kind": "prose", "range": (local_cursor, end)})
        cursor = end
    if cursor != len(content) or len(spans) > MAX_SEGMENTS:
        return prepared, _bounded_fallback(message_key, content)

    raw_offsets = {0, len(content)}
    raw_offsets.update(value for span in spans for value in span["range"])
    raw_offsets.update(value for claim in claim_records.values() for value in claim["range"])
    raw_offsets.update(value for ref in refs for value in ref["range"])
    offsets = _offset_map(content, raw_offsets)

    indexed_spans = [
        {
            "id": span["id"], "kind": span["kind"], "start": offsets[span["range"][0]],
            "end": offsets[span["range"][1]], **({"reference_id": span["reference_id"]} if "reference_id" in span else {}),
        }
        for span in spans
    ]
    claims = [
        {
            "id": claim["id"], "start": offsets[claim["range"][0]], "end": offsets[claim["range"][1]],
            "source_ids": claim["source_ids"],
        }
        for claim in claim_records.values()
    ]
    references = [
        {
            "id": ref["id"], "claim_id": ref["claim_id"], "source_id": ref["source_id"],
            "start": offsets[ref["range"][0]], "end": offsets[ref["range"][1]],
        }
        for ref in refs
    ]
    index = {"version": SEGMENT_VERSION, "message_id": message_key, "spans": indexed_spans, "claims": claims, "references": references}
    if len(json.dumps(index, ensure_ascii=True, separators=(",", ":")).encode("ascii")) > MAX_SEGMENT_BYTES:
        index = _bounded_fallback(message_key, content)
    return prepared, index


def valid_segment_index(index: Any, content: str, sources: list[dict[str, Any]]) -> bool:
    """Validate persisted spans and references before returning them to clients."""
    if not isinstance(index, dict) or index.get("version") != SEGMENT_VERSION:
        return False
    message_key = index.get("message_id")
    if not isinstance(message_key, str) or not _MESSAGE_KEY.fullmatch(message_key):
        return False
    spans, claims, references = index.get("spans"), index.get("claims"), index.get("references")
    if not isinstance(spans, list) or len(spans) > MAX_SEGMENTS:
        return False
    if not isinstance(claims, list) or len(claims) > MAX_CLAIMS:
        return False
    if not isinstance(references, list) or len(references) > MAX_REFERENCES:
        return False
    content_end = _utf16_length(content)
    raw_offsets = {0, content_end}
    for span in spans:
        if isinstance(span, dict):
            raw_offsets.update(value for value in (span.get("start"), span.get("end")) if type(value) is int)
    for claim in claims:
        if isinstance(claim, dict):
            raw_offsets.update(value for value in (claim.get("start"), claim.get("end")) if type(value) is int)
    for ref in references:
        if isinstance(ref, dict):
            raw_offsets.update(value for value in (ref.get("start"), ref.get("end")) if type(value) is int)
    python_offsets = _python_offset_map(content, raw_offsets)
    if python_offsets is None:
        return False
    cursor = 0
    span_ids: set[str] = set()
    citation_spans: dict[str, tuple[int, int]] = {}
    for span in spans:
        if not isinstance(span, dict):
            return False
        start, end, kind, span_id = span.get("start"), span.get("end"), span.get("kind"), span.get("id")
        if type(start) is not int or type(end) is not int or start != cursor or not start < end <= content_end:
            return False
        if not isinstance(kind, str) or kind not in {"prose", "code", "citation", "mixed"} or not isinstance(span_id, str) or span_id in span_ids:
            return False
        span_ids.add(span_id)
        if kind == "citation":
            ref_id = span.get("reference_id")
            if not isinstance(ref_id, str) or ref_id in citation_spans:
                return False
            if not _MARKER.fullmatch(content[python_offsets[start] : python_offsets[end]]):
                return False
            citation_spans[ref_id] = (start, end)
        cursor = end
    if cursor != content_end and content_end != 0:
        return False
    stable_ids = {
        stable_id
        for source in sources
        if isinstance(source, dict)
        for stable_id in (source.get("stable_id"),)
        if isinstance(stable_id, str) and _STABLE_SOURCE_ID.fullmatch(stable_id)
    }
    claim_by_id: dict[str, dict[str, Any]] = {}
    for claim in claims:
        if not isinstance(claim, dict):
            return False
        claim_id, start, end, source_ids = claim.get("id"), claim.get("start"), claim.get("end"), claim.get("source_ids")
        if not isinstance(claim_id, str) or claim_id in claim_by_id or type(start) is not int or type(end) is not int or not start < end <= content_end:
            return False
        if not isinstance(source_ids, list) or not source_ids or any(
            not isinstance(source_id, str) or source_id not in stable_ids for source_id in source_ids
        ):
            return False
        if not any(span.get("kind") == "prose" and span["start"] <= start and end <= span["end"] for span in spans):
            return False
        claim_by_id[claim_id] = claim
    reference_ids: set[str] = set()
    for ref in references:
        if not isinstance(ref, dict):
            return False
        ref_id, claim_id, source_id = ref.get("id"), ref.get("claim_id"), ref.get("source_id")
        start, end = ref.get("start"), ref.get("end")
        if (
            not isinstance(ref_id, str) or ref_id in reference_ids
            or not isinstance(claim_id, str) or claim_id not in claim_by_id
        ):
            return False
        if (
            type(start) is not int or type(end) is not int or not isinstance(source_id, str)
            or source_id not in stable_ids or citation_spans.get(ref_id) != (start, end)
        ):
            return False
        if source_id not in claim_by_id[claim_id]["source_ids"]:
            return False
        reference_ids.add(ref_id)
    return reference_ids == set(citation_spans)


def decode_segment_index(raw: str | None, content: str, sources: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Decode a bounded persisted index, returning None for legacy or invalid rows."""
    if not isinstance(raw, str) or not raw or len(raw) > MAX_SEGMENT_BYTES:
        return None
    if len(raw.encode("utf-8", errors="replace")) > MAX_SEGMENT_BYTES:
        return None
    try:
        index = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return index if valid_segment_index(index, content, sources) else None
