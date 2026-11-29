"""Regression coverage for the shared bounded SQLite backup cipher."""

import importlib

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

cipher = importlib.import_module("scripts._backup_cipher")


def test_snapshot_layout_is_legacy_through_one_chunk_and_round_trips():
    key = b"0123456789abcdef0123456789abcdef"
    nonce = b"n" * 12
    aesgcm = AESGCM(key)

    for size in (0, 1, 7, 8):
        plain = bytes(range(size))
        blob = cipher.encrypt_sqlite_snapshot(aesgcm, nonce, plain, 8)
        assert blob == nonce + aesgcm.encrypt(nonce, plain, None)
        assert not cipher.is_chunked(blob)
        assert cipher.decrypt_sqlite_snapshot(aesgcm, blob) == plain


def test_chunked_layout_binds_header_and_position_with_fresh_nonces(monkeypatch):
    key = b"0123456789abcdef0123456789abcdef"
    aesgcm = AESGCM(key)
    nonces = iter((b"a" * 12, b"b" * 12, b"c" * 12))
    calls = []

    def token_bytes(size):
        calls.append(size)
        return next(nonces)

    monkeypatch.setattr(cipher.secrets, "token_bytes", token_bytes)
    plain = bytes(range(23))
    blob = cipher.encrypt_sqlite_snapshot(aesgcm, b"x" * 12, plain, 8)

    assert calls == [12, 12, 12]
    assert blob[:8] == cipher.CHUNK_MAGIC
    assert cipher.is_chunked(blob)
    assert len(blob) == 24 + len(plain) + 28 * 3
    assert cipher.decrypt_sqlite_snapshot(aesgcm, blob) == plain


def test_chunked_header_relations_are_rejected_before_decrypt(monkeypatch):
    key = b"0123456789abcdef0123456789abcdef"
    aesgcm = AESGCM(key)
    valid = cipher.encrypt_sqlite_snapshot(aesgcm, b"x" * 12, b"a" * 9, 8)

    class NoDecrypt:
        def decrypt(self, *args):
            raise AssertionError("malformed container reached AEAD")

    malformed = [
        cipher.CHUNK_MAGIC + b"\0" * 16 + valid[24:],
        valid[:8] + b"\0\0\0\0" + valid[12:],
        valid[:20] + b"\0\0\0\0" + valid[24:],
        valid[:-1],
        valid + b"x",
    ]
    for blob in malformed:
        with pytest.raises(cipher.BackupCipherError):
            cipher.decrypt_sqlite_snapshot(NoDecrypt(), blob)


def test_tampering_reordering_and_wrong_key_raise_invalid_tag():
    key = b"0123456789abcdef0123456789abcdef"
    blob = cipher.encrypt_sqlite_snapshot(AESGCM(key), b"x" * 12, b"z" * 17, 8)
    chunks = [blob[24:52], blob[52:80], blob[80:]]
    reordered = blob[:24] + chunks[1] + chunks[0] + chunks[2]
    edited_header = bytearray(blob)
    edited_header[11] ^= 1

    for damaged in (reordered, bytes(edited_header)):
        with pytest.raises(InvalidTag):
            cipher.decrypt_sqlite_snapshot(AESGCM(key), damaged)
    with pytest.raises(InvalidTag):
        cipher.decrypt_sqlite_snapshot(
            AESGCM(b"fedcba9876543210fedcba9876543210"), blob
        )


def test_legacy_magic_prefix_and_short_or_broken_artifacts_are_typed(monkeypatch):
    key = b"0123456789abcdef0123456789abcdef"
    nonce = cipher.CHUNK_MAGIC + b"1234"
    legacy = nonce + AESGCM(key).encrypt(nonce, b"legacy", None)
    assert not cipher.is_chunked(legacy)
    assert cipher.decrypt_sqlite_snapshot(AESGCM(key), legacy) == b"legacy"

    class NoDecrypt:
        def decrypt(self, *args):
            raise AssertionError("short artifact reached AEAD")

    for size in (0, 1, 7, 19, 27):
        with pytest.raises(cipher.BackupCipherError, match=str(size)):
            cipher.decrypt_sqlite_snapshot(NoDecrypt(), b"x" * size)

    class BrokenAEAD:
        def decrypt(self, *args):
            raise ValueError("bad nonce")

    with pytest.raises(cipher.BackupCipherError) as failure:
        cipher.decrypt_sqlite_snapshot(BrokenAEAD(), b"x" * 28)
    assert isinstance(failure.value.__cause__, ValueError)


def test_invalid_chunk_size_is_rejected():
    with pytest.raises(cipher.BackupCipherError):
        cipher.encrypt_sqlite_snapshot(AESGCM(b"0123456789abcdef"), b"n" * 12, b"", 0)
