"""Operator-entrypoint regressions for backup, restore, and migration CLIs."""

import gc
import hashlib
import json
import os
import sqlite3
from types import SimpleNamespace

import lancedb
import pytest
from scripts._backup_cipher import is_chunked

from scripts import backup_set, backup_sqlite, migrate_memories, restore

KEY1 = b"11111111111111111111111111111111"
KEY2 = b"22222222222222222222222222222222"


def _seed(db_path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO files VALUES (1, 'one')")
        conn.commit()
    finally:
        conn.close()


def _close(*objects):
    objects = list(objects)
    objects.clear()
    gc.collect()


def _clear_aes_env(monkeypatch, **values):
    for name in list(os.environ):
        if name.startswith("AES_KEY"):
            monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def _sqlite_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return tuple(conn.execute("SELECT id, name FROM files ORDER BY id").fetchall())
    finally:
        conn.close()


def _vector_state(vector_dir):
    db = lancedb.connect(str(vector_dir))
    table = db.open_table("chunks")
    try:
        version = int(table.version)
        versions = {
            int(entry["version"]): entry["metadata"]
            for entry in table.list_versions()
        }
        return {
            "version": version,
            "generation": versions[version],
            "versions": versions,
            "tags": tuple(
                sorted(
                    (name, int(info["version"]))
                    for name, info in table.tags.list().items()
                )
            ),
            "rows": tuple(
                sorted(
                    tuple(sorted(row.items()))
                    for row in table.to_arrow().to_pylist()
                )
            ),
        }
    finally:
        del table, db
        gc.collect()


def _filesystem_digests(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _managed_filesystem_digests(root):
    result = {}
    for managed_root in (root / "vaults", root / "draft-room"):
        for path in sorted(managed_root.rglob("*")):
            if path.is_file():
                result[path.relative_to(root).as_posix()] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
    return result


def _destination_state(root):
    state = {
        "sqlite": _sqlite_rows(root / "app.db"),
        "vectors": _vector_state(root / "lancedb"),
        "files": _filesystem_digests(root),
    }
    gc.collect()
    return state


def test_restore_cli_replaces_populated_destination_and_rejects_corrupt_set(
    tmp_path, monkeypatch
):
    _clear_aes_env(monkeypatch, AES_KEY=KEY1.decode())
    source = tmp_path / "source"
    _seed(source / "app.db")
    conn = sqlite3.connect(source / "app.db")
    try:
        conn.execute("INSERT INTO files VALUES (2, 'source-two')")
        conn.commit()
    finally:
        conn.close()

    source_vectors = source / "lancedb"
    source_db = lancedb.connect(str(source_vectors))
    source_table = source_db.create_table(
        "chunks", data=[{"chunk_id": "1", "file_id": "1", "text": "source-one"}]
    )
    source_table.tags.create("source-initial", int(source_table.version))
    source_table.add(
        [{"chunk_id": "2", "file_id": "2", "text": "source-two"}]
    )
    source_table.add(
        [{"chunk_id": "3", "file_id": "1", "text": "source-three"}]
    )

    vault = source / "vaults" / "alpha"
    vault.mkdir(parents=True)
    (vault / "document.txt").write_text("source vault document", encoding="utf-8")
    draft_room = source / "draft-room"
    draft_room.mkdir()
    (draft_room / "draft.json").write_text('{"draft":"source"}', encoding="utf-8")
    (draft_room / "notes.txt").write_text("source draft notes", encoding="utf-8")

    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    backup_dir = tmp_path / "backup-set"
    backup_set.create_backup_set(
        backup_dir,
        lancedb_dir=source_vectors,
        lancedb_tables={"chunks": source_table},
        vault_dirs=[vault],
        draft_room_dir=draft_room,
        key_provider=lambda: (KEY1, "v1"),
    )
    del source_table, source_db
    gc.collect()

    source_sqlite = _sqlite_rows(source / "app.db")
    source_vectors_state = _vector_state(source_vectors)
    source_managed_files = _managed_filesystem_digests(source)

    dest = tmp_path / "dest"
    _seed(dest / "app.db")
    conn = sqlite3.connect(dest / "app.db")
    try:
        conn.execute("INSERT INTO files VALUES (88, 'destination-only')")
        conn.commit()
    finally:
        conn.close()
    dest_vectors = dest / "lancedb"
    dest_db = lancedb.connect(str(dest_vectors))
    dest_table = dest_db.create_table(
        "chunks", data=[{"chunk_id": "90", "file_id": "88", "text": "dest-one"}]
    )
    dest_table.add(
        [{"chunk_id": "91", "file_id": "88", "text": "dest-two"}]
    )
    dest_table.tags.create("destination-only", int(dest_table.version))
    del dest_table, dest_db
    gc.collect()
    dest_vault = dest / "vaults" / "alpha"
    dest_vault.mkdir(parents=True)
    (dest_vault / "document.txt").write_text("destination vault", encoding="utf-8")
    dest_draft = dest / "draft-room"
    dest_draft.mkdir()
    (dest_draft / "draft.json").write_text('{"draft":"destination"}', encoding="utf-8")
    (dest_draft / "destination-only.txt").write_text("destination notes", encoding="utf-8")

    populated_state = _destination_state(dest)
    assert populated_state["sqlite"] != source_sqlite
    assert populated_state["vectors"] != source_vectors_state
    assert _managed_filesystem_digests(dest) != source_managed_files

    monkeypatch.setattr(
        "sys.argv", ["restore.py", str(backup_dir), "--dest", str(dest)]
    )
    restore.main()

    manifest = json.loads(
        (backup_dir / "backup_manifest.json").read_text(encoding="utf-8")
    )
    vector_item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    backup_tag = vector_item["tables"][0]["tag"]
    tagged_version = dict(source_vectors_state["tags"])[backup_tag]
    restored_state = _destination_state(dest)
    assert restored_state["sqlite"] == source_sqlite
    assert restored_state["vectors"]["version"] == tagged_version + 1
    assert restored_state["vectors"]["generation"] == source_vectors_state["versions"][tagged_version]
    assert restored_state["vectors"]["generation"] == restored_state["vectors"]["versions"][tagged_version + 1]
    assert restored_state["vectors"]["tags"] == source_vectors_state["tags"]
    assert restored_state["vectors"]["rows"] == source_vectors_state["rows"]
    assert _managed_filesystem_digests(dest) == source_managed_files

    manifest_path = backup_dir / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    last_item = manifest["items"][-1]
    assert last_item["kind"] == "draft_room"
    corrupt_relpath = sorted(last_item["files"])[-1]
    corrupt_artifact = backup_dir / last_item["path"] / corrupt_relpath
    corrupt_artifact.write_bytes(corrupt_artifact.read_bytes() + b"corrupt")

    before_rejection = _destination_state(dest)
    monkeypatch.setattr(
        "sys.argv", ["restore.py", str(backup_dir), "--dest", str(dest)]
    )
    with pytest.raises(restore.RestoreError, match="digest mismatch"):
        restore.main()
    after_rejection = _destination_state(dest)
    assert after_rejection == before_rejection


def test_backup_and_restore_cli_wire_unverified_vector_override(tmp_path, monkeypatch):
    _clear_aes_env(monkeypatch, AES_KEY=KEY1.decode())
    source = tmp_path / "source"
    _seed(source / "app.db")
    source_vectors = source / "lancedb"
    db = lancedb.connect(str(source_vectors))
    table = db.create_table(
        "chunks", data=[{"chunk_id": "1", "file_id": "999", "text": "x"}]
    )
    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    monkeypatch.setenv("AES_KEY", KEY1.decode())
    monkeypatch.setattr("sys.argv", ["backup_set.py", "--output", str(tmp_path / "set"), "--lancedb-dir", str(source_vectors)])
    backup_set.main()
    manifest = json.loads((tmp_path / "set" / "backup_manifest.json").read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    assert item["vector_refs"]["absent"] == 1
    _close(table, db)
    table = db = None

    dest = tmp_path / "dest"
    monkeypatch.setattr("sys.argv", ["restore.py", str(tmp_path / "set"), "--dest", str(dest)])
    with pytest.raises(restore.RestoreError, match="allow-unverified-vectors"):
        restore.main()
    monkeypatch.setattr(
        "sys.argv",
        ["restore.py", str(tmp_path / "set"), "--dest", str(dest), "--allow-unverified-vectors"],
    )
    restore.main()
    assert (dest / "app.db").exists()
    gc.collect()


def test_single_file_cli_emits_chunked_and_legacy_artifacts(tmp_path, monkeypatch):
    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v1", AES_KEY_V1=KEY1.decode())
    source = tmp_path / "source"
    _seed(source / "app.db")
    monkeypatch.setattr(backup_sqlite, "settings", SimpleNamespace(sqlite_path=source / "app.db"))
    monkeypatch.setattr(backup_sqlite, "ENCRYPTION_CHUNK_SIZE", 16)
    monkeypatch.setenv("AES_KEY_VERSION", "v1")
    monkeypatch.setenv("AES_KEY_V1", KEY1.decode())
    monkeypatch.setattr("sys.argv", ["backup_sqlite.py", "--output", str(tmp_path / "legacy")])
    monkeypatch.setattr(
        "scripts.backup_sqlite.SecretManager",
        lambda: SimpleNamespace(get_aes_key=lambda: (KEY1, "v1")),
    )
    backup_sqlite.main()
    artifact = next((tmp_path / "legacy").glob("*.enc"))
    blob = artifact.read_bytes()
    assert is_chunked(blob)
    target = tmp_path / "restored.db"
    monkeypatch.setattr(
        "backend.app.services.secret_manager.SecretManager.get_aes_key",
        lambda self, version=None: (KEY1, version or "v1"),
    )
    migrate_memories.decrypt_backup(artifact, target)
    conn = sqlite3.connect(target)
    try:
        assert conn.execute("SELECT id FROM files").fetchall() == [(1,)]
    finally:
        conn.close()


def test_migration_rollback_uses_rotated_version_and_chunked_file(tmp_path, monkeypatch):
    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v1", AES_KEY_V1=KEY1.decode())
    source = tmp_path / "source.db"
    _seed(source)
    monkeypatch.setattr(backup_sqlite, "settings", SimpleNamespace(sqlite_path=source))
    monkeypatch.setattr(backup_sqlite, "ENCRYPTION_CHUNK_SIZE", 16)
    monkeypatch.setattr(
        "scripts.backup_sqlite.SecretManager",
        lambda: SimpleNamespace(get_aes_key=lambda version=None: (KEY1, "v1")),
    )
    monkeypatch.setenv("AES_KEY_VERSION", "v1")
    monkeypatch.setenv("AES_KEY_V1", KEY1.decode())
    legacy = backup_sqlite.backup_sqlite(tmp_path / "legacy")
    encrypted = legacy.read_bytes()
    assert is_chunked(encrypted)
    monkeypatch.setenv("AES_KEY_VERSION", "v2")
    monkeypatch.setenv("AES_KEY_V2", KEY2.decode())
    monkeypatch.setenv("AES_KEY_V1", KEY1.decode())
    target = tmp_path / "rollback.db"
    monkeypatch.setattr(
        "backend.app.services.secret_manager.SecretManager.get_aes_key",
        lambda self, version=None: (KEY1 if version == "v1" else KEY2, version or "v2"),
    )
    migrate_memories.decrypt_backup(legacy, target)
    conn = sqlite3.connect(target)
    try:
        assert conn.execute("SELECT id FROM files").fetchall() == [(1,)]
    finally:
        conn.close()


def test_cli_help_exposes_override_and_restore_rejects_missing_tag(tmp_path, monkeypatch):
    _clear_aes_env(monkeypatch, AES_KEY=KEY1.decode())
    with pytest.raises(SystemExit) as help_exit:
        monkeypatch.setattr("sys.argv", ["restore.py", "--help"])
        restore.main()
    assert help_exit.value.code == 0

    source = tmp_path / "source"
    _seed(source / "app.db")
    vector_root = source / "lancedb"
    db = lancedb.connect(str(vector_root))
    table = db.create_table(
        "chunks", data=[{"chunk_id": "1", "file_id": "1", "text": "x"}]
    )
    backup_set.create_backup_set(
        tmp_path / "set",
        lancedb_dir=vector_root,
        lancedb_tables={"chunks": table},
        key_provider=lambda: (KEY1, "v1"),
    )
    _close(table, db)
    table = db = None
    manifest_path = tmp_path / "set" / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    lancedb_item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    lancedb_item["tables"] = []
    lancedb_item.pop("vector_refs", None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(restore.RestoreError, match="tag"):
        restore.restore_backup_set(
            tmp_path / "set", tmp_path / "dest", key_provider=lambda: (KEY1, "v1")
        )
    gc.collect()
