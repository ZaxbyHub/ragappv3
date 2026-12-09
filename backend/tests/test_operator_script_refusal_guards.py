"""Regression checks for issue #1100 operator refusal ordering and races."""

import importlib.util
import io
import sqlite3
import sys
import threading
import time
import types
from contextlib import redirect_stdout
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "backend"))


def _load(name, script):
    spec = importlib.util.spec_from_file_location(
        name, _REPO_ROOT / "scripts" / script
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mig = _load("operator_guard_migrate", "migrate_embeddings.py")
rst = _load("operator_guard_reset", "reset_embeddings.py")


def _make_db(path, rows=((1, "indexed"),)):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE files (id INTEGER PRIMARY KEY, status TEXT, "
            "chunk_count INTEGER, processed_at TIMESTAMP, modified_at TIMESTAMP)"
        )
        conn.executemany("INSERT INTO files(id, status) VALUES (?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


def _rows(path):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT id, status FROM files ORDER BY id").fetchall()
    finally:
        conn.close()


def _run_reset(monkeypatch, db_path, lance_path):
    monkeypatch.setattr(
        rst,
        "settings",
        types.SimpleNamespace(sqlite_path=str(db_path), lancedb_path=lance_path),
    )
    output = io.StringIO()
    raised = None
    try:
        with redirect_stdout(output):
            rst.reset_all_embeddings()
    except BaseException as exc:  # noqa: BLE001 - capture refusal outcome
        raised = exc
    return output.getvalue(), raised


def _run_migrate(**kwargs):
    output = io.StringIO()
    raised = None
    try:
        with redirect_stdout(output):
            result = mig.run_migration(**kwargs)
    except BaseException as exc:  # noqa: BLE001 - capture refusal outcome
        result = None
        raised = exc
    return result, output.getvalue(), raised


def _containment_paths(base, leg):
    if leg == "equal":
        db_dir = base / "data"
        lance = db_dir
    elif leg == "ancestor":
        db_dir = base / "data"
        lance = base
    else:
        db_dir = base / "deep" / "inner"
        lance = base
    db_dir.mkdir(parents=True)
    db = db_dir / "app.db"
    _make_db(db)
    return db, lance


@pytest.mark.parametrize("leg", ["equal", "ancestor", "indirect"])
@pytest.mark.parametrize("dry_run,force", [(False, False), (True, False)])
def test_migrate_containment_precedes_dimension_detection(
    tmp_path, monkeypatch, leg, dry_run, force
):
    db, lance = _containment_paths(tmp_path / leg, leg)
    lance.mkdir(exist_ok=True)
    detected = []

    def detect_matching_dimension(path):
        detected.append(path)
        return rst.settings.embedding_dim

    monkeypatch.setattr(mig, "_detect_stored_dim", detect_matching_dimension)

    _, output, raised = _run_migrate(
        lancedb_path=lance, sqlite_path=db, dry_run=dry_run, force=force
    )

    assert isinstance(raised, SystemExit) and raised.code == 8
    assert not detected, "containment must run before dimension detection"
    assert str(db.resolve()) in output
    assert str(lance.resolve()) in output
    assert "nothing was migrated" in output.lower()
    assert _rows(db) == [(1, "indexed")]


def test_migrate_both_missing_keeps_exit_7_before_containment(tmp_path, monkeypatch):
    lance = tmp_path / "missing-store"
    db = lance / "app.db"
    monkeypatch.setattr(mig, "_detect_stored_dim", lambda path: pytest.fail("detected"))

    _, output, raised = _run_migrate(
        lancedb_path=lance, sqlite_path=db, dry_run=False, force=True
    )

    assert isinstance(raised, SystemExit) and raised.code == 7
    assert "neither path exists" in output.lower()
    assert not lance.exists()


def test_migrate_shared_prefix_sibling_is_not_containment(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    db = data / "app.db"
    _make_db(db, rows=((1, "archived"),))
    lance = tmp_path / "data-lance"
    lance.mkdir()
    monkeypatch.setattr(mig, "_detect_stored_dim", lambda path: rst.settings.embedding_dim)

    result, _, raised = _run_migrate(
        lancedb_path=lance, sqlite_path=db, dry_run=False, force=False
    )

    assert raised is None
    assert result == 0
    assert _rows(db) == [(1, "archived")]


def test_reset_missing_database_precedes_containment(tmp_path, monkeypatch):
    lance = tmp_path / "data"
    lance.mkdir()
    db = lance / "missing.db"

    output, raised = _run_reset(monkeypatch, db, lance)

    assert isinstance(raised, SystemExit) and raised.code == 8
    assert "does not exist" in output.lower()
    assert str(db) in output and str(lance) in output
    assert not db.exists()


def test_reset_link_refusal_precedes_containment(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    db = data / "app.db"
    _make_db(db)
    (data / "index.marker").write_text("index", encoding="utf-8")
    monkeypatch.setattr(rst, "_is_link_or_junction", lambda path: True)

    output, raised = _run_reset(monkeypatch, db, data)

    assert isinstance(raised, SystemExit) and raised.code == 8
    assert "symlink or junction" in output.lower()
    assert "nothing was reset or renamed" in output.lower()
    assert _rows(db) == [(1, "indexed")]
    assert (data / "index.marker").exists()


def test_reset_factory_lock_error_without_confirmed_writer_is_preserved(
    tmp_path, monkeypatch
):
    db = tmp_path / "app.db"
    _make_db(db)
    lance = tmp_path / "lancedb"
    lance.mkdir()
    factory_error = sqlite3.OperationalError("database is locked")

    def fail_factory(path):
        raise factory_error

    monkeypatch.setattr(rst, "get_db_connection", fail_factory)
    _, raised = _run_reset(monkeypatch, db, lance)

    assert raised is factory_error
    assert _rows(db) == [(1, "indexed")]
    assert not list(tmp_path.glob("*.rollback-*"))


def test_reset_factory_lock_error_with_writer_is_clean_refusal(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    _make_db(db)
    lance = tmp_path / "lancedb"
    lance.mkdir()
    (lance / "index.marker").write_text("index", encoding="utf-8")
    writer = sqlite3.connect(str(db), timeout=0)
    acquired = []
    original_factory = rst.get_db_connection

    def acquire_writer_then_open(path):
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE files SET status='indexed' WHERE id=1")
        acquired.append(True)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rst, "get_db_connection", acquire_writer_then_open)
    try:
        output, raised = _run_reset(monkeypatch, db, lance)
    finally:
        writer.rollback()
        writer.close()

    assert acquired
    assert isinstance(raised, SystemExit) and raised.code == 8
    assert str(db) in output and str(lance) in output
    assert "stop the application" in output.lower()
    assert _rows(db) == [(1, "indexed")]
    assert (lance / "index.marker").exists()
    assert not list(tmp_path.glob("*.rollback-*"))


def test_reset_writer_probe_does_not_wait_for_releasing_writer(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    _make_db(db)
    lance = tmp_path / "lancedb"
    lance.mkdir()
    marker = lance / "index.marker"
    marker.write_text("index", encoding="utf-8")
    writer = sqlite3.connect(str(db), timeout=0, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE files SET status='indexed' WHERE id=1")
    timer = threading.Timer(0.3, writer.rollback)
    timer.start()
    started = time.monotonic()
    try:
        output, raised = _run_reset(monkeypatch, db, lance)
        elapsed = time.monotonic() - started
    finally:
        timer.join()
        writer.close()

    assert isinstance(raised, SystemExit) and raised.code == 8
    assert elapsed < 2.0, f"writer probe blocked for {elapsed:.2f}s"
    assert str(db) in output and str(lance) in output
    assert _rows(db) == [(1, "indexed")]
    assert marker.exists()
    assert not list(tmp_path.glob("*.rollback-*"))


def test_reset_writer_released_control_completes(tmp_path, monkeypatch):
    db = tmp_path / "app.db"
    _make_db(db)
    lance = tmp_path / "lancedb"
    lance.mkdir()
    (lance / "index.marker").write_text("index", encoding="utf-8")
    writer = sqlite3.connect(str(db), timeout=0)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE files SET status='indexed' WHERE id=1")
    writer.rollback()
    writer.close()

    _, raised = _run_reset(monkeypatch, db, lance)

    assert raised is None
    assert _rows(db) == [(1, "pending")]
    assert lance.is_dir() and not list(lance.iterdir())
    assert list(tmp_path.glob("*.rollback-*"))


def test_reset_post_probe_writer_contention_refuses_before_rename(
    tmp_path, monkeypatch
):
    db = tmp_path / "app.db"
    _make_db(db)
    lance = tmp_path / "lancedb"
    lance.mkdir()
    marker = lance / "index.marker"
    marker.write_text("index", encoding="utf-8")
    writer = sqlite3.connect(str(db), timeout=0)
    original_factory = rst.get_db_connection

    def acquire_writer_then_return_connection(path):
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE files SET status='indexed' WHERE id=1")
        return original_factory(path)

    monkeypatch.setattr(rst, "get_db_connection", acquire_writer_then_return_connection)
    try:
        output, raised = _run_reset(monkeypatch, db, lance)
    finally:
        writer.rollback()
        writer.close()

    assert isinstance(raised, SystemExit) and raised.code == 8
    assert str(db) in output and str(lance) in output
    assert "stop the application" in output.lower()
    assert _rows(db) == [(1, "indexed")]
    assert marker.exists()
    assert not list(tmp_path.glob("*.rollback-*"))
