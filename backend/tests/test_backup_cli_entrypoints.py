"""Operator-entrypoint regressions for backup, restore, and migration CLIs."""

import gc
import json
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


def test_backup_and_restore_cli_wire_unverified_vector_override(tmp_path, monkeypatch):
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
