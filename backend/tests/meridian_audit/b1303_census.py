"""Occurrence-by-occurrence census of persisted-column JSON parser inputs.

DISCOVERY keeps every occurrence it can reach.  An AST walk collects every
statically recoverable string expression in the module - a literal, an
f-string, a concatenation, a name bound to such a shape in a scope the
census can read, a ``''.join([...])`` list, an augmented assignment of such
a shape - as its own candidate, with its source span (file, line, column)
and its enclosing function, so among the admitted shapes no assignment can
overwrite another branch and no branch is lost.  Every character of a
resolved statement maps
back to the literal it came from, so an occurrence keeps its source
location.  Both inventories scan the MASKED text, so a call inside a
comment or inside the SQL's own quoted text is not an executable site.

RECONCILIATION does not share that front end.  An independent lexical scan
of the same file finds the JSON-function call sites by line, so a site one
side sees and the other misses is a difference that fails the check.

DISPOSITION is mechanical.  The WHOLE argument must be one bound parameter or
one literal for the occurrence to be not applicable - a composite expression
that begins with one is not.  The WHOLE argument must be the canonical guard
shape - ``CASE WHEN json_valid(X) THEN X END``, or that shape with an ELSE
whose operand is exactly ``NULL`` or a string literal whose text is
well-formed JSON - for the occurrence to be guarded; so must a call inside
the THEN branch of a CASE branch whose WHEN condition is exactly
``json_valid(<the same column>)``, where no other branch of that CASE reads
the column.  A call inside a CHECK clause whose WHOLE predicate is exactly
``json_valid(<column>)`` or ``json_type(<column>) = '<literal>'`` for the
same column is guarded by the same-statement CHECK guarantee.  A NAMED
EXCEPTION is exempt; it names the PLACE of a reviewed occurrence - the
file, the IDENTITY of the outermost enclosing function, the column and
the call - and the statement that sits there, so a statement that moves
inside its function keeps its exception, two distinct outermost functions
with the same bare name are two different places, and a statement that is
not the reviewed one is reported again as stale, except in two accepted
limits of the place (a move into or out of a nested function of the same
outermost function, and the positional ordinal that separates
same-named definitions; see ``NAMED_EXCEPTIONS``); everything else the
census reaches is a violation or unresolved.  An
argument the census cannot classify is unresolved, and an unresolved site
fails the check with a diagnostic.

WHAT THIS DOES NOT ESTABLISH.  The census reads the source shapes listed
above and nothing else.  It does not read a statement whose text is produced
at run time by a transformation of a literal, by tuple unpacking, by a
``match``/``case`` rebinding, by a conditional ``+=``, by an unshadowed
comprehension target or by a conditional expression: each of those
constructs assembles SQL that never reaches a disposition, so the census
neither reports nor clears it.  Those six classes are recorded as KNOWN BLIND
controls in ``test_b1303.py``: each one executes and raises SQLite's
``malformed JSON`` while the census reports exactly what it reports today,
so a change that makes the census see one of them fails a control and the
stated residual must be updated with it.  The census enumerates tracked
Python modules under ``backend/app`` (or the on-disk Python files when git
metadata is unavailable); it does not enumerate consumers within those
modules, so an occurrence it cannot reach is invisible, and no tree-wide
bound is installed.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from tokenize import open as open_python_source

READERS = ("json_extract", "json_each", "json_type", "json_array_length", "json_tree")
WRITERS = ("json_set", "json_insert", "json_replace", "json_remove", "json_patch")
JSON_FUNCTIONS = READERS + WRITERS + ("json",)

_CALL_RE = re.compile(
    r"\b(json_extract|json_each|json_type|json_array_length|json_tree|json_set|json_insert|"
    r"json_replace|json_remove|json_patch|json)\s*\(",
    re.IGNORECASE,
)
_SQL_RE = re.compile(
    r"\b(select|insert|update|delete|create|drop|alter|replace|with|pragma|vacuum|from|where|join|"
    r"into|values|table|index|exists|case|like|between|order|group|having|limit|offset|union|"
    r"distinct|cast|check|default|primary|unique|references|returning|null)\b",
    re.IGNORECASE,
)
_PLACEHOLDER = "__INTERPOLATED_SQL_VALUE__"
_SEVERITY = {"violation": 3, "unresolved": 2, "guarded": 1, "not-applicable": 0}
_IDENT_START = re.compile(r"[A-Za-z_]")
_IDENT_BODY = re.compile(r"[A-Za-z0-9_$]")
_KEYWORDS = frozenset(
    "and as by case check create cross default delete do drop else end except exists from full "
    "group having if in index inner insert into is join key left like limit not null offset on or "
    "order outer primary references replace returning right select set table then union unique "
    "update using values when where with".split()
)


@dataclass
class Candidate:
    """One statically resolved string expression of a module.

    ``text`` is the SQL text the expression carries: the raw contents of the
    literals it holds, concatenated the way Python concatenates them, so a
    statement that is assembled from several adjacent literals - or from a
    module-level constant, or from a ``''.join([...])`` list - is read as
    one statement.  ``pieces`` maps every character range of that text back to
    the literal it came from, so an occurrence keeps its source location.
    ``function`` is the bare name of the outermost enclosing function;
    ``function_key`` is the IDENTITY that function has in a named-exception
    place (see ``exception_key``).
    """

    file: str
    function: str
    span_start: int
    span_end: int
    text: str
    pieces: list
    diagnostics: list = field(default_factory=list)
    function_key: str = ""


@dataclass
class Site:
    """One JSON-function call site.

    ``function`` is the bare name of the outermost enclosing function -
    what the failure messages read.  ``function_key`` is the identity the
    named-exception place is keyed by: the qualified name of that
    function, with an ordinal where one file defines the same qualified
    name more than once (see ``exception_key``).
    """

    file: str
    function: str
    line: int
    column: int
    call: str
    text: str
    offset: int
    function_key: str = ""


@dataclass
class Disposition:
    """What a call site means."""

    site: Site
    kind: str
    reason: str


@dataclass
class Context:
    """The named exceptions and nothing else.

    Every entry is keyed by the PLACE of a reviewed occurrence and by the
    statement it names: ``(file, function, column, call, digest)`` maps to
    ``{count, reason}``.  The function part of the place is the IDENTITY
    of the outermost enclosing function - its qualified name (the
    enclosing class chain joined with ``.`` before the function name),
    with an ordinal in document order where one file defines that
    qualified name more than once - never the bare name, so two distinct
    outermost functions with one name are two places.  The place carries
    no line, so a statement that moves inside its function keeps its
    exception; the digest is the reviewed statement's, so an edit of it
    does not; the count is how many times that statement must occur in
    that function, so a duplicate of it does not either.
    """

    exceptions: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Masking: string literals, quoted identifiers and comments are blanked, so
# guard-like text inside them is not SQL structure.
# ---------------------------------------------------------------------------


def _blank_range(out: list, start: int, end: int) -> None:
    for j in range(start, end):
        if out[j] != "\n":
            out[j] = " "


def _blank_quoted(sql: str, out: list, start: int, quote: str) -> int:
    n, i = len(sql), start + 1
    while i < n:
        if sql[i] == quote:
            if i + 1 < n and sql[i + 1] == quote:
                _blank_range(out, i, i + 2)
                i += 2
                continue
            return i + 1
        _blank_range(out, i, i + 1)
        i += 1
    return i


def mask_sql(sql: str) -> str:
    """The SQL with literal contents, quoted identifiers and comments blanked."""
    out, n, i = list(sql), len(sql), 0
    while i < n:
        ch = sql[i]
        if ch in "'\"":
            i = _blank_quoted(sql, out, i, ch)
        elif ch == "[":
            end = sql.find("]", i + 1)
            end = n if end == -1 else end
            _blank_range(out, i + 1, end)
            i = end + 1
        elif ch == "`":
            end = sql.find("`", i + 1)
            end = n if end == -1 else end
            _blank_range(out, i + 1, end)
            i = end + 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            end = n if end == -1 else end
            _blank_range(out, i, end)
            i = end
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
            _blank_range(out, i, end)
            i = end
        else:
            i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------


@dataclass
class Token:
    """One SQL token of the masked statement."""

    kind: str
    text: str
    value: str
    start: int
    end: int


def tokenize(masked: str, raw: str) -> list:
    """Tokens of the masked statement; a string literal carries its raw value."""
    tokens: list = []
    i, n = 0, len(masked)
    while i < n:
        ch = masked[i]
        if ch == "'":
            j = masked.find(ch, i + 1)
            j = n if j == -1 else j
            value = raw[i + 1 : j].replace("''", "'")
            tokens.append(Token("string", masked[i : j + 1], value, i, j + 1))
            i = j + 1
        elif ch == '"':
            j = masked.find(ch, i + 1)
            j = n if j == -1 else j
            tokens.append(Token("ident", masked[i : j + 1], raw[i + 1 : j].replace('""', '"'), i, j + 1))
            i = j + 1
        elif ch in "[`":
            close = {"[": "]", "`": "`"}[ch]
            j = masked.find(close, i + 1)
            j = n if j == -1 else j
            tokens.append(Token("ident", masked[i : j + 1], raw[i + 1 : j], i, j + 1))
            i = j + 1
        elif ch == "?":
            j = i + 1
            while j < n and masked[j].isdigit():
                j += 1
            tokens.append(Token("param", masked[i:j], masked[i:j], i, j))
            i = j
        elif ch in ":@$" and i + 1 < n and _IDENT_BODY.match(masked[i + 1]):
            j = i + 1
            while j < n and _IDENT_BODY.match(masked[j]):
                j += 1
            tokens.append(Token("param", masked[i:j], masked[i:j], i, j))
            i = j
        elif ch.isdigit():
            j = i
            while j < n and (masked[j].isdigit() or masked[j] in "._"):
                j += 1
            tokens.append(Token("number", masked[i:j], masked[i:j], i, j))
            i = j
        elif _IDENT_START.match(ch):
            j = i
            while j < n and _IDENT_BODY.match(masked[j]):
                j += 1
            text = masked[i:j]
            while j + 1 < n and masked[j] == "." and _IDENT_START.match(masked[j + 1]):
                k = j + 1
                while k < n and _IDENT_BODY.match(masked[k]):
                    k += 1
                text = masked[i:k]
                j = k
            if text == _PLACEHOLDER:
                kind = "placeholder"
            elif text.lower() in _KEYWORDS:
                kind = "keyword"
            else:
                kind = "ident"
            tokens.append(Token(kind, text, text, i, j))
            i = j
        elif ch.isspace():
            i += 1
        else:
            tokens.append(Token("punct", ch, ch, i, i + 1))
            i += 1
    return tokens


def call_sites(tokens: list) -> list:
    """Every JSON-function call in the token stream."""
    sites = []
    for index, token in enumerate(tokens):
        if token.kind not in ("ident", "keyword") or token.text.lower() not in JSON_FUNCTIONS:
            continue
        if index + 1 >= len(tokens) or tokens[index + 1].text != "(":
            continue
        sites.append((index, token.text.lower()))
    return sites


def argument_span(tokens: list, index: int) -> tuple:
    """(first, last) token index of the call's first argument."""
    depth, start, end = 0, None, None
    for i in range(index + 1, len(tokens)):
        text = tokens[i].text
        if tokens[i].kind == "punct":
            if text == "(":
                depth += 1
                if depth == 1 and start is None:
                    start = i + 1
            elif text == ")":
                depth -= 1
                if depth == 0:
                    if start is None:
                        return (-1, -1)
                    return (start, end if end is not None else i - 1)
            elif text == "," and depth == 1 and start is not None and end is None:
                end = i - 1
    return (start, end if end is not None else (start - 1 if start is not None else -1))


# ---------------------------------------------------------------------------
# Discovery: every statically recoverable string expression of the module,
# each occurrence on its own.
# ---------------------------------------------------------------------------


def scan_literals(source: str) -> list:
    """Every Python string literal of the source, found by a raw-text scan."""
    return _scan_literals(source)


def line_starts(source: str) -> list:
    """The character offset of every line start of the source."""
    return _line_starts(source)


def _nested(node, parents) -> bool:
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            return True
        cur = parents.get(cur)
    return False


def _outermost_functions(tree, parents) -> dict:
    names: dict = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        chain, cur = [], node
        while cur in parents:
            cur = parents[cur]
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                chain.append(cur.name)
        names[id(node)] = chain[-1] if chain else node.name
    return names


def _class_chain(node, parents) -> list:
    """The classes ``node`` is defined in, outermost first."""
    chain, cur = [], node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, ast.ClassDef):
            chain.append(cur.name)
    chain.reverse()
    return chain


def _outermost_function_keys(tree, parents) -> dict:
    """The IDENTITY of the outermost function of every function node.

    The value is the qualified name of the OUTERMOST enclosing function -
    its enclosing class chain joined with ``.`` before its own name - so
    the same method name on two classes of one file, or one name defined
    twice at module level, are two identities and never one.  Where one
    file gives the same qualified name to two or more outermost
    definitions, an ordinal in document order separates them: the order
    the definitions appear in the file, never their line numbers, so a
    line shift above them changes nothing.
    """
    outer_of: dict = {}
    outer_nodes: dict = {}
    qualified: dict = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        cur, outer = node, node
        while cur in parents:
            cur = parents[cur]
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                outer = cur
        outer_of[id(node)] = id(outer)
        outer_nodes[id(outer)] = outer
        if id(outer) not in qualified:
            qualified[id(outer)] = ".".join(_class_chain(outer, parents) + [outer.name])
    by_name: dict = {}
    for outer_id, name in qualified.items():
        by_name.setdefault(name, []).append(outer_id)
    ordinal: dict = {}
    for group in by_name.values():
        if len(group) < 2:
            continue
        ordered = sorted(
            group,
            key=lambda outer_id: (
                outer_nodes[outer_id].lineno,
                outer_nodes[outer_id].col_offset,
            ),
        )
        for position, outer_id in enumerate(ordered, start=1):
            ordinal[outer_id] = position
    keys: dict = {}
    for node_id, outer_id in outer_of.items():
        name = qualified[outer_id]
        keys[node_id] = name if outer_id not in ordinal else f"{name}#{ordinal[outer_id]}"
    return keys


def _scope_of(node, fn_names, parents) -> str:
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return fn_names.get(id(cur), cur.name)
    return ""


def _scope_key_of(node, fn_keys, parents) -> str:
    """The identity of the outermost enclosing function of a node, or ``""``."""
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return fn_keys.get(id(cur), "")
    return ""


def _line_starts(source: str) -> list:
    """The character offset of every line start."""
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def _offset_of(source: str, starts: list, line: int, column: int) -> int:
    """The character offset of an AST (line, column) pair.

    ``ast`` reports the column in UTF-8 bytes while the source is a string,
    so the byte column is converted to a character column first.
    """
    text = source.splitlines(keepends=True)[line - 1]
    head = text.encode("utf-8")[:column].decode("utf-8", "ignore")
    return starts[line - 1] + len(head)


def _position(source: str, starts: list, offset: int) -> tuple:
    """The (line, column) of a character offset."""
    line = bisect.bisect_right(starts, offset) - 1
    return line + 1, offset - starts[line] + 1


def _docstring_ids(tree) -> set:
    """The ids of the docstring constants of a module."""
    ids: set = set()
    owners = [tree] + [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    for owner in owners:
        body = getattr(owner, "body", None)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            ids.add(id(body[0].value))
    return ids


def _span(node, source: str, starts: list) -> tuple:
    """The raw source range of an AST node."""
    return (
        _offset_of(source, starts, node.lineno, node.col_offset),
        _offset_of(source, starts, node.end_lineno, node.end_col_offset),
    )


def _literal_pieces(source: str, literals: list, span_start: int, span_end: int) -> list:
    """The literal pieces of a source range, in source order."""
    return [
        (source[lit.content_start : lit.content_end], lit.content_start)
        for lit in literals
        if not lit.docstring and span_start <= lit.span_start and lit.span_end <= span_end
    ]


def _assemble(parts: list) -> tuple:
    """(text, pieces) of a list of literal chunks."""
    text = ""
    pieces = []
    for chunk, source_offset in parts:
        pieces.append((len(text), len(chunk), source_offset))
        text += chunk
    return text, pieces


def _concat(left: tuple, right: tuple, separator: str = "") -> tuple:
    """(text, pieces) of two resolved expressions joined together."""
    text = left[0] + separator + right[0]
    pieces = list(left[1])
    offset = len(left[0]) + len(separator)
    for start, length, source_offset in right[1]:
        pieces.append((start + offset, length, source_offset))
    return text, pieces


class _Ambiguous(Exception):
    """A statically visible binding the census cannot choose between."""


def _scope_chain(node, parents) -> list:
    """The scope nodes around a node, innermost first (the module last).

    A comprehension is a scope of its own: its targets shadow the names of
    the scopes around it.  A class body is a scope of its own, but a method
    does not close over it - Python resolves a name in a method against the
    module and the enclosing functions, never against the class namespace.
    """
    chain = []
    cur = parents.get(node)
    in_function = False
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            chain.append(cur)
            in_function = True
        elif isinstance(cur, ast.ClassDef):
            if not in_function:
                chain.append(cur)
        elif isinstance(cur, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            chain.append(cur)
        elif isinstance(cur, ast.Module):
            chain.append(cur)
        cur = parents.get(cur)
    return chain


def _block_of(node, parents) -> tuple:
    """The identity of the block a statement sits in.

    The branches of an if/else, of a try and of a loop are blocks of their
    own: a name bound in one branch and in another is not decided by the
    source.
    """
    cur = node
    while True:
        parent = parents.get(cur)
        if parent is None:
            return (id(parents), 0)
        if isinstance(
            parent,
            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            return (id(parent), 0)
        if isinstance(
            parent,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.With,
                ast.AsyncWith,
                ast.Try,
                ast.ExceptHandler,
            ),
        ):
            for name in ("body", "orelse", "finalbody", "handlers"):
                branch = getattr(parent, name, None)
                if isinstance(branch, list):
                    for index, statement in enumerate(branch):
                        if statement is cur:
                            return (id(parent), (name, index))
                elif branch is cur:
                    return (id(parent), (name, id(cur)))
            return (id(parent), ("body", 0))
        cur = parent


def _comprehension_targets(target) -> list:
    """The names a comprehension target binds."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out = []
        for element in target.elts:
            out.extend(_comprehension_targets(element))
        return out
    return []


def _scope_bindings(tree, parents) -> tuple:
    """(bindings, parameters) of every scope of a module.

    ``bindings`` maps a scope's id to the names it binds, each to the
    assignments of that name in source order; ``parameters`` maps a scope's
    id to the names its parameters shadow.
    """
    bindings: dict = {}
    parameters: dict = {}

    def owner(node):
        chain = _scope_chain(node, parents)
        return chain[0] if chain else tree

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = parameters.setdefault(id(node), set())
            args = node.args
            for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
                names.add(arg.arg)
            if args.vararg:
                names.add(args.vararg.arg)
            if args.kwarg:
                names.add(args.kwarg.arg)
        elif isinstance(node, ast.Assign):
            table = bindings.setdefault(id(owner(node)), {})
            for target in node.targets:
                if isinstance(target, ast.Name):
                    table.setdefault(target.id, []).append(
                        (node.lineno, _block_of(node, parents), "assign", node.value)
                    )
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            table = bindings.setdefault(id(owner(node)), {})
            table.setdefault(node.target.id, []).append(
                (node.lineno, _block_of(node, parents), "assign", node.value)
            )
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            table = bindings.setdefault(id(owner(node)), {})
            table.setdefault(node.target.id, []).append(
                (node.lineno, _block_of(node, parents), "aug", node.value)
            )
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            table = bindings.setdefault(id(node), {})
            for generator in node.generators:
                for name in _comprehension_targets(generator.target):
                    table.setdefault(name, []).append(
                        (generator.target.lineno, _block_of(node, parents), "target", None)
                    )
    return bindings, parameters





class _Resolver:
    """The statically recoverable string expressions of one module."""

    def __init__(self, source: str, literals: list) -> None:
        self.source = source
        self.literals = literals
        self.starts = _line_starts(source)
        self.tree = ast.parse(source)
        self.parents = {
            child: node for node in ast.walk(self.tree) for child in ast.iter_child_nodes(node)
        }
        self.bindings, self.parameters = _scope_bindings(self.tree, self.parents)
        self._active: set = set()

    def chain(self, node) -> list:
        """The scope chain of a node."""
        return _scope_chain(node, self.parents)

    def resolve(self, node, chain: list, depth: int = 0):
        """(text, pieces) of a statically recoverable string expression.

        A literal, an f-string, a concatenation, a name bound to a string
        expression in the scope that uses it and a ``''.join([...])`` list
        are recoverable; anything else is not, and the census does not
        pretend it is.
        """
        if node is None or depth > 8:
            return None
        marker = id(node)
        if marker in self._active:
            return None
        self._active.add(marker)
        try:
            return self._resolve(node, chain, depth)
        finally:
            self._active.discard(marker)

    def _resolve(self, node, chain: list, depth: int):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            parts = self._literal_parts(node)
            return _assemble(parts) if parts else None
        if isinstance(node, ast.JoinedStr):
            parts = self._literal_parts(node)
            return _assemble(parts) if parts else None
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Add):
                left = self.resolve(node.left, chain, depth + 1)
                right = self.resolve(node.right, chain, depth + 1)
                if left is None and right is None:
                    return None
                if left is None:
                    return right
                if right is None:
                    return left
                return _concat(left, right)
            if isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant):
                if isinstance(node.left.value, str):
                    return self.resolve(node.left, chain, depth + 1)
            return None
        if isinstance(node, ast.Name):
            return self._resolve_name(node, chain, depth)
        if isinstance(node, ast.AugAssign):
            return self._resolve_augassign(node, chain, depth)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "join" and node.args:
                return self._resolve_join(node, chain, depth)
        return None

    def _literal_parts(self, node) -> list:
        span_start, span_end = _span(node, self.source, self.starts)
        return _literal_pieces(self.source, self.literals, span_start, span_end)

    def _resolve_name(self, node, chain: list, depth: int):
        """The resolved text of a name, looked up in its scope chain.

        A name is resolved in the scope that uses it: the innermost scope
        that binds it wins, a parameter shadows the scopes outside it, and
        the binding in force at the use is the one that counts.  A binding
        the census cannot choose between - two branches of the same name -
        and a comprehension target that hides a binding around it are
        reported, not resolved to one convenient reading.
        """
        for position, scope in enumerate(chain):
            scope_id = id(scope)
            if node.id in self.parameters.get(scope_id, ()):
                return None
            entries = self.bindings.get(scope_id, {}).get(node.id)
            if not entries:
                continue
            chosen, competing = self._binding_in_force(entries, node.lineno)
            if competing:
                if self._string_binding(chosen, entries, depth):
                    raise _Ambiguous(
                        "the name is bound in more than one block"
                    )
                return None
            if chosen[2] == "target":
                if self._string_outside(node.id, chain[position + 1:], depth):
                    raise _Ambiguous(
                        "a comprehension target hides a binding around it"
                    )
                return None
            return self._resolve_entry(chosen, entries, depth)
        return None

    def _string_binding(self, entries: list, all_entries: list, depth: int) -> bool:
        """True when one of the competing bindings carries a JSON call.

        The census reports a name it cannot choose between only when the
        choice decides a consumer: a binding that carries a JSON call.  A
        name rebound between two SQL fragments that carry none is not a
        consumer either way.
        """
        for entry in entries:
            try:
                resolved = self._resolve_entry(entry, all_entries, depth + 1)
            except _Ambiguous:
                continue
            if resolved is not None and _CALL_RE.search(resolved[0]):
                return True
        return False

    def _string_outside(self, name: str, scopes: list, depth: int) -> bool:
        """True when a scope around this one binds the name to a consumer."""
        for scope in scopes:
            entries = self.bindings.get(id(scope), {}).get(name)
            if not entries:
                continue
            if self._string_binding(entries, entries, depth):
                return True
        return False

    def _bound_outside(self, name: str, scopes: list) -> bool:
        """True when a scope around this one binds the name."""
        for scope in scopes:
            if name in self.bindings.get(id(scope), {}):
                return True
        return False

    def _binding_in_force(self, entries: list, lineno: int):
        """The binding of a name that is in force at a line.

        Two bindings of the same name in different blocks - the branches of
        an if/else - leave the value at the use undecided: the census
        reports the construction instead of choosing one branch.
        """
        in_force = [entry for entry in entries if entry[0] <= lineno]
        if not in_force:
            in_force = [entries[0]]
        blocks = {entry[1] for entry in in_force}
        if len(blocks) > 1:
            return in_force, True
        return in_force[-1], False

    def _resolve_entry(self, entry, entries: list, depth: int):
        """The resolved text of one binding."""
        if depth > 8:
            return None
        lineno, _block, kind, value = entry
        if kind == "assign":
            return self.resolve(value, self.chain(value), depth + 1)
        # an augmented assignment: the value is the previous one plus this
        previous = [item for item in entries if item[0] < lineno]
        if not previous:
            return None
        chosen, competing = self._binding_in_force(previous, lineno)
        if competing:
            return None
        left = self._resolve_entry(chosen, entries, depth + 1)
        right = self.resolve(value, self.chain(value), depth + 1)
        if left is None or right is None:
            return None
        return _concat(left, right)

    def _resolve_augassign(self, node, chain: list, depth: int):
        """The resolved text of an augmented assignment: ``sql += fragment``."""
        if not chain or not isinstance(node.target, ast.Name):
            return None
        entries = self.bindings.get(id(chain[0]), {}).get(node.target.id)
        if not entries:
            return None
        entry, competing = self._binding_in_force(entries, node.lineno)
        if competing:
            return None
        return self._resolve_entry(entry, entries, depth)

    def _resolve_join(self, node, chain: list, depth: int):
        """The resolved text of a ``''.join([...])`` assembly.

        The separator is a string expression of its own, so its characters
        are mapped to its literal exactly like the elements' are.
        """
        elements = node.args[0]
        if not isinstance(elements, (ast.List, ast.Tuple)):
            return None
        separator = self.resolve(node.func.value, chain, depth + 1)
        if separator is None:
            return None
        parts = []
        for element in elements.elts:
            resolved = self.resolve(element, chain, depth + 1)
            if resolved is None:
                return None
            parts.append(resolved)
        sep_text = separator[0]
        text = sep_text.join(part[0] for part in parts)
        pieces = []
        offset = 0
        for index, part in enumerate(parts):
            if index:
                for start, length, source_offset in separator[1]:
                    pieces.append((start + offset, length, source_offset))
                offset += len(sep_text)
            for start, length, source_offset in part[1]:
                pieces.append((start + offset, length, source_offset))
            offset += len(part[0])
        return text, pieces


def _visible_assembly(node) -> bool:
    """True for a statically visible SQL assembly the census must resolve.

    A ``''.join([...])`` list of literals is visible in the source: the
    census recovers its text or, when the part it can read is SQL-bearing,
    reports a blocking diagnostic.  A list the source builds at run time is
    not visible and stays outside the census, as the disclosed limitation
    says.
    """
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "join" and node.args:
            return isinstance(node.args[0], (ast.List, ast.Tuple))
    return False


def _partial_join_text(node, resolver, chain: list) -> str:
    """The text of the resolvable part of a join assembly.

    It tells a SQL assembly the census cannot read from a join that builds
    something else - a hash preimage, a log line, a piece of markup.
    """
    elements = node.args[0]
    if not isinstance(elements, (ast.List, ast.Tuple)):
        return ""
    separator = resolver.resolve(node.func.value, chain, 1)
    sep_text = separator[0] if separator is not None else ""
    chunks = []
    for element in elements.elts:
        resolved = resolver.resolve(element, chain, 1)
        chunks.append(resolved[0] if resolved is not None else "")
    return sep_text.join(chunks)


def _drop_consumed(candidates: list) -> list:
    """Drop the fragments that a statically visible SQL assembly consumes.

    A fragment whose own text carries no SQL keyword is not a statement of
    its own: the assembly that holds it is the statement, and the occurrence
    is judged there.  Keeping both would report the occurrence twice and
    leave the two inventories unable to pair it one-to-one.
    """
    sql_bearing = [
        cand for cand in candidates if cand.text and _SQL_RE.search(mask_sql(cand.text))
    ]
    consumed = set()
    for cand in candidates:
        if not cand.pieces or _SQL_RE.search(mask_sql(cand.text)):
            continue
        offsets = {source_offset for _start, _length, source_offset in cand.pieces}
        for other in sql_bearing:
            if other is cand:
                continue
            other_offsets = {source_offset for _start, _length, source_offset in other.pieces}
            if offsets & other_offsets:
                consumed.add(id(cand))
                break
    return [cand for cand in candidates if id(cand) not in consumed]


def candidates(file_rel: str, source: str, literals: list) -> list:
    """Every statically recoverable string expression of the module.

    The walk is branch-independent: every expression carries its own span
    and its own pieces, so an assignment in one branch does not remove the
    candidates of another branch - the census may still be unable to decide
    between two of them, and it says so instead of choosing one.  A statically visible assembly the census
    cannot resolve, and a resolved statement that holds a call no literal
    accounts for, are reported as blocking diagnostics.
    """
    resolver = _Resolver(source, literals)
    tree = resolver.tree
    parents = resolver.parents
    fn_names = _outermost_functions(tree, parents)
    fn_keys = _outermost_function_keys(tree, parents)
    docstrings = _docstring_ids(tree)
    starts = resolver.starts
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Attribute) and node.func.attr == "join"):
                continue
            if not node.args or not isinstance(node.args[0], (ast.List, ast.Tuple)):
                # not a statically visible assembly
                continue
        elif not isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.AugAssign)):
            continue
        if isinstance(node, ast.Constant) and not isinstance(node.value, str):
            continue
        if id(node) in docstrings:
            continue
        if _nested(node, parents):
            continue
        span_start, span_end = _span(node, source, starts)
        ambiguous = ""
        try:
            resolved = resolver.resolve(node, resolver.chain(node))
        except _Ambiguous as exc:
            resolved = None
            ambiguous = str(exc)
        cand = Candidate(
            file_rel,
            _scope_of(node, fn_names, parents),
            span_start,
            span_end,
            resolved[0] if resolved is not None else "",
            resolved[1] if resolved is not None else [],
            function_key=_scope_key_of(node, fn_keys, parents),
        )
        if resolved is None:
            if ambiguous:
                cand.diagnostics.append(
                    f"a statically visible binding could not be read: {ambiguous}"
                )
            elif _visible_assembly(node):
                partial = _partial_join_text(node, resolver, resolver.chain(node))
                if _SQL_RE.search(mask_sql(partial)):
                    cand.diagnostics.append(
                        "a statically visible SQL assembly could not be resolved"
                    )
        else:
            for match in _CALL_RE.finditer(mask_sql(cand.text)):
                if _source_offset(cand, match.start()) is None:
                    cand.diagnostics.append(
                        f"the resolved statement holds a {match.group(1).lower()} call"
                        " that no literal accounts for"
                    )
        out.append(cand)
    return _drop_consumed(out)


def _source_offset(candidate: Candidate, offset: int):
    """The source offset of a character of the resolved text."""
    for start, length, source_offset in candidate.pieces:
        if start <= offset < start + length:
            return source_offset + (offset - start)
    return None


def sites_of(candidate: Candidate, source: str, starts: list) -> list:
    """The JSON-function call sites of one resolved expression.

    The MASKED text is scanned, so a JSON-looking text inside the SQL's own
    quoted text or inside a SQL comment is not a call site.
    """
    masked = mask_sql(candidate.text)
    out = []
    for match in _CALL_RE.finditer(masked):
        offset = match.start()
        source_offset = _source_offset(candidate, offset)
        if source_offset is None:
            continue
        line, column = _position(source, starts, source_offset)
        out.append(
            Site(
                candidate.file,
                candidate.function,
                line,
                column,
                match.group(1).lower(),
                candidate.text,
                offset,
                candidate.function_key,
            )
        )
    return out


# ---------------------------------------------------------------------------
# The independent inventory: a lexical scan of the raw file.
# ---------------------------------------------------------------------------


class Literal:
    """One Python string literal, found without the AST."""

    __slots__ = ("span_start", "span_end", "content_start", "content_end", "docstring")

    def __init__(self, span_start, span_end, content_start, content_end, docstring):
        self.span_start = span_start
        self.span_end = span_end
        self.content_start = content_start
        self.content_end = content_end
        self.docstring = docstring


_LITERAL_RE = re.compile(r"(?:[rRbBuUfF]{0,3})(\"\"\"|'''|\"|')")
_DEF_HEADER_RE = re.compile(r"^(?:async\s+)?(?:def|class)\b.*:\s*(?:#.*)?$")


def _scan_literals(source: str) -> list:
    """Every Python string literal of the source, found by a raw-text scan.

    The scan knows nothing about the AST: it walks the text, skips comments
    and records the literals with their spans.  A literal is a docstring when
    it is the first statement of a module, a class or a function body, which
    the scan recognizes lexically: the literal opens a logical line, the
    previous code line opens a ``def``/``class`` block (or the literal is the
    first one of the file) and nothing but a comment follows it.
    """
    code = []
    for line in source.splitlines():
        stripped = line.strip()
        code.append("" if not stripped or stripped.startswith("#") else stripped)
    out = []
    i, n = 0, len(source)
    line_no = 0
    line_start = 0
    while i < n:
        ch = source[i]
        if ch == "\n":
            line_no += 1
            i += 1
            line_start = i
            continue
        if ch in " \t\r":
            i += 1
            continue
        if ch == "#":
            end = source.find("\n", i)
            i = n if end == -1 else end
            continue
        match = _LITERAL_RE.match(source, i)
        if not match:
            i += 1
            continue
        quote = match.end()
        delim = match.group(1)
        close = quote
        while close < n:
            if source[close] == "\\":
                close += 2
                continue
            if source.startswith(delim, close):
                break
            close += 1
        if close >= n:
            content_end = span_end = n
        else:
            content_end = close
            span_end = close + len(delim)
        content_start = quote
        opens = source[line_start:i].strip() == ""
        newline = source.find("\n", span_end)
        tail = source[span_end : n if newline == -1 else newline]
        alone = tail.strip() == "" or tail.strip().startswith("#")
        previous = ""
        for back in range(line_no - 1, -1, -1):
            if code[back]:
                previous = code[back]
                break
        if "#" in previous:
            previous = previous.split("#", 1)[0].rstrip()
        docstring = False
        if opens and alone:
            if not out and line_no == 0:
                docstring = True
            elif previous.endswith(":") or _DEF_HEADER_RE.match(previous):
                docstring = True
        out.append(Literal(i, span_end, content_start, content_end, docstring))
        line_no += source[i:span_end].count("\n")
        newline = source.rfind("\n", i, span_end)
        if newline != -1:
            line_start = i + newline + 1
        i = span_end
    return out


def lexical_sites(file_rel: str, source: str) -> list:
    """The JSON-function call sites of a file, found by a raw-text scan.

    A deliberately different front end from the AST walk the discovery uses:
    the file text is scanned for string literals and every JSON-function call
    inside a literal is reported with its position.  The MASKED literal is
    scanned, so a JSON-looking text inside the SQL's own quoted text or
    inside a SQL comment is not a call site here either.
    """
    starts = _line_starts(source)
    out = []
    for lit in _scan_literals(source):
        if lit.docstring:
            continue
        content = source[lit.content_start : lit.content_end]
        masked = mask_sql(content)
        for match in _CALL_RE.finditer(masked):
            offset = lit.content_start + match.start()
            line, column = _position(source, starts, offset)
            out.append(
                Site(file_rel, "", line, column, match.group(1).lower(), content, match.start())
            )
    return out


# ---------------------------------------------------------------------------
# Disposition
# ---------------------------------------------------------------------------


def _column_text(tokens: list, first: int, last: int):
    """The column reference of an argument, or None."""
    parts = []
    i = first
    while i <= last:
        token = tokens[i]
        if token.kind != "ident":
            return None
        parts.append(token.value)
        if i + 2 <= last and tokens[i + 1].text == "." and tokens[i + 2].kind == "ident":
            i += 2
            continue
        if i + 1 <= last:
            return None
        break
    return ".".join(parts) if parts else None


def _case_branches(tokens: list, index: int) -> tuple:
    """The branches of the CASE whose keyword is at ``index``.

    Returns ``(branches, else_range, end)`` where ``branches`` is a list of
    ``(condition_range, then_range)`` pairs - one per WHEN - and every range
    is a pair of token indexes.  The CASE/END nesting is honoured, so a
    nested CASE is never mistaken for the end of the outer one.
    """
    branches: list = []
    else_range = None
    i = index + 1
    while i < len(tokens):
        token = tokens[i]
        if token.kind != "keyword":
            i += 1
            continue
        word = token.text.lower()
        if word == "case":
            i = _skip_nested(tokens, i)
            continue
        if word == "end":
            return branches, else_range, i
        if word == "when":
            cond_start = i + 1
            then_at = _find_at_depth(tokens, cond_start, ("then",))
            if then_at is None:
                return branches, else_range, len(tokens) - 1
            then_start = then_at + 1
            then_end = _find_at_depth(tokens, then_start, ("when", "else", "end"))
            if then_end is None:
                then_end = len(tokens) - 1
            branches.append(((cond_start, then_at - 1), (then_start, then_end - 1)))
            i = then_end
            continue
        if word == "else":
            else_start = i + 1
            else_end = _find_at_depth(tokens, else_start, ("end",))
            if else_end is None:
                else_end = len(tokens)
            else_range = (else_start, else_end - 1)
            i = else_end
            continue
        i += 1
    return branches, else_range, len(tokens) - 1


def _skip_nested(tokens: list, index: int) -> int:
    """The index just after the CASE that starts at ``index``."""
    depth = 1
    i = index + 1
    while i < len(tokens):
        token = tokens[i]
        if token.kind == "keyword":
            word = token.text.lower()
            if word == "case":
                depth += 1
            elif word == "end":
                depth -= 1
                if depth == 0:
                    return i + 1
        i += 1
    return len(tokens)


def _find_at_depth(tokens: list, start: int, words: tuple):
    """The index of the first keyword of ``words`` at the CASE's own depth."""
    depth = 0
    i = start
    while i < len(tokens):
        token = tokens[i]
        if token.kind == "keyword":
            word = token.text.lower()
            if word == "case":
                depth += 1
            elif word == "end":
                if depth == 0:
                    return i if "end" in words else None
                depth -= 1
            elif depth == 0 and word in words:
                return i
        i += 1
    return None


def _check_clauses(tokens: list) -> list:
    """The token ranges of the CHECK clauses of a statement."""
    out = []
    for i, token in enumerate(tokens):
        if token.kind != "keyword" or token.text.lower() != "check":
            continue
        if i + 1 >= len(tokens) or tokens[i + 1].text != "(":
            continue
        depth = 0
        for j in range(i + 1, len(tokens)):
            if tokens[j].text == "(":
                depth += 1
            elif tokens[j].text == ")":
                depth -= 1
                if depth == 0:
                    out.append((i + 2, j - 1))
                    break
    return out


def _check_guarantee(tokens: list, start: int, end: int):
    """The column a CHECK clause guarantees to hold well-formed JSON."""
    if start > end:
        return None
    if (
        end - start == 3
        and tokens[start].kind == "ident"
        and tokens[start].text.lower() == "json_valid"
        and tokens[start + 1].text == "("
        and tokens[start + 2].kind == "ident"
        and tokens[start + 3].text == ")"
    ):
        return tokens[start + 2].value.lower()
    if (
        end - start == 5
        and tokens[start].kind == "ident"
        and tokens[start].text.lower() == "json_type"
        and tokens[start + 1].text == "("
        and tokens[start + 2].kind == "ident"
        and tokens[start + 3].text == ")"
        and tokens[start + 4].text == "="
        and tokens[start + 5].kind == "string"
    ):
        return tokens[start + 2].value.lower()
    return None


def _case_indices(tokens: list) -> list:
    """The indexes of every CASE keyword, outermost first.

    A nested CASE is a CASE of its own: its branches and its condition are
    read separately from the CASE that holds it.
    """
    return [
        i
        for i, token in enumerate(tokens)
        if token.kind == "keyword" and token.text.lower() == "case"
    ]


def _is_validity_condition(tokens: list, condition: tuple, column: str) -> bool:
    """True for the condition ``json_valid(<the same column>)`` and nothing else."""
    start, end = condition
    if end - start != 3:
        return False
    if tokens[start].kind != "ident" or tokens[start].text.lower() != "json_valid":
        return False
    if tokens[start + 1].text != "(" or tokens[start + 2].kind != "ident":
        return False
    if tokens[start + 3].text != ")":
        return False
    return tokens[start + 2].value.lower() == column.lower()


def _guarded_by_case(tokens: list, index: int, column: str) -> bool:
    """True when the call sits in the THEN branch of a canonical guard.

    The branch's WHEN condition must be EXACTLY ``json_valid(<the same
    column>)``: an extra boolean term (``OR 1``), an inverted test or a
    second term defeats it.  A call in a second WHEN branch is not in the
    guarded branch at all.  No other branch of the same CASE may read the
    column, because that branch is not protected by the guard.
    """
    for case_index in _case_indices(tokens):
        branches, else_range, end = _case_branches(tokens, case_index)
        for condition, then in branches:
            if not (then[0] <= index <= then[1]):
                continue
            if not _is_validity_condition(tokens, condition, column):
                continue
            if _reads_outside(tokens, case_index, then, end, column):
                continue
            return True
    return False


def _reads_outside(tokens: list, case_index: int, protected: tuple, end: int, column: str) -> bool:
    """True when another branch of the CASE reads the column unprotected."""
    for other, call in call_sites(tokens):
        if other <= case_index or other > end:
            continue
        if call == "json_valid":
            continue
        first, last = argument_span(tokens, other)
        if first < 0 or first > last:
            continue
        if tokens[first].kind != "ident":
            continue
        other_column = _column_text(tokens, first, last)
        if other_column is None or other_column.lower() != column.lower():
            continue
        if protected[0] <= other <= protected[1]:
            continue
        return True
    return False


def _is_json_text(value: str) -> bool:
    """True when the text is well-formed JSON."""
    try:
        json.loads(value)
    except (TypeError, ValueError):
        return False
    return True


def _canonical_argument(tokens: list, first: int, last: int) -> bool:
    """True for the exact safe shape of a CASE argument.

    The whole argument must be ``CASE WHEN json_valid(X) THEN X END``, or
    that shape with an ``ELSE`` whose operand is exactly one token: the
    keyword ``NULL`` or a string literal whose text is well-formed JSON.
    A trailing expression in the THEN branch (``X || 'bad'``) and an ELSE
    that supplies malformed text (``ELSE 'not json'``) are not the safe
    shape.
    """
    if last - first < 6:
        return False
    if tokens[first].kind != "keyword" or tokens[first].text.lower() != "case":
        return False
    if tokens[last].kind != "keyword" or tokens[last].text.lower() != "end":
        return False
    if tokens[first + 1].kind != "keyword" or tokens[first + 1].text.lower() != "when":
        return False
    if tokens[first + 2].kind != "ident" or tokens[first + 2].text.lower() != "json_valid":
        return False
    if tokens[first + 3].text != "(" or tokens[first + 4].kind != "ident":
        return False
    if tokens[first + 5].text != ")":
        return False
    if tokens[first + 6].kind != "keyword" or tokens[first + 6].text.lower() != "then":
        return False
    guarded = tokens[first + 4].value.lower()
    operand = first + 7
    if operand > last or tokens[operand].kind != "ident":
        return False
    if tokens[operand].value.lower() != guarded:
        return False
    if operand + 1 == last:
        return True
    if tokens[operand + 1].kind != "keyword" or tokens[operand + 1].text.lower() != "else":
        return False
    if operand + 3 != last:
        return False
    value = tokens[operand + 2]
    if value.kind == "keyword" and value.text.lower() == "null":
        return True
    if value.kind == "string" and _is_json_text(value.value):
        return True
    return False


def digest(text: str) -> str:
    """A digest of the tokenized, masked statement text."""
    tokens = tokenize(mask_sql(text), text)
    normalized = " ".join(f"{t.kind}:{t.value}" for t in tokens)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


class Census:
    """Judge the call sites of the candidates.

    There are two keys in this engine and they are not the same key.  The
    OCCURRENCE grouping key is the source location of a call - the file,
    the line, the column and the call - and the reconciliation and the
    one-disposition-per-occurrence rules depend on it.  The NAMED
    EXCEPTION key is the PLACE of a reviewed occurrence - the file, the
    IDENTITY of the outermost enclosing function, the column and the call
    - together with the digest of the statement the occurrence sits in.
    The identity is that function's qualified name, with an ordinal in
    document order where one file defines the same qualified name twice,
    so two distinct outermost functions with the same bare name are two
    places in one version of a file.  The line is not part of it: a
    statement that moves inside its function keeps its exception, and an
    occurrence that moves to another outermost function - same-named or
    not - or to another file, finds no exception and is reported again,
    except in the two accepted limits stated at ``NAMED_EXCEPTIONS``: a
    move into or out of a nested function of the same outermost function,
    and, where one file already defines a qualified name more than once,
    a reorder or replacement of those definitions together with a move
    of the statement into the one that takes its ordinal.

    This class is the ONE implementation of the named-exception lookup.
    """

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.stale: list = []
        self._by_place: dict = {}
        for key, spec in ctx.exceptions.items():
            self._by_place.setdefault(tuple(key[:4]), []).append((key[4], spec))

    def judge(
        self,
        site: Site,
        kind: str,
        reason: str,
        statement: str,
        statement_function: str,
        counts: dict,
    ) -> Disposition:
        """The disposition of one occurrence, the named exceptions included.

        An occurrence is exempt when the exception that names its place
        names the statement it sits in AND that statement occurs as often
        as the exception says.  An exception whose statement is not the one
        there now is stale, and a stale exception fails the census.
        """
        place = exception_key(site)
        if statement_function != site.function:
            # the occurrence and the statement it sits in are not in the
            # same function: no exception can name this occurrence
            return Disposition(site, kind, reason)
        found = digest(statement)
        spec = self.ctx.exceptions.get(place + (found,))
        if spec is not None:
            expected = spec.get("count", 1)
            observed = counts.get((place, found), 0)
            if observed == expected:
                return Disposition(site, "exempt", spec.get("reason", "named exception"))
            return self._stale(
                site,
                place,
                found,
                f"the statement occurs {observed} time(s) where the exception"
                f" names {expected}",
            )
        if self._by_place.get(place):
            return self._stale(
                site,
                place,
                found,
                "the statement there is not the statement the exception names",
            )
        return Disposition(site, kind, reason)

    def _stale(self, site: Site, place: tuple, found: str, why: str) -> Disposition:
        """A named exception that no longer names what it names.

        The message names the file, the function, the call, what the
        exception expects (the digest and the count) and what was found,
        and it tells the reader what to do with it.
        """
        expected = ", ".join(
            f"digest {digest_value} x{spec.get('count', 1)}"
            for digest_value, spec in self._by_place.get(place, ())
        )
        message = (
            f"the named exception for {site.file} [{site.function}] {site.call}"
            f" at column {site.column} (line {site.line}) does not match: {why};"
            f" the exception names {expected} and the statement found has digest"
            f" {found} - review the occurrence and update the entry only if it"
            " is still the reviewed statement"
        )
        self.stale.append(message)
        return Disposition(site, "stale", message)

    def _classify(self, candidate: Candidate, site: Site) -> tuple:
        masked = mask_sql(candidate.text)
        if not _SQL_RE.search(masked):
            return "not-applicable", "the text is not a SQL statement"
        tokens = tokenize(masked, candidate.text)
        index = None
        for i, token in enumerate(tokens):
            if token.start == site.offset:
                index = i
                break
        if index is None:
            return "unresolved", "the call site could not be located in the statement"
        first, last = argument_span(tokens, index)
        if first < 0 or first > last:
            return "unresolved", "the call has no argument"
        head = tokens[first]
        if first == last and head.kind == "param":
            return "not-applicable", "the argument is a bound parameter"
        if first == last and head.kind in ("string", "number"):
            return "not-applicable", "the argument is a literal"
        if head.kind == "punct" and head.text == "{":
            return (
                "unresolved",
                "the argument is a renderer placeholder, not a bound parameter",
            )
        if head.kind == "placeholder":
            return (
                "unresolved",
                "the argument is a renderer placeholder, not a bound parameter",
            )
        if head.kind == "keyword" and head.text.lower() == "case":
            if _canonical_argument(tokens, first, last):
                return "guarded", "the canonical safe-case argument"
            return "unresolved", "the CASE argument is not the canonical safe-case shape"
        if head.kind != "ident":
            return (
                "unresolved",
                "the argument is not a column, a parameter, a literal or a safe expression",
            )
        column = _column_text(tokens, first, last)
        if column is None:
            return "unresolved", "the argument is not a column reference"
        if _guarded_by_case(tokens, index, column):
            return "guarded", "inside the THEN branch of CASE WHEN json_valid(col) THEN ... END"
        for start, end in _check_clauses(tokens):
            if not (start <= index <= end):
                continue
            guaranteed = _check_guarantee(tokens, start, end)
            if guaranteed is not None and guaranteed == column.lower():
                return "guarded", "the CHECK constraint guarantees the column's JSON validity"
        return "violation", f"{site.call}({column}) - unguarded persisted-column input"


@dataclass
class Scan:
    """One run of the census over a tree of modules.

    ``entries`` holds every candidate with the source it came from,
    ``discovery`` the occurrences the AST walk found and ``independent`` the
    occurrences the raw-text scan found.  Both lists are produced on this
    run; no total is carried forward from an earlier one.
    """

    entries: list
    discovery: list
    independent: list


def scan_tree(root) -> Scan:
    """Run both inventories over tracked Python files under ``backend/app``.

    Fall back to the on-disk walk when git is unavailable, fails, or reports
    no Python files, as on a source snapshot without repository metadata.
    """
    app_root = root / "backend" / "app"
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", "backend/app"],
            cwd=root,
            check=False,
            capture_output=True,
            timeout=60,
        )
        tracked = sorted(
            entry.decode(errors="surrogateescape")
            for entry in proc.stdout.split(b"\0")
            if entry.endswith(b".py")
        ) if proc.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        tracked = []
    paths = [root / rel for rel in tracked] if tracked else sorted(app_root.rglob("*.py"))

    entries, discovery, independent = [], [], []
    for path in paths:
        rel = path.relative_to(root).as_posix()
        with open_python_source(path) as source_file:
            source = source_file.read()
        starts = _line_starts(source)
        literals = _scan_literals(source)
        for cand in candidates(rel, source, literals):
            entries.append((cand, source, starts))
            discovery.extend(sites_of(cand, source, starts))
        independent.extend(lexical_sites(rel, source))
    return Scan(entries, discovery, independent)


def exception_key(site: Site) -> tuple:
    """The PLACE of an occurrence: the key a named exception is looked up by.

    The place is the file, the IDENTITY of the OUTERMOST enclosing
    function, the column of the call and the call itself.  The identity
    is that function's qualified name - the enclosing class chain joined
    with ``.`` before the function name - with an ordinal in document
    order where one file defines the same qualified name more than once,
    so two distinct outermost functions with the same bare name never
    share a place.  It carries no line: a statement that moves inside its
    function keeps the place it was reviewed at, and a statement that
    moves to another outermost function - same-named or not - or to
    another file,
    does not, with two stated limits, both accepted by the maintainer: a statement moved between two
    nested functions of one outermost function (or into or out of one) keeps its place, and
    where one file already defines a qualified name more than once, the
    ordinal is a position, so a change that reorders or replaces those
    definitions and moves the statement into the one that takes its
    ordinal keeps the place.  The column is part of it, so a reindentation or a reflow
    of the statement changes the place: that is an edit, and it is
    reported.
    """
    return (site.file, site.function_key, site.column, site.call)


def dispositions(scan: Scan, ctx: Context) -> list:
    """One disposition per occurrence of this run.

    An occurrence that several resolved expressions hold - the literal it
    sits in and the statement it is concatenated into - is judged in the
    most severe of them, and its named exception is checked against the
    statement context that holds it.
    """
    census = Census(ctx)
    grouped: dict = {}
    out = []
    for cand, source, starts in scan.entries:
        for site in sites_of(cand, source, starts):
            key = (site.file, site.line, site.column, site.call)
            grouped.setdefault(key, []).append((cand, site))
        for message in cand.diagnostics:
            line, column = _position(source, starts, cand.span_start)
            site = Site(cand.file, cand.function, line, column, "sql", cand.text, 0)
            out.append(Disposition(site, "unresolved", message))
    # The statement every occurrence sits in, and the occurrence the group
    # reports: the most severe reading of it.
    statements: dict = {}
    statement_functions: dict = {}
    reported: dict = {}
    verdicts: dict = {}
    for key, entries in grouped.items():
        reads = [(cand, site, census._classify(cand, site)) for cand, site in entries]
        _, site, (kind, reason) = max(reads, key=lambda item: _SEVERITY[item[2][0]])
        context = max(entries, key=lambda item: len(item[0].text))[0]
        statements[key] = context.text
        statement_functions[key] = context.function
        reported[key] = site
        verdicts[key] = (kind, reason)
    # How often each reviewed statement occurs in the tree: a named
    # exception names how many occurrences of its statement there are.
    counts: dict = {}
    for key in grouped:
        counted = (exception_key(reported[key]), digest(statements[key]))
        counts[counted] = counts.get(counted, 0) + 1
    for key in sorted(grouped):
        site = reported[key]
        kind, reason = verdicts[key]
        out.append(
            census.judge(
                site,
                kind,
                reason,
                statements[key],
                statement_functions[key],
                counts,
            )
        )
    out.sort(key=lambda item: (item.site.file, item.site.line, item.site.column))
    return out


# ---------------------------------------------------------------------------
# The named exceptions: the reviewed occurrences that are not canonical.
#
# Every entry is bound to the PLACE of a reviewed occurrence - the file,
# the IDENTITY of the OUTERMOST enclosing function, the column of the call
# and the call itself - and to the reviewed statement: the digest of the
# tokenized, masked statement the occurrence sits in.  It also names how
# many times that statement must occur in that function.
#
# The identity in the place is the outermost function's QUALIFIED name -
# the enclosing class chain joined with ``.`` before the function name -
# with an ordinal in document order where one file defines the same
# qualified name more than once (the same method name on two classes, or
# one name defined twice at module level).  Within one version of a
# file two distinct outermost functions never share a place, and a
# statement moved between them - same column, same digest, same count -
# is reported again, except in the two accepted limits stated below.
# The
# ordinal follows the order the definitions appear in, never their line
# numbers, so a line shift above them changes nothing.  Two stated
# limits, both accepted by the maintainer: a statement moved into, out
# of or between nested functions of one outermost function keeps its
# place (today four entries cover five writes in two reindex methods
# that contain nested helpers); and because the ordinal is a position,
# where one file already defines a qualified name more than once, a
# change that reorders or replaces those definitions and moves the
# reviewed statement into the one that takes its ordinal keeps the
# exception.
#
# The place carries no line.  A statement that moves inside its function
# keeps its exception, so a merge that adds or removes lines above a
# reviewed occurrence does not turn the census red; a statement that moves
# to ANOTHER outermost function, or to another file, finds no exception
# and is reported as a violation again, except in the two accepted
# limits above.
#
# The digest keeps the exception honest.  An edited literal, an edited
# predicate or a same-count substitution changes it, so the statement found
# is not the reviewed one and the census reports the occurrence as stale.
# The COUNT keeps it honest against a copy: the same statement twice in
# one function is two occurrences where the exception names one, and a
# deleted call is none where the exception names two, and both are stale.
#
# WHAT THE PLACE DOES NOT COVER, STATED HONESTLY.  The function of a
# place is the OUTERMOST enclosing function, so a statement that moves
# into, out of or between nested functions of the same outer function keeps
# its exception: such a move is not caught.  A duplicate of the statement is
# caught, by the count.  The column is part of the place, so a
# reindentation or a reflow of the statement changes it: that is an edit,
# and it is reported.
#
# The digest of the statement is the fifth element of the key because the
# place alone does not name a statement: in ``background_tasks.py`` the
# column 57 of ``_run_reindex_job_row`` holds two different reviewed
# statements - the retry ledger writer and the duplicate ledger writer -
# and one key per place could name only one of them.
# ---------------------------------------------------------------------------
NAMED_EXCEPTIONS = {
    ("backend/app/api/routes/memories.py", "_memory_published_to_wiki", 23, "json_extract", "e47a69126b229eb2"): {
        "count": 1,
        "reason": "the legacy AND-form guard: the statement tests json_valid(details_json) and completes with a malformed cell",
    },
    ("backend/app/models/database.py", "migrate_add_wiki_lint_findings_json_check", 35, "json_type", "6f3a643e4c7727be"): {
        "count": 2,
        "reason": "the CHECK-constraint migration reads the old table's column through a CASE that tests json_valid first and normalises a malformed cell",
    },
    ("backend/app/models/database.py", "migrate_wiki_lint_findings_legacy_backfill", 27, "json_extract", "9a7e668ee6ba93bb"): {
        "count": 1,
        "reason": "the legacy AND-form guard of the backfill: the migration tests json_valid(details) and completes with a malformed cell",
    },
    ("backend/app/services/background_tasks.py", "BackgroundProcessor._reverse_sync_disabled_queues", 26, "json_set", "63f57e054659281b"): {
        "count": 1,
        "reason": "fenced writer: the payload is validated before the write",
    },
    ("backend/app/services/background_tasks.py", "BackgroundProcessor._run_reindex_job_row", 57, "json_set", "58968f4f218f8f65"): {
        "count": 1,
        "reason": "fenced writer: the payload is validated before the write",
    },
    ("backend/app/services/background_tasks.py", "BackgroundProcessor._run_reindex_job_row", 57, "json_set", "e783ddd7c64c3dfb"): {
        "count": 2,
        "reason": "fenced writer: the payload is validated before the write",
    },
    ("backend/app/services/background_tasks.py", "BackgroundProcessor._settle_stalled_reindex", 57, "json_set", "58968f4f218f8f65"): {
        "count": 1,
        "reason": "fenced writer: the payload is validated before the write",
    },
    ("backend/app/services/background_tasks.py", "BackgroundProcessor._settle_stalled_reindex", 57, "json_set", "e783ddd7c64c3dfb"): {
        "count": 1,
        "reason": "fenced writer: the payload is validated before the write",
    },
    ("backend/app/services/feedback_reranker.py", "FeedbackReranker._build_feedback_query", 35, "json_extract", "09db90f3b870a0ea"): {
        "count": 1,
        "reason": "the object-typed branch: the inner value is read only when the element is an object",
    },
    ("backend/app/services/feedback_reranker.py", "FeedbackReranker._build_feedback_query", 35, "json_extract", "1bd5b9cc9919a492"): {
        "count": 1,
        "reason": "the object-typed branch: the inner value is read only when the element is an object",
    },
    ("backend/app/services/wiki_store.py", "WikiStore.ensure_unverified_query_lint_finding", 44, "json_each", "6f14c8130a43d42b"): {
        "count": 1,
        "reason": "the column carries a CHECK constraint that rejects malformed JSON",
    },
    ("backend/app/services/wiki_store.py", "WikiStore.list_jobs", 27, "json_extract", "574c4b9da4f5d637"): {
        "count": 1,
        "reason": "the outer-CASE Wiki jobs filter: a malformed payload_json row is filtered out instead of aborting the query",
    },
    ("backend/app/services/wiki_store.py", "WikiStore.list_jobs", 27, "json_extract", "9a37aac6ed7f5a57"): {
        "count": 1,
        "reason": "the outer-CASE Wiki jobs filter: a malformed payload_json row is filtered out instead of aborting the query",
    },
    ("backend/app/services/wiki_store.py", "WikiStore.list_jobs", 28, "json_extract", "3414b7d2557b25ec"): {
        "count": 1,
        "reason": "the outer-CASE Wiki jobs filter: a malformed payload_json row is filtered out instead of aborting the query",
    },
    ("backend/app/services/wiki_store.py", "WikiStore.list_lint_findings", 48, "json_each", "1d42c784aa45b6ed"): {
        "count": 1,
        "reason": "the column carries a CHECK constraint that rejects malformed JSON",
    },
    ("backend/app/services/wiki_store.py", "WikiStore.reactivate_claim_if_superseded", 28, "json_each", "b0378e5a433a8d6e"): {
        "count": 1,
        "reason": "the column carries a CHECK constraint that rejects malformed JSON",
    },
}
