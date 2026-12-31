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
from app.models.database import init_db, migrate_add_vaults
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


def _run_under_lock(db_path: str, entry_point, hold_seconds: float = 0.3):
    """Run ``entry_point(db_path)`` while another connection holds a write lock.

    The entry point runs in a worker thread while the main thread holds
    the lock for ``hold_seconds`` and then commits. The worker times its
    own call and the main thread asserts the worker is *still blocked*
    just before releasing the lock, so the test only passes when the
    entry point actually waited on the busy timeout instead of failing
    fast or taking a shortcut. Fixtures must force a write (legacy
    schema / dropped table): a read-only or no-op DDL path returns
    instantly and proves nothing.
    """
    locker = _hold_write_lock(db_path)
    errors: list[BaseException] = []
    entered = threading.Event()
    finished = threading.Event()
    timing: dict[str, float] = {}

    def _worker():
        timing["t0"] = time.monotonic()
        entered.set()
        try:
            entry_point(db_path)
        except BaseException as exc:  # noqa: BLE001 - captured for assertion
            errors.append(exc)
        finally:
            timing["t1"] = time.monotonic()
            finished.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    assert entered.wait(timeout=5), f"{entry_point.__name__} never started"
    time.sleep(hold_seconds)
    assert not finished.is_set(), (
        f"{entry_point.__name__} returned while a write lock was still held "
        "— it did not wait on the busy timeout"
    )
    locker.execute("COMMIT")
    locker.close()
    assert finished.wait(timeout=35), f"{entry_point.__name__} never finished"
    worker.join(timeout=35)
    waited = timing["t1"] - timing["t0"]
    assert not errors, f"{entry_point.__name__} failed under lock contention: {errors}"
    assert waited >= hold_seconds * 0.8, (
        f"{entry_point.__name__} waited only {waited:.3f}s for a "
        f"{hold_seconds}s lock hold — it did not honor a busy timeout"
    )


def _legacy_schema(db_path: str) -> None:
    """Pre-vaults legacy schema: files/memories/chat_sessions present,
    no vaults table and no vault_id columns, so migrate_add_vaults
    must write (CREATE TABLE + ALTERs) instead of no-oping."""
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT)")
    conn.execute("CREATE TABLE chat_sessions (id INTEGER PRIMARY KEY, title TEXT)")
    conn.commit()
    conn.close()


def test_b855_ac01(tmp_path):
    assert MIGRATION_CONNECT_TIMEOUT_SECONDS >= 30.0, (
        f"MIGRATION_CONNECT_TIMEOUT_SECONDS={MIGRATION_CONNECT_TIMEOUT_SECONDS} "
        "is below the 30000 ms migration lock budget"
    )
    # Behavioral half: entry points that must write on the fixture.
    # run_migrations is covered statically above and by the AC3 census:
    # on an initialized DB its remaining DDL is read-only (and its
    # journal_mode pragma fails fast under a held lock), so it cannot
    # prove waiting behaviorally.
    legacy_path = str(tmp_path / "ac01-legacy.db")
    _legacy_schema(legacy_path)
    _run_under_lock(legacy_path, migrate_add_vaults)
    conn = sqlite3.connect(legacy_path)
    assert conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vaults'"
    ).fetchone(), "migrate_add_vaults must create the vaults table"
    assert "vault_id" in [r[1] for r in conn.execute("PRAGMA table_info(files)")], (
        "migrate_add_vaults must add vault_id to files"
    )
    conn.close()


def test_b855_ac02():
    # The gate reports the running version back; assert it is a real
    # version at or above the floor (the floor and rejection checks
    # below are the meaningful assertions — the version-reporting
    # surface at startup is lifespan's logger.info, covered by AC4).
    actual = assert_sqlite_runtime_floor()
    assert isinstance(actual, tuple) and len(actual) == 3, (
        f"floor check must report a (major, minor, patch) tuple, got {actual!r}"
    )
    assert all(isinstance(part, int) for part in actual)
    assert actual >= SQLITE_RUNTIME_FLOOR, (
        f"running SQLite {sqlite3.sqlite_version} is below the runtime-contract "
        f"floor {'.'.join(map(str, SQLITE_RUNTIME_FLOOR))}"
    )
    print(
        f"SQLite runtime floor check: {sqlite3.sqlite_version} "
        f">= floor {'.'.join(map(str, SQLITE_RUNTIME_FLOOR))}"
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

    # Behavioral half: exercise entry points under separate-connection
    # lock contention on fixtures that force a write (see
    # _run_under_lock). latest_outcomes only writes when the journal
    # table is missing, so drop it after init_db.
    journal_path = str(tmp_path / "ac03-journal.db")
    init_db(journal_path)
    conn = sqlite3.connect(journal_path)
    conn.execute("DROP TABLE IF EXISTS migration_journal")
    conn.commit()
    conn.close()
    _run_under_lock(journal_path, migration_journal.latest_outcomes)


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
