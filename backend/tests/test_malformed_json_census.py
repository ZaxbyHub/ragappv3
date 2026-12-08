"""Source-aware census for persisted SQLite JSON parser inputs.
Inspect SQL literals in production Python without pinning line numbers or
parser counts. Runtime tests exercise the behavior of individual readers.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

_CALL = re.compile(r"\b(json_extract|json_each)\s*\(", re.IGNORECASE)


def _sql_literals(source: str) -> list[str]:
    tree = ast.parse(source)
    parents = {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }
    candidates = (ast.Constant, ast.BinOp, ast.JoinedStr)

    def render(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = render(node.left), render(node.right)
            if left is not None or right is not None:
                placeholder = " __INTERPOLATED_SQL_VALUE__ "
                return (left if left is not None else placeholder) + (
                    right if right is not None else placeholder
                )
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                elif isinstance(value, ast.FormattedValue):
                    parts.append(" __INTERPOLATED_SQL_VALUE__ ")
            return "".join(parts)
        return None

    found = []
    for node in ast.walk(tree):
        if not isinstance(node, candidates):
            continue
        ancestor = parents.get(node)
        nested = False
        while ancestor is not None:
            if isinstance(ancestor, candidates):
                nested = True
                break
            ancestor = parents.get(ancestor)
        if nested:
            continue
        value = render(node)
        if value is not None and re.search(
            r"\b(?:SELECT|UPDATE|INSERT|DELETE)\b", value, re.I
        ):
            found.append(value)
    return found


def _call_arg(sql: str, match: re.Match[str]) -> tuple[str, int]:
    start, depth, quote = match.end(), 1, None
    i = start
    while i < len(sql):
        ch = sql[i]
        if quote:
            if ch == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return sql[start:i].strip(), i + 1
        elif ch == "," and depth == 1:
            return sql[start:i].strip(), i
        i += 1
    return sql[start:].strip(), len(sql)


def _regions(sql: str, predicate: str) -> list[tuple[str, int, int]]:
    regions = []
    pattern = re.compile(r"\bCASE\s+WHEN\s+" + predicate + r"\s+THEN\b", re.I)
    tokens = re.compile(r"\bCASE\b|\bEND\b|\bELSE\b", re.I)
    for match in pattern.finditer(sql):
        depth, end = 1, len(sql)
        for token in tokens.finditer(sql, match.end()):
            word = token.group(0).upper()
            if word == "CASE":
                depth += 1
            elif word == "END":
                depth -= 1
                if depth == 0:
                    end = token.start()
                    break
            elif word == "ELSE" and depth == 1:
                end = token.start()
                break
        regions.append((match.group(1).lower(), match.end(), end))
    return regions


def _is_inside_guard(sql: str, position: int, column: str) -> bool:
    return any(
        col == column.lower() and start <= position < end
        for col, start, end in _regions(sql, r"json_valid\s*\(\s*([\w.]+)\s*\)")
    )


def _has_safe_case_argument(argument: str, column: str) -> bool:
    pattern = (
        r"^\s*CASE\s+WHEN\s+json_valid\s*\(\s*"
        + re.escape(column)
        + r"\s*\)\s+THEN\s+"
        + re.escape(column)
        + r"(?:\s+ELSE\s+NULL)?\s+END\s*$"
    )
    return re.search(pattern, argument, re.I) is not None


def _source_column(expression: str, column: str) -> bool:
    return (
        re.search(
            r"(?<![\w.])(?:[\w]+\.)?" + re.escape(column) + r"\b", expression, re.I
        )
        is not None
    )


def _guarded_payload_call(sql: str, match: re.Match[str], argument: str) -> bool:
    column = re.search(r"(?:[\w]+\.)?payload_json", argument, re.I)
    if column and _has_safe_case_argument(argument, column.group(0)):
        return True
    direct = re.fullmatch(r"\s*((?:[\w]+\.)?payload_json)\s*", argument, re.I)
    if direct:
        return _is_inside_guard(sql, match.start(), direct.group(1))
    return False


def _object_typed_src_value_guard(sql: str, position: int) -> bool:
    regions = _regions(sql, r"([\w.]+)\s*=\s*'object'")
    return any(
        col == "src.type" and start <= position < end for col, start, end in regions
    )


def _violations(sql: str) -> list[str]:
    errors, calls = [], list(_CALL.finditer(sql))
    guarded_sources = [
        call
        for call in calls
        if call.group(1).lower() == "json_each"
        and _source_column(_call_arg(sql, call)[0], "sources")
        and re.search(r"\bcm\.sources\b", _call_arg(sql, call)[0], re.I)
    ]
    for match in calls:
        name = match.group(1).lower()
        argument, _ = _call_arg(sql, match)
        if name == "json_extract" and _source_column(argument, "payload_json"):
            if not _guarded_payload_call(sql, match, argument):
                errors.append("jobs.payload_json json_extract input is unguarded")
        elif name == "json_extract" and _source_column(argument, "src.value"):
            source_guarded = any(
                _has_safe_case_argument(_call_arg(sql, each)[0], "cm.sources")
                for each in guarded_sources
            )
            if not source_guarded or not _object_typed_src_value_guard(
                sql, match.start()
            ):
                errors.append(
                    "feedback src.value extraction lacks guarded source/object checks"
                )
        elif name == "json_each" and re.search(r"\bcm\.sources\b", argument, re.I):
            if not _has_safe_case_argument(argument, "cm.sources"):
                errors.append("chat_messages.sources json_each input is unguarded")
    return errors


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend" / "app").is_dir():
            return parent
    raise RuntimeError("test must be placed inside repository")


def _production_violations(root: Path) -> list[str]:
    app, errors = root / "backend" / "app", []
    for path in sorted(app.rglob("*.py")):
        try:
            sqls = _sql_literals(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeError) as exc:
            errors.append(f"{path}: could not inspect SQL literals: {exc}")
            continue
        for sql in sqls:
            errors.extend(
                f"{path.relative_to(root)}: {issue}" for issue in _violations(sql)
            )
    return errors


class TestMalformedJsonCensus(unittest.TestCase):
    def test_relevant_persisted_sql_inputs_are_guarded(self):
        self.assertEqual(_production_violations(_repo_root()), [])

    def test_positive_control_detects_new_unguarded_extract(self):
        self.assertEqual(
            len(_violations("SELECT json_extract(payload_json, '$.id') FROM jobs")), 1
        )

    def test_positive_control_rejects_parser_in_else_branch(self):
        sql = "SELECT CASE WHEN json_valid(payload_json) THEN NULL ELSE json_extract(payload_json, '$.id') END FROM jobs"
        self.assertEqual(len(_violations(sql)), 1)

    def test_accepts_qualified_alias_and_repeated_calls(self):
        sql = (
            "SELECT CASE WHEN json_valid(j.payload_json) THEN json_extract(j.payload_json, '$.a') END, "
            "CASE WHEN json_valid(j2.payload_json) THEN json_extract(j2.payload_json, '$.b') END FROM jobs j, jobs j2"
        )
        self.assertEqual(_violations(sql), [])

    def test_repeated_calls_are_checked_individually(self):
        sql = (
            "SELECT CASE WHEN json_valid(j.payload_json) THEN json_extract(j.payload_json, '$.a') END, "
            "json_extract(j.payload_json, '$.b') FROM jobs j"
        )
        self.assertEqual(len(_violations(sql)), 1)

    def test_accepts_fstring_sql_and_finds_unprotected_payload_call(self):
        sqls = _sql_literals(
            "query = f\"SELECT json_extract(j.payload_json, '$.id') FROM {table}\""
        )
        self.assertEqual(len(sqls), 1)
        self.assertEqual(len(_violations(sqls[0])), 1)

    def test_rejects_case_argument_returning_unvalidated_expression(self):
        sql = "SELECT json_extract(CASE WHEN json_valid(payload_json) THEN other_json END, '$.x') FROM jobs"
        self.assertEqual(len(_violations(sql)), 1)

    def test_accepts_guarded_json_each_and_object_typed_source_value(self):
        sql = (
            "SELECT CASE WHEN src.type = 'object' THEN json_extract(src.value, '$.file_id') END "
            "FROM chat_messages cm JOIN json_each(CASE WHEN json_valid(cm.sources) "
            "THEN cm.sources END) src"
        )
        self.assertEqual(_violations(sql), [])

    def test_sees_sql_concatenated_with_placeholders(self):
        sqls = _sql_literals(
            "query = (\"SELECT json_extract(j.payload_json, '$.id') FROM jobs j WHERE id IN (\" "
            '+ placeholders + ")")'
        )
        self.assertEqual(len(sqls), 1)
        self.assertEqual(len(_violations(sqls[0])), 1)
