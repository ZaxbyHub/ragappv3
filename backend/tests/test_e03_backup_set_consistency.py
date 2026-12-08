"""Issue #1177 acceptance check AC8 — a backup taken while the app runs must
either restore as a CROSS-STORE-CONSISTENT set, or restore must reject it.

RED at base, GREEN after the fix.

The base producer snapshots SQLite BEFORE it tags LanceDB and copies the tree,
with no write barrier in between (``scripts/backup_set.py``).  An ingest that
commits its ``files`` row and then adds its chunks therefore lands in the
LanceDB tag but NOT in the SQLite snapshot, and restore's only cross-store
check (journal ids) cannot see it — so the restored set carries vector rows
whose ``file_id`` is absent from the restored ``files`` table.

The check drives the race deterministically: the table passed to
``create_backup_set`` is a proxy whose ``tags.create`` FIRST commits
``files(id=99)`` into the live SQLite and adds a ``file_id=99`` chunk to the
live LanceDB table and THEN cuts the tag, so the tag captures the raced
vector.  Real ``lancedb`` and real SQLite are used (temp dirs only).

The clean control in this file runs the same harness WITHOUT the injected
ingest and must find zero orphan rows — it shows the harness itself is sound.

RED at base, GREEN after the fix.
"""

import gc
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import lancedb  # noqa: E402

from scripts import backup_set as backup_set_module  # noqa: E402
from scripts import restore as restore_module  # noqa: E402

TEST_KEY = b"0123456789abcdef0123456789abcdef"  # 32 bytes
SEEDED_FILE_IDS = (1, 2, 3, 4, 5)
RACED_FILE_ID = 99


def _key_provider():
    return (TEST_KEY, "v1")


def _seed_app_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
        for i in SEEDED_FILE_IDS:
            conn.execute("INSERT INTO files VALUES (?, ?)", (i, f"file-{i}"))
        conn.commit()
    finally:
        conn.close()


def _file_ids(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    try:
        return tuple(
            row[0]
            for row in conn.execute("SELECT id FROM files ORDER BY id").fetchall()
        )
    finally:
        conn.close()


class _RacingTags:
    """``table.tags`` proxy: commits the raced ingest, THEN cuts the tag."""

    def __init__(self, table, live_db, chunk_id, file_id):
        self._table = table
        self._live_db = live_db
        self._chunk_id = chunk_id
        self._file_id = file_id

    def create(self, tag, version):
        # The racing ingest: its SQLite commit lands AFTER the producer's
        # snapshot (so it is not in it), its vector add lands BEFORE the tag
        # is cut (so the tag captures it).
        conn = sqlite3.connect(str(self._live_db))
        try:
            conn.execute(
                "INSERT INTO files VALUES (?, ?)", (self._file_id, "raced")
            )
            conn.commit()
        finally:
            conn.close()
        self._table.add(
            [
                {
                    "chunk_id": self._chunk_id,
                    "file_id": self._file_id,
                    "text": "raced",
                }
            ]
        )
        return self._table.tags.create(tag, int(self._table.version))

    def __getattr__(self, name):
        return getattr(self._table.tags, name)


class _RacingTable:
    """Table proxy whose ``tags.create`` performs the raced ingest."""

    def __init__(self, table, live_db, chunk_id, file_id):
        self._table = table
        self.tags = _RacingTags(table, live_db, chunk_id, file_id)

    def __getattr__(self, name):
        return getattr(self._table, name)


def _run_scenario(tmp_path, monkeypatch, inject_race):
    """Create a backup set (with or without the raced ingest) and restore it.

    Returns a dict with the restore outcome and the orphan bookkeeping.
    """
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    lancedb_dir = src / "lancedb"

    connections = []
    db = lancedb.connect(str(lancedb_dir))
    connections.append(db)
    table = db.create_table(
        "chunks",
        data=[{"chunk_id": "1", "file_id": "1", "text": "seeded"}],
    )

    if inject_race:
        passed_table = _RacingTable(
            table, src / "app.db", str(RACED_FILE_ID), str(RACED_FILE_ID)
        )
    else:
        passed_table = table

    out = tmp_path / "set"
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)
    backup_set_module.create_backup_set(
        out,
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": passed_table},
        key_provider=_key_provider,
    )

    live_reader = lancedb.connect(str(lancedb_dir))
    connections.append(live_reader)
    live_table = live_reader.open_table("chunks")
    source_vector_ids = [
        str(value)
        for value in live_table.to_arrow().column("file_id").to_pylist()
    ]
    del live_table
    source_file_ids = {str(value) for value in _file_ids(src / "app.db")}

    dest = tmp_path / "dest"

    def factory(name):
        conn = lancedb.connect(str(dest / "lancedb"))
        connections.append(conn)
        return conn.open_table(name)

    outcome = {
        "restore": "ok",
        "error": "",
        "orphans": [],
        "file_ids": [],
        "source_vector_ids": source_vector_ids,
        "source_file_ids": sorted(source_file_ids),
        "restored_file_ids": [],
    }
    try:
        restore_module.restore_backup_set(
            out, dest, lancedb_factory=factory, key_provider=_key_provider
        )
    except restore_module.RestoreError as exc:
        outcome["restore"] = "rejected"
        outcome["error"] = str(exc).split(":")[0]
    finally:
        # Release every LanceDB handle before the temp dirs are removed
        # (Windows keeps open handles).
        connections.clear()
        del table, passed_table
        gc.collect()

    if outcome["restore"] == "ok":
        reader = lancedb.connect(str(dest / "lancedb"))
        try:
            restored_table = reader.open_table("chunks")
            file_ids = [
                str(value)
                for value in restored_table.to_arrow().column("file_id").to_pylist()
            ]
            del restored_table
        finally:
            del reader
            gc.collect()
        restored_db_ids = {str(value) for value in _file_ids(dest / "app.db")}
        outcome["file_ids"] = file_ids
        outcome["restored_file_ids"] = sorted(restored_db_ids)
        outcome["orphans"] = sorted(set(file_ids) - restored_db_ids)

    gc.collect()
    return outcome


def test_interleaved_ingest_set_is_rejected_or_restores_consistently(
    tmp_path, monkeypatch
):
    """AC8 (#1177.3): the raced set must be rejected or restore consistently.

    RED at base, GREEN after the fix.
    """
    tag = "AC8-CROSS-STORE-INCONSISTENT-SET-RESTORED"

    outcome = _run_scenario(tmp_path, monkeypatch, inject_race=True)

    if outcome["restore"] == "rejected":
        assert outcome["error"] == "vector reference evidence mismatch", (
            f"{tag}: restore was rejected for an unrelated reason: "
            f"{outcome['error']}"
        )
        assert str(RACED_FILE_ID) in outcome["source_vector_ids"]
        assert str(RACED_FILE_ID) in outcome["source_file_ids"]
        return

    assert str(RACED_FILE_ID) in outcome["source_vector_ids"]
    assert str(RACED_FILE_ID) in outcome["source_file_ids"]
    assert str(RACED_FILE_ID) in outcome["file_ids"]
    assert str(RACED_FILE_ID) in outcome["restored_file_ids"]
    orphans = outcome["orphans"]
    assert orphans == [], (
        f"{tag}: restore reported success but restored {len(orphans)} chunk "
        f"row(s) whose file_id is missing from the restored files table "
        f"({orphans}); the restored vector file_ids are "
        f"{outcome['file_ids']} — a set taken during an ingest must either "
        "restore consistently or be rejected"
    )


def test_clean_backup_set_restores_without_orphan_vectors(tmp_path, monkeypatch):
    """Control for AC8: the same harness WITHOUT the injected ingest is clean.

    GREEN at base, GREEN after the fix.
    """
    tag = "AC8-CONTROL-HARNESS-UNSOUND"

    outcome = _run_scenario(tmp_path, monkeypatch, inject_race=False)

    assert outcome["restore"] == "ok", (
        f"{tag}: the clean backup set was rejected: {outcome['error']}"
    )
    assert outcome["orphans"] == [], (
        f"{tag}: the clean backup set restored {len(outcome['orphans'])} "
        f"orphan chunk row(s) ({outcome['orphans']}) — the harness itself "
        "is unsound"
    )


def _make_wal_snapshot(path: Path) -> bytes:
    writer = sqlite3.connect(str(path))
    pin = None
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE files (id INTEGER PRIMARY KEY)")
        writer.execute(
            "CREATE TABLE migration_journal "
            "(id INTEGER PRIMARY KEY, migration_name TEXT, detail TEXT)"
        )
        writer.commit()
        pin = sqlite3.connect(str(path))
        pin.execute("BEGIN")
        pin.execute("SELECT id FROM files").fetchall()
        writer.executemany("INSERT INTO files VALUES (?)", [(4,), (9,)])
        writer.execute(
            "INSERT INTO migration_journal VALUES (?, ?, ?)",
            (12, "index_generation:12", "generation detail"),
        )
        writer.commit()
        assert Path(f"{path}-wal").stat().st_size > 0
        return backup_set_module.snapshot_sqlite(path)
    finally:
        if pin is not None:
            pin.close()
        writer.close()


def test_snapshot_readers_roundtrip_real_wal_snapshot(tmp_path):
    snapshot_bytes = _make_wal_snapshot(tmp_path / "wal-app.db")

    assert backup_set_module.sqlite_file_ids_from_bytes(snapshot_bytes) == {"4", "9"}
    assert backup_set_module._snapshot_generation_binding(snapshot_bytes) == {
        "id": 12,
        "name": "index_generation:12",
        "detail": "generation detail",
    }


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        ("file_ids", {"4", "9"}),
        (
            "generation",
            {"id": 12, "name": "index_generation:12", "detail": "generation detail"},
        ),
    ],
)
def test_live_sqlite_readers_quote_hash_in_database_path(tmp_path, reader, expected):
    live_db = tmp_path / "live#directory" / "app.db"
    live_db.parent.mkdir()
    conn = sqlite3.connect(str(live_db))
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE migration_journal "
            "(id INTEGER PRIMARY KEY, migration_name TEXT, detail TEXT)"
        )
        conn.executemany("INSERT INTO files VALUES (?)", [(4,), (9,)])
        conn.execute(
            "INSERT INTO migration_journal VALUES (?, ?, ?)",
            (12, "index_generation:12", "generation detail"),
        )
        conn.commit()
    finally:
        conn.close()

    assert "#" in str(live_db)
    if reader == "file_ids":
        result = backup_set_module.live_file_ids(live_db)
    else:
        result = backup_set_module.live_generation_binding(live_db)

    assert result == expected


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        ("file_ids", {"4", "9"}),
        (
            "generation",
            {"id": 12, "name": "index_generation:12", "detail": "generation detail"},
        ),
    ],
)
def test_snapshot_readers_quote_hash_in_temp_paths(
    tmp_path, monkeypatch, reader, expected
):
    import tempfile

    snapshot_bytes = _make_wal_snapshot(tmp_path / f"wal-hash-{reader}.db")
    snapshot_dir = tmp_path / "snapshot#directory"
    snapshot_dir.mkdir()
    real_mkstemp = tempfile.mkstemp
    temp_paths = []

    def mkstemp(*, suffix):
        fd, name = real_mkstemp(suffix=suffix, dir=snapshot_dir)
        temp_paths.append(Path(name))
        return fd, name

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)

    if reader == "file_ids":
        result = backup_set_module.sqlite_file_ids_from_bytes(snapshot_bytes)
    else:
        result = backup_set_module._snapshot_generation_binding(snapshot_bytes)

    assert result == expected
    assert len(temp_paths) == 1
    assert temp_paths[0].parent == snapshot_dir


@pytest.mark.parametrize("reader", ["file_ids", "generation"])
def test_snapshot_reader_fails_closed_when_tempfile_unlink_fails(
    tmp_path, monkeypatch, reader
):
    import os
    import tempfile

    snapshot_bytes = _make_wal_snapshot(tmp_path / f"wal-{reader}.db")
    leftover = tmp_path / f"leftover-{reader}.db"

    def mkstemp(suffix):
        del suffix
        return os.open(leftover, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600), str(leftover)

    real_unlink = os.unlink

    def fail_unlink(path, *args, **kwargs):
        if Path(path) == leftover:
            raise OSError("forced unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(backup_set_module.os, "unlink", fail_unlink)

    with pytest.raises(backup_set_module.BackupError, match="leftover path") as exc:
        if reader == "file_ids":
            backup_set_module.sqlite_file_ids_from_bytes(snapshot_bytes)
        else:
            backup_set_module._snapshot_generation_binding(snapshot_bytes)

    assert str(leftover) in str(exc.value)
    assert leftover.exists()


def test_snapshot_reader_reports_unlink_failure_with_all_cleanup_errors(
    tmp_path, monkeypatch
):
    import os
    import tempfile

    snapshot_bytes = _make_wal_snapshot(tmp_path / "wal-cleanup-errors.db")
    leftover = tmp_path / "leftover-cleanup-errors.db"
    close_error = sqlite3.ProgrammingError("forced connection close failure")
    unlink_error = OSError("forced plaintext unlink failure")
    real_connect = sqlite3.connect
    real_unlink = os.unlink

    class FailingCloseConnection:
        def __init__(self, connection):
            self._connection = connection

        def close(self):
            self._connection.close()
            raise close_error

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def mkstemp(suffix):
        del suffix
        return os.open(leftover, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600), str(leftover)

    def connect(*args, **kwargs):
        return FailingCloseConnection(real_connect(*args, **kwargs))

    def fail_unlink(path, *args, **kwargs):
        if Path(path) == leftover:
            raise unlink_error
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(backup_set_module.sqlite3, "connect", connect)
    monkeypatch.setattr(backup_set_module.os, "unlink", fail_unlink)

    with pytest.raises(backup_set_module.SnapshotCleanupError) as exc:
        backup_set_module.sqlite_file_ids_from_bytes(snapshot_bytes)

    assert str(leftover) in str(exc.value)
    assert str(close_error) in str(exc.value)
    assert str(unlink_error) in str(exc.value)
    assert exc.value.__cause__ is unlink_error
    assert leftover.exists()


def test_retry_reopens_handles_and_rediscovers_current_table_inventory(
    tmp_path, monkeypatch
):
    lancedb_dir = tmp_path / "lancedb"
    lancedb_dir.mkdir()
    original_table = type("Table", (), {"version": 1})()
    refreshed_table = type("Table", (), {"version": 7})()
    late_table = type("Table", (), {"version": 3})()
    opened = []
    late_table_created = False

    class LiveDB:
        def list_tables(self, page_token=None):
            names = ["chunks"]
            if late_table_created:
                names.append("late_table")
            return type(
                "Response", (), {"tables": names, "page_token": None}
            )()

        def open_table(self, name):
            opened.append(name)
            return {"chunks": refreshed_table, "late_table": late_table}[name]

    class LanceDB:
        def __init__(self):
            self.connections = 0

        def connect(self, path):
            assert path == str(lancedb_dir)
            self.connections += 1
            return LiveDB()

    fake_lancedb = LanceDB()
    monkeypatch.setitem(sys.modules, "lancedb", fake_lancedb)
    attempts = []

    def write_set(staging, **kwargs):
        nonlocal late_table_created
        tables = kwargs["lancedb_tables"]
        attempts.append(tables)
        if tables["chunks"].version != 7:
            late_table_created = True
            raise backup_set_module.BackupError("generation changed")
        staging.mkdir()
        (staging / backup_set_module.MANIFEST_NAME).write_text("{}")

    monkeypatch.setattr(backup_set_module, "_write_set", write_set)
    output = tmp_path / "set"
    backup_set_module.create_backup_set(
        output,
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": original_table},
    )

    assert attempts[0]["chunks"] is original_table
    assert fake_lancedb.connections == 1
    assert opened == ["chunks", "late_table"]
    assert attempts[1] == {"chunks": refreshed_table, "late_table": late_table}
    assert attempts[1]["chunks"].version != attempts[0]["chunks"].version


def test_retry_real_lancedb_second_handle_observes_new_generation(
    tmp_path, monkeypatch
):
    lancedb_dir = tmp_path / "lancedb"
    db = lancedb.connect(str(lancedb_dir))
    original_table = db.create_table(
        "chunks", data=[{"chunk_id": "1", "file_id": "1", "text": "seeded"}]
    )
    original_version = int(original_table.version)
    attempts = []

    def write_set(staging, **kwargs):
        table = kwargs["lancedb_tables"]["chunks"]
        attempts.append((table, int(table.version)))
        if len(attempts) == 1:
            writer_db = lancedb.connect(str(lancedb_dir))
            writer_table = writer_db.open_table("chunks")
            writer_table.add(
                [{"chunk_id": "2", "file_id": "2", "text": "second handle"}]
            )
            assert int(writer_table.version) > original_version
            raise backup_set_module.BackupError("retry after generation changed")
        assert int(table.version) > original_version
        assert table.count_rows() == 2
        staging.mkdir()
        (staging / backup_set_module.MANIFEST_NAME).write_text("{}")

    monkeypatch.setattr(backup_set_module, "_write_set", write_set)
    backup_set_module.create_backup_set(
        tmp_path / "set",
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": original_table},
    )

    assert attempts[0][0] is original_table
    assert attempts[0][1] == original_version
    assert attempts[1][0] is not original_table
    assert attempts[1][1] > attempts[0][1]
    del original_table, db
    gc.collect()


def test_dropped_live_table_returns_restart_verdict(tmp_path, monkeypatch):
    staged = {"chunks": backup_set_module._TableScan(
        "tag", backup_set_module._TableRefs({"missing-file"}, 0, True, 1)
    )}
    scan_calls = []

    def scan_tagged_refs(path, tables, *, latest=False):
        scan_calls.append(latest)
        return {} if latest else staged

    monkeypatch.setattr(backup_set_module, "scan_tagged_refs", scan_tagged_refs)
    monkeypatch.setattr(backup_set_module, "live_generation_binding", lambda path: {"id": 1})
    monkeypatch.setattr(backup_set_module, "live_file_ids", lambda path: set())
    import sqlite3; sqlite3.connect(str(tmp_path / "app.db")).close()
    state = backup_set_module._WriteState(
        {}, None, [{"table": "chunks", "tag": "tag"}], tmp_path / "staged",
        set(), {"id": 1}, lambda _: None, {"id": 1},
    )

    verdict = backup_set_module._reconcile_vector_refs(
        state, tmp_path / "app.db", tmp_path / "lancedb"
    )

    assert verdict.action == "restart"
    assert "dropped" in verdict.reason
    assert scan_calls == [False, True]


def test_reconciliation_scans_live_tables_once_for_all_candidates(
    tmp_path, monkeypatch
):
    staged = {
        "first": backup_set_module._TableScan(
            "first-tag", backup_set_module._TableRefs({"missing-one"}, 0, True, 1)
        ),
        "second": backup_set_module._TableScan(
            "second-tag", backup_set_module._TableRefs({"missing-two"}, 0, True, 1)
        ),
    }
    live = {
        name: backup_set_module._TableScan(
            scan.tag, backup_set_module._TableRefs(scan.refs.file_ids, 0, True, 1)
        )
        for name, scan in staged.items()
    }
    scan_calls = []

    def scan_tagged_refs(path, tables, *, latest=False):
        scan_calls.append(latest)
        return live if latest else staged

    monkeypatch.setattr(backup_set_module, "scan_tagged_refs", scan_tagged_refs)
    monkeypatch.setattr(backup_set_module, "live_generation_binding", lambda path: {"id": 1})
    monkeypatch.setattr(backup_set_module, "live_file_ids", lambda path: set())
    import sqlite3; sqlite3.connect(str(tmp_path / "app.db")).close()
    state = backup_set_module._WriteState(
        {}, None,
        [{"table": name, "tag": scan.tag} for name, scan in staged.items()],
        tmp_path / "staged", set(), {"id": 1}, lambda _: None, {"id": 1},
    )

    verdict = backup_set_module._reconcile_vector_refs(
        state, tmp_path / "app.db", tmp_path / "lancedb"
    )

    assert verdict.action == "publish"
    assert scan_calls == [False, True]


def test_retry_uses_fresh_staging_after_partial_cleanup_failure(
    tmp_path, monkeypatch, caplog
):
    partial_cleanup_calls = []
    staging_paths = []
    cleanup_error = OSError("forced staging cleanup failure")

    def leave_partial_staging(path, **kwargs):
        partial_cleanup_calls.append(Path(path))
        raise cleanup_error

    def write_set(staging, **kwargs):
        staging_paths.append(staging)
        staging.mkdir(exist_ok=True)
        if len(staging_paths) == 1:
            (staging / "stale.marker").write_text("failed attempt")
            raise backup_set_module.BackupError("restart")
        (staging / backup_set_module.MANIFEST_NAME).write_text("{}")

    monkeypatch.setattr(backup_set_module.shutil, "rmtree", leave_partial_staging)
    monkeypatch.setattr(backup_set_module, "_write_set", write_set)
    output = tmp_path / "set"

    backup_set_module.create_backup_set(output)

    assert len(staging_paths) == 2
    assert staging_paths[0] != staging_paths[1]
    assert partial_cleanup_calls == [staging_paths[0]]
    assert any(
        record.levelname == "WARNING"
        and str(staging_paths[0]) in record.getMessage()
        and str(cleanup_error) in record.getMessage()
        for record in caplog.records
    )
    assert not (output / "stale.marker").exists()


def test_terminal_staging_cleanup_failure_is_logged_and_preserves_failure(
    tmp_path, monkeypatch, caplog
):
    staging_paths = []
    rolled_back_tags = []
    cleanup_error = OSError("forced terminal staging cleanup failure")

    class Tags:
        def delete(self, tag):
            rolled_back_tags.append(tag)

    table = type("Table", (), {"tags": Tags()})()

    def fail_staging_cleanup(path, **kwargs):
        raise cleanup_error

    def fail_write_set(staging, **kwargs):
        staging_paths.append(staging)
        staging.mkdir(exist_ok=True)
        kwargs["created_tags"].append((table, f"tag-{len(staging_paths)}"))
        raise backup_set_module.BackupError("reconciliation failed")

    monkeypatch.setattr(backup_set_module.shutil, "rmtree", fail_staging_cleanup)
    monkeypatch.setattr(backup_set_module, "_write_set", fail_write_set)

    with pytest.raises(
        backup_set_module.BackupError,
        match="^vector reference reconciliation exhausted attempts: reconciliation failed$",
    ) as exc:
        backup_set_module.create_backup_set(tmp_path / "set")

    assert str(exc.value) == (
        "vector reference reconciliation exhausted attempts: reconciliation failed"
    )
    assert len(staging_paths) == backup_set_module._VECTOR_REF_ATTEMPTS
    terminal_staging = staging_paths[-1]
    assert rolled_back_tags == [f"tag-{index}" for index in range(1, len(staging_paths) + 1)]
    assert terminal_staging.exists()
    assert any(
        record.levelname == "WARNING"
        and str(terminal_staging) in record.getMessage()
        and str(cleanup_error) in record.getMessage()
        for record in caplog.records
    )


def test_snapshot_cleanup_failure_is_not_retried_and_rolls_back(
    tmp_path, monkeypatch
):
    import os
    import tempfile

    data_dir = tmp_path / "data"
    sqlite_path = data_dir / "app.db"
    _seed_app_db(sqlite_path)
    leftover_paths = []
    reader_calls = []
    staging_paths = []
    deleted_tags = []
    cleanup_error = OSError("forced plaintext snapshot unlink failure")
    real_snapshot_reader = backup_set_module._read_snapshot_bytes
    real_write_set = backup_set_module._write_set

    class Tags:
        def delete(self, tag):
            deleted_tags.append(tag)

    table = type("Table", (), {"tags": Tags()})()

    def mkstemp(suffix):
        del suffix
        path = tmp_path / f"plaintext-{len(leftover_paths)}.db"
        leftover_paths.append(path)
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600), str(path)

    real_unlink = os.unlink

    def fail_first_snapshot_unlink(path, *args, **kwargs):
        if Path(path) == leftover_paths[0]:
            raise cleanup_error
        return real_unlink(path, *args, **kwargs)

    def count_snapshot_reader(*args, **kwargs):
        reader_calls.append(args[0])
        return real_snapshot_reader(*args, **kwargs)

    def write_set(staging, **kwargs):
        staging_paths.append(staging)
        staging.mkdir()
        kwargs["created_tags"].append((table, f"tag-{len(staging_paths)}"))
        real_write_set(
            staging,
            lancedb_dir=None,
            lancedb_tables=None,
            vault_dirs=(),
            draft_room_dir=None,
            key_provider=_key_provider,
            created_tags=kwargs["created_tags"],
        )

    monkeypatch.setattr(backup_set_module.settings, "data_dir", data_dir)
    monkeypatch.setattr(backup_set_module, "_read_snapshot_bytes", count_snapshot_reader)
    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(backup_set_module.os, "unlink", fail_first_snapshot_unlink)
    monkeypatch.setattr(backup_set_module, "_write_set", write_set)

    with pytest.raises(backup_set_module.BackupError) as exc:
        backup_set_module.create_backup_set(tmp_path / "set")

    assert len(reader_calls) == 1
    assert exc.type is backup_set_module.SnapshotCleanupError
    assert str(leftover_paths[0]) in str(exc.value)
    assert exc.value.__cause__ is cleanup_error
    assert len(staging_paths) == 1
    assert not (tmp_path / "set").exists()
    assert deleted_tags == ["tag-1"]
    assert not staging_paths[0].exists()
    assert leftover_paths[0].exists()
