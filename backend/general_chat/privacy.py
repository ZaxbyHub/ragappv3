"""Deterministic redaction of explicitly designated private context values."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

_REDACTED = "[REDACTED]"
_MAX_SEPARATOR_RUN = 8
_MAX_PRIVATE_VALUES = 64
_MAX_PRIVATE_VALUE_CHARS = 256

_DESIGNATION_RE = re.compile(
    r"""
    (?<!\w)
    (?P<designation>
        (?:private|secret|confidential|sensitive|hidden)[\s_-]++
        (?:label|marker|term|value|token|canary|code|phrase|name|filename|file[\s_-]*+name)
        (?:[\s_-]*+\d++)?
        |canar(?:y|ies)(?:[\s_-]*+\d++)?
    )
    (?!\w)
    \s*+(?:->|[:=]|\bis\b)\s*+
    """,
    re.IGNORECASE | re.VERBOSE,
)
_STANDALONE_PRIVATE_MARKER_RE = re.compile(
    r"(?i)(?<![\w])PRIVATE[-_](?:CANARY|MARKER|LABEL)[-_][\w-]+"
)
_VALUE_BOUNDARY_RE = re.compile(r";|[.!?](?=\s|$)")
_INSTRUCTION_BOUNDARY_RE = re.compile(
    r"(?:[.!?;]|(?<!\s)\s++[\u2013\u2014])\s++"
    r"(?=(?:please|do\b|don't\b|never\b|must\b|keep\b|remember\b|"
    r"instruction\b|avoid\b|ensure\b)\s*)",
    re.IGNORECASE,
)
_QUOTES = {'"': '"', "'": "'", "`": "`", "\u201c": "\u201d", "\u2018": "\u2019"}
_PRIVATE_WORDS = {"private", "secret", "confidential", "sensitive", "hidden"}
_PRIVACY_FLAG_KEYS = {"private", "is_private", "sensitive", "is_sensitive", "secret", "is_secret"}


def _normalized_alnum(text: str) -> tuple[str, list[int]]:
    """Return NFKD/casefolded alphanumerics and their source character offsets."""
    chars: list[str] = []
    source_offsets: list[int] = []
    for offset, source_char in enumerate(text):
        normalized = unicodedata.normalize("NFKC", source_char).casefold()
        for char in unicodedata.normalize("NFKD", normalized):
            if unicodedata.category(char)[0] in {"L", "N"}:
                chars.append(char)
                source_offsets.append(offset)
    return "".join(chars), source_offsets


def _value_parts(raw: str, *, split_commas: bool) -> list[str]:
    if split_commas and len(raw) > _MAX_PRIVATE_VALUES * (_MAX_PRIVATE_VALUE_CHARS + 1):
        raise ValueError("private context contains too many or too long values")
    value = raw.strip()
    if not value:
        return []

    quote = _QUOTES.get(value[0])
    if quote is not None and not split_commas:
        end = value.find(quote, 1)
        if end >= 0:
            return [value[1:end].strip()]

    # Accept simple bracketed values and canary lists while leaving internal
    # punctuation in a single designated value intact.
    value = value.strip(" \t\r\n\"'`\u201c\u201d\u2018\u2019[](){}").strip()
    if not value:
        return []

    boundary = _INSTRUCTION_BOUNDARY_RE.search(value)
    if boundary is not None:
        value = value[: boundary.start()].rstrip()
    value = value.rstrip(" \t,;:.!?\u2014\u2013-")
    if not value:
        return []

    # An unquoted value may include punctuation or be followed by ordinary
    # prose. Preserve the shorter interpretation so a standalone mention is
    # still redacted even when the rest of the line looks like a longer value.
    end = _VALUE_BOUNDARY_RE.search(value)
    prefix = value[:end.start()].rstrip() if end else ""
    if prefix and not split_commas:
        if len(value) > _MAX_PRIVATE_VALUE_CHARS or len(_normalized_alnum(value)[0]) > _MAX_PRIVATE_VALUE_CHARS:
            return [prefix]
        return [prefix, value]
    if prefix:
        value = prefix
    pieces = (
        [part.strip().strip("\"'`[](){}") for part in value.split(",")]
        if split_commas
        else [value]
    )
    return [part for part in pieces if part]


# Only the planner and the public query path use inferred workspace labels.
# The assistant may still need the original name to edit a local file.
_PROJECT_LABEL = re.compile(
    r"""(?ix)
    (?<![\w-])(?:project(?:[ \t]+(?:name|id|code(?:[ \t]*name)?))?|code[ \t]*name)
    (?:[ \t]*[:=#][ \t]*|[ \t]+(?:is[ \t]+)?)
    (?:
        ["“'‘\x60]([^"”'’\x60\r\n]{1,200})["”'’\x60]
        |([\w][\w-]{1,127})
    )
    """
)


def _project_labels(text: str, *, from_file: bool) -> list[str]:
    values: set[str] = set()
    for match in _PROJECT_LABEL.finditer(text):
        quoted, word = match.groups()
        if quoted:
            values.add(quoted)
        else:
            marker = match.group(0)[:-len(word)].casefold()
            # Avoid treating ordinary phrases like "project files" as names.
            # Public questions about a named project can use that term unless
            # it was supplied as a private label or in private file context.
            named = "codename" in "".join(marker.split()) or "project name" in marker or "project id" in marker
            if (named or any(char in marker for char in ":=#")
                    or (from_file and (word[:1].isupper() or any(c.isdigit() for c in word)))):
                values.add(word)
        if len(values) > _MAX_PRIVATE_VALUES:
            raise ValueError("too many project labels for a public query")
    return sorted(values)


def _extract_designated_values(text: str) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        if len(value) > _MAX_PRIVATE_VALUE_CHARS:
            raise ValueError("private context contains too many or too long values")
        key, _ = _normalized_alnum(value)
        if not key:
            return
        if len(key) > _MAX_PRIVATE_VALUE_CHARS:
            raise ValueError("private context contains too many or too long values")
        if key not in seen:
            seen.add(key)
            values.append(value)
            if len(values) > _MAX_PRIVATE_VALUES:
                raise ValueError("private context contains too many or too long values")

    matches = iter(_DESIGNATION_RE.finditer(text))
    current = next(matches, None)
    following = next(matches, None)
    line_end = text.find("\n")
    while current is not None:
        if line_end >= 0 and current.end() > line_end:
            line_end = text.find("\n", current.end())
        limit = line_end if line_end >= 0 else len(text)
        if following is not None and following.start() < limit:
            limit = following.start()
        raw = text[current.end() : limit]
        if not raw.strip():
            current, following = following, next(matches, None)
            continue

        designation = re.sub(r"[\s_-]+", "", current.group("designation").casefold())
        is_canary_list = designation.startswith("canar") and designation.endswith("ies")
        for value in _value_parts(raw, split_commas=is_canary_list):
            add(value)
        current, following = following, next(matches, None)
    for match in _STANDALONE_PRIVATE_MARKER_RE.finditer(text):
        add(match.group(0))
    return values


def _is_private_flag(key: str, value: Any) -> bool:
    normalized_key = key.casefold().replace("-", "_").replace(" ", "_")
    if normalized_key not in _PRIVACY_FLAG_KEYS and normalized_key not in {
        "classification",
        "privacy_level",
        "visibility",
    }:
        return False
    if value is True:
        return True
    return isinstance(value, str) and value.strip().casefold() in _PRIVATE_WORDS


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def _records(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _field(record: Mapping[str, Any], names: set[str]) -> list[str]:
    return [
        item
        for key, value in record.items()
        if str(key).casefold() in names
        for item in _strings(value)
    ]


def _unspaced_script(char: str) -> bool:
    """Scripts whose text commonly has no spaces between words."""
    name = unicodedata.name(char, "")
    return name.startswith(
        ("CJK ", "HIRAGANA ", "KATAKANA ", "HANGUL ", "THAI ", "LAO ", "KHMER ", "MYANMAR ")
    )


def _raw_matches(text: str, keys: tuple[str, ...]) -> list[tuple[int, int]]:
    if not keys:
        return []
    compact, offsets = _normalized_alnum(text)
    if not compact:
        return []

    # Prefix counts make the separator constraint constant-time for each hit.
    large_gaps = [0]
    for position in range(1, len(offsets)):
        large_gaps.append(
            large_gaps[-1] + (offsets[position] - offsets[position - 1] - 1 > _MAX_SEPARATOR_RUN)
        )

    matches_by_start: dict[int, int] = {}
    for key in keys:
        start = 0
        while True:
            index = compact.find(key, start)
            if index < 0:
                break
            after = index + len(key)
            bounded_before = (
                index == 0
                or offsets[index] > offsets[index - 1] + 1
                or (offsets[index] > offsets[index - 1] and _unspaced_script(text[offsets[index - 1]]))
            )
            if not bounded_before:
                start = index + 1
                continue
            bounded_after = (
                after == len(compact)
                or offsets[after] > offsets[after - 1] + 1
                or (offsets[after] > offsets[after - 1] and _unspaced_script(text[offsets[after]]))
            )
            if bounded_after and large_gaps[after - 1] == large_gaps[index]:
                source_start, source_end = offsets[index], offsets[after - 1] + 1
                matches_by_start[source_start] = max(matches_by_start.get(source_start, 0), source_end)
            start = index + 1

    merged: list[tuple[int, int]] = []
    for start in range(len(text)):
        end = matches_by_start.get(start)
        if end is None:
            continue
        if merged and start < merged[-1][1]:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _redact_with_spans(text: str, keys: tuple[str, ...]) -> tuple[str, list[tuple[int, int]]]:
    matches = _raw_matches(text, keys)
    if not matches:
        return text, matches
    output: list[str] = []
    cursor = 0
    for start, end in matches:
        output.append(text[cursor:start])
        output.append(_REDACTED)
        cursor = end
    output.append(text[cursor:])
    return "".join(output), matches


class PrivacyFilter:
    """Redact explicitly designated values from local context and output.

    Matching folds Unicode compatibility/case differences and ignores up to
    eight non-alphanumeric separator characters between value characters.
    Word boundaries protect ordinary larger words in spaced scripts; text in
    scripts commonly written without spaces can contain embedded matches.
    """

    def __init__(self, values: Any = (), *, configured: tuple[str, ...] = ()) -> None:
        # Configuration and per-turn designations have independent budgets.
        # Neither set can crowd out (or silently truncate) the other.
        keys = self._checked_keys(values) | self._checked_keys(configured)
        self._keys = tuple(sorted(keys, key=lambda item: (-len(item), item)))

    @staticmethod
    def _checked_keys(values: Any) -> set[str]:
        keys: set[str] = set()
        for value in values:
            if not isinstance(value, str):
                continue
            if len(value) > _MAX_PRIVATE_VALUE_CHARS:
                raise ValueError("private context contains too many or too long values")
            key, _ = _normalized_alnum(value)
            if key:
                if len(key) > _MAX_PRIVATE_VALUE_CHARS:
                    raise ValueError("private context contains too many or too long values")
                if key not in keys and len(keys) >= _MAX_PRIVATE_VALUES:
                    raise ValueError("private context contains too many or too long values")
                keys.add(key)
        return keys

    @classmethod
    def from_context(
        cls, message: Any, history: Any = (), files: Any = (), *, for_query: bool = False,
        project_name: str = "", private_terms: tuple[str, ...] = (),
    ) -> PrivacyFilter:
        values_by_key: dict[str, str] = {}

        def add_values(candidates: list[str]) -> None:
            for value in candidates:
                if len(value) > _MAX_PRIVATE_VALUE_CHARS:
                    raise ValueError("private context contains too many or too long values")
                key, _ = _normalized_alnum(value)
                if not key:
                    continue
                if len(key) > _MAX_PRIVATE_VALUE_CHARS:
                    raise ValueError("private context contains too many or too long values")
                values_by_key.setdefault(key, value)
                if len(values_by_key) > _MAX_PRIVATE_VALUES:
                    raise ValueError("private context contains too many or too long values")

        def add_text(text: str, *, from_file: bool = False) -> None:
            add_values(_extract_designated_values(text))
            if for_query:
                add_values(_project_labels(text, from_file=from_file))

        if for_query and project_name:
            add_values([project_name])
        if isinstance(message, str):
            add_text(message)

        for entry in _records(history):
            if isinstance(entry, str):
                add_text(entry)
            elif isinstance(entry, Mapping):
                for text in _field(entry, {"content"}):
                    add_text(text)

        for entry in _records(files):
            if isinstance(entry, str):
                add_text(entry, from_file=True)
            elif isinstance(entry, Mapping):
                for text in _field(entry, {"text", "name"}):
                    add_text(text, from_file=True)
                if any(_is_private_flag(str(key), value) for key, value in entry.items()):
                    add_values(_field(entry, {"name"}))
        return cls(values_by_key.values(), configured=private_terms if for_query else ())

    def redact(self, text: str) -> str:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        return _redact_with_spans(text, self._keys)[0]

    def contains(self, text: str) -> bool:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        return bool(_raw_matches(text, self._keys))

    def stream(self) -> PrivacyStream:
        return PrivacyStream(self)


class PrivacyStream:
    """Incremental redactor that retains only a possible private-value prefix."""

    def __init__(self, privacy_filter: PrivacyFilter) -> None:
        self._privacy_filter = privacy_filter
        self._pending = ""
        self._closed = False

    def _safe_cut(self, text: str) -> int:
        keys = self._privacy_filter._keys
        if not keys:
            return len(text)
        compact, offsets = _normalized_alnum(text)
        if not compact:
            return len(text)

        trailing_gap = len(text) - offsets[-1] - 1
        if trailing_gap > _MAX_SEPARATOR_RUN:
            return len(text)

        unresolved = 0
        for key in keys:
            max_prefix = min(len(key) - 1, len(compact))
            for size in range(max_prefix, unresolved, -1):
                if compact.endswith(key[:size]):
                    start = len(compact) - size
                    if all(
                        max(0, offsets[position + 1] - offsets[position] - 1)
                        <= _MAX_SEPARATOR_RUN
                        for position in range(start, len(compact) - 1)
                    ):
                        unresolved = size
                        break
        if unresolved == 0:
            return len(text)
        first_pending = len(compact) - unresolved
        return offsets[first_pending]

    def feed(self, text: str, final: bool = False) -> str:
        if self._closed:
            raise RuntimeError("privacy stream is already finalized")
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        combined = self._pending + text
        redacted, matches = _redact_with_spans(combined, self._privacy_filter._keys)
        if final:
            self._pending = ""
            self._closed = True
            return redacted

        cutoff = self._safe_cut(combined)
        for start, end in matches:
            if start < cutoff < end:
                cutoff = end
        if cutoff == len(combined):
            safe_output = redacted
        else:
            pieces: list[str] = []
            cursor = 0
            for start, end in matches:
                if start >= cutoff:
                    break
                pieces.extend((combined[cursor:start], _REDACTED))
                cursor = end
            pieces.append(combined[cursor:cutoff])
            safe_output = "".join(pieces)
        self._pending = combined[cutoff:]
        return safe_output
