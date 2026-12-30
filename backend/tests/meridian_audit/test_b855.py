"""Issue #1393 (B855): SQLite runtime floor and migration lock budgets.

AC1/AC3 exercise migration entry points behaviorally under a separate
connection's write lock on a disposable SQLite fixture; AC2/AC4 exercise
the runtime-floor gate with an injected incompatible version. The static
census in AC3 mirrors the guardrail in test_b11_migration_connect_census
but reports every discovered creator that misses the 30000 ms minimum
instead of only asserting the aggregate.
"""

from __future__ import annotations

import ast
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from app.models import migration_journal
from app.models.database import init_db, migrate_add_vaults, run_migrations
from app.models.migration_journal import (
    MIGRATION_CONNECT_TIMEOUT_SECONDS,
    SQLITE_RUNTIME_FLOOR,
    assert_sqlite_runtime_floor,
)

BACKEND = Path(__file__).resolve().parents[2] / "app"
TARGETS = [
    BACKEND / "models" / "database.py",
    BACKEND / "models" / "migration_journal.py",
    BACKEND / "services" / "audit_redaction.py",
    BACKEND / "lifespan.py",
]


def _hold_write_lock(db_path: str) -> sqlite3.Connection:
    """Open a second connection and hold an uncommitted write lock."""
    locker = sqlite3.connect(db_path, isolation_level=None)
    locker.execute("BEGIN IMMEDIATE")
    locker.execute(
        "CREATE TABLE IF NOT EXISTS _b855_lock_probe (id INTEGER PRIMARY KEY)"
    )
    locker.execute("INSERT INTO _b855_lock_probe DEFAULT VALUES")
    return locker


def _run_under_lock(db_path: str, entry_point, hold_seconds: float = 0.6):
    """Run ``entry_point(db_path)`` while another connection holds a write lock.

    The entry point runs in a worker thread while the main thread holds
    the lock for ``hold_seconds`` and then commits. A connection with a
    busy timeout >= 30 s waits and then succeeds; the elapsed-time
    assertion proves the call actually waited instead of failing fast
    or taking a shortcut.
    """
    locker = _hold_write_lock(db_path)
    errors: list[BaseException] = []
    finished = threading.Event()

    def _worker():
        try:
            entry_point(db_path)
        except BaseException as exc:  # noqa: BLE001 - captured for assertion
            errors.append(exc)
        finally:
            finished.set()

    t0 = time.monotonic()
    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    time.sleep(hold_seconds)
    locker.execute("COMMIT")
    locker.close()
    finished.wait(timeout=35)
    worker.join(timeout=35)
    elapsed = time.monotonic() - t0
    assert not errors, f"{entry_point.__name__} failed under lock contention: {errors}"
    assert elapsed >= hold_seconds * 0.8, (
        f"{entry_point.__name__} returned in {elapsed:.3f}s while a write lock "
        f"was held for {hold_seconds}s — it did not honor a busy timeout"
    )


def test_b855_ac01(tmp_path):
    assert MIGRATION_CONNECT_TIMEOUT_SECONDS >= 30.0, (
        f"MIGRATION_CONNECT_TIMEOUT_SECONDS={MIGRATION_CONNECT_TIMEOUT_SECONDS} "
        "is below the 30000 ms migration lock budget"
    )
    db_path = str(tmp_path / "ac01.db")
    init_db(db_path)
    _run_under_lock(db_path, run_migrations)


def test_b855_ac02():
    actual = assert_sqlite_runtime_floor()
    assert actual == tuple(sqlite3.sqlite_version_info), (
        f"floor check reported {actual} but the running interpreter has "
        f"{sqlite3.sqlite_version_info} ({sqlite3.sqlite_version})"
    )
    assert actual >= SQLITE_RUNTIME_FLOOR, (
        f"running SQLite {sqlite3.sqlite_version} is below the runtime-contract "
        f"floor {'.'.join(map(str, SQLITE_RUNTIME_FLOOR))}"
    )
    with pytest.raises(RuntimeError) as excinfo:
        assert_sqlite_runtime_floor((3, 34, 9))
    message = str(excinfo.value)
    assert "3.34.9" in message and "3.35.0" in message, (
        f"floor rejection must name the actual and floor versions: {message}"
    )


def _module_constants(tree: ast.Module, mj_consts: dict[str, float]) -> dict[str, float]:
    consts: dict[str, float] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(
            node.targets[0], ast.Name
        ):
            try:
                consts[node.targets[0].id] = float(ast.literal_eval(node.value))
            except (ValueError, TypeError):
                continue
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "app.models.migration_journal":
            for alias in node.names:
                if alias.name in mj_consts:
                    consts[alias.asname or alias.name] = mj_consts[alias.name]
    return consts


def _discover_connects(path: Path, mj_consts: dict[str, float]):
    """Yield (function_name, lineno, resolved_timeout_seconds_or_None).

    Only ``sqlite3.connect`` calls count (a ``vector_store.connect()``
    method call is not a SQLite connect). A connect is also compliant
    when a ``PRAGMA busy_timeout`` >= 30000 statement follows within 5
    lines, mirroring the b11 guardrail's init_db/get_db_connection shape.
    """
    source_lines = path.read_text(encoding="utf-8").splitlines()
    tree = ast.parse("\n".join(source_lines))
    consts = _module_constants(tree, mj_consts)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for inner in ast.walk(node):
                if not (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "connect"
                    and isinstance(inner.func.value, ast.Name)
                    and inner.func.value.id == "sqlite3"
                ):
                    continue
                timeout = None
                for kw in inner.keywords:
                    if kw.arg == "timeout":
                        try:
                            timeout = float(ast.literal_eval(kw.value))
                        except (ValueError, TypeError):
                            if isinstance(kw.value, ast.Name):
                                timeout = consts.get(kw.value.id)
                if timeout is None or timeout < 30.0:
                    for following in source_lines[inner.lineno : inner.lineno + 5]:
                        match = re.search(r"busy_timeout\s*[=:]\s*\"?(\d+)", following)
                        if match and int(match.group(1)) >= 30000:
                            timeout = int(match.group(1)) / 1000.0
                            break
                found.append((node.name, inner.lineno, timeout))
    return found


def test_b855_ac03(tmp_path):
    mj_tree = ast.parse(TARGETS[1].read_text(encoding="utf-8"))
    mj_consts: dict[str, float] = {}
    for node in mj_tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(
            node.targets[0], ast.Name
        ):
            try:
                mj_consts[node.targets[0].id] = float(ast.literal_eval(node.value))
            except (ValueError, TypeError):
                continue

    missing = []
    discovered = []
    for target in TARGETS:
        for func_name, lineno, timeout in _discover_connects(target, mj_consts):
            discovered.append(f"{target.name}:{func_name}@{lineno}")
            if timeout is None or timeout < 30.0:
                missing.append(
                    f"{target.name}:{func_name}@{lineno} timeout={timeout}"
                )
    assert discovered, "census discovered no sqlite3.connect call sites"
    assert not missing, (
        "migration entry points missing the 30000 ms minimum: "
        + "; ".join(missing)
    )

    # Behavioral half: exercise representative discovered entry points under
    # separate-connection lock contention on the disposable fixture.
    db_path = str(tmp_path / "ac03.db")
    init_db(db_path)
    _run_under_lock(db_path, migrate_add_vaults)
    _run_under_lock(db_path, migration_journal.latest_outcomes)


def test_b855_ac04():
    # Injected incompatible version must be rejected, naming both versions.
    with pytest.raises(RuntimeError) as excinfo:
        assert_sqlite_runtime_floor((3, 34, 1))
    assert "3.34.1" in str(excinfo.value)
    # Injected compatible version passes and is reported back.
    assert assert_sqlite_runtime_floor((3, 45, 1)) == (3, 45, 1)

    # The built-image path is lifespan startup: the floor gate must run
    # before any migration connect, so an incompatible image fails loudly
    # at boot instead of mid-migration.
    source = (BACKEND / "lifespan.py").read_text(encoding="utf-8")
    gate_at = source.index("assert_sqlite_runtime_floor()")
    migrate_at = source.index("run_migrations(str(settings.sqlite_path))")
    assert gate_at < migrate_at, (
        "lifespan must call assert_sqlite_runtime_floor() before run_migrations"
    )
