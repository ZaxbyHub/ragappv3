"""Acceptance checks for issue #1080 — reset_embeddings refuses unusable
databases BEFORE any wipe.

Frozen issue-tracer checks. Each test encodes the POST-fix contract, so it is
RED at base, GREEN after the fix. The Phase-2 reproduction falsified the
issue's stated mechanism (the wipe does NOT run on these states at base): with
no ``files`` table — or a missing database file, which ``get_db_connection``
first materializes as a stray empty file — the unguarded core
``UPDATE files ...`` crashes with an unhandled ``sqlite3.OperationalError``
traceback instead of the sibling migrate guard's taxonomy refusal. The checks
therefore pin the CLEAN-REFUSAL semantics the ACs demand:

- AC4 (test_no_files_table_refuses_before_wipe): a sqlite file WITHOUT a
  ``files`` table plus a sentinel LanceDB directory must produce a clean
  non-zero refusal naming BOTH paths (a refusal message, not just the startup
  banner), never an unhandled sqlite traceback — and the index survives.
- AC5 (test_missing_database_refuses_before_wipe): same shape with the sqlite
  path missing entirely; additionally the refusal must fire BEFORE any
  database file is created (at base the script materializes a stray empty
  database via ``sqlite3.connect`` before crashing).

Importing scripts/reset_embeddings.py pulls in backend.app.config settings,
which validates env vars; backend/tests/conftest.py sets
ADMIN_SECRET_TOKEN/USERS_ENABLED/JWT_SECRET_KEY in pytest_configure (before
collection), so a normal module-level import is fine here.
"""

import importlib.util
import io
import sqlite3
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "reset_embeddings.py"

sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "backend"))

_spec = importlib.util.spec_from_file_location("rst_embs_checks", _SCRIPT)
rst = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rst)


def _run_reset(monkeypatch, db_path, lancedb_dir):
    """Point the loaded script at the temp stores and capture its behavior.

    The real Settings' sqlite_path is a read-only property, so the script's
    module global is swapped for a plain namespace (the test_b16 pattern).
    Returns (captured stdout, raised exception-or-None); the assertions —
    not this harness — discriminate clean refusals from crashes.
    """
    monkeypatch.setattr(
        rst,
        "settings",
        types.SimpleNamespace(sqlite_path=str(db_path), lancedb_path=lancedb_dir),
    )
    buf = io.StringIO()
    raised = None
    try:
        with redirect_stdout(buf):
            rst.reset_all_embeddings()
    except BaseException as exc:  # noqa: BLE001 - probe captures everything
        raised = exc
    return buf.getvalue(), raised


def _assert_clean_refusal_naming_both_paths(out, raised, db_path, lancedb_dir):
    """The #1080 refusal contract: SystemExit(8) mirroring the migrate guard's
    taxonomy, both paths named in a refusal message, no sqlite traceback."""
    low = out.lower()
    # (a) a CLEAN refusal — never an unhandled sqlite3.OperationalError.
    assert not isinstance(raised, sqlite3.OperationalError), (
        "reset_embeddings died with an unhandled sqlite3.OperationalError "
        f"traceback instead of a clean refusal (#1080): {raised!r}"
    )
    # (b) the refusal is a real non-zero exit with the migrate guard's exit-8
    # taxonomy code — a printed ERROR alone (function returning normally) is
    # NOT a refusal (plan-critic round 1 tightening).
    assert isinstance(raised, SystemExit) and raised.code == 8, (
        "reset_embeddings must refuse with SystemExit(8) mirroring the "
        f"migrate guard taxonomy (#1080); raised={raised!r}"
    )
    printed_refusal = "refus" in low or "error" in low
    assert printed_refusal, (
        "output carries no refusal-indicating phrase (#1080); output tail="
        + repr(out[-400:])
    )
    # (c) the REFUSAL BLOCK itself names BOTH the sqlite path and the LanceDB
    # path — scoped to the output AFTER the "ERROR:" line so the startup
    # banner (which prints both paths before any check runs) cannot satisfy
    # the assertion on its own (implementation-review round 1, M4 probe).
    refusal_block = out.split("ERROR:", 1)[-1] if "ERROR:" in out else ""
    assert refusal_block, (
        "no ERROR refusal block in the output (#1080); output tail="
        + repr(out[-400:])
    )
    assert str(db_path) in refusal_block, (
        f"the refusal block does not name the sqlite path (#1080): {str(db_path)!r}"
    )
    assert str(lancedb_dir) in refusal_block, (
        f"the refusal block does not name the LanceDB path (#1080): {str(lancedb_dir)!r}"
    )


def test_no_files_table_refuses_before_wipe(tmp_path, monkeypatch):
    """AC4 (#1080): files table absent + LanceDB index present -> clean
    non-zero refusal naming both paths, before any rmtree; index survives."""
    db_path = tmp_path / "app.db"
    conn = sqlite3.connect(str(db_path))
    # A sqlite file WITHOUT a files table (a single unrelated table).
    conn.executescript("CREATE TABLE unrelated (id INTEGER PRIMARY KEY);")
    conn.commit()
    conn.close()
    lancedb_dir = tmp_path / "lancedb"
    lancedb_dir.mkdir()
    marker = lancedb_dir / "sentinel.marker"
    marker.write_text("live vectors", encoding="utf-8")

    out, raised = _run_reset(monkeypatch, db_path, lancedb_dir)

    _assert_clean_refusal_naming_both_paths(out, raised, db_path, lancedb_dir)
    # (c) the index survived: no wipe ran before the refusal.
    assert marker.exists(), "the sentinel index file was destroyed (#1080)"
    assert lancedb_dir.is_dir()


def test_missing_database_refuses_before_wipe(tmp_path, monkeypatch):
    """AC5 (#1080): database file missing + LanceDB index present -> clean
    non-zero refusal naming both paths, before any wipe AND before any
    database file is created; index survives."""
    db_path = tmp_path / "app.db"  # deliberately NOT created
    lancedb_dir = tmp_path / "lancedb"
    lancedb_dir.mkdir()
    marker = lancedb_dir / "sentinel.marker"
    marker.write_text("live vectors", encoding="utf-8")
    assert not db_path.exists()

    out, raised = _run_reset(monkeypatch, db_path, lancedb_dir)

    _assert_clean_refusal_naming_both_paths(out, raised, db_path, lancedb_dir)
    # The refusal must fire BEFORE any database file is materialized at the
    # misconfigured path (at base get_db_connection's sqlite3.connect creates
    # a stray empty database before the crash).
    assert not db_path.exists(), (
        "reset_embeddings materialized a stray database file at the missing "
        "path before refusing (#1080)"
    )
    # The index survived: no wipe ran before the refusal.
    assert marker.exists(), "the sentinel index file was destroyed (#1080)"
    assert lancedb_dir.is_dir()


# ---------------------------------------------------------------------------
# Issue #1100 AC1 — the live-writer refusal (the sibling script's probe)
# ---------------------------------------------------------------------------


def _seed_files_table(path):
    """A WAL application database with two rows claiming vectors."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            "CREATE TABLE files (id INTEGER PRIMARY KEY, file_name TEXT,"
            " status TEXT, chunk_count INTEGER, processed_at TIMESTAMP,"
            " modified_at TIMESTAMP)"
        )
        conn.executemany(
            "INSERT INTO files VALUES (?, 'doc.txt', ?, ?, NULL, NULL)",
            [(1, "indexed", 5), (2, "partial", 2)],
        )
        conn.commit()
    finally:
        conn.close()


def _all_file_rows(path):
    """Every column of every files row, ordered by id."""
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("SELECT * FROM files ORDER BY id").fetchall()
    finally:
        conn.close()


def test_live_writer_refused_before_reset(tmp_path, monkeypatch):
    """AC1 (#1100 AC1): while another connection holds the application SQLite
    database in a write transaction, ``reset_embeddings`` must refuse with
    stop-the-app guidance BEFORE the status reset commits — a non-zero clean
    exit naming both store paths, every ``files`` row unchanged, and the
    LanceDB directory untouched (no rollback sibling). It must NOT surface a
    raw ``sqlite3.OperationalError``.

    The control leg (same harness, no writer held) must reset cleanly, so a
    refusal cannot be confused with a broken harness.

    DISCLOSURE: the script's own ``get_db_connection`` is wrapped to set
    ``PRAGMA busy_timeout=1500`` after the real constructor (which sets 30 000
    ms), exactly as the issue #1100 reproduction probe does. At the base
    revision the reset's ``UPDATE`` therefore waits ~1.5 s instead of ~30 s
    before the raw ``sqlite3.OperationalError`` escapes; the exception CLASS
    and the absence of a clean refusal are the same at the real timeout, so
    the shortened wait changes only the wall clock.

    RED at base, GREEN after the fix.
    """
    real_get_db_connection = rst.get_db_connection

    def _short_busy_get_db_connection(sqlite_path):
        conn = real_get_db_connection(sqlite_path)
        conn.execute("PRAGMA busy_timeout=1500")
        return conn

    monkeypatch.setattr(rst, "get_db_connection", _short_busy_get_db_connection)

    # --- the refusal leg: a second connection holds BEGIN IMMEDIATE --------
    db_path = tmp_path / "app.db"
    _seed_files_table(db_path)
    lancedb_dir = tmp_path / "lancedb"
    lancedb_dir.mkdir()
    marker = lancedb_dir / "sentinel.marker"
    marker.write_text("live vectors", encoding="utf-8")
    rows_before = _all_file_rows(db_path)

    writer = sqlite3.connect(str(db_path))
    writer.execute("PRAGMA busy_timeout=1500")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE files SET status='indexed' WHERE id=2")
    try:
        out, raised = _run_reset(monkeypatch, db_path, lancedb_dir)
    finally:
        writer.rollback()
        writer.close()

    assert not isinstance(raised, sqlite3.OperationalError), (
        "AC1: reset_embeddings escaped with a raw sqlite3.OperationalError "
        "instead of refusing cleanly while another connection held the "
        f"database in a write transaction: {raised!r}"
    )
    assert isinstance(raised, SystemExit) and raised.code != 0, (
        "AC1: reset_embeddings must refuse with a non-zero exit while the "
        f"database is locked by a live writer; raised={raised!r}"
    )
    refusal_block = out.split("ERROR:", 1)[-1] if "ERROR:" in out else ""
    assert refusal_block, (
        "AC1: the refusal printed no ERROR block; output tail=" + repr(out[-400:])
    )
    assert str(db_path) in refusal_block, (
        f"AC1: the refusal block does not name the SQLite path {str(db_path)!r}"
    )
    assert str(lancedb_dir) in refusal_block, (
        f"AC1: the refusal block does not name the LanceDB path "
        f"{str(lancedb_dir)!r}"
    )
    lowered = refusal_block.lower()
    stop_the_app = (
        "stop the app",
        "stop it first",
        "stop the application",
        "still running",
        "docker compose stop",
        "stop knowledgevault",
    )
    assert any(phrase in lowered for phrase in stop_the_app), (
        "AC1: the refusal carries no stop-the-app guidance; refusal block="
        + repr(refusal_block[-400:])
    )
    assert _all_file_rows(db_path) == rows_before, (
        "AC1: the status reset committed while the database was held by a "
        f"live writer (before: {rows_before}, after: {_all_file_rows(db_path)})"
    )
    assert marker.exists(), (
        "AC1: the LanceDB index was destroyed while the refusal was pending"
    )
    assert not any(".rollback-" in p.name for p in tmp_path.iterdir()), (
        "AC1: the LanceDB index was renamed to a rollback sibling despite the "
        "live-writer refusal"
    )

    # --- the control leg: no writer held, the same harness resets cleanly --
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    control_db = control_dir / "app.db"
    _seed_files_table(control_db)
    control_lance = control_dir / "lancedb"
    control_lance.mkdir()
    (control_lance / "sentinel.marker").write_text("live vectors", encoding="utf-8")

    out, raised = _run_reset(monkeypatch, control_db, control_lance)

    assert raised is None, (
        f"AC1 (control): the reset raised with no live writer held: {raised!r}"
    )
    control_rows = _all_file_rows(control_db)
    assert control_rows and all(row[2] == "pending" for row in control_rows), (
        "AC1 (control): the no-writer reset did not move the rows to pending: "
        f"{control_rows}"
    )
    assert any(
        ".rollback-" in p.name for p in control_dir.iterdir()
    ), "AC1 (control): the no-writer reset preserved no rollback sibling"
    assert control_lance.exists() and not any(control_lance.iterdir()), (
        "AC1 (control): the no-writer reset did not recreate the live index "
        "directory empty"
    )
