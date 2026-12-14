"""
Vault-specific upload path provider.

Provides per-vault upload directories and handles migration from legacy flat structure.
"""

import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

from app.config import settings
from app.services.atomic_write import temp_sibling

logger = logging.getLogger(__name__)

MigrationError = Literal["copy", "size_mismatch", "row_update"]


def _unlink_quietly(path: Path) -> None:
    """Best-effort unlink that never raises.

    Cleanup runs on failure paths, so a failure to delete the artifact must
    not mask the original error — nor, in a per-file loop, abort the
    remaining files (issue #786 review PRR-006). An un-unlinkable temp is a
    canonical watcher-skipped ``.part``, so it is logged and left behind
    rather than raised.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        # issue #982 Family B: temp names carry the user's filename stem.
        logger.warning(
            "Could not remove upload temp (path_len=%d): %s",
            len(str(path)),
            type(exc).__name__,
        )
        logger.debug("Could not remove upload temp %s: %s", path, exc)


@dataclass
class UploadPathProvider:
    """Provides vault-specific upload paths."""

    def get_upload_dir(self, vault_id: int) -> Path:
        """Returns the upload directory for a specific vault. Creates the directory if it doesn't exist."""
        return settings.vault_uploads_dir(vault_id)

    def resolve(self, filename: str, vault_id: int) -> Path:
        """Returns full path for an existing upload file."""
        return self.get_upload_dir(vault_id) / filename

    def get_legacy(self, filename: str) -> Path:
        """Fallback: returns path in the old flat uploads directory."""
        return settings.uploads_dir / filename

    def is_migrated(self, filename: str, vault_id: int) -> bool:
        """Check if a file has been migrated to the new vault location."""
        return self.resolve(filename, vault_id).exists()

    def file_exists(self, filename: str, vault_id: int) -> bool:
        """Check if file exists in either new or legacy location."""
        if self.is_migrated(filename, vault_id):
            return True
        # Check legacy location
        return self.get_legacy(filename).exists()

    def resolve_any(self, filename: str, vault_id: int) -> Optional[Path]:
        """Find file in new location, then legacy, return None if not found."""
        new_path = self.resolve(filename, vault_id)
        if new_path.exists():
            return new_path
        legacy_path = self.get_legacy(filename)
        if legacy_path.exists():
            return legacy_path
        return None


@dataclass
class MigrationResult:
    """Keep legacy failed filenames and classify genuine per-file errors."""

    total: int
    migrated: int
    failed: list[str]
    can_rollback: bool
    errors: list[MigrationError] = field(default_factory=list)


def migrate_uploads(dry_run: bool = False) -> MigrationResult:
    """
    Migrate files from flat uploads directory to per-vault directories.

    Args:
        dry_run: If True, only count files without moving them

    Returns:
        MigrationResult with counts and any failures
    """
    provider = UploadPathProvider()

    # Get all files in old location
    old_dir = settings.uploads_dir
    if not old_dir.exists():
        logger.info("No legacy uploads directory found, skipping migration")
        return MigrationResult(total=0, migrated=0, failed=[], can_rollback=False)

    old_files = list(old_dir.glob("*"))
    if not old_files:
        logger.info("No files in legacy uploads directory, skipping migration")
        return MigrationResult(total=0, migrated=0, failed=[], can_rollback=False)

    logger.info(f"Starting migration of {len(old_files)} files")

    migrated = 0
    failed = []
    errors: list[MigrationError] = []

    for f in old_files:
        if not f.is_file():
            continue

        # Resolve the destination from the row naming the exact legacy path
        # (never by file_name: a same-named row in another vault must not
        # hijack the destination). No matching row = drifted stored string or
        # orphaned bytes: skip before touching anything.
        try:
            vault_id = _lookup_vault_id_for_path(str(f))
        except ValueError as e:
            failed.append(f.name)
            logger.warning(str(e))
            continue

        # Determine destination
        dest_dir = provider.get_upload_dir(vault_id)
        dest_path = dest_dir / f.name

        # Never overwrite (and later revert-unlink) bytes this run did not
        # create: a pre-existing destination means a previous partial run or
        # an upload already lives there (issue #692 review follow-up F-002).
        if dest_path.exists():
            failed.append(f.name)
            logger.warning(
                "Destination already exists for uploaded file (name_len=%d,"
                " path_len=%d); skipping to avoid overwriting existing bytes",
                len(f.name),
                len(str(dest_path)),
            )
            logger.debug(
                "Destination %s already exists for %s; skipping to avoid "
                "overwriting existing bytes",
                dest_path,
                f.name,
            )
            continue

        if dry_run:
            logger.info(
                f"[DRY RUN] Would move uploaded file to vault {vault_id}"
                f" (name_len={len(f.name)})"
            )
            logger.debug(f"[DRY RUN] Would move {f.name} to vault {vault_id}")
            migrated += 1
            continue

        # Copy to a canonical temp sibling and size-check BEFORE anything
        # reaches the watched destination path (issue #786): a kill mid-copy
        # leaves a `.part` artifact FileWatcher skips, not a truncated
        # document the next scan ingests.
        temp_path = temp_sibling(dest_path)
        try:
            # Copy to new location
            shutil.copy2(f, temp_path)

            # Verify size match
            if f.stat().st_size != temp_path.stat().st_size:
                _unlink_quietly(temp_path)  # Rollback copy
                failed.append(f.name)
                errors.append("size_mismatch")
                logger.warning(
                    f"Size mismatch for uploaded file (name_len={len(f.name)})"
                    f", skipping"
                )
                logger.debug(f"Size mismatch for {f.name}, skipping")
                continue

            # Bytes complete and size-verified: place them atomically.
            os.replace(temp_path, dest_path)

            # Rename source instead of deleting - safe backup
            backup_path = f.with_suffix(f.suffix + ".migrated")
            f.rename(backup_path)
        except Exception as e:
            # Best-effort cleanup: an unlink that itself raises (a Windows
            # sharing violation on the temp, say) must NOT escape this arm —
            # it would abort the whole per-file loop and drop every remaining
            # file's migration, including the MigrationResult (issue #886
            # review PRR-006).
            _unlink_quietly(temp_path)
            failed.append(f.name)
            errors.append("copy")
            logger.error(
                f"Failed to migrate uploaded file (name_len={len(f.name)},"
                f" exc={type(e).__name__})"
            )
            logger.debug(f"Failed to migrate {f.name}: {e}")
            continue

        # The bytes are committed to the new location; move the row with them
        # in the same logical operation (issue #692 / R2-L3-C01). Keyed by the
        # exact source path so only the row(s) that named these bytes are
        # rewritten — never same-name rows in other vaults or rows pointing
        # at other legitimate roots. A zero-row match is a drifted path
        # string (no row claims these bytes) and is treated as failure so the
        # revert below restores the pre-migration state instead of silently
        # counting a mismatched migration as migrated.
        try:
            if _set_file_row_path(str(f), str(dest_path)) == 0:
                # #982: this raised text is formatted by the except arm's
                # default-level ERRORs — keep the user-derived path out of
                # it; full path at DEBUG only.
                logger.debug(
                    f"no files row names the legacy path being migrated ({f})"
                )
                raise RuntimeError(
                    f"no files row names the legacy path being migrated"
                    f" (path_len={len(str(f))})"
                )
        except Exception as e:
            failed.append(f.name)
            errors.append("row_update")
            if backup_path.exists():
                if f.exists():
                    # Path.rename replaces silently on POSIX, so an explicit
                    # guard is the only cross-platform way to detect that the
                    # source name reappeared (concurrent upload/restore). The
                    # only surviving copy stays at dest_path — never unlink
                    # it; the logged paths let an operator repair the row.
                    logger.error(
                        "Migration row update failed (name_len=%d) AND the "
                        "source name reappeared (path_len=%d); bytes remain "
                        "at a non-default location (dest_path_len=%d) while "
                        "the row still names the reappeared file — manual "
                        "row repair needed (update error: %s)",
                        len(f.name),
                        len(str(f)),
                        len(str(dest_path)),
                        type(e).__name__,
                    )
                    logger.debug(
                        "Migration row update failed for %s AND the source "
                        "name %s reappeared; bytes remain at %s while the "
                        "row still names the reappeared file — manual row "
                        "repair needed (update error: %s)",
                        f.name,
                        f,
                        dest_path,
                        e,
                    )
                else:
                    try:
                        # Restore the source name FIRST; only then is it safe
                        # to drop the copy. A failed restore keeps the bytes
                        # at dest_path for the same never-delete-the-only-copy
                        # reason.
                        backup_path.rename(f)
                        dest_path.unlink()
                        logger.error(
                            "Migration row update failed (name_len=%d); "
                            "reverted the bytes to the legacy path the row "
                            "still names (update error: %s)",
                            len(f.name),
                            type(e).__name__,
                        )
                        logger.debug(
                            "Migration row update failed for %s; reverted the "
                            "bytes to the legacy path the row still names: %s",
                            f.name,
                            e,
                        )
                    except OSError as restore_exc:
                        logger.error(
                            "Migration row update failed (name_len=%d) AND "
                            "the source restore failed (%s); bytes remain at "
                            "a non-default location (dest_path_len=%d) while "
                            "the row still names the legacy path "
                            "(path_len=%d) — manual row repair needed",
                            len(f.name),
                            type(restore_exc).__name__,
                            len(str(dest_path)),
                            len(str(f)),
                        )
                        logger.debug(
                            "Migration row update failed for %s AND the "
                            "source restore failed (%s); bytes remain at %s "
                            "while the row still names %s — manual row repair "
                            "needed",
                            f.name,
                            restore_exc,
                            dest_path,
                            f,
                        )
            else:
                logger.error(
                    "Migration row update failed (name_len=%d, error: %s)",
                    len(f.name),
                    type(e).__name__,
                )
                logger.debug("Migration row update failed for %s: %s", f.name, e)
            continue

        migrated += 1
        if migrated % 200 == 0:
            logger.info("Upload migration progress: %d files migrated", migrated)
        logger.debug(f"Migrated {f.name} to vault {vault_id}")

    logger.info(
        f"Migration complete: {migrated}/{len(old_files)} files migrated, {len(failed)} failed"
    )

    return MigrationResult(
        total=len(old_files),
        migrated=migrated,
        failed=failed,
        can_rollback=migrated > 0,
        errors=errors,
    )


def _lookup_vault_id(filename: str) -> int:
    from app.models.database import get_pool
    # Pass the configured pool size so that even if this runs before lifespan
    # seeds the pool (defense in depth), it caches at the intended size rather
    # than the default 5. See issue #302.
    pool = get_pool(str(settings.sqlite_path), max_size=settings.db_pool_max_size)
    conn = pool.get_connection()
    try:
        row = conn.execute(
            "SELECT vault_id FROM files WHERE file_name = ?", (filename,)
        ).fetchone()
        if row:
            return row[0]
        raise ValueError(f"Could not determine vault_id for file: {filename}")
    finally:
        pool.release_connection(conn)


def _lookup_vault_id_for_path(path: str) -> int:
    """Resolve the vault that owns the row naming exactly ``path``.

    Unlike :func:`_lookup_vault_id` (file_name-keyed, first-row-wins), this
    keys on the exact stored path, so a migrated file is always filed into
    the vault whose row actually claims those bytes — a same-named row in
    another vault can never hijack the destination (issue #692 review
    follow-up F-005/F-006). Raises ValueError when no row names the path
    (drifted stored strings, orphaned bytes): the caller skips the file
    instead of copying bytes that no row will ever point at.
    """
    from app.models.database import get_pool

    pool = get_pool(str(settings.sqlite_path), max_size=settings.db_pool_max_size)
    conn = pool.get_connection()
    try:
        row = conn.execute(
            "SELECT vault_id FROM files WHERE file_path = ?", (path,)
        ).fetchone()
        if row:
            return row[0]
        # #982: the caller logs this message at WARNING (default level) —
        # keep the user-derived path out of the raised text; full path at
        # DEBUG only.
        logger.debug(f"Could not determine vault for file: {path}")
        raise ValueError(f"Could not determine vault for file (path_len={len(path)})")
    finally:
        pool.release_connection(conn)


def _set_file_row_path(old_path: str, new_path: str) -> int:
    """Point the files row(s) naming ``old_path`` at ``new_path``.

    The durable bookkeeping half of every on-disk upload move (issue #692 /
    R2-L3-C01): the two stores must never disagree about where the bytes
    live. Keyed by the exact stored path so only the row(s) that named the
    moved bytes are rewritten. Returns the number of rows updated; callers
    that require a match treat 0 as a failure (a drifted path string means
    no row claims these bytes, so the on-disk move must not stand).
    """
    from app.models.database import get_pool

    pool = get_pool(str(settings.sqlite_path), max_size=settings.db_pool_max_size)
    conn = pool.get_connection()
    try:
        cursor = conn.execute(
            "UPDATE files SET file_path = ? WHERE file_path = ?",
            (new_path, old_path),
        )
        updated = int(cursor.rowcount or 0)
        if updated:
            conn.commit()
    finally:
        pool.release_connection(conn)
    return updated


def rollback_migration() -> dict:
    """
    Rollback migration: move files from vault directories back to flat uploads.

    Returns dict with 'moved', 'skipped', 'failed' lists.
    """
    UploadPathProvider()
    results = {"moved": [], "skipped": [], "failed": []}

    old_dir = settings.uploads_dir
    old_dir.mkdir(parents=True, exist_ok=True)

    # Iterate through all vault directories
    vaults_dir = settings.vaults_dir
    if not vaults_dir.exists():
        return results

    for vault_dir in vaults_dir.iterdir():
        if not vault_dir.is_dir():
            continue

        uploads_dir = vault_dir / "uploads"
        if not uploads_dir.exists():
            continue

        for f in uploads_dir.glob("*"):
            if not f.is_file():
                continue

            dest = old_dir / f.name

            # Handle name collision
            if dest.exists():
                # Rename with suffix
                stem = f.stem
                suffix = 1
                while dest.exists():
                    dest = old_dir / f"{stem}_{suffix}{f.suffix}"
                    suffix += 1

            try:
                shutil.move(str(f), str(dest))
            except Exception as e:
                results["failed"].append(f"{f}: {e}")
                continue
            results["moved"].append(str(f))
            # Row moves with the bytes (issue #692 / R2-L3-C01): rows pointing
            # at the vault location follow it back to the flat directory —
            # including collision-renamed destinations, which update to the
            # actual new name. Best-effort: a failure is recorded, not raised.
            # A zero-row match is legitimate here (leftover bytes no row
            # references), so it is only logged.
            try:
                if _set_file_row_path(str(f), str(dest)) == 0:
                    logger.debug(
                        "Rollback moved %s back but no files row referenced "
                        "it; nothing to update", f,
                    )
            except Exception as e:
                results["failed"].append(f"{f}: row update failed: {e}")

    logger.info(
        f"Rollback complete: {len(results['moved'])} moved, {len(results['skipped'])} skipped, {len(results['failed'])} failed"
    )
    return results


def _rename_vault_folder(vault_id: int, old_name: str, new_name: str) -> bool:
    """
    Rename vault upload folder when vault is renamed.

    Vault directories are ID-based (data/vaults/{vault_id}/), so the
    directory path does not change when the vault name changes. This
    function is a no-op and exists only for future name-based schemes.

    Returns True (directory identity is preserved).
    """
    logger.debug(
        "Vault %d renamed from '%s' to '%s' — directory path unchanged (ID-based scheme)",
        vault_id, old_name, new_name,
    )
    return True
