"""Issue #1177 acceptance checks AC6/AC7 — no single AES-GCM message may
carry more than the encryption chunk size, and the snapshot must still
round-trip byte for byte.

RED at base, GREEN after the fix.

Both producers encrypt the WHOLE snapshot in one ``AESGCM.encrypt`` call and
neither module defines a chunk size, so a large enough database cannot be
backed up at all (``cryptography`` refuses a plaintext over 2**31-1 bytes).

The byte-identity comparison is taken against a snapshot produced the SAME
WAY the producer produces it — ``scripts.backup_sqlite.snapshot_sqlite()``,
the WAL-safe copy primitive both producers encrypt — because the artifact
holds the snapshot image, not the live ``app.db`` file bytes.

RED at base, GREEN after the fix.
"""

import os
import sqlite3
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.backup_sqlite import snapshot_sqlite  # noqa: E402

from scripts import backup_set as backup_set_module  # noqa: E402
from scripts import backup_sqlite as backup_sqlite_module  # noqa: E402
from scripts import restore as restore_module  # noqa: E402

_SAVED_DATA_DIR = os.environ.get("DATA_DIR")
import scripts.migrate_memories as migrate_memories  # noqa: E402

if _SAVED_DATA_DIR is None:
    os.environ.pop("DATA_DIR", None)

CHUNK_SIZE = 64 * 1024
MIN_SNAPSHOT_BYTES = 256 * 1024
RAW_KEY = "0123456789abcdef0123456789abcdef"  # 32 chars -> 32 raw bytes
SEEDED_FILE_IDS = (1, 2, 3, 4, 5)


def _clear_aes_env(monkeypatch, **values):
    """Remove every ``AES_KEY*`` variable, then set the given ones."""
    for name in list(os.environ):
        if name.startswith("AES_KEY"):
            monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def _install_chunk_guard(monkeypatch, limit):
    """Refuse (and record) any single AES-GCM plaintext over ``limit``.

    The class method is patched, so EVERY call site is intercepted — the
    wrapper stands in for the real ``cryptography`` size limit.
    """
    original = AESGCM.encrypt
    sizes = []

    def encrypt(self_, nonce, data, associated_data=None):
        sizes.append(len(data))
        if len(data) > limit:
            raise OverflowError(
                f"one AES-GCM message of {len(data)} bytes exceeds the "
                f"{limit}-byte chunk"
            )
        return original(self_, nonce, data, associated_data)

    monkeypatch.setattr(AESGCM, "encrypt", encrypt)
    return sizes


def _seed_large_app_db(path: Path) -> None:
    """Seed a database whose snapshot is comfortably over the chunk size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
        for i in SEEDED_FILE_IDS:
            conn.execute("INSERT INTO files VALUES (?, ?)", (i, f"file-{i}"))
        conn.execute("CREATE TABLE padding (id INTEGER PRIMARY KEY, blob BLOB)")
        pad = b"x" * 65536
        conn.executemany(
            "INSERT INTO padding VALUES (?, ?)",
            ((i, pad) for i in range(1, 9)),
        )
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


def test_set_snapshot_over_chunk_size_is_chunk_encrypted_and_restores_exactly(
    tmp_path, monkeypatch
):
    """AC6 (#1177.1): the set producer chunks a large snapshot; restore is exact.

    RED at base, GREEN after the fix.
    """
    tag = "AC6-SET-SNAPSHOT-NOT-ENCRYPTED-IN-CHUNKS"

    if not hasattr(backup_set_module, "ENCRYPTION_CHUNK_SIZE"):
        pytest.fail(
            f"{tag} NO-CHUNK-SIZE-SURFACE: scripts.backup_set has no "
            "attribute 'ENCRYPTION_CHUNK_SIZE' (AttributeError: module "
            "'scripts.backup_set' has no attribute 'ENCRYPTION_CHUNK_SIZE') "
            "— the producer must bound every AES-GCM message to the chunk "
            "size"
        )
    monkeypatch.setattr(backup_set_module, "ENCRYPTION_CHUNK_SIZE", CHUNK_SIZE)
    sizes = _install_chunk_guard(monkeypatch, CHUNK_SIZE)

    _clear_aes_env(monkeypatch, AES_KEY=RAW_KEY)
    src = tmp_path / "src"
    _seed_large_app_db(src / "app.db")
    monkeypatch.setattr(backup_set_module.settings, "data_dir", src)

    # The producer's own snapshot primitive: the artifact must hold these
    # exact bytes.
    expected = snapshot_sqlite(src / "app.db")
    assert len(expected) >= MIN_SNAPSHOT_BYTES, (
        f"{tag} HARNESS: the seeded snapshot is only {len(expected)} bytes; "
        f"it must be at least {MIN_SNAPSHOT_BYTES}"
    )

    out = tmp_path / "set"
    try:
        backup_set_module.create_backup_set(out)
    except Exception as exc:  # noqa: BLE001 — the exception text IS the signal
        pytest.fail(
            f"{tag}: create_backup_set raised {type(exc).__name__}: {exc} — a "
            f"snapshot of {len(expected)} bytes must be encrypted in chunks "
            f"of at most {CHUNK_SIZE} bytes"
        )

    dest = tmp_path / "dest"
    try:
        restore_module.restore_backup_set(out, dest)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: restore_backup_set raised {type(exc).__name__}: {exc}"
        )

    restored = (dest / "app.db").read_bytes()
    assert restored == expected, (
        f"{tag}: the restored app.db is {len(restored)} bytes and differs "
        f"from the {len(expected)}-byte snapshot the producer encrypted — "
        "the chunked format must reproduce the original database bytes"
    )
    assert sizes and max(sizes) <= CHUNK_SIZE, (
        f"{tag}: an AES-GCM message carried {max(sizes) if sizes else 0} "
        f"bytes, over the {CHUNK_SIZE}-byte chunk"
    )
    assert len(sizes) >= 2, (
        f"{tag}: the whole snapshot went through {len(sizes)} AES-GCM "
        "message(s); a snapshot larger than the chunk size must be split"
    )
    assert _file_ids(dest / "app.db") == SEEDED_FILE_IDS, (
        f"{tag}: the restored database lost its seeded rows"
    )


def test_legacy_snapshot_over_chunk_size_is_chunk_encrypted_and_decrypts_exactly(
    tmp_path, monkeypatch
):
    """AC7 (#1177.2): the legacy producer chunks a large snapshot; decrypt is exact.

    RED at base, GREEN after the fix.
    """
    tag = "AC7-LEGACY-SNAPSHOT-NOT-ENCRYPTED-IN-CHUNKS"

    if not hasattr(backup_sqlite_module, "ENCRYPTION_CHUNK_SIZE"):
        pytest.fail(
            f"{tag} NO-CHUNK-SIZE-SURFACE: scripts.backup_sqlite has no "
            "attribute 'ENCRYPTION_CHUNK_SIZE' (AttributeError: module "
            "'scripts.backup_sqlite' has no attribute "
            "'ENCRYPTION_CHUNK_SIZE') — the legacy producer must bound every "
            "AES-GCM message to the chunk size"
        )
    monkeypatch.setattr(
        backup_sqlite_module, "ENCRYPTION_CHUNK_SIZE", CHUNK_SIZE
    )
    sizes = _install_chunk_guard(monkeypatch, CHUNK_SIZE)

    _clear_aes_env(monkeypatch, AES_KEY=RAW_KEY)
    src = tmp_path / "src"
    _seed_large_app_db(src / "app.db")
    monkeypatch.setattr(backup_sqlite_module.settings, "data_dir", src)

    expected = snapshot_sqlite(src / "app.db")
    assert len(expected) >= MIN_SNAPSHOT_BYTES, (
        f"{tag} HARNESS: the seeded snapshot is only {len(expected)} bytes; "
        f"it must be at least {MIN_SNAPSHOT_BYTES}"
    )

    try:
        legacy_path = backup_sqlite_module.backup_sqlite(tmp_path / "legacy")
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: backup_sqlite raised {type(exc).__name__}: {exc} — a "
            f"snapshot of {len(expected)} bytes must be encrypted in chunks "
            f"of at most {CHUNK_SIZE} bytes"
        )

    target = tmp_path / "restored.db"
    try:
        migrate_memories.decrypt_backup(legacy_path, target)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(
            f"{tag}: decrypt_backup raised {type(exc).__name__}: {exc} — the "
            "chunked legacy file must decrypt"
        )

    restored = target.read_bytes()
    assert restored == expected, (
        f"{tag}: the decrypted file is {len(restored)} bytes and differs "
        f"from the {len(expected)}-byte snapshot the producer encrypted — "
        "the chunked format must reproduce the original database bytes"
    )
    assert sizes and max(sizes) <= CHUNK_SIZE, (
        f"{tag}: an AES-GCM message carried {max(sizes) if sizes else 0} "
        f"bytes, over the {CHUNK_SIZE}-byte chunk"
    )
    assert len(sizes) >= 2, (
        f"{tag}: the whole snapshot went through {len(sizes)} AES-GCM "
        "message(s); a snapshot larger than the chunk size must be split"
    )
    assert _file_ids(target) == SEEDED_FILE_IDS, (
        f"{tag}: the decrypted database lost its seeded rows"
    )
