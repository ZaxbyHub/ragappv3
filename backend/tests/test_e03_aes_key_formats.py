"""Issue #729 acceptance checks AC1/AC2 — the two documented ``AES_KEY``
encodings must round-trip a backup set through the DEFAULT key providers.

RED at base, GREEN after the fix.

``.env.example`` documents ``AES_KEY=<64-char-hex-or-32-byte-base64>``.  The
base tree hands the configured value to AES-GCM as raw UTF-8 bytes
(``backend/app/services/secret_manager.py``), so the documented encodings
reach ``AESGCM(key)`` as 64 resp. 44 bytes and the backup dies with
``ValueError: AESGCM key must be 128, 192, or 256 bits``.

Both checks pin the criterion's own control FIRST: a raw 32-character value
(``0123456789abcdef0123456789abcdef`` — all hex, yet NOT one of the two
documented encodings) keeps resolving to its UTF-8 bytes from
``SecretManager().get_aes_key()[0]``.

RED at base, GREEN after the fix.
"""

import os
import secrets
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.app.services.secret_manager import SecretManager  # noqa: E402

from scripts import backup_set as backup_set_module  # noqa: E402
from scripts import restore as restore_module  # noqa: E402

RAW_CONTROL_KEY = "0123456789abcdef0123456789abcdef"  # 32 chars, all hex
SEEDED_FILE_IDS = (1, 2, 3, 4, 5)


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


def _assert_raw_control(monkeypatch, tag):
    """The criterion's control: a raw 32-character key keeps its UTF-8 bytes."""
    _clear_aes_env(monkeypatch, AES_KEY=RAW_CONTROL_KEY)
    resolved = SecretManager().get_aes_key()[0]
    assert resolved == RAW_CONTROL_KEY.encode("utf-8"), (
        f"{tag} RAW-32-CHAR-KEY-LOST: SecretManager().get_aes_key()[0] "
        f"resolved to {resolved!r} instead of the raw key's UTF-8 bytes "
        f"{RAW_CONTROL_KEY.encode('utf-8')!r}; a 32-character value is not "
        "one of the two documented encodings and must keep resolving to its "
        "UTF-8 bytes"
    )


def test_hex_aes_key_creates_and_restores_a_backup_set(tmp_path, monkeypatch):
    """AC1 (#729.1): ``AES_KEY`` = 64-character hex -> create + restore a set.

    RED at base, GREEN after the fix.
    """
    tag = "AC1-HEX-AES-KEY-UNUSABLE"
    _assert_raw_control(monkeypatch, tag)

    hex_key = secrets.token_hex(32)  # 64 hex characters
    assert len(hex_key) == 64, f"{tag} HARNESS: generated key is not 64 chars"
    _clear_aes_env(monkeypatch, AES_KEY=hex_key)

    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)

    out = tmp_path / "set"
    try:
        backup_set_module.create_backup_set(out)
    except Exception as exc:  # noqa: BLE001 — the exception text IS the signal
        pytest.fail(
            f"{tag}: create_backup_set raised {type(exc).__name__}: {exc} — a "
            "64-character hex AES_KEY is a documented format and must "
            "produce a backup set"
        )

    dest = tmp_path / "dest"
    try:
        restore_module.restore_backup_set(out, dest)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: restore_backup_set raised {type(exc).__name__}: {exc} — "
            "a set written under a 64-character hex AES_KEY must restore"
        )

    restored_db = dest / "app.db"
    assert restored_db.exists(), f"{tag}: restore produced no app.db"
    file_ids = _file_ids(restored_db)
    assert file_ids == SEEDED_FILE_IDS, (
        f"{tag}: restored files rows are {file_ids}, expected "
        f"{SEEDED_FILE_IDS}"
    )


def test_base64_aes_key_creates_and_restores_a_backup_set(tmp_path, monkeypatch):
    """AC2 (#729.2): ``AES_KEY`` = 44-character base64 of 32 bytes.

    RED at base, GREEN after the fix.
    """
    tag = "AC2-BASE64-AES-KEY-UNUSABLE"
    _assert_raw_control(monkeypatch, tag)

    import base64

    b64_key = base64.b64encode(os.urandom(32)).decode()
    assert len(b64_key) == 44, f"{tag} HARNESS: generated key is not 44 chars"
    _clear_aes_env(monkeypatch, AES_KEY=b64_key)

    src = tmp_path / "src"
    _seed_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)

    out = tmp_path / "set"
    try:
        backup_set_module.create_backup_set(out)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: create_backup_set raised {type(exc).__name__}: {exc} — a "
            "44-character base64 AES_KEY is a documented format and must "
            "produce a backup set"
        )

    dest = tmp_path / "dest"
    try:
        restore_module.restore_backup_set(out, dest)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: restore_backup_set raised {type(exc).__name__}: {exc} — "
            "a set written under a base64 AES_KEY must restore"
        )

    restored_db = dest / "app.db"
    assert restored_db.exists(), f"{tag}: restore produced no app.db"
    file_ids = _file_ids(restored_db)
    assert file_ids == SEEDED_FILE_IDS, (
        f"{tag}: restored files rows are {file_ids}, expected "
        f"{SEEDED_FILE_IDS}"
    )
