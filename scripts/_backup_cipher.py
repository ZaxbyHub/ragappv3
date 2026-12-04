"""Bounded AES-GCM container codec for SQLite backup snapshots."""

import secrets
import struct

DEFAULT_ENCRYPTION_CHUNK_SIZE = 64 * 1024 * 1024
CHUNK_MAGIC = b"KVBK2CHN"
LEGACY_CHUNK_MAGIC = b"KVBK1CHN"
CHUNK_HEADER_SIZE = 40
LEGACY_CHUNK_HEADER_SIZE = 24
SNAPSHOT_ID_OFFSET = len(CHUNK_MAGIC)
SNAPSHOT_ID_SIZE = 16


class BackupCipherError(ValueError):
    """A SQLite backup ciphertext does not match a supported layout."""


def _header(
    snapshot_id: bytes, chunk_size: int, plaintext_length: int, chunk_count: int
) -> bytes:
    return (
        CHUNK_MAGIC
        + snapshot_id
        + struct.pack(">I", chunk_size)
        + struct.pack(">Q", plaintext_length)
        + struct.pack(">I", chunk_count)
    )


def _chunk_aad(header: bytes, index: int) -> bytes:
    return header + struct.pack(">I", index)


def _chunk_header(blob: bytes) -> tuple[int, int, int, int] | None:
    if blob.startswith(CHUNK_MAGIC):
        header_size = CHUNK_HEADER_SIZE
        fields_offset = len(CHUNK_MAGIC) + SNAPSHOT_ID_SIZE
        if len(blob) < header_size:
            return None
    elif blob.startswith(LEGACY_CHUNK_MAGIC):
        header_size = LEGACY_CHUNK_HEADER_SIZE
        fields_offset = len(LEGACY_CHUNK_MAGIC)
        if len(blob) < header_size:
            return None
    else:
        return None

    chunk_size, plaintext_length, chunk_count = struct.unpack(
        ">IQI", blob[fields_offset:header_size]
    )
    if chunk_size < 1 or chunk_count < 1 or plaintext_length < 1:
        return None
    expected_count = (plaintext_length + chunk_size - 1) // chunk_size
    expected_length = header_size + plaintext_length + 28 * chunk_count
    if chunk_count != expected_count or len(blob) != expected_length:
        return None
    return chunk_size, plaintext_length, chunk_count, header_size


def is_chunked(blob: bytes) -> bool:
    return _chunk_header(blob) is not None


def _is_chunk_marked(blob: bytes) -> bool:
    return blob.startswith((CHUNK_MAGIC, LEGACY_CHUNK_MAGIC))


def encrypt_sqlite_snapshot(aesgcm, nonce: bytes, plaintext: bytes, chunk_size: int) -> bytes:
    if chunk_size < 1:
        raise BackupCipherError(f"chunk size must be at least 1, got {chunk_size}")
    if len(plaintext) <= chunk_size:
        return nonce + aesgcm.encrypt(nonce, plaintext, None)
    chunk_count = (len(plaintext) + chunk_size - 1) // chunk_size
    snapshot_id = secrets.token_bytes(SNAPSHOT_ID_SIZE)
    header = _header(snapshot_id, chunk_size, len(plaintext), chunk_count)
    parts = [header]
    for index, start in enumerate(range(0, len(plaintext), chunk_size)):
        chunk_nonce = secrets.token_bytes(12)
        chunk = plaintext[start : start + chunk_size]
        parts.append(chunk_nonce)
        parts.append(aesgcm.encrypt(chunk_nonce, chunk, _chunk_aad(header, index)))
    return b"".join(parts)


def decrypt_sqlite_snapshot(aesgcm, blob: bytes) -> bytes:
    # Stdlib-only contract: cryptography is never imported here. A failed
    # authentication tag is identified BY CLASS NAME on the raised exception
    # (the caller passes an AESGCM whose decrypt raises
    # cryptography.exceptions.InvalidTag), so the codec distinguishes a wrong
    # key (re-raised unchanged) from a malformed artifact (BackupCipherError)
    # without importing the third-party module.
    chunk_header = _chunk_header(blob)
    if chunk_header is None:
        if len(blob) < 28:
            raise BackupCipherError(
                f"legacy encrypted snapshot is {len(blob)} bytes; at least 28 required"
            )
        nonce, ciphertext = blob[:12], blob[12:]
        try:
            return aesgcm.decrypt(nonce, ciphertext, None)
        except Exception as exc:
            if type(exc).__name__ == "InvalidTag" and not _is_chunk_marked(blob):
                raise
            raise BackupCipherError(
                f"legacy encrypted snapshot could not be decrypted: {exc}"
            ) from exc

    chunk_size, plaintext_length, chunk_count, header_size = chunk_header
    header = blob[:header_size]
    cursor = header_size
    plaintext = bytearray()
    for index in range(chunk_count):
        nonce = blob[cursor : cursor + 12]
        cursor += 12
        chunk_length = min(chunk_size, plaintext_length - len(plaintext))
        ciphertext = blob[cursor : cursor + chunk_length + 16]
        cursor += chunk_length + 16
        try:
            plaintext.extend(
                aesgcm.decrypt(nonce, ciphertext, _chunk_aad(header, index))
            )
        except Exception as exc:
            if type(exc).__name__ == "InvalidTag":
                raise
            raise BackupCipherError(
                f"chunk {index} could not be decrypted: {exc}"
            ) from exc
    return bytes(plaintext)
