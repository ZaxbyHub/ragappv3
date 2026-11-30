"""Issue #729 acceptance checks AC3/AC4 — a backup must be decryptable with
the key version its manifest / file name records, as long as that version's
key is still configured.

RED at base, GREEN after the fix.

* AC3 (#729.3): a set written under ``AES_KEY_VERSION=v1`` (with
  ``AES_KEY_V1``) must still decrypt after the environment rotates to
  ``AES_KEY_VERSION=v2`` (with ``AES_KEY_V2``) while ``AES_KEY_V1`` stays
  configured.  The base tree always asks for the DEFAULT version, so the
  restore dies with ``RestoreError: sqlite artifact failed to decrypt``.
* AC4 (#729.4): the legacy single-file producer writes
  ``db_<timestamp>-<token>_kv1.enc`` — the file name records the key
  version — but ``decrypt_backup`` asks for the default version too, so the
  base tree leaks an uncaught ``InvalidTag``.

RED at base, GREEN after the fix.
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import backup_set as backup_set_module  # noqa: E402
from scripts import backup_sqlite as backup_sqlite_module  # noqa: E402
from scripts import restore as restore_module  # noqa: E402

# Valid 32-character raw keys (32 bytes -> AES-256).  Neither is a hex nor
# a 44-character base64 value, so no decoder may reinterpret them.
KEY_V1 = "K1-" + "a" * 29
KEY_V2 = "K2-" + "b" * 29
SEEDED_FILE_IDS = (1, 2, 3, 4, 5)

_SAVED_DATA_DIR = os.environ.get("DATA_DIR")
import scripts.migrate_memories as migrate_memories  # noqa: E402

if _SAVED_DATA_DIR is None:
    # scripts.migrate_memories sets DATA_DIR at import time; do not leak it.
    os.environ.pop("DATA_DIR", None)


def _clear_aes_env(monkeypatch, **values):
    """Remove every ``AES_KEY*`` variable, then set the given ones."""
    for name in list(os.environ):
        if name.startswith("AES_KEY"):
            monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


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


def test_rotated_key_version_restores_set_with_its_manifest_version_key(
    tmp_path, monkeypatch
):
    """AC3 (#729.3): a v1 set restores with the v1 key after rotation to v2.

    RED at base, GREEN after the fix.
    """
    tag = "AC3-ROTATED-SET-NOT-DECRYPTED-BY-MANIFEST-VERSION"

    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v1", AES_KEY_V1=KEY_V1)
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)

    out = tmp_path / "set"
    try:
        backup_set_module.create_backup_set(out)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: create_backup_set under v1 raised {type(exc).__name__}: "
            f"{exc}"
        )

    manifest = json.loads(
        (out / "backup_manifest.json").read_text(encoding="utf-8")
    )
    sqlite_item = next(
        item for item in manifest["items"] if item.get("kind") == "sqlite"
    )
    assert sqlite_item.get("key_version") == "v1", (
        f"{tag}: the manifest names key version "
        f"{sqlite_item.get('key_version')!r}, expected 'v1'"
    )

    # Rotate: v2 becomes the default, the v1 key stays configured.
    _clear_aes_env(
        monkeypatch, AES_KEY_VERSION="v2", AES_KEY_V2=KEY_V2, AES_KEY_V1=KEY_V1
    )

    dest = tmp_path / "dest"
    try:
        restore_module.restore_backup_set(out, dest)
    except restore_module.RestoreError as exc:
        pytest.fail(
            f"{tag}: restore rejected the v1 set after the rotation to v2: "
            f"{str(exc).split(':')[0]}"
        )
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: restore_backup_set raised {type(exc).__name__}: {exc}"
        )

    restored_db = dest / "app.db"
    assert restored_db.exists(), f"{tag}: restore produced no app.db"
    file_ids = _file_ids(restored_db)
    assert file_ids == SEEDED_FILE_IDS, (
        f"{tag}: restored files rows are {file_ids}, expected "
        f"{SEEDED_FILE_IDS}"
    )


def test_unversioned_fallback_key_is_labeled_and_restorable_after_rotation(
    tmp_path, monkeypatch
):
    fallback_key = "fallback-key-material-32-bytes!!"
    _clear_aes_env(
        monkeypatch, AES_KEY_VERSION="v2", AES_KEY=fallback_key
    )
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)

    out = tmp_path / "set"
    backup_set_module.create_backup_set(out)
    manifest = json.loads(
        (out / "backup_manifest.json").read_text(encoding="utf-8")
    )
    sqlite_item = next(
        item for item in manifest["items"] if item.get("kind") == "sqlite"
    )
    assert sqlite_item["key_version"] == "fallback=aes-key"

    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="v3",
        AES_KEY=fallback_key,
        AES_KEY_DEFAULT=KEY_V2,
        AES_KEY_V3=KEY_V2,
    )
    dest = tmp_path / "restored"
    restore_module.restore_backup_set(out, dest)
    assert _file_ids(dest / "app.db") == SEEDED_FILE_IDS


def test_default_label_resolves_original_aes_key_not_aes_key_default(
    tmp_path, monkeypatch
):
    fallback_key = KEY_V1
    _clear_aes_env(
        monkeypatch, AES_KEY_VERSION="v2", AES_KEY=fallback_key
    )
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)

    out = tmp_path / "set"
    backup_set_module.create_backup_set(out)
    manifest = json.loads(
        (out / "backup_manifest.json").read_text(encoding="utf-8")
    )
    sqlite_item = next(
        item for item in manifest["items"] if item.get("kind") == "sqlite"
    )
    assert sqlite_item["key_version"] == "fallback=aes-key"

    # No AES_KEY_V2 was used at creation. When restoring an "fallback=aes-key"
    # label, the AES_KEY source used to encrypt must be used even when a
    # conflicting AES_KEY_DEFAULT value is configured.
    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="v2",
        AES_KEY=fallback_key,
        AES_KEY_DEFAULT=KEY_V2,
    )
    dest = tmp_path / "restored"
    restore_module.restore_backup_set(out, dest)
    assert _file_ids(dest / "app.db") == SEEDED_FILE_IDS


def test_legacy_unversioned_label_restores_with_aes_key_unversioned(
    tmp_path, monkeypatch
):
    legacy_key = KEY_V1
    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="v2",
        AES_KEY_UNVERSIONED=legacy_key,
        AES_KEY=KEY_V2,
    )
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)
    out = tmp_path / "set"
    backup_set_module.create_backup_set(
        out, key_provider=lambda: (legacy_key.encode(), "unversioned")
    )

    dest = tmp_path / "restored"
    restore_module.restore_backup_set(out, dest)
    assert _file_ids(dest / "app.db") == SEEDED_FILE_IDS


def test_default_setting_fallback_records_unversioned_and_restores_original_key(
    tmp_path, monkeypatch
):
    original_key = KEY_V1
    _clear_aes_env(
        monkeypatch, AES_KEY_VERSION="default", AES_KEY=original_key
    )
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)

    out = tmp_path / "set"
    backup_set_module.create_backup_set(out)
    manifest = json.loads(
        (out / "backup_manifest.json").read_text(encoding="utf-8")
    )
    sqlite_item = next(
        item for item in manifest["items"] if item.get("kind") == "sqlite"
    )
    assert sqlite_item["key_version"] == "fallback=aes-key"

    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="default",
        AES_KEY=original_key,
        AES_KEY_DEFAULT=KEY_V2,
    )
    dest = tmp_path / "restored"
    restore_module.restore_backup_set(out, dest)
    assert _file_ids(dest / "app.db") == SEEDED_FILE_IDS


def test_legacy_default_label_prefers_aes_key_default(tmp_path, monkeypatch):
    legacy_key = KEY_V1
    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="v2",
        AES_KEY_DEFAULT=legacy_key,
        AES_KEY=KEY_V2,
    )
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)
    out = tmp_path / "set"
    backup_set_module.create_backup_set(
        out, key_provider=lambda: (legacy_key.encode(), "default")
    )

    dest = tmp_path / "restored"
    restore_module.restore_backup_set(out, dest)
    assert _file_ids(dest / "app.db") == SEEDED_FILE_IDS


def test_unversioned_fallback_key_labels_legacy_file_with_recoverable_provider(
    tmp_path, monkeypatch
):
    fallback_key = "fallback-key-material-32-bytes!!"
    _clear_aes_env(
        monkeypatch, AES_KEY_VERSION="v2", AES_KEY=fallback_key
    )
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_sqlite_module.settings, "data_dir", src)

    legacy_path = backup_sqlite_module.backup_sqlite(tmp_path / "legacy")
    assert legacy_path.name.endswith("_kfallback=aes-key.enc")

    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="v3",
        AES_KEY=fallback_key,
        AES_KEY_V3=KEY_V2,
    )
    target = tmp_path / "restored.db"
    migrate_memories.decrypt_backup(legacy_path, target)
    assert _file_ids(target) == SEEDED_FILE_IDS


def test_rotated_aes_key_set_restore_hint_names_original_aes_key(
    tmp_path, monkeypatch
):
    original_key = "original-key-material-32-bytes!!"
    rotated_key = "rotated-key-material-32-bytes!!!"
    _clear_aes_env(monkeypatch, AES_KEY=original_key)
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)
    out = tmp_path / "set"
    backup_set_module.create_backup_set(out)

    _clear_aes_env(monkeypatch, AES_KEY=rotated_key)
    with pytest.raises(restore_module.RestoreError) as failure:
        restore_module.restore_backup_set(out, tmp_path / "restored")

    message = str(failure.value)
    assert "set AES_KEY to the key in use when the backup was created" in message
    assert "AES_KEY_FALLBACK" not in message
    assert "AES_KEY_V" not in message


def test_rotated_aes_key_legacy_restore_hint_names_original_aes_key(
    tmp_path, monkeypatch
):
    original_key = "original-key-material-32-bytes!!"
    rotated_key = "rotated-key-material-32-bytes!!!"
    _clear_aes_env(monkeypatch, AES_KEY=original_key)
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_sqlite_module.settings, "data_dir", src)
    legacy_path = backup_sqlite_module.backup_sqlite(tmp_path / "legacy")
    assert legacy_path.name.endswith("_kfallback=aes-key.enc")

    _clear_aes_env(monkeypatch, AES_KEY=rotated_key)
    with pytest.raises(restore_module.RestoreError) as failure:
        migrate_memories.decrypt_backup(legacy_path, tmp_path / "restored.db")

    message = str(failure.value)
    assert "set AES_KEY to the key in use when the backup was created" in message
    assert "AES_KEY_FALLBACK" not in message
    assert "AES_KEY_V" not in message


def test_rotated_legacy_file_decrypts_with_the_version_its_name_records(
    tmp_path, monkeypatch
):
    """AC4 (#729.4): ``decrypt_backup`` uses the version in the file name.

    RED at base, GREEN after the fix.
    """
    tag = "AC4-ROTATED-LEGACY-NOT-DECRYPTED-BY-NAME-VERSION"

    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v1", AES_KEY_V1=KEY_V1)
    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_sqlite_module.settings, "data_dir", src)

    try:
        legacy_path = backup_sqlite_module.backup_sqlite(tmp_path / "legacy")
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: backup_sqlite under v1 raised {type(exc).__name__}: {exc}"
        )

    assert legacy_path.name.endswith("_kv1.enc"), (
        f"{tag}: the legacy file is named {legacy_path.name!r}; it must "
        "record the key version it was written under ('kv1')"
    )

    # Rotate: v2 becomes the default, the v1 key stays configured.
    _clear_aes_env(
        monkeypatch, AES_KEY_VERSION="v2", AES_KEY_V2=KEY_V2, AES_KEY_V1=KEY_V1
    )

    target = tmp_path / "restored.db"
    try:
        migrate_memories.decrypt_backup(legacy_path, target)
    except Exception as exc:  # noqa: BLE001 — the class name IS the signal
        pytest.fail(
            f"{tag}: decrypt_backup raised {type(exc).__name__}: {exc} — the "
            "file name records key version v1 and AES_KEY_V1 is still "
            "configured"
        )

    assert target.exists(), f"{tag}: decrypt_backup wrote no target file"
    file_ids = _file_ids(target)
    assert file_ids == SEEDED_FILE_IDS, (
        f"{tag}: decrypted files rows are {file_ids}, expected "
        f"{SEEDED_FILE_IDS}"
    )
