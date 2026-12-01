"""Regression coverage for documented AES keys and recorded-key readers."""

import base64
import builtins
import os
import sqlite3

import pytest
from backend.app.services.secret_manager import SecretManager, SecretManagerError
from cryptography.exceptions import InvalidTag

from scripts import backup_set, backup_sqlite, migrate_memories, restore


def _clear_aes_env(monkeypatch, **values):
    for name in list(os.environ):
        if name.startswith("AES_KEY"):
            monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0123456789abcdef0123456789abcdef" * 2, bytes.fromhex("0123456789abcdef" * 4)),
        (base64.b64encode(bytes(range(32))).decode(), bytes(range(32))),
        ("raw-key-16-bytes", b"raw-key-16-bytes"),
        ("raw-key-is-24-bytes-long", b"raw-key-is-24-bytes-long"),
        ("0123456789abcdef0123456789abcdef", b"0123456789abcdef0123456789abcdef"),
        ("é" * 16, ("é" * 16).encode("utf-8")),
        ("not valid base64!", b"not valid base64!"),
        (base64.b64encode(b"short").decode(), base64.b64encode(b"short").decode().encode()),
    ],
)
def test_aes_key_encodings_decode_only_documented_32_byte_forms(
    monkeypatch, value, expected
):
    _clear_aes_env(monkeypatch, AES_KEY=value)
    key, version = SecretManager().get_aes_key()
    assert key == expected
    assert version == "fallback=aes-key"


def test_hmac_key_remains_raw_utf8(monkeypatch):
    value = "0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("AUDIT_HMAC_KEY", value)
    assert SecretManager().get_hmac_key()[0] == value.encode("utf-8")


def test_recorded_versions_are_normalized_and_provider_shapes_are_supported():
    calls = []

    def versioned(version):
        calls.append(version)
        return (b"k" * 32, version)

    def zero_argument():
        calls.append("bare")
        return (b"k" * 32, "v0")

    class Provider:
        def __call__(self, version):
            calls.append(version)
            return (b"k" * 32, version)

    assert restore._key_for_item(versioned, " V1 ") == (b"k" * 32, "v1")
    assert restore._key_for_item(versioned, "  ") == (b"k" * 32, None)
    assert restore._key_for_item(zero_argument, "v2") == (b"k" * 32, "v0")
    assert restore._key_for_item(Provider(), "V3") == (b"k" * 32, "v3")
    assert calls == ["v1", None, "bare", "v3"]


def test_provider_exception_is_a_versioned_restore_error():
    def broken(version):
        raise OSError("provider offline")

    with pytest.raises(restore.RestoreError, match="v7") as failure:
        restore._key_for_item(broken, "V7")
    assert isinstance(failure.value.__cause__, OSError)


def test_default_provider_resolves_recorded_version(monkeypatch):
    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v2", AES_KEY_V1="v" * 32)
    assert restore._default_key_provider("v1") == (b"v" * 32, "v1")


def test_default_label_prefers_legacy_versioned_key_then_fallback(monkeypatch):
    _clear_aes_env(
        monkeypatch,
        AES_KEY_DEFAULT="d" * 32,
        AES_KEY="f" * 32,
        AES_KEY_V2="2" * 32,
    )
    manager = SecretManager()
    assert manager.get_aes_key("default") == (b"d" * 32, "default")

    monkeypatch.delenv("AES_KEY_DEFAULT")
    assert manager.get_aes_key("default") == (b"f" * 32, "fallback=aes-key")


def test_fallback_label_resolves_only_aes_key(monkeypatch):
    _clear_aes_env(
        monkeypatch,
        AES_KEY_DEFAULT="d" * 32,
        AES_KEY="f" * 32,
    )
    assert SecretManager().get_aes_key("fallback=aes-key") == (
        b"f" * 32,
        "fallback=aes-key",
    )

    monkeypatch.delenv("AES_KEY")
    with pytest.raises(SecretManagerError, match=r"fallback\?aes-key"):
        SecretManager().get_aes_key("fallback=aes-key")


def test_unversioned_version_uses_its_explicit_key(monkeypatch):
    _clear_aes_env(
        monkeypatch,
        AES_KEY_UNVERSIONED="u" * 32,
        AES_KEY="f" * 32,
    )
    assert SecretManager().get_aes_key("unversioned") == (
        b"u" * 32,
        "unversioned",
    )



def test_missing_requested_version_uses_unversioned_fallback(monkeypatch):
    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="v2",
        AES_KEY="f" * 32,
    )
    assert SecretManager().get_aes_key() == (b"f" * 32, "fallback=aes-key")


def test_first_party_import_error_is_not_reported_as_missing_cryptography(
    tmp_path, monkeypatch
):
    artifact = tmp_path / "encrypted.enc"
    artifact.write_bytes(b"encrypted")
    original_import = builtins.__import__

    def broken_first_party_import(name, *args, **kwargs):
        if name == "scripts._backup_cipher":
            raise ImportError("first-party import is broken")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", broken_first_party_import)
    with pytest.raises(ImportError, match="first-party import is broken"):
        migrate_memories.decrypt_backup(artifact, tmp_path / "restored.db")


def test_missing_cryptography_import_reports_install_hint(tmp_path, monkeypatch):
    artifact = tmp_path / "encrypted.enc"
    artifact.write_bytes(b"encrypted")
    original_import = builtins.__import__

    def missing_crypto_import(name, *args, **kwargs):
        if name == "cryptography.exceptions":
            raise ImportError("No module named cryptography")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_crypto_import)
    with pytest.raises(RuntimeError, match="cryptography library is not available"):
        migrate_memories.decrypt_backup(artifact, tmp_path / "restored.db")


def test_missing_key_error_sanitizes_and_bounds_requested_version(monkeypatch):
    _clear_aes_env(monkeypatch)
    version = "v2\r\n\x1b[31m" + "x" * 128

    with pytest.raises(SecretManagerError) as failure:
        SecretManager().get_aes_key(version)

    message = str(failure.value)
    assert "\r" not in message
    assert "\n" not in message
    assert "\x1b" not in message
    label = message.split("version '", 1)[1].split("'", 1)[0]
    assert len(label) <= 64
    assert all(char.isalnum() or char in "_.-?" for char in label)


def test_legacy_backup_name_version_parser():
    for filename, expected in (
        ("db_20260101_kv1.enc", "v1"),
        ("db_20260101_krelease-1.enc", "release-1"),
        ("db_20260101_kv1_backup.enc", "v1_backup"),
        ("db_20260101_k2.enc", "2"),
        ("db_20260101.enc", None),
    ):
        assert backup_sqlite.key_version_from_backup_name(filename) == expected


def test_legacy_unversioned_backup_name_uses_explicit_key(tmp_path, monkeypatch):
    _clear_aes_env(
        monkeypatch,
        AES_KEY_VERSION="v2",
        AES_KEY_UNVERSIONED="u" * 32,
        AES_KEY="f" * 32,
    )
    assert migrate_memories.SecretManager().get_aes_key("unversioned") == (
        b"u" * 32,
        "unversioned",
    )


def test_missing_recorded_key_is_typed_and_names_environment_variable(
    tmp_path, monkeypatch
):
    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v2", AES_KEY_V2="2" * 32)
    artifact = tmp_path / "old_kv1.enc"
    artifact.write_bytes(b"x" * 28)
    target = tmp_path / "target.db"
    with pytest.raises(restore.RestoreError, match="AES_KEY_V1"):
        migrate_memories.decrypt_backup(artifact, target)
    assert not target.exists()


def test_legacy_reader_sanitizes_and_bounds_filename_key_version(
    tmp_path, monkeypatch
):
    _clear_aes_env(monkeypatch)
    version = "v2\r\n\x1b[31m" + "x" * 128
    artifact = tmp_path / "backup.enc"
    artifact.write_bytes(b"x" * 12 + b"y" * 16)
    monkeypatch.setattr(backup_sqlite, "key_version_from_backup_name", lambda _: version)

    with pytest.raises(restore.RestoreError) as failure:
        migrate_memories.decrypt_backup(artifact, tmp_path / "target.db")

    message = str(failure.value)
    label = message.split("with key version '", 1)[1].split("';", 1)[0]
    assert len(label) <= 64
    assert "\r" not in label
    assert "\n" not in label
    assert "\x1b" not in label
    assert all(char.isascii() and (char.isalnum() or char in "._-=?") for char in label)


def test_legacy_reader_reports_short_artifact_and_bad_tag_as_restore_error(
    tmp_path, monkeypatch
):
    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v1", AES_KEY_V1="1" * 32)
    target = tmp_path / "target.db"
    artifact = tmp_path / "short_kv1.enc"
    for size in (0, 1, 7, 19, 27):
        artifact.write_bytes(b"x" * size)
        with pytest.raises(restore.RestoreError):
            migrate_memories.decrypt_backup(artifact, target)
        assert not target.exists()

    artifact.write_bytes(b"x" * 12 + b"y" * 16)
    with pytest.raises(restore.RestoreError) as failure:
        migrate_memories.decrypt_backup(artifact, target)
    assert isinstance(failure.value.__cause__, InvalidTag)
    assert not target.exists()


def test_restore_failure_does_not_create_destination(tmp_path, monkeypatch):
    _clear_aes_env(monkeypatch, AES_KEY_VERSION="v1", AES_KEY_V1="1" * 32)
    source = tmp_path / "source.db"
    connection = sqlite3.connect(source)
    try:
        connection.execute("CREATE TABLE t (id INTEGER)")
        connection.commit()
    finally:
        connection.close()
    malformed_set = tmp_path / "set"
    malformed_set.mkdir()
    (malformed_set / "app.db.enc").write_bytes(b"x" * 19)
    import json

    (malformed_set / "backup_manifest.json").write_text(
        json.dumps(
            {
                "schema": "ragapp-backup-set/1",
                "items": [
                    {
                        "kind": "sqlite",
                        "name": "app.db",
                        "path": "app.db.enc",
                        "sha256": __import__("hashlib").sha256(b"x" * 19).hexdigest(),
                        "key_version": "v1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    dest = tmp_path / "dest"
    with pytest.raises(restore.RestoreError):
        restore.restore_backup_set(malformed_set, dest)
    assert not dest.exists()
