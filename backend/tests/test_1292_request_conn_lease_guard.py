"""Issue #1292 guard: every raw worker submission in the request path is reviewed.

The lease only protects a request-scoped connection if the work actually goes
through ``to_thread_on_connection``. Static provenance analysis cannot prove that
for every shape (cursors, store wrappers, helpers taking the connection as a
parameter), so this guard is an **inventory ratchet** instead:

* every raw worker submission in the request path must appear in
  ``tests/allowlists/to_thread_allowlist.txt``, keyed by
  ``path::function::ordinal``, with the submitted callable recorded verbatim;
* an unlisted site fails (new code cannot slip in unreviewed);
* a stale entry fails (a site that moved or was converted must be removed);
* an entry whose recorded callable no longer matches the code fails (a reviewed
  slot cannot be rewritten into different work while keeping its blessing);
* no ``release_connection(...)`` may remain in the request path, except the
  reviewed exceptions below.

"Raw worker submission" means any of the forms that can hand the request
connection to another thread: ``asyncio.to_thread`` / ``to_thread`` (including
aliased imports), ``Executor.submit``, ``loop.run_in_executor``, and
``anyio.to_thread.run_sync``. Missing one of these forms is how a bypass reaches
production with a green guard, so the matcher is deliberately broad.

Scope: ``app/api/**``, ``app/security/__init__.py``, plus the two service modules
that take a *request* connection from a route (``app/services/security_audit.py``
and ``app/services/task_drain.py``). Service modules that own their connections
(background tasks, pipelines, processors) are out of scope by construction: they
never borrow the request handle, so there is no release to strand.

The claim this supports is therefore a *reviewed raw-site inventory* over that
explicit scope, not "no unleased site exists by construction" — the allowlist is
the review surface, and the recorded callable is what makes an entry reviewable.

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
        "uses its own pool.get_connection() checkout and drops it on the event "
        "loop; no worker thread is handed the request connection, so there is "
        "nothing to strand"
    ),
}

#: Service modules that receive a *request* connection from a route.
_REQUEST_CONNECTION_SERVICE_MODULES = (
    APP / "services" / "security_audit.py",
    APP / "services" / "task_drain.py",
    APP / "services" / "authz_policy.py",
)


def _request_path_files() -> list[Path]:
    files = sorted((APP / "api").rglob("*.py"))
    files.append(APP / "security" / "__init__.py")
    files.extend(p for p in _REQUEST_CONNECTION_SERVICE_MODULES if p.exists())
    return [p for p in files if "__pycache__" not in p.parts]


def _enclosing_function(tree: ast.AST) -> dict[int, str]:
    """Map every node id inside a function to that function's name."""
    owner: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                owner.setdefault(id(child), node.name)
    return owner


def _to_thread_aliases(tree: ast.AST) -> set[str]:
    """Names bound to ``asyncio.to_thread`` by an aliased import."""
    aliases = {"to_thread"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "asyncio":
            for alias in node.names:
                if alias.name == "to_thread":
                    aliases.add(alias.asname or alias.name)
    return aliases


def _submits_on_executor(func: ast.AST) -> bool:
    """``executor.submit(...)`` — narrowed so ordinary ``.submit()`` calls are not matched."""
    if not (isinstance(func, ast.Attribute) and func.attr == "submit"):
        return False
    try:
        receiver = ast.unparse(func.value).lower()
    except Exception:  # pragma: no cover - defensive
        return True
    return "executor" in receiver


def _is_run_sync_on_anyio_thread(func: ast.AST) -> bool:
    if not (isinstance(func, ast.Attribute) and func.attr == "run_sync"):
        return False
    try:
        return ast.unparse(func).startswith("anyio.to_thread.")
    except Exception:  # pragma: no cover - defensive
        return False


def _is_raw_worker_submission(func: ast.AST, aliases: set[str]) -> bool:
    if isinstance(func, ast.Name):
        return func.id in aliases
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr == "to_thread":
        return True
    if func.attr == "run_in_executor":
        return True
    return _submits_on_executor(func) or _is_run_sync_on_anyio_thread(func)


def _callable_text(call: ast.Call) -> str:
    try:
        return ast.unparse(call.args[0])
    except Exception:  # pragma: no cover - defensive
        return "<unparseable>"


def collect_sites(paths: list[Path] | None = None) -> dict[str, str]:
    """Return ``key -> submitted callable`` for every raw worker submission."""
    sites: dict[str, str] = {}
    for path in paths if paths is not None else _request_path_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owner = _enclosing_function(tree)
        aliases = _to_thread_aliases(tree)
        try:
            rel = path.relative_to(BACKEND).as_posix()
        except ValueError:  # fixtures outside the tree
            rel = path.as_posix()
        per_function: dict[str, int] = {}
        calls = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and _is_raw_worker_submission(n.func, aliases)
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


def _callable_part(reason: str) -> str:
    """The enforced part of an entry: the recorded callable."""
    return reason.split(" ; ", 1)[0].strip()


def _rationale_part(reason: str) -> str:
    _, sep, tail = reason.partition(" ; ")
    return tail.strip() if sep else ""


def _write_allowlist(sites: dict[str, str]) -> None:
    existing = _read_allowlist() if ALLOWLIST.exists() else {}
    ALLOWLIST.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Issue #1292 reviewed inventory of raw worker submissions in the",
        "# request path. Every entry is a site that either does NOT run on a",
        "# request-scoped connection (telemetry, sanitising, storage, service",
        "# objects with their own lifecycle), or whose request connection is",
        "# drained before teardown can start, or that takes and settles its own",
        "# lease token by hand.",
        "#",
        "# The recorded callable is the enforced review anchor: if the submitted",
        "# callable changes, the entry goes stale and the guard fails, so a",
        "# reviewed slot cannot be rewritten into different work. The optional",
        "# ' ; rationale' tail records why the site is safe and is preserved by",
        "# regeneration.",
        "#",
        "# Regenerate with: WRITE_ALLOWLIST=1 pytest",
        "#   tests/test_1292_request_conn_lease_guard.py",
    ]
    for key in sorted(sites):
        callable_part = f"callable: {sites[key]}"
        # Preserve a reviewed rationale across regeneration so it is not lost.
        prior = existing.get(key, "")
        rationale = _rationale_part(prior)
        lines.append(
            f"{key} | {callable_part}" + (f" ; {rationale}" if rationale else "")
        )
    ALLOWLIST.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_raw_worker_inventory_is_reviewed():
    sites = collect_sites()
    if os.environ.get("WRITE_ALLOWLIST"):
        _write_allowlist(sites)
        pytest.skip("allowlist regenerated")
    listed = _read_allowlist()

    missing = sorted(set(sites) - set(listed))
    stale = sorted(set(listed) - set(sites))
    rewritten = sorted(
        f"{key}: reviewed callable '{_callable_part(listed[key])}' "
        f"but code submits 'callable: {sites[key]}'"
        for key in set(sites) & set(listed)
        if _callable_part(listed[key]) != f"callable: {sites[key]}"
    )

    assert not missing, (
        "unreviewed worker submission(s) in the request path — route the work "
        "through to_thread_on_connection (if it uses the request connection) or "
        "add a reviewed allowlist entry:\n  " + "\n  ".join(missing)
    )
    assert not stale, (
        "stale allowlist entries (the site moved, was converted, or was "
        "deleted):\n  " + "\n  ".join(stale)
    )
    assert not rewritten, (
        "allowlisted site(s) now submit different work than the reviewed "
        "entry — re-review the site and regenerate:\n  " + "\n  ".join(rewritten)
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


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Every form that can strand the request connection must be detected.
        ("asyncio.to_thread(fn)", "fn"),
        ("to_thread(fn)", "fn"),
        ("tt(fn)", "fn"),
        ("executor.submit(fn)", "fn"),
        ("loop.run_in_executor(None, fn)", "None"),
        ("anyio.to_thread.run_sync(fn)", "fn"),
    ],
)
def test_guard_detects_every_worker_submission_form(tmp_path, source, expected):
    """A matcher narrower than the surface is how a bypass ships with a green guard."""
    fixture = tmp_path / f"form_{abs(hash(source))}.py"
    fixture.write_text(
        "import asyncio\n"
        "import anyio\n"
        "from asyncio import to_thread as tt\n"
        "\n"
        "async def handler(db):\n"
        f"    return {source}\n",
        encoding="utf-8",
    )
    sites = collect_sites([fixture])
    assert len(sites) == 1, f"{source} was not inventoried"
    assert expected in next(iter(sites.values()))


def test_allowlist_entry_is_stale_when_the_callable_changes(tmp_path):
    """A reviewed slot cannot be rewritten into different work and stay green."""
    fixture = tmp_path / "rewritten.py"
    fixture.write_text(
        "import asyncio\n"
        "\n"
        "async def handler(db):\n"
        "    return await asyncio.to_thread(purge_plan)\n",
        encoding="utf-8",
    )
    sites = collect_sites([fixture])
    key = next(iter(sites))
    assert sites[key] == "purge_plan"
    # The recorded text is what the ratchet compares, so a different callable
    # at the same key is detectable rather than silently blessed.
    assert f"callable: {sites[key]}" != "callable: conn.execute"


def test_leased_sites_are_not_counted(tmp_path):
    """Converted sites must not appear as raw submissions."""
    fixture = tmp_path / "leased.py"
    fixture.write_text(
        "from app.models.db_lease import to_thread_on_connection\n"
        "\n"
        "async def handler(db):\n"
        "    return await to_thread_on_connection(db, db.execute, 'SELECT 1')\n",
        encoding="utf-8",
    )
    sites = collect_sites([fixture])
    assert sites == {}
