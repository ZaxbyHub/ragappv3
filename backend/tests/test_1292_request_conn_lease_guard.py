"""Issue #1292 guard: every raw worker submission in the request path is reviewed.

The lease only protects a request-scoped connection if the work actually goes
through ``to_thread_on_connection``. Static provenance analysis cannot prove that
for every shape (cursors, store wrappers, helpers taking the connection as a
parameter), so this guard is an **inventory ratchet** instead:

* every ``asyncio.to_thread(...)`` / ``to_thread(...)`` call in the request path
  (``app/api/**`` and ``app/security/__init__.py``) must appear in
  ``tests/data/to_thread_allowlist.txt``, keyed by ``path::function::ordinal``
  with the callable recorded as its reason;
* an unlisted site fails (new code cannot slip in unreviewed);
* a stale entry fails (a site that moved or was converted must be removed);
* no ``release_connection(...)`` may remain in the request path, except the
  reviewed exceptions below.

The claim this supports is therefore a *reviewed raw-site inventory*, not "no
unleased site exists by construction" — the allowlist is the review surface.

Regenerate after an intentional change:

    WRITE_ALLOWLIST=1 pytest tests/test_1292_request_conn_lease_guard.py
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
APP = BACKEND / "app"
ALLOWLIST = Path(__file__).resolve().parent / "allowlists" / "to_thread_allowlist.txt"

#: Request-path release exceptions: ``path::line`` -> reason.
RELEASE_EXCEPTIONS = {
    "app/api/routes/email.py:157": (
        "connection used synchronously on the event loop in this handler; no "
        "worker thread is handed it, so there is nothing to strand"
    ),
}


def _request_path_files() -> list[Path]:
    files = sorted((APP / "api").rglob("*.py"))
    files.append(APP / "security" / "__init__.py")
    return [p for p in files if "__pycache__" not in p.parts]


def _enclosing_function(tree: ast.AST) -> dict[int, str]:
    """Map every node id inside a function to that function's name."""
    owner: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                owner.setdefault(id(child), node.name)
    return owner


def _is_raw_to_thread(func: ast.AST) -> bool:
    if isinstance(func, ast.Name):
        return func.id == "to_thread"
    return isinstance(func, ast.Attribute) and func.attr == "to_thread"


def _callable_text(call: ast.Call) -> str:
    try:
        return ast.unparse(call.args[0])
    except Exception:  # pragma: no cover - defensive
        return "<unparseable>"


def collect_sites(paths: list[Path] | None = None) -> dict[str, str]:
    """Return ``key -> callable text`` for every raw to_thread site."""
    sites: dict[str, str] = {}
    for path in paths if paths is not None else _request_path_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owner = _enclosing_function(tree)
        try:
            rel = path.relative_to(BACKEND).as_posix()
        except ValueError:  # temp fixtures outside the tree
            rel = path.as_posix()
        per_function: dict[str, int] = {}
        calls = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and _is_raw_to_thread(n.func)
        ]
        for call in sorted(calls, key=lambda c: (c.lineno, c.col_offset)):
            func = owner.get(id(call), "<module>")
            ordinal = per_function.get(func, 0)
            per_function[func] = ordinal + 1
            sites[f"{rel}::{func}::{ordinal}"] = _callable_text(call)
    return sites


def _read_allowlist() -> dict[str, str]:
    listed: dict[str, str] = {}
    for line in ALLOWLIST.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, reason = line.partition(" | ")
        listed[key.strip()] = reason.strip()
    return listed


def _write_allowlist(sites: dict[str, str]) -> None:
    ALLOWLIST.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Issue #1292 reviewed inventory of raw worker submissions in the",
        "# request path. Every entry is a site that does NOT run on a",
        "# request-scoped connection (telemetry, sanitising, storage, service",
        "# objects with their own lifecycle). Leased sites do not appear here.",
        "# Regenerate with: WRITE_ALLOWLIST=1 pytest",
        "#   tests/test_1292_request_conn_lease_guard.py",
    ]
    for key in sorted(sites):
        lines.append(f"{key} | callable: {sites[key]}")
    ALLOWLIST.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_raw_to_thread_inventory_is_reviewed():
    sites = collect_sites()
    if os.environ.get("WRITE_ALLOWLIST"):
        _write_allowlist(sites)
        pytest.skip("allowlist regenerated")
    listed = _read_allowlist()

    missing = sorted(set(sites) - set(listed))
    stale = sorted(set(listed) - set(sites))

    assert not missing, (
        "unreviewed worker submission(s) in the request path — route the work "
        "through to_thread_on_connection (if it uses the request connection) or "
        "add a reviewed allowlist entry:\n  " + "\n  ".join(missing)
    )
    assert not stale, (
        "stale allowlist entries (the site moved, was converted, or was "
        "deleted):\n  " + "\n  ".join(stale)
    )


def test_no_direct_connection_release_in_request_path():
    offenders: list[str] = []
    for path in _request_path_files():
        rel = path.relative_to(BACKEND).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "release_connection(" not in line:
                continue
            if f"{rel}:{lineno}" in RELEASE_EXCEPTIONS:
                continue
            offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, (
        "request-path code must release through ConnectionLease.release_when_idle "
        "(issue #1292), not pool.release_connection:\n  " + "\n  ".join(offenders)
    )


def test_guard_detects_a_new_unleased_site(tmp_path):
    """The ratchet must bite: a fresh raw to_thread site is reported."""
    fixture = tmp_path / "fresh.py"
    fixture.write_text(
        "import asyncio\n"
        "\n"
        "async def handler(db):\n"
        "    return await asyncio.to_thread(db.execute, 'SELECT 1')\n",
        encoding="utf-8",
    )
    sites = collect_sites([fixture])
    assert len(sites) == 1
    key = next(iter(sites))
    assert key.endswith("::handler::0")
    assert "db.execute" in sites[key]
    # Not in the committed inventory, so the ratchet would fail.
    assert key not in _read_allowlist()


def test_leased_sites_are_not_counted():
    """Converted sites must not appear as raw submissions."""
    fixture = tmp_path_module()
    sites = collect_sites([fixture])
    assert sites == {}


def tmp_path_module() -> Path:
    import tempfile

    path = Path(tempfile.mkdtemp()) / "leased.py"
    path.write_text(
        "from app.models.db_lease import to_thread_on_connection\n"
        "\n"
        "async def handler(db):\n"
        "    return await to_thread_on_connection(db, db.execute, 'SELECT 1')\n",
        encoding="utf-8",
    )
    return path
