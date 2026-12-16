"""
Shared upload validation helpers.

Extension/content consistency checks and filename sanitization used by the
document upload path. Kept in a service module so non-route callers can reuse
the exact same validation logic.
"""

import os
import re
from pathlib import Path

# Magic byte signatures for file types where extension spoofing is high-risk.
# Text-based formats (txt, md, csv, json, yaml, etc.) have no fixed binary header
# and are intentionally excluded from this check.
_MAGIC_BYTES: dict[str, bytes] = {
    ".pdf": b"%PDF",
    ".docx": b"PK\x03\x04",
    ".xlsx": b"PK\x03\x04",
    ".pptx": b"PK\x03\x04",
    ".xls": b"\xd0\xcf\x11\xe0",  # OLE Compound File
}

# OOXML formats are ZIP containers; the generic PK\x03\x04 signature only
# proves the upload is *a* ZIP, not a well-formed docx/xlsx/pptx. Map each
# extension to the format-specific member that must be present (B3-1).
_OOXML_REQUIRED_MEMBERS: dict[str, str] = {
    ".docx": "word/document.xml",
    ".xlsx": "xl/workbook.xml",
    ".pptx": "ppt/presentation.xml",
}

# Raster image extensions accepted through the standalone image ingestion path
# (issue #460); the canonical registry lives in app/services/document_artifacts.
# Per-extension accepted header prefixes for an *early* extension/header
# consistency screen at upload time. The authoritative check is the real image
# decode in :func:`validate_image_content`; these just reject obvious polyglots.
# TIFF accepts both byte orders (II*\x00 little-endian, MM\x00* big-endian).
_IMAGE_MAGIC_BYTES: dict[str, tuple[bytes, ...]] = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".bmp": (b"BM",),
    ".tif": (b"II*\x00", b"MM\x00*"),
    ".tiff": (b"II*\x00", b"MM\x00*"),
    ".webp": (b"RIFF",),
}

# Stable, bounded image validation failure codes (issue #460).
IMAGE_ERROR_INVALID = "invalid_image"
IMAGE_ERROR_UNSUPPORTED = "unsupported_image"
IMAGE_ERROR_DECOMPRESSION_BOMB = "decompression_bomb"
IMAGE_ERROR_TOO_MANY_FRAMES = "too_many_frames"
IMAGE_ERROR_MISSING_LIBRARY = "missing_library"

# Header prefixes of formats that must never be accepted in the raster artifact
# path (SVG/HTML are vector/markup, not raster; decode rejects them, this is a
# fast guard).
_RASTER_REJECT_HEADERS: tuple[bytes, ...] = (
    b"<svg",
    b"<?xml",
    b"<!DOCTYPE html",
    b"<html",
    b"<!doctype html",
)


def _check_magic_bytes(extension: str, header: bytes) -> bool:
    """Return True if header matches expected magic bytes for the extension.

    For OOXML formats (.docx/.xlsx/.pptx) this only verifies the generic ZIP
    signature; full structural validation (required member presence) is done
    post-write by :func:`_validate_ooxml_member` (B3-1), because the ZIP
    central directory lives at the end of the file and cannot be inspected
    from the 8-byte upload-time header.
    """
    magic = _MAGIC_BYTES.get(extension)
    if magic is None:
        return True
    return header[: len(magic)] == magic


def _validate_ooxml_member(path, required_member: str) -> bool:
    """Return True if the ZIP at ``path`` contains ``required_member`` (B3-1).

    Fail-closed: any zip/IO error returns False so a malformed archive is
    rejected rather than reaching the parser. An entry-count guard caps the
    cost of inspecting a maliciously large central directory.
    """
    import zipfile

    try:
        with zipfile.ZipFile(str(path)) as zf:
            names = zf.namelist()
    except (zipfile.BadZipFile, OSError):
        return False
    if len(names) > 10000:
        return False
    return any(name == required_member for name in names)


def validate_ingest_candidate(path) -> tuple[bool, str | None]:
    """Screen one on-disk file with the upload route's structural checks.

    Used by ``FileWatcher.scan_once`` (issue #693 / RT-S5-02) so bytes that
    reach ingestion through a scanned directory — a completed upload, an
    interrupted upload's leftovers, an attachment the scan discovers before
    its producer enqueues it directly — pass the same extension/content
    screens the upload route enforces before trusting the bytes, regardless
    of origin. Producers that enqueue WITHOUT a scan (the email poller and
    draft promotion) do not pass through this gate; their validation remains
    their own (issue #693 scoped the gate to ``scan_once``).

    Parity with the upload route: the extension is derived exactly as
    ``documents.py`` does (``Path(...).suffix.lower()``) and passed to every
    lookup; the screens are the 8-byte magic-byte check, the image polyglot
    header screens (only for extensions in ``_IMAGE_MAGIC_BYTES``), and the
    full-file OOXML member check. The route's PIL-based raster decode is
    intentionally NOT mirrored here: a per-scan image decode is a hot-path
    cost the scan contract does not require, and the upload route remains
    the authoritative decode path.

    Returns ``(True, None)`` when the file may be enqueued, or
    ``(False, reason)`` with a stable reason string. Fail-closed on IO
    errors: unreadable bytes are not enqueued.
    """
    file_suffix = Path(str(path)).suffix.lower()

    try:
        with open(str(path), "rb") as fh:
            header = fh.read(32)
    except OSError:
        return False, "unreadable"

    if len(header) == 0:
        # Exact route parity (documents.py rejects only the empty upload at
        # this stage): a 1-7 byte text file is as acceptable here as through
        # the upload route — the signature screens below handle short headers
        # (header[:len(magic)] cannot match a longer signature).
        return False, "empty"

    if not _check_magic_bytes(file_suffix, header):
        return False, "magic_mismatch"

    if file_suffix in _IMAGE_MAGIC_BYTES:
        if _detect_image_reject_header(header):
            return False, "image_header_rejected"
        if not _check_image_magic(file_suffix, header):
            return False, "image_magic_mismatch"

    required_member = _OOXML_REQUIRED_MEMBERS.get(file_suffix)
    if required_member is not None:
        if not _validate_ooxml_member(path, required_member):
            return False, "ooxml_member_missing"

    return True, None


def _check_image_magic(extension: str, header: bytes) -> bool:
    """True if ``header`` matches an accepted image prefix for ``extension``.

    For non-raster extensions (or raster extensions with no configured
    signature) this returns True so the caller's authoritative content check is
    the decoder, not this cheap screen. Used only as an early polyglot guard.
    """
    signatures = _IMAGE_MAGIC_BYTES.get(extension)
    if not signatures:
        return True
    return any(header.startswith(sig) for sig in signatures)


def _detect_image_reject_header(header: bytes) -> bool:
    """True if ``header`` looks like vector/markup that is not a raster image."""
    lowered = header.lower()
    return any(lowered.startswith(sig) for sig in _RASTER_REJECT_HEADERS)


def validate_image_content(
    path,
    *,
    max_pixels: int | None = None,
    max_frames: int | None = None,
) -> tuple[bool, str | None]:
    """Authoritatively verify ``path`` decodes as a bounded raster image.

    Suffix acceptance alone is insufficient (issue #460): a spoofed/corrupt file
    that merely carries a ``.png``/``.jpg`` name must be rejected. This actually
    decodes the image (PIL) under decompression-bomb and frame-count bounds and
    rejects SVG/HTML and any non-raster payload.

    Returns ``(True, None)`` for a valid raster image, or ``(False, error_code)``
    with a stable :data:`IMAGE_ERROR_*` code. When Pillow is unavailable it
    returns ``IMAGE_ERROR_MISSING_LIBRARY`` so an image upload is rejected rather
    than accepted unvalidated. ``max_pixels``/``max_frames`` default to the
    configured settings when omitted.
    """
    try:
        from PIL import Image

        _HAS_PIL = True
    except ImportError:  # pragma: no cover - environment dependent
        _HAS_PIL = False

    if not _HAS_PIL:
        return False, IMAGE_ERROR_MISSING_LIBRARY

    if max_pixels is None or max_frames is None:
        try:
            from app.config import settings

            if max_pixels is None:
                max_pixels = settings.max_asset_pixels
            if max_frames is None:
                max_frames = settings.max_asset_frames
        except Exception:  # pragma: no cover - settings import failure
            if max_pixels is None:
                max_pixels = 50_000_000
            if max_frames is None:
                max_frames = 64

    str_path = str(path)
    try:
        with open(str_path, "rb") as fh:
            header = fh.read(32)
    except OSError:
        return False, IMAGE_ERROR_INVALID

    if _detect_image_reject_header(header):
        return False, IMAGE_ERROR_UNSUPPORTED

    try:
        with Image.open(str_path) as img:
            width = getattr(img, "width", 0) or 0
            height = getattr(img, "height", 0) or 0
            if width and height and width * height > max_pixels:
                return False, IMAGE_ERROR_DECOMPRESSION_BOMB
            frames = getattr(img, "n_frames", 1) or 1
            if frames > max_frames:
                return False, IMAGE_ERROR_TOO_MANY_FRAMES
            # Force a real decode so a corrupt/truncated payload is rejected.
            img.load()
    except Exception:
        return False, IMAGE_ERROR_INVALID

    return True, None


def secure_filename(filename: str) -> str:
    """
    Sanitize a filename to prevent security issues.

    - Strips paths using os.path.basename
    - Removes non-ASCII characters
    - Replaces spaces with underscores
    - Allows only alphanumeric, dots, hyphens, and underscores
    """
    # Strip paths. A client-supplied name is hostile on EVERY platform: a
    # Windows host would honour backslash separators that POSIX basename
    # leaves as inert characters, so the sanitized result differed by host
    # OS. Normalize separators first; the result is identical everywhere.
    filename = os.path.basename(filename.replace("\\", "/"))

    # Replace spaces with underscores
    filename = filename.replace(" ", "_")

    # Remove non-ASCII characters
    filename = filename.encode("ascii", "ignore").decode("ascii")

    # Allow only alphanumeric, dots, hyphens, and underscores
    filename = re.sub(r"[^a-zA-Z0-9._-]", "", filename)

    return filename


#: Path separators that are CONTENT in a user-authored title/name but would be
#: treated as path structure by ``secure_filename`` (which basenames first, so
#: "A/B notes" would silently lose "A/"). Issue #789 introduced the fold for
#: draft export filenames; issues #902 generalize it to every content-title
#: call site. Upload FILENAME callers keep raw ``secure_filename`` semantics —
#: a client-supplied path in an upload filename is hostile, not content.
_TITLE_SEPARATOR_RE = re.compile("[/\\\\]")

#: A leading single character followed by one or more colons. ``ntpath``
#: parses ``X:`` at position 0/1 as a drive prefix and ``os.path.basename``
#: strips it, so ``"Q: the essence"`` silently lost its ``Q`` on Windows
#: hosts (issue #915). On CI's pinned Python 3.11 only an ASCII letter
#: counts as a drive; CPython >= 3.12 treats ANY character followed by a
#: colon as one, so this matches any non-colon first character (a superset,
#: and safe: ``secure_filename``'s whitelist drops colons anyway, so removing
#: them changes nothing on POSIX). The whole colon RUN is dropped, not just
#: one, because ``"Q:: notes"`` folded one colon at a time would leave
#: ``"Q: notes"``, which ntpath would strip again. After the sub, index 1 of
#: the result is never a colon, so no drive can remain (``"A:Q: notes"``
#: becomes ``"AQ: notes"``, whose ``Q:`` is not at position 0). Other
#: colons (``"Note: plan"``) are not at index 1 and survive ``basename`` on
#: both implementations; the sanitizer then drops them identically.
_DRIVE_PREFIX_RE = re.compile(r"^([^:]):+")


def fold_title_separators(text: str) -> str:
    r"""Rewrite title/path separators to underscores before sanitizing.

    ``secure_filename`` strips client *paths* (``os.path.basename`` first), so
    feeding it a raw title silently drops everything before a ``/`` or ``\``
    (issue #789: ``A/B test results`` exported as ``B_test_results``). In a
    title the separator is content, not a path, so it is rewritten to an
    underscore before sanitizing; the ASCII-safe name itself is unchanged for
    pure-ASCII separator-free titles.

    A title starting with a drive-like ``X:`` prefix (including repeated
    colons, ``X::``) is folded to the bare leading character as well (issue #915): on Windows, ``ntpath.basename`` eats the
    prefix itself, so ``Q: the essence`` exported as ``_the_essence-...``
    instead of the POSIX ``Q_the_essence-...``. After the fold neither
    ``os.path`` implementation sees a drive, and the sanitized name — and the
    ``fold_title_separators`` output reused for the ``filename*`` header
    parameter — is identical on both. Titles without a leading ``X:`` are
    byte-identical to the pre-fold behavior.
    """
    folded = _TITLE_SEPARATOR_RE.sub("_", text)
    return _DRIVE_PREFIX_RE.sub(r"\1", folded)
