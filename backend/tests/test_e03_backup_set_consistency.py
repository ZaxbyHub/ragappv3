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

    dest = tmp_path / "dest"

    def factory(name):
        conn = lancedb.connect(str(dest / "lancedb"))
        connections.append(conn)
        return conn.open_table(name)

    outcome = {"restore": "ok", "error": "", "orphans": [], "file_ids": []}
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
        # The criterion's second branch: restore rejected the mismatched set.
        return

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
