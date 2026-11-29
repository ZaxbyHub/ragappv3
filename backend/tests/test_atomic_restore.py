"""Issue #1177 acceptance check AC12 — a restore that rejects a LATE member
must leave the destination exactly as it was.

GREEN at base, GREEN after the fix.

Restore is all-or-nothing: every manifest digest is verified in a private
staging directory before the destination is touched, so a rejection (here a
digest mismatch on the LAST manifest item, detected after the SQLite
artifact and the vector tree were staged) must leave the destination's DB
records, its vector generation (table version and tag list) and its
filesystem digests byte-identical.

Real ``lancedb`` and real SQLite are used (temp dirs only).

GREEN at base, GREEN after the fix.
"""

import gc
import hashlib
import json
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
SEEDED_ROW_IDS = (1, 2, 3)


def _key_provider():
    return (TEST_KEY, "v1")


def _seed_app_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
        for i in SEEDED_FILE_IDS:
            conn.execute("INSERT INTO files VALUES (?, ?)", (i, f"file-{i}"))
        for i in SEEDED_ROW_IDS:
            conn.execute("INSERT INTO t VALUES (?, ?)", (i, f"row-{i}"))
        conn.commit()
    finally:
        conn.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fin:
        for chunk in iter(lambda: fin.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dest_state(dest: Path) -> dict:
    """The destination's DB records, vector generation and filesystem digests."""
    conn = sqlite3.connect(str(dest / "app.db"))
    try:
        files = conn.execute("SELECT id, name FROM files ORDER BY id").fetchall()
        rows = conn.execute("SELECT id, val FROM t ORDER BY id").fetchall()
    finally:
        conn.close()

    lancedb_conn = lancedb.connect(str(dest / "lancedb"))
    try:
        table = lancedb_conn.open_table("chunks")
        state = {
            "vector_version": int(table.version),
            "vector_tags": sorted(table.tags.list()),
            "vector_rows": table.count_rows(),
        }
        del table
    finally:
        del lancedb_conn
        gc.collect()

    state["db_files"] = files
    state["db_rows"] = rows
    state["digests"] = {
        path.relative_to(dest).as_posix(): _sha256(path)
        for path in sorted(dest.rglob("*"))
        if path.is_file()
    }
    return state


def test_restore_rejecting_late_member_preserves_destination_state(
    tmp_path, monkeypatch
):
    """AC12 (#1177.7): the destination survives a late-member rejection.

    GREEN at base, GREEN after the fix.
    """
    tag = "AC12-DESTINATION-NOT-PRESERVED"

    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    lancedb_dir = src / "lancedb"
    vault = src / "vaults" / "7"
    vault.mkdir(parents=True)
    (vault / "file.txt").write_bytes(b"vault-bytes")
    draft = src / "draft-room"
    draft.mkdir()
    (draft / "note.txt").write_bytes(b"draft-bytes")

    db = lancedb.connect(str(lancedb_dir))
    table = db.create_table(
        "chunks",
        data=[{"chunk_id": "1", "file_id": "1", "text": "seeded"}],
    )

    out = tmp_path / "set"
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)
    backup_set_module.create_backup_set(
        out,
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": table},
        vault_dirs=[vault],
        draft_room_dir=draft,
        key_provider=_key_provider,
    )
    del table, db
    gc.collect()

    dest = tmp_path / "dest"
    connections = []

    def factory(name):
        conn = lancedb.connect(str(dest / "lancedb"))
        connections.append(conn)
        return conn.open_table(name)

    try:
        restore_module.restore_backup_set(
            out, dest, lancedb_factory=factory, key_provider=_key_provider
        )
    except Exception as exc:  # noqa: BLE001 — the exception text IS the signal
        pytest.fail(
            f"{tag}: the initial restore of the fresh set failed: "
            f"{type(exc).__name__}: {exc}"
        )
    connections.clear()
    gc.collect()

    before = _dest_state(dest)

    # Corrupt the digest of a file in the LAST manifest item: the rejection
    # happens after the SQLite artifact and the vector tree were staged.
    manifest = json.loads(
        (out / "backup_manifest.json").read_text(encoding="utf-8")
    )
    last_item = manifest["items"][-1]
    victim = sorted(last_item["files"])[0]
    (out / last_item["path"] / victim).write_bytes(b"corrupted-late-member")

    rejection = None
    try:
        restore_module.restore_backup_set(
            out, dest, lancedb_factory=factory, key_provider=_key_provider
        )
    except restore_module.RestoreError as exc:
        rejection = exc
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: the late-member restore raised {type(exc).__name__}: {exc}"
        )
    connections.clear()
    gc.collect()

    assert rejection is not None, (
        f"{tag}: the corrupted late member was NOT rejected — the restore "
        "reported success instead of refusing the set"
    )
    assert "digest mismatch" in str(rejection), (
        f"{tag}: the late member was not rejected on its digest: "
        f"{str(rejection).split(':')[0]}"
    )

    after = _dest_state(dest)
    differing = sorted(
        key for key in set(before) | set(after) if before.get(key) != after.get(key)
    )
    assert not differing, (
        f"{tag}: the destination changed across the rejected restore "
        f"(differing state keys: {differing})"
    )
