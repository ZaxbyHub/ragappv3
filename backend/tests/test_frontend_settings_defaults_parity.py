"""Guard SettingsResponse and frontend fallbacks against Settings defaults."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.api.routes.settings import SettingsResponse
from app.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_STORE_PATH = REPO_ROOT / "frontend/src/stores/useSettingsStore.ts"
FRONTEND_SRC = REPO_ROOT / "frontend/src"

_FROM_SETTINGS = re.compile(
    r"function\s+fromSettings\s*\(settings:\s*SettingsResponse\)"
    r"\s*:\s*SettingsFormData\s*\{(?P<body>.*?)\n\}",
    re.DOTALL,
)
_DEFAULT_FORM_DATA = re.compile(
    r"const\s+defaultFormData:\s*SettingsFormData\s*=\s*"
    r"\{(?P<body>.*?)^\};",
    re.DOTALL | re.MULTILINE,
)
_LITERAL_FALLBACK = re.compile(
    r"(?m)^\s*(?P<field>[A-Za-z_]\w*)\s*:\s*"
    r"settings\.(?P=field)\s*\?\?\s*"
    r"(?P<value>true|false|-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    r"|[A-Za-z_]\w*)\s*,",
)
# A literal is a boolean, a number or a quoted string.  A literal must be
# followed by a delimiter so that expressions such as ``10 * 1024 * 1024``
# are never read as the literal ``10``.
_LITERAL_VALUE = (
    r"\"[^\"\\]*\"|'[^'\\]*'|true|false|"
    r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
)
_LITERAL_END = r"(?=\s*[,;)\]}]|\s*$)"
_OBJECT_LITERAL = re.compile(
    r"(?m)^\s*(?P<field>[A-Za-z_]\w*)\s*:\s*"
    r"(?P<value>true|false|-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    r"|\"[^\"\\]*\"|'[^'\\]*'|[A-Za-z_]\w*)\s*,",
)
# Inline component fallbacks: ``formData.<field> ?? <literal|constant>``.
_INLINE_FALLBACK = re.compile(
    r"formData\.(?P<field>[A-Za-z_]\w*)\s*\?\?\s*"
    r"(?P<value>" + _LITERAL_VALUE + r"|[A-Za-z_]\w*)" + _LITERAL_END,
    re.MULTILINE,
)
# The same fallback without the value, used to prove the scan is not blind.
_INLINE_FALLBACK_SHAPE = re.compile(
    r"formData\.(?P<field>[A-Za-z_]\w*)\s*\?\?",
)
# Module level constants a fallback may reference instead of a literal.
_INLINE_CONSTANT = re.compile(
    r"(?m)\b(?:const|let|var)\s+(?P<name>[A-Za-z_]\w*)\s*(?::[^=;\n]+)?=\s*"
    r"(?P<value>" + _LITERAL_VALUE + r")" + _LITERAL_END,
)
# fromSettings string fallbacks: ``decodeStr(settings.<field> ..., "literal")``.
_DECODE_STR_FALLBACK = re.compile(
    r"decodeStr\(\s*settings\.(?P<field>[A-Za-z_]\w*)\b(?P<args>[^()]*),\s*"
    r"(?P<value>" + _LITERAL_VALUE + r"|[A-Za-z_]\w*)\s*\)",
)
# fromSettings string fallbacks written as a direct ``?? "literal"``.
_DIRECT_STRING_FALLBACK = re.compile(
    r"settings\.(?P<field>[A-Za-z_]\w*)\s*\?\?\s*"
    r"(?P<value>\"[^\"\\]*\"|'[^'\\]*'|[A-Za-z_]\w*)" + _LITERAL_END,
    re.MULTILINE,
)
_DECODE_STR_SHAPE = re.compile(r"decodeStr\(\s*settings\.(?P<field>[A-Za-z_]\w*)\b")
_DIRECT_STRING_SHAPE = re.compile(r"settings\.(?P<field>[A-Za-z_]\w*)\s*\?\?\s*\"")


def _literal_value(raw: str) -> bool | int | float | str:
    if raw[:1] in {'"', "'"}:
        return raw[1:-1]
    if raw in {"true", "false"}:
        return raw == "true"
    return float(raw) if any(c in raw for c in ".eE") else int(raw)


def _resolve_literal(raw: str, constants: dict[str, Any]) -> Any:
    """Resolve a literal, following one level of local constant references.

    Returns ``None`` when the token is not a comparable literal (an imported
    constant, a member expression, ...); such a token carries no default the
    backend could contradict.
    """
    if raw in constants:
        return constants[raw]
    if raw[:1] in {'"', "'"}:
        return raw[1:-1]
    if raw in {"true", "false"}:
        return raw == "true"
    if raw[:1].isalpha() or raw[:1] == "_":
        return None
    try:
        return _literal_value(raw)
    except ValueError:
        return None


def _file_constants(source: str) -> dict[str, Any]:
    """Collect the literal module-level constants declared in a source file."""
    constants: dict[str, Any] = {}
    for item in _INLINE_CONSTANT.finditer(source):
        value = _resolve_literal(item.group("value"), constants)
        if value is not None:
            constants[item.group("name")] = value
    return constants


def _settings() -> Settings:
    # Match the repository's settings tests: ignore dotenv files while
    # retaining the test environment established by conftest.py.
    return Settings(_env_file=None)


def _frontend_literal_fallbacks() -> dict[str, Any]:
    source = FRONTEND_STORE_PATH.read_text(encoding="utf-8")
    match = _FROM_SETTINGS.search(source)
    assert match is not None, "fromSettings(SettingsResponse) mapping was not found"
    constants = _file_constants(source)
    fallbacks: dict[str, Any] = {}
    for item in _LITERAL_FALLBACK.finditer(match.group("body")):
        value = _resolve_literal(item.group("value"), constants)
        if value is None:
            continue
        fallbacks[item.group("field")] = value
    return fallbacks


# One top-level defaultFormData entry per line. The value runs to end of line;
# a single trailing comma is stripped by the resolver. An entry this pattern
# cannot read (multi-line arrays, commented entries) is FLAGGED by the strict
# parser below rather than skipped — fail-closed per review round-5 R4.
_SEED_LINE = re.compile(r"(?m)^[ \t]+(?P<field>[A-Za-z_]\w*)\s*:\s*(?P<value>.+)$")


def _resolve_seed_value(raw: str, constants: dict[str, Any]) -> Any:
    """Resolve one defaultFormData entry value.

    Returns ``None`` when the entry is not a comparable literal — the caller
    must treat that as a flagged entry, never as a skip.
    """
    value = raw.strip()
    if value.endswith(","):
        value = value[:-1].rstrip()
    resolved = _resolve_literal(value, constants)
    if resolved is not None:
        return resolved
    if value == "[]":
        return []
    if re.fullmatch(r"\d+(?:[ \t]*\*[ \t]*\d+)+", value):
        product = 1
        for factor in re.split(r"[ \t]*\*[ \t]*", value):
            product *= int(factor)
        return product
    if re.fullmatch(r"\d[\d_]*", value):
        return int(value.replace("_", ""))
    return None


def _seed_defaults_from_body(
    body: str, constants: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Parse a defaultFormData body fail-closed.

    Returns ``(resolved, flagged)``. ``flagged`` maps every entry that could
    not be resolved to a comparable literal to a reason
    (``unresolvable-identifier`` or ``unrecognized-expression``); the caller
    must compare or explicitly justify each flagged entry — nothing may be
    silently skipped while count thresholds still pass.
    """
    resolved: dict[str, Any] = {}
    flagged: dict[str, str] = {}
    for item in _SEED_LINE.finditer(body):
        field = item.group("field")
        raw = item.group("value")
        value = _resolve_seed_value(raw, constants)
        if value is None:
            resolved.pop(field, None)
            token = raw.strip()
            if token.endswith(","):
                token = token[:-1].rstrip()
            reason = (
                "unresolvable-identifier"
                if re.fullmatch(r"[A-Za-z_]\w*", token)
                else "unrecognized-expression"
            )
            flagged[field] = reason
        else:
            flagged.pop(field, None)
            resolved[field] = value
    return resolved, flagged


def _frontend_seed_defaults_strict() -> tuple[dict[str, Any], dict[str, str]]:
    """Parse the real defaultFormData fail-closed: (resolved, flagged)."""
    source = FRONTEND_STORE_PATH.read_text(encoding="utf-8")
    match = _DEFAULT_FORM_DATA.search(source)
    assert match is not None, "defaultFormData seed object was not found"
    return _seed_defaults_from_body(match.group("body"), _file_constants(source))


def _frontend_seed_defaults() -> dict[str, Any]:
    return _frontend_seed_defaults_strict()[0]


def _same_default(frontend: Any, backend: Any) -> bool:
    # Python considers bools equal to 0 and 1; keep their JSON types distinct.
    if isinstance(frontend, bool) or isinstance(backend, bool):
        return type(frontend) is bool and type(backend) is bool and frontend is backend
    return frontend == backend


def _frontend_sources() -> list[Path]:
    """Every frontend source file that may carry an inline fallback."""
    sources: list[Path] = []
    for pattern in ("*.ts", "*.tsx"):
        for path in sorted(FRONTEND_SRC.rglob(pattern)):
            if ".test." in path.name or ".spec." in path.name:
                continue
            sources.append(path)
    return sources


def _frontend_inline_fallbacks() -> tuple[
    dict[str, list[tuple[str, Any]]], dict[str, list[str]]
]:
    """Scan the frontend for ``formData.<field> ?? <literal>`` fallbacks.

    Returns the comparable literals per field plus the raw (unparsed)
    occurrences per field, so a caller can tell an empty default set from a
    blind scan.
    """
    literals: dict[str, list[tuple[str, Any]]] = {}
    raw: dict[str, list[str]] = {}
    for path in _frontend_sources():
        source = path.read_text(encoding="utf-8")
        constants = _file_constants(source)
        relative = path.relative_to(REPO_ROOT).as_posix()
        for item in _INLINE_FALLBACK_SHAPE.finditer(source):
            raw.setdefault(item.group("field"), []).append(relative)
        for item in _INLINE_FALLBACK.finditer(source):
            value = _resolve_literal(item.group("value"), constants)
            if value is None:
                continue
            literals.setdefault(item.group("field"), []).append((relative, value))
    return literals, raw


def _frontend_string_fallbacks() -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Scan fromSettings for the string fallback used for each field."""
    source = FRONTEND_STORE_PATH.read_text(encoding="utf-8")
    match = _FROM_SETTINGS.search(source)
    assert match is not None, "fromSettings(SettingsResponse) mapping was not found"
    body = match.group("body")
    constants = _file_constants(source)
    fallbacks: dict[str, Any] = {}
    raw: dict[str, list[str]] = {}
    for pattern in (_DECODE_STR_SHAPE, _DIRECT_STRING_SHAPE):
        for item in pattern.finditer(body):
            raw.setdefault(item.group("field"), []).append("useSettingsStore.ts")
    for pattern in (_DECODE_STR_FALLBACK, _DIRECT_STRING_FALLBACK):
        for item in pattern.finditer(body):
            value = _resolve_literal(item.group("value"), constants)
            if value is None:
                continue
            fallbacks.setdefault(item.group("field"), value)
    return fallbacks, raw


def test_settings_response_class_defaults_match_backend_settings() -> None:
    settings = _settings()
    # Pydantic exposes both positional and keyword defaults in normalized
    # form, including values defined by constants or arithmetic expressions.
    common = SettingsResponse.model_fields.keys() & Settings.model_fields.keys()
    factories = {
        name for name in common
        if SettingsResponse.model_fields[name].default_factory is not None
    }
    assert not factories, f"SettingsResponse defaults use dynamic factories: {factories}"
    comparable = {
        name: SettingsResponse.model_fields[name].default
        for name in common
        if not SettingsResponse.model_fields[name].is_required()
    }

    assert comparable, "no SettingsResponse defaults overlapping Settings were found"
    expected_fields = {
        "max_distance_threshold",
        "reranking_enabled",
        "reranker_top_n",
        "hybrid_alpha",
    }
    assert expected_fields <= comparable.keys(), (
        "SettingsResponse default scan missed known overlapping fields: "
        f"{expected_fields - comparable.keys()}"
    )
    mismatches = {
        name: (response_default, getattr(settings, name))
        for name, response_default in comparable.items()
        if not _same_default(response_default, getattr(settings, name))
    }
    assert not mismatches, (
        "SettingsResponse class defaults differ from Settings(): "
        f"{mismatches}"
    )


def test_from_settings_fallbacks_match_backend_settings() -> None:
    settings = _settings()
    fallbacks = _frontend_literal_fallbacks()
    settings_fields = Settings.model_fields

    # These known shared mappings make a parser or source-shape change fail
    # loudly instead of allowing an empty/partial scan to pass vacuously.
    required_mappings = {
        "retrieval_top_k",
        "auto_scan_enabled",
        "max_distance_threshold",
        "reranking_enabled",
        "reranker_top_n",
        "hybrid_search_enabled",
        "hybrid_alpha",
    }
    assert required_mappings <= fallbacks.keys(), (
        "fromSettings literal fallback scan missed known mappings: "
        f"{required_mappings - fallbacks.keys()}"
    )

    comparable = {
        name: value for name, value in fallbacks.items() if name in settings_fields
    }
    assert comparable, "no recognized fromSettings fallbacks overlap Settings"
    mismatches = {
        name: (frontend_default, getattr(settings, name))
        for name, frontend_default in comparable.items()
        if not _same_default(frontend_default, getattr(settings, name))
    }
    assert not mismatches, (
        "fromSettings literal fallbacks differ from Settings(): "
        f"{mismatches}"
    )

    # Inline component fallbacks: a component that renders
    # ``formData.<field> ?? <literal>`` must not invent its own default.
    inline_literals, inline_raw = _frontend_inline_fallbacks()
    assert inline_literals or not inline_raw, (
        "inline component fallback scan found no comparable literals"
    )
    known_inline = {
        "initial_retrieval_top_k",
        "reranker_top_n",
        "hybrid_alpha",
        "thinking_reasoning_control",
        "thinking_reasoning_effort",
        "editorial_reasoning_control",
        "instant_reasoning_control",
        "editorial_enable_thinking",
    }
    # A known field that still carries an inline fallback has to be scanned;
    # a field whose fallback was removed has nothing left to contradict.
    assert not (known_inline & inline_raw.keys()) - inline_literals.keys(), (
        "inline component fallback scan missed known fields: "
        f"{(known_inline & inline_raw.keys()) - inline_literals.keys()}"
    )
    inline_mismatches: dict[str, list[tuple[str, Any, Any]]] = {}
    for field, occurrences in inline_literals.items():
        if field not in settings_fields:
            continue
        backend_value = getattr(settings, field)
        for relative_path, literal in occurrences:
            if not _same_default(literal, backend_value):
                inline_mismatches.setdefault(field, []).append(
                    (relative_path, literal, backend_value)
                )
    assert not inline_mismatches, (
        "inline component fallbacks differ from Settings(): "
        f"{inline_mismatches}"
    )

    # fromSettings string fallbacks (``decodeStr(settings.<field>, "x")`` and
    # ``settings.<field> ?? "x"``) must not contradict the backend default.
    string_fallbacks, string_raw = _frontend_string_fallbacks()
    assert string_fallbacks or not string_raw, (
        "fromSettings string fallback scan found no comparable literals"
    )
    known_string_fields = {
        "reranker_model",
        "ollama_embedding_url",
        "embedding_model",
    }
    assert not (known_string_fields & string_raw.keys()) - string_fallbacks.keys(), (
        "fromSettings string fallback scan missed known fields: "
        f"{(known_string_fields & string_raw.keys()) - string_fallbacks.keys()}"
    )
    string_mismatches: dict[str, tuple[Any, Any]] = {}
    for field, literal in string_fallbacks.items():
        if field not in settings_fields:
            continue
        backend_value = getattr(settings, field)
        if not isinstance(backend_value, str):
            continue
        if not _same_default(literal, backend_value):
            string_mismatches[field] = (literal, backend_value)
    assert not string_mismatches, (
        "fromSettings string fallbacks differ from Settings(): "
        f"{string_mismatches}"
    )


def test_default_form_data_matches_backend_settings() -> None:
    """Every defaultFormData literal equals a freshly built Settings()."""
    settings = _settings()
    seed_defaults, flagged = _frontend_seed_defaults_strict()
    settings_fields = Settings.model_fields

    # Fail-closed (review round-5 R4): every defaultFormData entry must be
    # compared or explicitly justified as non-comparable here. An entry the
    # parser cannot resolve must never be silently skipped while the required
    # subset and count thresholds below still pass.
    non_comparable_justified: dict[str, str] = {}
    unexpected = {
        field: reason
        for field, reason in flagged.items()
        if field not in non_comparable_justified
    }
    assert not unexpected, (
        "defaultFormData entries escaped comparison "
        "(resolve them or add a non_comparable_justified reason): "
        f"{unexpected}"
    )

    # Demonstration: an unrecognized backend-overlapping expression is
    # flagged by the parser, not dropped.
    probe_resolved, probe_flagged = _seed_defaults_from_body(
        "  retrieval_top_k: computeIt(),\n", {}
    )
    assert probe_resolved == {}
    assert probe_flagged == {"retrieval_top_k": "unrecognized-expression"}

    # These known fields make a parser or source-shape change fail loudly
    # instead of allowing an empty/partial scan to pass vacuously.
    required_fields = {
        "retrieval_top_k",
        "max_distance_threshold",
        "reranker_top_n",
        "hybrid_alpha",
        "embedding_doc_prefix",
        "embedding_query_prefix",
        "reranker_model",
        "ollama_embedding_url",
        "embedding_model",
    }
    assert required_fields <= seed_defaults.keys(), (
        "defaultFormData scan missed known fields: "
        f"{required_fields - seed_defaults.keys()}"
    )

    comparable = {
        name: value for name, value in seed_defaults.items() if name in settings_fields
    }
    assert len(comparable) >= 40, (
        "defaultFormData scan overlapped too few Settings fields: "
        f"{len(comparable)}"
    )
    mismatches = {
        name: (seed_defaults[name], getattr(settings, name))
        for name in comparable
        if not _same_default(seed_defaults[name], getattr(settings, name))
    }
    assert not mismatches, (
        "defaultFormData differs from Settings(): "
        f"{mismatches}"
    )


def test_default_form_data_seed_and_reset_defaults_match_backend_settings() -> None:
    settings = _settings()
    seed_defaults = _frontend_seed_defaults()
    required_fields = {
        "retrieval_top_k",
        "auto_scan_enabled",
        "max_distance_threshold",
        "reranking_enabled",
        "reranker_top_n",
        "hybrid_search_enabled",
        "hybrid_alpha",
    }
    assert required_fields <= seed_defaults.keys(), (
        "defaultFormData seed scan missed known reset defaults: "
        f"{required_fields - seed_defaults.keys()}"
    )
    seed_mismatches = {
        name: (seed_defaults[name], getattr(settings, name))
        for name in required_fields
        if not _same_default(seed_defaults[name], getattr(settings, name))
    }
    assert not seed_mismatches, (
        "defaultFormData seed/reset defaults differ from Settings(): "
        f"{seed_mismatches}"
    )

    source = FRONTEND_STORE_PATH.read_text(encoding="utf-8")
    reset_state = source.split("resetState: () => {", maxsplit=1)
    assert len(reset_state) == 2, "settings store resetState action was not found"
    reset_block = reset_state[1].split("\n  },", maxsplit=1)[0]
    assert re.search(
        r"formData:\s*\{\s*\.\.\.defaultFormData\s*\}", reset_block
    ), "resetState no longer resets from defaultFormData"
