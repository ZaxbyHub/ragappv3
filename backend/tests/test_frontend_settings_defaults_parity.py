"""Guard SettingsResponse and frontend fallbacks against Settings defaults."""

from __future__ import annotations

import ast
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
# The same fallback line without restricting the right-hand side, scoped to
# SAME-NAME KEY-COLON LINES (``field: settings.field ??``) — this shape does
# NOT enumerate every ``settings.<field> ??`` spelling in the file (r2
# UI-003: parenthesized receivers, quoted keys and optional chaining are
# outside it; the separate string and inline scans cover other spellings).
# The right-hand side is cut from the line tail by depth (``_fallback_rhs``),
# so parenthesized or call-argument expressions are recorded in full instead
# of being skipped (feedback F-002 / Stage B R3 — every recorded occurrence
# must be compared or explicitly rejected).
_FALLBACK_SHAPE = re.compile(
    r"(?m)^\s*(?P<field>[A-Za-z_]\w*)\s*:\s*"
    r"settings\.(?P=field)\s*\?\?"
)


def _fallback_rhs(tail: str) -> str:
    """Cut the right-hand side out of the text following a ``??`` operator.

    Returns the substring up to the first statement delimiter (``,`` , ``;``,
    or a closing bracket at depth 0) so expressions keep their own internal
    commas and parentheses: ``fn(a, b)`` and ``(0.5)`` come back intact.
    Commas and brackets inside quoted strings are not delimiters (Stage B
    R6), and a ``//`` comment outside quotes ends the expression.
    """
    depth = 0
    quote = ""
    escape = False
    i = 0
    while i < len(tail):
        ch = tail[i]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = ""
            i += 1
            continue
        if ch in {'"', "'"}:
            quote = ch
            i += 1
            continue
        if tail.startswith("//", i):
            return tail[:i].strip()
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return tail[:i].strip()
            depth -= 1
        elif ch in ",;" and depth == 0:
            return tail[:i].strip()
        i += 1
    return tail.strip()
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
# Every ``formData.<field> ??`` OCCURRENCE, including optional chaining
# (``formData?.field ??``); bracket-LITERAL access (``formData["field"] ??``
# and ``formData?.["field"] ??``) has its own shape below — dynamic
# ``formData[k]`` is deliberately not matched: it carries no literal field
# name to compare. The right-hand side comes from the line tail via
# ``_fallback_rhs`` so parenthesized expressions record in full (feedback
# F-012 / Stage B R3; r2 UI-004 widened the dot-only shape, Stage B R2
# added the optional-bracket combination).
_INLINE_FALLBACK_SHAPE = re.compile(
    r"formData(?:\?\.|\.)" r"(?P<field>[A-Za-z_]\w*)" r"\s*\?\?"
)
_INLINE_BRACKET_SHAPE = re.compile(
    r"formData(?:\?\.)?\[\s*[\"'](?P<field>[A-Za-z_]\w*)[\"']\s*\]\s*\?\?"
)
_INLINE_FALLBACK_SHAPES = (_INLINE_FALLBACK_SHAPE, _INLINE_BRACKET_SHAPE)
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
# Any STRING-ISH right-hand side counts as a raw occurrence — double-quoted,
# single-quoted, or identifier (the forms ``_DIRECT_STRING_FALLBACK``
# attempts) — so an occurrence the resolver cannot resolve fails the count
# check instead of vanishing (r2 UNCL-004: the old ``\\"``-only shape let
# an unresolved identifier fallback disappear from both the resolved values
# and the raw counts). Numeric/boolean RHS occurrences are owned by the
# key-colon ``_FALLBACK_SHAPE`` literal scan, not here.
_DIRECT_STRING_SHAPE = re.compile(
    r"settings\.(?P<field>[A-Za-z_]\w*)\s*\?\?\s*(?:[\"']|[A-Za-z_])"
)


def _literal_value(raw: str) -> bool | int | float | str:
    if raw[:1] in {'"', "'"}:
        return raw[1:-1]
    if raw in {"true", "false"}:
        return raw == "true"
    return float(raw) if any(c in raw for c in ".eE") else int(raw)


class _NotArith(Exception):
    """Raised when an expression is not pure numeric arithmetic."""


_ARITH_OPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    # FloorDiv and Mod are intentionally absent (r2 UI-002): Python's
    # floor-division and modulo semantics diverge from JavaScript for
    # negative operands (and Python ints are arbitrary-precision where JS
    # Numbers are float64), so an expression using them would compare equal
    # under Python while the frontend evaluates something else. Such an
    # expression fails closed as non-arithmetic (None -> occurrence count
    # mismatch -> AssertionError).
    ast.Pow: lambda a, b: a**b,
}

# JS Number is float64: integers beyond 2**53 are not representable, so a
# Python-exact result above this bound can never equal the frontend's value
# (r2 UI-002). Exponents are pre-bounded too, so ``10 ** 10 ** 10`` fails
# closed instead of exhausting memory (r2 UI-001).
_JS_SAFE_INT = 2**53
_MAX_POW_EXPONENT = 1024


def _resolve_arithmetic(raw: str) -> Any:
    """Evaluate a pure numeric arithmetic expression such as ``10 * 1024 * 1024``.

    Returns ``None`` when the expression uses anything beyond numeric
    literals and the whitelisted operators (no names, no calls). Underscore
    digit separators (``4_000_000``) are handled by the parser itself.
    """
    try:
        tree = ast.parse(raw, mode="eval")
    except SyntaxError:
        return None

    def ev(node: ast.AST) -> int | float:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if isinstance(node.value, int) and abs(node.value) > _JS_SAFE_INT:
                # Reject unsafe OPERANDS at the leaf: a result-only bound
                # misses cancellation (2**53+1 - 2**53 is 1 in Python but 0
                # in JS) — Stage B R3.
                raise _NotArith
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _ARITH_OPS:
            left = ev(node.left)
            right = ev(node.right)
            if isinstance(left, int) and abs(left) > _JS_SAFE_INT:
                raise _NotArith
            if isinstance(right, int) and abs(right) > _JS_SAFE_INT:
                raise _NotArith
            if isinstance(node.op, ast.Pow):
                # Pre-bound the exponent so a huge power fails closed
                # before it is computed (r2 UI-001).
                if abs(right) > _MAX_POW_EXPONENT:
                    raise _NotArith
            result = _ARITH_OPS[type(node.op)](left, right)
            if isinstance(result, int) and abs(result) > _JS_SAFE_INT:
                # Beyond float64 exact-integer range: Python and JavaScript
                # can no longer agree (r2 UI-002).
                raise _NotArith
            return result
        if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub):
            value = ev(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        raise _NotArith

    try:
        return ev(tree)
    except (_NotArith, ZeroDivisionError, OverflowError, RecursionError, MemoryError):
        return None


def _resolve_literal(raw: str, constants: dict[str, Any]) -> Any:
    """Resolve a literal, following one level of local constant references.

    Returns ``None`` when the token is not a comparable literal (an imported
    constant, a member expression, ...); such a token carries no default the
    backend could contradict. Pure numeric arithmetic expressions resolve to
    their value (feedback F-002).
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
        return _resolve_arithmetic(raw)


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
    body = match.group("body")
    constants = _file_constants(source)
    # Occurrence-driven fail-closed scan (feedback F-002 / Stage B R3): every
    # ``settings.<field> ??`` occurrence is enumerated independently of RHS
    # shape, the right-hand side is cut from the line tail by depth, and each
    # occurrence must resolve to a comparable value (or the check fails) and
    # agree with any earlier occurrence of the same field. Arithmetic and
    # underscore expressions (``10 * 1024 * 1024``, ``4_000_000``) resolve
    # through ``_resolve_literal``; they used to be skipped silently.
    fallbacks: dict[str, Any] = {}
    for item in _FALLBACK_SHAPE.finditer(body):
        field = item.group("field")
        line_end = body.find("\n", item.end())
        tail = body[item.end() :] if line_end == -1 else body[item.end() : line_end]
        rhs = _fallback_rhs(tail)
        value = _resolve_literal(rhs, constants)
        if value is None:
            raise AssertionError(
                "fromSettings fallback not compared against Settings(): "
                f"{field} ?? {rhs}"
            )
        if field in fallbacks and fallbacks[field] != value:
            raise AssertionError(
                f"conflicting fromSettings fallbacks for {field}: "
                f"{fallbacks[field]!r} vs {value!r}"
            )
        fallbacks[field] = value
    assert fallbacks, "fromSettings fallback scan found no occurrences"
    return fallbacks


# Any indented `key: value` property line, whatever the key's shape: bare
# identifiers, quoted keys ("retrieval_top_k"), computed keys ([expr]) — the
# key text runs to the first colon. Lines that never reach this pattern
# (spread entries, method shorthand, ...) are FLAGGED by the strict parser
# below rather than skipped — fail-closed per review rounds 5/6 R4.
_SEED_PROPERTY = re.compile(r"^[ \t]+(?P<key>[^:\n]+?)\s*:\s*(?P<value>.*)$")


def _strip_line_comment(line: str) -> str:
    """Remove a trailing ``//`` comment from one line, respecting quotes."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(line):
        char = line[i]
        if quote:
            out.append(char)
            if char == "\\" and i + 1 < len(line):
                out.append(line[i + 1])
                i += 2
                continue
            if char == quote:
                quote = ""
            i += 1
            continue
        if char in {'"', "'"}:
            quote = char
            out.append(char)
            i += 1
            continue
        if char == "/" and i + 1 < len(line) and line[i + 1] == "/":
            break
        out.append(char)
        i += 1
    return "".join(out)


def _bracket_delta(text: str) -> int:
    """Net open-bracket count of ``text``, ignoring brackets inside strings."""
    depth = 0
    quote = ""
    i = 0
    while i < len(text):
        char = text[i]
        if quote:
            if char == "\\" and i + 1 < len(text):
                i += 2
                continue
            if char == quote:
                quote = ""
            i += 1
            continue
        if char in {'"', "'"}:
            quote = char
        elif char in "{[(":
            depth += 1
        elif char in "}])":
            depth -= 1
        i += 1
    return depth


def _resolve_seed_value(raw: str, constants: dict[str, Any]) -> Any:
    """Resolve one defaultFormData entry value.

    Returns ``None`` when the entry is not a comparable literal — the caller
    must treat that as a flagged entry, never as a skip. Integers beyond the
    JavaScript float64-safe range are rejected too: Python holds them exactly
    where JS Number rounds, so a Python-exact comparison would certify a
    value the frontend does not actually use (r2 UI-002 Stage B R1 — the
    bound must cover EVERY seed resolution path, not just ``_resolve_arithmetic``).
    """
    value = raw.strip()
    if value.endswith(","):
        value = value[:-1].rstrip()
    resolved = _resolve_literal(value, constants)
    if resolved is not None:
        if isinstance(resolved, int) and not isinstance(resolved, bool):
            if abs(resolved) > _JS_SAFE_INT:
                return None
        return resolved
    if value == "[]":
        return []
    if re.fullmatch(r"\d+(?:[ \t]*\*[ \t]*\d+)+", value):
        product = 1
        for factor in re.split(r"[ \t]*\*[ \t]*", value):
            product *= int(factor)
        if abs(product) > _JS_SAFE_INT:
            return None
        return product
    if re.fullmatch(r"\d[\d_]*", value):
        number = int(value.replace("_", ""))
        if abs(number) > _JS_SAFE_INT:
            return None
        return number
    return None


def _normalize_seed_key(key_text: str) -> tuple[str, str | None]:
    """Map a property key shape to a comparable field name, or flag it.

    Returns ``(field, None)`` when the key names a real Settings field
    shape — a bare identifier, a quoted identifier, or a computed key whose
    inner expression is a string literal (``["retrieval_top_k"]`` resolves
    to ``retrieval_top_k`` and is therefore compared). Returns
    ``(raw_key, reason)`` when the shape cannot name a field at runtime:
    a computed key with a non-literal inner expression (``[SOME_NAME]`` —
    runtime name unknown) or any other unsupported shape. Nothing resolves
    under a key that comparison would silently exclude (round-7 R4).
    """
    if re.fullmatch(r"[A-Za-z_]\w*", key_text):
        return key_text, None
    if (
        len(key_text) >= 2
        and key_text[0] == key_text[-1]
        and key_text[0] in {'"', "'"}
    ):
        inner = key_text[1:-1]
        if re.fullmatch(r"[A-Za-z_]\w*", inner):
            return inner, None
        return key_text, "unsupported-key-shape"
    if key_text.startswith("[") and key_text.endswith("]"):
        inner = key_text[1:-1].strip()
        if (
            len(inner) >= 2
            and inner[0] == inner[-1]
            and inner[0] in {'"', "'"}
            and re.fullmatch(r"[A-Za-z_]\w*", inner[1:-1])
        ):
            return inner[1:-1], None
        return key_text, "computed-key"
    return key_text, "unsupported-key-shape"


def _seed_defaults_from_body(
    body: str, constants: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Enumerate a defaultFormData body fail-closed.

    Every indented line is accounted for: comment lines are skipped;
    ``key: value`` properties (any key shape) are resolved or flagged
    (``unresolvable-identifier`` / ``unrecognized-expression``); continuation
    lines of a multi-line value are folded into their property; any other
    indented line (spread, method shorthand, ...) is flagged
    ``unparsed-entry``. Returns ``(resolved, flagged)`` — the caller must
    compare or explicitly justify every flagged entry; nothing may be
    silently skipped while count thresholds still pass.
    """
    resolved: dict[str, Any] = {}
    flagged: dict[str, str] = {}

    def record(field: str, raw_value: str) -> None:
        value = _resolve_seed_value(raw_value, constants)
        if value is None:
            resolved.pop(field, None)
            token = raw_value.strip()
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

    pending_key: str | None = None
    pending_value = ""
    pending_depth = 0
    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        clean = _strip_line_comment(raw_line).rstrip()
        if not clean.strip():
            continue
        if pending_key is not None:
            piece = _strip_line_comment(stripped)
            pending_value += " " + piece
            pending_depth += _bracket_delta(piece)
            if pending_depth <= 0:
                record(pending_key, pending_value)
                pending_key = None
                pending_value = ""
            continue
        item = _SEED_PROPERTY.match(clean)
        if item is None:
            field = clean.strip().rstrip(",")
            resolved.pop(field, None)
            flagged[field] = "unparsed-entry"
            continue
        field, key_reason = _normalize_seed_key(item.group("key").strip())
        if key_reason is not None:
            resolved.pop(field, None)
            flagged[field] = key_reason
            continue
        value = item.group("value").strip()
        pending_depth = _bracket_delta(value)
        if pending_depth > 0:
            pending_key = field
            pending_value = value
            continue
        record(field, value)
    if pending_key is not None:
        # EOF with an unterminated multi-line value: surface it, never hide it.
        record(pending_key, pending_value)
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
    # All JS/TS extensions, not just .ts/.tsx: a production source in a
    # sibling extension must be scanned, not silently skipped (r2 UI-005).
    for pattern in ("*.ts", "*.tsx", "*.js", "*.jsx", "*.mts", "*.cts"):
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
        # Occurrence-driven pass (feedback F-012 / Stage B R3): every
        # ``formData.<field> ??`` occurrence is recorded as raw, the RHS is
        # cut from the line tail by depth (parenthesized expressions record
        # in full), and an occurrence that does not resolve fails the check
        # instead of vanishing from the comparison. Dot/optional-dot and
        # bracket-literal (incl. optional-bracket) spellings each carry a
        # shape (r2 UI-004 / Stage B R2).
        for shape in _INLINE_FALLBACK_SHAPES:
            for item in shape.finditer(source):
                field = item.group("field")
                line_end = source.find("\n", item.end())
                tail = (
                    source[item.end() :]
                    if line_end == -1
                    else source[item.end() : line_end]
                )
                rhs = _fallback_rhs(tail)
                raw.setdefault(field, []).append(relative)
                value = _resolve_literal(rhs, constants)
                if value is None:
                    raise AssertionError(
                        "inline component fallback not compared against Settings(): "
                        f"formData.{field} ?? {rhs} ({relative})"
                    )
                literals.setdefault(field, []).append((relative, value))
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
    resolved_values: dict[str, list[Any]] = {}
    for pattern in (_DECODE_STR_SHAPE, _DIRECT_STRING_SHAPE):
        for item in pattern.finditer(body):
            raw.setdefault(item.group("field"), []).append("useSettingsStore.ts")
    for pattern in (_DECODE_STR_FALLBACK, _DIRECT_STRING_FALLBACK):
        for item in pattern.finditer(body):
            value = _resolve_literal(item.group("value"), constants)
            if value is None:
                continue
            field = item.group("field")
            resolved_values.setdefault(field, []).append(value)
            fallbacks.setdefault(field, value)
    # Fail closed (feedback F-012): every raw occurrence must have been
    # compared, and all occurrences of one field must agree — setdefault
    # keeping only the first value used to hide a divergent later default.
    for field, paths in raw.items():
        values = resolved_values.get(field, [])
        if len(values) != len(paths):
            raise AssertionError(
                "string fallback occurrences not compared against Settings(): "
                f"{field} ({len(values)}/{len(paths)} resolved)"
            )
        if len(set(values)) > 1:
            raise AssertionError(
                f"conflicting string fallbacks for {field}: {values}"
            )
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
    # Every occurrence must resolve: one comparable literal must not mask a
    # second, non-comparable occurrence of the same field (feedback F-012).
    inline_unresolved = {
        field: len(paths) - len(inline_literals.get(field, []))
        for field, paths in inline_raw.items()
        if len(paths) != len(inline_literals.get(field, []))
    }
    assert not inline_unresolved, (
        "inline component fallback occurrences not compared: "
        f"{inline_unresolved}"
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

    # Demonstration (round-6 R4): a quoted key — valid TypeScript the bare-key
    # regex used to miss entirely — is enumerated and resolved, not skipped.
    quoted_resolved, quoted_flagged = _seed_defaults_from_body(
        '  "retrieval_top_k": 999,\n', {}
    )
    assert quoted_resolved == {"retrieval_top_k": 999}
    assert quoted_flagged == {}

    # Demonstration (round-6 R4): a valid-but-unsupported property shape
    # (spread entry) is flagged, never silently omitted from the scan.
    spread_resolved, spread_flagged = _seed_defaults_from_body(
        "  ...otherDefaults,\n", {}
    )
    assert spread_resolved == {}
    assert spread_flagged == {"...otherDefaults": "unparsed-entry"}

    # Demonstration (round-7 R4): a computed key with a string-literal inner
    # resolves to its ACTUAL property name and is compared — it must not sit
    # under the bracketed key that comparison would silently exclude.
    computed_resolved, computed_flagged = _seed_defaults_from_body(
        '  ["retrieval_top_k"]: 999,\n', {}
    )
    assert computed_resolved == {"retrieval_top_k": 999}
    assert computed_flagged == {}

    # Demonstration (round-7 R4): a computed key whose inner expression is
    # not a literal cannot name a field at runtime — flagged, not compared
    # under a phantom key.
    dynamic_resolved, dynamic_flagged = _seed_defaults_from_body(
        "  [SOME_NAME]: 1,\n", {}
    )
    assert dynamic_resolved == {}
    assert dynamic_flagged == {"[SOME_NAME]": "computed-key"}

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
