"""Regression coverage for the shared bounded SQLite backup cipher."""

import importlib
import struct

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
    values = iter((b"s" * 16, b"a" * 12, b"b" * 12, b"c" * 12))
    calls = []

    def token_bytes(size):
        calls.append(size)
        return next(values)

    monkeypatch.setattr(cipher.secrets, "token_bytes", token_bytes)
    plain = bytes(range(23))
    blob = cipher.encrypt_sqlite_snapshot(aesgcm, b"x" * 12, plain, 8)

    assert calls == [16, 12, 12, 12]
    assert blob[:8] == b"KVBK2CHN"
    assert blob[:8] == cipher.CHUNK_MAGIC
    assert cipher.is_chunked(blob)
    assert len(blob) == cipher.CHUNK_HEADER_SIZE + len(plain) + 28 * 3
    assert cipher.decrypt_sqlite_snapshot(aesgcm, blob) == plain


def test_chunked_header_relations_are_rejected_before_decrypt(monkeypatch):
    key = b"0123456789abcdef0123456789abcdef"
    aesgcm = AESGCM(key)
    valid = cipher.encrypt_sqlite_snapshot(aesgcm, b"x" * 12, b"a" * 9, 8)

    malformed = [
        cipher.CHUNK_MAGIC + b"\0" * 32 + valid[40:],
        valid[:24] + b"\0\0\0\0" + valid[28:],
        valid[:36] + b"\0\0\0\0" + valid[40:],
        valid[:-1],
        valid + b"x",
        cipher.CHUNK_MAGIC
        + b"\0" * 16
        + struct.pack(">IQI", 8, 8, 2)
        + b"\0" * 64,
    ]
    for blob in malformed:
        assert cipher.is_chunked(blob) is False
        # Structurally rejected marked blobs may reach legacy AEAD to preserve
        # valid legacy ciphertexts whose nonce shares the chunk magic prefix.
        with pytest.raises(cipher.BackupCipherError):
            cipher.decrypt_sqlite_snapshot(aesgcm, blob)


def test_version_1_chunk_header_remains_readable():
    key = b"0123456789abcdef0123456789abcdef"
    aesgcm = AESGCM(key)
    plaintext = b"legacy-v1!"
    chunk_size = 8
    chunk_count = 2
    header = (
        cipher.LEGACY_CHUNK_MAGIC
        + struct.pack(">I", chunk_size)
        + struct.pack(">Q", len(plaintext))
        + struct.pack(">I", chunk_count)
    )
    records = []
    for index, start in enumerate(range(0, len(plaintext), chunk_size)):
        nonce = bytes((index + 1,)) * 12
        chunk = plaintext[start : start + chunk_size]
        records.extend((nonce, aesgcm.encrypt(nonce, chunk, header + struct.pack(">I", index))))

    blob = header + b"".join(records)
    assert cipher.is_chunked(blob)
    assert cipher.decrypt_sqlite_snapshot(aesgcm, blob) == plaintext


def test_same_index_records_cannot_be_spliced_between_snapshots():
    key = b"0123456789abcdef0123456789abcdef"
    aesgcm = AESGCM(key)
    chunk_size = 8
    plain_a = b"a" * 23
    plain_b = b"b" * 23
    blob_a = cipher.encrypt_sqlite_snapshot(aesgcm, b"x" * 12, plain_a, chunk_size)
    blob_b = cipher.encrypt_sqlite_snapshot(aesgcm, b"y" * 12, plain_b, chunk_size)

    record_width = 12 + chunk_size + 16
    offset = cipher.CHUNK_HEADER_SIZE
    spliced = (
        blob_a[:offset]
        + blob_b[offset : offset + record_width]
        + blob_a[offset + record_width :]
    )
    with pytest.raises(InvalidTag):
        cipher.decrypt_sqlite_snapshot(aesgcm, spliced)


def test_structurally_valid_header_mutation_is_authenticated():
    key = b"0123456789abcdef0123456789abcdef"
    blob = cipher.encrypt_sqlite_snapshot(AESGCM(key), b"x" * 12, b"z" * 17, 8)
    edited_header = bytearray(blob)
    edited_header[cipher.SNAPSHOT_ID_OFFSET] ^= 1

    assert cipher.is_chunked(bytes(edited_header))
    with pytest.raises(InvalidTag):
        cipher.decrypt_sqlite_snapshot(AESGCM(key), bytes(edited_header))


def test_malformed_chunk_marker_is_typed_but_legacy_magic_prefix_decrypts():
    key = b"0123456789abcdef0123456789abcdef"
    for magic in (cipher.CHUNK_MAGIC, cipher.LEGACY_CHUNK_MAGIC):
        legacy_nonce = magic + b"1234"
        legacy = legacy_nonce + AESGCM(key).encrypt(legacy_nonce, b"legacy", None)
        assert cipher.decrypt_sqlite_snapshot(AESGCM(key), legacy) == b"legacy"

    for magic in (cipher.CHUNK_MAGIC, cipher.LEGACY_CHUNK_MAGIC):
        malformed = magic + b"\0" * 32
        with pytest.raises(cipher.BackupCipherError):
            cipher.decrypt_sqlite_snapshot(AESGCM(key), malformed)


def test_tampering_reordering_and_wrong_key_raise_invalid_tag():
    key = b"0123456789abcdef0123456789abcdef"
    blob = cipher.encrypt_sqlite_snapshot(AESGCM(key), b"x" * 12, b"z" * 17, 8)
    header_size = cipher.CHUNK_HEADER_SIZE
    first_width = 12 + 8 + 16
    second_width = first_width
    chunks = [
        blob[header_size : header_size + first_width],
        blob[header_size + first_width : header_size + first_width + second_width],
        blob[header_size + first_width + second_width :],
    ]
    reordered = blob[:header_size] + chunks[1] + chunks[0] + chunks[2]

    with pytest.raises(InvalidTag):
        cipher.decrypt_sqlite_snapshot(AESGCM(key), reordered)
    with pytest.raises(InvalidTag):
        cipher.decrypt_sqlite_snapshot(
            AESGCM(b"fedcba9876543210fedcba9876543210"), blob
        )


def test_legacy_magic_prefix_and_short_or_broken_artifacts_are_typed(monkeypatch):
    key = b"0123456789abcdef0123456789abcdef"
    nonce = cipher.LEGACY_CHUNK_MAGIC + b"1234"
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
