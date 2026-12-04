"""Consistent backup sets binding SQLite, LanceDB and source/artifact files
(issue #518, Workstream E3 — legacy-12/E04; producer hardening #727).

A backup set is a directory containing:

* ``app.db.enc`` — AES-GCM (12-byte nonce || ciphertext) WAL-safe snapshot
  of ``settings.sqlite_path`` taken via the sqlite3 backup API;
* the whole ``lancedb/`` tree, with each named table's version pinned by a
  ``backup-<timestamp>-<token>`` tag BEFORE the copy (tagged versions
  survive later ``optimize()`` compaction, so a restore checks out the
  exact generation; the token keeps same-second sets from colliding);
* any vault directories and the draft-room directory, copied verbatim —
  a source that exists but holds no files is recorded with an explicit
  ``"empty": true`` marker instead of an unrestorable empty files map, and
  a source that does not exist is simply not part of the set (#727,
  T1-28-K-02);
* ``backup_manifest.json`` — schema ``ragapp-backup-set/1`` binding every
  artifact with sha256 digests (and per-table version tags) so restore can
  verify integrity end to end.

The set is BUILT under a sibling staging directory and renamed into place
only when complete; a non-empty existing output directory is refused
before anything is snapshotted or tagged, so re-running into a used
directory can never merge stale files into a new set (#727, T1-28-S2-07).
If a run fails after tags were created, the tags it created are deleted
(best effort); when that rollback itself fails the staging directory is
KEPT as evidence and the remaining live tags are named in the error log.

Use ``scripts/restore.py`` to restore and verify a set; the scheduled
operation (host cron / Windows Task Scheduler) is documented in
docs/operations.md and docs/admin-guide.md.
"""

import argparse
import contextvars
import gc
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import sys
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT))
# backend.app.config imports ``app.*`` absolutely (config.py L13), which
# only resolves with backend/ itself on the path (issue #727 / T1-28-K-01).
sys.path.append(str(ROOT / "backend"))

from backend.app.config import settings  # noqa: E402
from backend.app.services.secret_manager import SecretManager  # noqa: E402

from app.models import migration_journal  # noqa: E402
from scripts._backup_cipher import (  # noqa: E402
    DEFAULT_ENCRYPTION_CHUNK_SIZE,
    encrypt_sqlite_snapshot,
    is_chunked,
)
from scripts.backup_sqlite import snapshot_sqlite  # noqa: E402

logger = logging.getLogger(__name__)

MANIFEST_NAME = "backup_manifest.json"
MANIFEST_SCHEMA = "ragapp-backup-set/1"
SQLITE_ARTIFACT = "app.db.enc"
LANCEDB_DIRNAME = "lancedb"
ENCRYPTION_CHUNK_SIZE = DEFAULT_ENCRYPTION_CHUNK_SIZE
_VECTOR_REF_ATTEMPTS = 3
_VECTOR_RESNAPSHOT_LIMIT = 3
_LIVE_READ_CONNECTION: contextvars.ContextVar[Optional[sqlite3.Connection]] = (
    contextvars.ContextVar("backup_live_read_connection", default=None)
)


class BackupError(Exception):
    """A backup set could not be created (refusal or failure)."""


class SnapshotCleanupError(BackupError):
    """A plaintext SQLite snapshot could not be removed."""


@dataclass
class _TableRefs:
    file_ids: set[str]
    unverifiable: int
    has_file_id: bool
    # Rows with a checkable reference (row count, NOT distinct ids: chunks of
    # one document share a file_id). Used when the snapshot has no `files`
    # table, where every checkable row is unverifiable.
    checkable_rows: int = 0


@dataclass
class _TableScan:
    tag: Optional[str]
    refs: _TableRefs


@dataclass
class _WriteState:
    sqlite_item: dict
    lancedb_item: Optional[dict]
    tables: List[dict]
    staged_lancedb_path: Optional[Path]
    snapshot_ids: Optional[set[str]]
    generation: Optional[dict]
    write_sqlite_artifact: Callable[[object], None]
    initial_generation: Optional[dict]
    scans: Optional[dict[str, _TableScan]] = None
    swap_state: Optional[dict] = None


@dataclass
class _ReconcileVerdict:
    action: str
    absent: set[str]
    unverifiable: int
    scans: dict[str, _TableScan]
    reason: str


def _default_key_provider() -> tuple:
    key, version = SecretManager().get_aes_key()
    return (key, str(version))


def normalise_file_ref(value: object) -> Optional[str]:
    """Canonical reference string for one vector row's file_id, or None.

    Returns None — meaning "this row cannot be checked against the files
    table" — for None, a bool, an empty/whitespace-only string, and ANY other
    non-int non-string type (float, list, timestamp, ...). The caller counts
    every None as an unverifiable row; nothing is dropped. Ints and numeric
    strings become the canonical decimal string; any other non-empty string
    is kept stripped as-is.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return str(int(stripped, 10))
    except ValueError:
        return stripped


def _read_sqlite_table(db_path: Path, table: str, query: str) -> Optional[list[tuple]]:
    conn = None
    try:
        quoted = urllib.parse.quote(str(Path(db_path).resolve()))
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn.execute(query).fetchall()
    except (sqlite3.Error, OSError) as exc:
        message = str(exc).lower()
        if isinstance(exc, sqlite3.OperationalError) and f"no such table: {table}" in message:
            return None
        raise BackupError(f"could not read {table} from {db_path}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()


def sqlite_file_ids(db_path: Path) -> Optional[set[str]]:
    rows = _read_sqlite_table(db_path, "files", 'SELECT id FROM "files"')
    if rows is None:
        return None
    result = set()
    for row in rows:
        normalised = normalise_file_ref(row[0])
        if normalised is None:
            raise BackupError(f"files table contains an unverifiable id in {db_path}")
        result.add(normalised)
    return result


def _read_snapshot_bytes(
    snapshot: bytes,
    reader: Callable[[sqlite3.Connection], object],
    description: str,
):
    import tempfile

    fd = -1
    name = None
    conn = None
    result = None
    failure = None
    cleanup_failures = []
    unlink_failure = None
    try:
        fd, name = tempfile.mkstemp(suffix=".snapshot.db")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        view = memoryview(snapshot)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("snapshot write made no progress")
            view = view[written:]
        os.close(fd)
        fd = -1
        quoted = urllib.parse.quote(str(Path(name).resolve()))
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True)
        result = reader(conn)
    except Exception as exc:
        failure = exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:  # noqa: BLE001 — cleanup must be reported
                cleanup_failures.append(exc)
        if fd >= 0:
            try:
                os.close(fd)
            except OSError as exc:
                cleanup_failures.append(exc)
        if name is not None:
            try:
                os.unlink(name)
            except OSError as exc:
                unlink_failure = exc
                cleanup_failures.append(exc)
    if cleanup_failures:
        leftover = f"; leftover path: {name}" if name is not None else ""
        errors = "; ".join(str(exc) for exc in cleanup_failures)
        cause = (
            unlink_failure
            if unlink_failure is not None
            else cleanup_failures[0]
        )
        raise SnapshotCleanupError(
            f"could not clean up plaintext SQLite snapshot{leftover}: {errors}"
        ) from cause
    if failure is not None:
        if isinstance(failure, BackupError):
            raise failure
        raise BackupError(
            f"could not read {description} from SQLite snapshot: {failure}"
        ) from failure
    return result


def sqlite_file_ids_from_bytes(snapshot: bytes) -> Optional[set[str]]:
    return _read_snapshot_bytes(
        snapshot, _sqlite_file_ids_from_connection, "files"
    )


def _read_generation_binding(conn: sqlite3.Connection) -> Optional[dict]:
    try:
        row = conn.execute(
            "SELECT id, migration_name, detail FROM migration_journal"
            " WHERE migration_name LIKE 'index_generation:%'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table: migration_journal" in str(exc).lower():
            return None
        raise
    if row is None:
        return None
    return {"id": int(row[0]), "name": str(row[1]), "detail": str(row[2] or "")}


def _live_sqlite_read(db_path: Path, reader: Callable[[sqlite3.Connection], object]):
    conn = None
    try:
        quoted = urllib.parse.quote(str(Path(db_path).resolve()))
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return reader(conn)
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"could not read live database {db_path}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()


def live_file_ids(db_path: Path) -> Optional[set[str]]:
    return _live_sqlite_read(db_path, lambda conn: _sqlite_file_ids_from_connection(conn))


def _sqlite_file_ids_from_connection(conn: sqlite3.Connection) -> Optional[set[str]]:
    try:
        rows = conn.execute('SELECT id FROM "files"').fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table: files" in str(exc).lower():
            return None
        raise
    result = set()
    for row in rows:
        normalised = normalise_file_ref(row[0])
        if normalised is None:
            raise sqlite3.DatabaseError("files table contains an unverifiable id")
        result.add(normalised)
    return result


def live_generation_binding(db_path: Path) -> Optional[dict]:
    connection = _LIVE_READ_CONNECTION.get()
    if connection is not None:
        return _read_generation_binding(connection)
    return _live_sqlite_read(db_path, _read_generation_binding)


def _live_generation_and_swap_state(db_path: Path) -> tuple[Optional[dict], dict, dict[int, str]]:
    if not Path(db_path).exists():
        return live_generation_binding(db_path), {"markers": [], "debts": []}, {}

    def read_state(conn: sqlite3.Connection):
        conn.execute("BEGIN")
        token = _LIVE_READ_CONNECTION.set(conn)
        try:
            generation = live_generation_binding(db_path)
            swap_state = migration_journal.read_index_swap_state(
                conn, store="vector_store", table_name="chunks"
            )
            tokens = {
                int(marker["swap_id"]): migration_journal.index_swap_preflight_token(
                    conn, swap_id=int(marker["swap_id"])
                )
                for marker in swap_state["markers"]
                if marker["active"]
            }
            conn.commit()
            return generation, swap_state, tokens
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            _LIVE_READ_CONNECTION.reset(token)

    return _live_sqlite_read(db_path, read_state)


def _close_proven_stale_markers(
    db_path: Path,
    live_lancedb_dir: Path,
    markers: Sequence[dict],
    preflight_tokens: Mapping[int, str],
) -> None:
    """Close exact dead markers only when mutation has not begun."""
    for marker in markers:
        if not marker["active"]:
            continue
        if marker["stage"] != "swap_started" or marker["intent"] is not None:
            continue
        try:
            owner = migration_journal.inspect_index_swap_owner(
                live_lancedb_dir, marker=marker
            )
        except migration_journal.IndexSwapOwnershipError:
            continue
        if owner != "dead":
            continue
        conn = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=30)
            migration_journal.close_stale_index_swap(
                conn,
                swap_id=int(marker["swap_id"]),
                store_path=Path(live_lancedb_dir).resolve(),
                expected_marker=marker,
                preflight_token=preflight_tokens.get(int(marker["swap_id"])),
            )
        except (sqlite3.Error, migration_journal.IndexSwapJournalError):
            pass
        finally:
            if conn is not None:
                conn.close()


def _table_refs_from_arrow(array: object) -> _TableRefs:
    file_ids: set[str] = set()
    unverifiable = 0
    checkable = 0
    for scalar in array:
        try:
            value = scalar.as_py()
        except (TypeError, ValueError, OverflowError):
            value = object()
        normalised = normalise_file_ref(value)
        if normalised is None:
            unverifiable += 1
        else:
            # COUNT THE ROW, not the distinct id: several chunks of one
            # document share a file_id, so the set's size undercounts the
            # rows the evidence speaks about. The set stays deduplicated for
            # membership (absent-id) computations.
            checkable += 1
            file_ids.add(normalised)
    return _TableRefs(file_ids, unverifiable, True, checkable)


def scan_tagged_refs(
    lancedb_dir: Path, tables: Mapping[str, str], *, latest: bool = False
) -> dict[str, _TableScan]:
    import lancedb

    db = None
    table_refs = []
    scans: dict[str, _TableScan] = {}
    try:
        db = lancedb.connect(str(lancedb_dir))
        names = _list_table_names(db)
        for name in names:
            table = db.open_table(name)
            table_refs.append(table)
            tag = tables.get(name)
            if not latest:
                if not tag:
                    raise BackupError(f"table {name} has no manifest tag")
                table.checkout(tag)
            schema = table.schema
            if "file_id" not in schema.names:
                refs = _TableRefs(set(), 0, False)
            else:
                arrow = table.search().select(["file_id"]).to_arrow()
                refs = _table_refs_from_arrow(arrow.column("file_id"))
            scans[name] = _TableScan(tag, refs)
            if "arrow" in locals():
                del arrow
            del table
        scans = dict(scans)
        return scans
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(f"could not scan tagged vector references: {exc}") from exc
    finally:
        table_refs.clear()
        db = None
        gc.collect()


def vector_refs_evidence(
    scans: Mapping[str, _TableScan], snapshot_ids: Optional[set[str]]
) -> dict:
    absent: set[str] = set()
    unverifiable = 0
    for scan in scans.values():
        refs = scan.refs
        if not refs.has_file_id:
            continue
        if snapshot_ids is None:
            # No files table: every checkable ROW is unverifiable — count
            # rows (checkable_rows), not distinct ids, so chunks of one
            # document are not collapsed into one unverifiable row.
            unverifiable += refs.unverifiable + refs.checkable_rows
        else:
            absent.update(refs.file_ids - snapshot_ids)
            unverifiable += refs.unverifiable
    tables = [
        {"table": name, "tag": scans[name].tag}
        for name in sorted(scans)
    ]
    return {
        "tables": tables,
        "absent": len(absent),
        "absent_sha256": hashlib.sha256("\n".join(sorted(absent)).encode()).hexdigest(),
        "unverifiable": unverifiable,
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest_tree(root: Path) -> dict:
    files: dict = {}
    if not root.exists():
        return files
    for path in sorted(root.rglob("*")):
        if path.is_file():
            files[path.relative_to(root).as_posix()] = _sha256_bytes(
                path.read_bytes()
            )
    return files


def _copy_tree(src: Path, dst: Path) -> None:
    if src.exists():
        shutil.copytree(src, dst, dirs_exist_ok=True)


def _restrict_permissions(root: Path) -> None:
    """Tighten a written tree to owner-only (0700 dirs / 0600 files).

    Backup/restore trees contain user documents and a decrypted database;
    the default umask on shared hosts would leave them group/world readable
    (swarm review, LOW hardening).
    """
    if not root.exists():
        return
    os.chmod(root, 0o700)
    for path in root.rglob("*"):
        try:
            os.chmod(path, 0o700 if path.is_dir() else 0o600)
        except OSError:  # pragma: no cover — read-only mount/locked file
            pass


def _delete_tag(table: object, tag: str) -> None:
    """Best-effort tag deletion across real lancedb and test fakes."""
    tags = getattr(table, "tags", None)
    delete = getattr(tags, "delete", None) if tags is not None else None
    if delete is not None:
        delete(tag)
        return
    raise BackupError(f"table object has no tags.delete: {table!r}")


def _rollback_tags(created_tags: Sequence[tuple]) -> List[str]:
    """Delete the tags this run created; return the ones that survived."""
    remaining: List[str] = []
    for table, tag in created_tags:
        try:
            _delete_tag(table, tag)
        except Exception as exc:  # noqa: BLE001 — rollback is best effort
            remaining.append(tag)
            logger.warning(
                "could not release created backup tag %r after a failed "
                "run: %s",
                tag,
                exc,
            )
    return remaining


def _snapshot_generation_binding(snapshot_bytes: bytes) -> Optional[dict]:
    """Latest authoritative index-generation row FROM THE SNAPSHOT BYTES.

    Reads the serialized SQLite image from a private temporary file,
    selecting the highest-id ``index_generation:%`` row from
    ``migration_journal`` — the C1 authoritative generation at snapshot
    time (issue #518: bind the manifest to the generation actually frozen
    in the set, never the live DB's newer rows). Returns None when the
    snapshot has no such row (fresh installs); readers treat absence as
    legacy.
    """
    return _read_snapshot_bytes(snapshot_bytes, _read_generation_binding, "generation")


def _snapshot_swap_state(snapshot_bytes: bytes) -> dict:
    """Read index-swap markers and fact debt FROM THE SNAPSHOT BYTES."""
    return _read_snapshot_bytes(
        snapshot_bytes,
        lambda conn: migration_journal.read_index_swap_state(
            conn, store="vector_store", table_name="chunks"
        ),
        "index swap state",
    )


def _tree_item(
    name: str, kind: str, rel_path: str, files: dict, source: Path
) -> dict:
    """A tree manifest item; an existing-but-fileless source is recorded
    with an explicit ``empty`` marker plus its directory skeleton, so
    restore recreates the tree's nested empty directories instead of only
    the root (#727, T1-28-K-02; swarm review pr1026 PRR-001)."""
    item = {
        "name": name,
        "kind": kind,
        "path": rel_path,
        "files": files,
    }
    if not files:
        item["empty"] = True
        item["dirs"] = sorted(
            path.relative_to(source).as_posix()
            for path in source.rglob("*")
            if path.is_dir()
        )
    return item


def _reconcile_vector_refs(
    state: _WriteState, live_db_path: Path, live_lancedb_dir: Path
) -> _ReconcileVerdict:
    table_tags = {entry["table"]: entry["tag"] for entry in state.tables}
    try:
        scans = scan_tagged_refs(state.staged_lancedb_path, table_tags)
    except BackupError as exc:
        return _ReconcileVerdict("restart", set(), 0, {}, str(exc))
    real_tables = set(scans)
    if real_tables - table_tags.keys():
        return _ReconcileVerdict(
            "restart", set(), 0, scans,
            f"untagged real tables: {sorted(real_tables - table_tags.keys())}",
        )
    snapshot_ids = state.snapshot_ids
    evidence = vector_refs_evidence(scans, snapshot_ids)
    absent: set[str] = set()
    for scan in scans.values():
        if scan.refs.has_file_id and snapshot_ids is not None:
            absent.update(scan.refs.file_ids - snapshot_ids)
    try:
        live_generation, live_swap_state, preflight_tokens = (
            _live_generation_and_swap_state(live_db_path)
        )
    except (BackupError, migration_journal.IndexSwapJournalError) as exc:
        return _ReconcileVerdict(
            "restart", absent, evidence["unverifiable"], scans,
            f"could not read live index swap state: {exc}",
        )
    snapshot_swap_state = state.swap_state or {"markers": [], "debts": []}
    snapshot_active = [
        marker for marker in snapshot_swap_state["markers"] if marker["active"]
    ]
    live_active = [marker for marker in live_swap_state["markers"] if marker["active"]]
    if live_active:
        _close_proven_stale_markers(
            live_db_path, live_lancedb_dir, live_active, preflight_tokens
        )
        return _ReconcileVerdict(
            "restart", absent, evidence["unverifiable"], scans,
            "live index swap marker is active",
        )
    if (
        snapshot_active
        or snapshot_swap_state["debts"]
        or live_swap_state["debts"]
    ):
        return _ReconcileVerdict(
            "restart", absent, evidence["unverifiable"], scans,
            "index swap marker or unsettled fact debt is present",
        )
    drift = live_generation != state.generation
    if not drift and not absent:
        state.scans = scans
        if evidence["unverifiable"]:
            logger.warning(
                "backup contains %d unverifiable vector references in %s",
                evidence["unverifiable"],
                sorted(name for name, scan in scans.items() if scan.refs.unverifiable),
            )
        return _ReconcileVerdict("publish", absent, evidence["unverifiable"], scans, "no drift")
    if drift:
        return _ReconcileVerdict("restart", absent, evidence["unverifiable"], scans, "generation changed")
    live_ids = live_file_ids(live_db_path)
    raced = absent & (live_ids or set())
    if snapshot_ids is None and live_ids is None:
        raced = set()
    deleted = set()
    if absent:
        live_refs = scan_tagged_refs(live_lancedb_dir, table_tags, latest=True)
        if set(live_refs) != set(scans):
            dropped = sorted(set(scans) - set(live_refs))
            added = sorted(set(live_refs) - set(scans))
            return _ReconcileVerdict(
                "restart", absent, evidence["unverifiable"], scans,
                f"live table inventory changed (dropped: {dropped}; added: {added})",
            )
        for table_name, scan in scans.items():
            candidate_ids = absent & scan.refs.file_ids
            now = live_refs[table_name].refs.file_ids
            deleted.update(candidate_ids - now)
    if deleted:
        return _ReconcileVerdict("restart", absent, evidence["unverifiable"], scans, f"post-tag deletion: {sorted(deleted)}")
    if raced:
        state.scans = scans
        return _ReconcileVerdict("resnapshot", absent, evidence["unverifiable"], scans, f"raced ingest: {sorted(raced)}")
    if absent:
        state.scans = scans
        logger.warning("backup contains %d vector file references absent from the snapshot", len(absent))
        if evidence["unverifiable"]:
            logger.warning("backup contains %d unverifiable vector references in %s", evidence["unverifiable"], sorted(name for name, scan in scans.items() if scan.refs.unverifiable))
        return _ReconcileVerdict("publish", absent, evidence["unverifiable"], scans, f"source orphans: {sorted(absent)}")


def _write_set(
    staging: Path,
    *,
    lancedb_dir: Optional[Path],
    lancedb_tables: Optional[Mapping[str, object]],
    vault_dirs: Sequence[Path],
    draft_room_dir: Optional[Path],
    key_provider: Optional[Callable[[], tuple]],
    created_tags: List[tuple],
) -> None:
    """Write the complete backup set into ``staging`` (manifest last)."""
    staging.mkdir(parents=True, exist_ok=True)
    provider = key_provider or _default_key_provider
    key, key_version = provider()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    # Same-second runs of the same table must not collide on the tag name
    # (#727, T1-28-S2-16): the timestamp stays human-readable, the token
    # carries the uniqueness. ``datetime`` is read at call time so the
    # frozen same-second check can pin it.
    run_token = secrets.token_hex(4)

    sqlite_item = {
        "name": "app.db",
        "kind": "sqlite",
        "path": SQLITE_ARTIFACT,
        "key_version": key_version,
    }
    state_data = {"snapshot_ids": None, "generation": None, "swap_state": None}

    def _write_sqlite_artifact(state: object) -> None:
        nonce = secrets.token_bytes(12)
        plaintext = snapshot_sqlite(Path(settings.sqlite_path))
        state_data["generation"] = _snapshot_generation_binding(plaintext)
        state_data["swap_state"] = _snapshot_swap_state(plaintext)
        ciphertext = encrypt_sqlite_snapshot(
            AESGCM(key), nonce, plaintext, ENCRYPTION_CHUNK_SIZE
        )
        sqlite_artifact = staging / SQLITE_ARTIFACT
        sqlite_artifact.write_bytes(ciphertext)
        os.chmod(sqlite_artifact, 0o600)
        state_data["snapshot_ids"] = sqlite_file_ids_from_bytes(plaintext)
        sqlite_item.update(
            {
                "sha256": _sha256_bytes(sqlite_artifact.read_bytes()),
                **({"cipher": "aes-gcm-chunked/1"} if is_chunked(ciphertext) else {}),
            }
        )
        if not is_chunked(ciphertext):
            sqlite_item.pop("cipher", None)

    _write_sqlite_artifact(None)
    generation_binding = state_data["generation"]
    items: List[dict] = [sqlite_item]

    # --- LanceDB: tag table versions BEFORE copying, then copy the tree ---
    tables_out: List[dict] = []
    if lancedb_dir is not None and not Path(lancedb_dir).exists():
        logger.info(
            "lancedb directory %s does not exist; the set will carry no "
            "lancedb item",
            lancedb_dir,
        )
    elif lancedb_dir is not None:
        backup_lancedb = staging / LANCEDB_DIRNAME
        tag = f"backup-{timestamp}-{run_token}"
        for name, table in (lancedb_tables or {}).items():
            table_tag = f"{tag}-{name}"
            # Real lancedb (>= 0.3x) manages tags through ``table.tags``;
            # ``create_tag`` remains supported for the frozen test fakes
            # and any older table objects (G5: the real path is exercised
            # by test_518_restore_drill_real.py).
            create_tag = getattr(table, "create_tag", None)
            if create_tag is not None:
                create_tag(table_tag)
            else:
                table.tags.create(table_tag, int(table.version))
            created_tags.append((table, table_tag))
            tables_out.append({"table": name, "tag": table_tag})
            logger.info("tagged lancedb table %s as %s", name, table_tag)
        _copy_tree(Path(lancedb_dir), backup_lancedb)
        lancedb_files = _digest_tree(backup_lancedb)
        write_state = _WriteState(
            sqlite_item=sqlite_item,
            lancedb_item=None,
            tables=tables_out,
            staged_lancedb_path=backup_lancedb,
            snapshot_ids=state_data["snapshot_ids"],
            generation=generation_binding,
            write_sqlite_artifact=_write_sqlite_artifact,
            initial_generation=generation_binding,
            swap_state=state_data["swap_state"],
        )
        verdict = _reconcile_vector_refs(
            write_state,
            Path(settings.sqlite_path),
            Path(lancedb_dir),
        )
        for resnapshot_count in range(_VECTOR_RESNAPSHOT_LIMIT + 1):
            if verdict.action != "resnapshot":
                break
            _write_sqlite_artifact(write_state)
            write_state.snapshot_ids = state_data["snapshot_ids"]
            write_state.swap_state = state_data["swap_state"]
            if state_data["generation"] != write_state.initial_generation:
                verdict = _ReconcileVerdict(
                    "restart", verdict.absent, verdict.unverifiable,
                    verdict.scans, "snapshot generation changed during resnapshot",
                )
                break
            verdict = _reconcile_vector_refs(
                write_state, Path(settings.sqlite_path), Path(lancedb_dir)
            )
        if verdict.action != "publish":
            raise BackupError(
                f"vector reference reconciliation failed: {verdict.reason}; "
                f"remaining ids: {sorted(verdict.absent)}"
            )
        # Manifest binding (#518): the lancedb item records the C1
        # authoritative generation (migration_journal row id + its SQLite
        # rowid) read from the SNAPSHOT, so restore can verify the restored
        # journal matches the vector tree this set froze.
        items.append(
            {
                "name": LANCEDB_DIRNAME,
                "kind": "lancedb",
                "path": LANCEDB_DIRNAME,
                "tables": tables_out,
                "generation": generation_binding,
                "files": lancedb_files,
                **({"vector_refs": vector_refs_evidence(verdict.scans, write_state.snapshot_ids)} if verdict.scans else {}),
                **({"empty": True} if not lancedb_files else {}),
            }
        )

    # --- Vault directories ---
    # Manifest paths are data_dir-relative: vaults live at
    # <data_dir>/vaults/<id> (config.py vault_dir), so the artifact path is
    # "vaults/<id>" — a bare leaf name would restore vaults to the wrong
    # location (Copilot review on PR #589). A vault directory that does
    # not exist is skipped, not recorded empty (#727, T1-28-K-02).
    for vault_dir in vault_dirs:
        if not Path(vault_dir).exists():
            logger.info(
                "vault directory %s does not exist; skipping it",
                vault_dir,
            )
            continue
        name = vault_dir.name
        vault_rel = f"vaults/{name}"
        target = staging / vault_rel
        _copy_tree(vault_dir, target)
        items.append(
            _tree_item(
                name, "vault", vault_rel, _digest_tree(target), vault_dir
            )
        )

    # --- Draft room ---
    # A deployment that never enabled the draft room has no directory; the
    # item is skipped entirely so restore never demands a missing artifact
    # (#727, T1-28-K-02).
    if draft_room_dir is not None and Path(draft_room_dir).exists():
        target = staging / "draft-room"
        _copy_tree(draft_room_dir, target)
        items.append(
            _tree_item(
                "draft-room",
                "draft_room",
                "draft-room",
                _digest_tree(target),
                draft_room_dir,
            )
        )
    elif draft_room_dir is not None:
        logger.info(
            "draft-room directory %s does not exist; the set will carry no "
            "draft-room item",
            draft_room_dir,
        )

    manifest_path = staging / MANIFEST_NAME
    manifest_path.write_text(
        json.dumps({"schema": MANIFEST_SCHEMA, "items": items}, indent=2),
        encoding="utf-8",
    )
    _restrict_permissions(staging)
    os.chmod(manifest_path, 0o600)


def create_backup_set(
    output_dir: Path,
    *,
    lancedb_dir: Optional[Path] = None,
    lancedb_tables: Optional[Mapping[str, object]] = None,
    vault_dirs: Sequence[Path] = (),
    draft_room_dir: Optional[Path] = None,
    key_provider: Optional[Callable[[], tuple]] = None,
) -> Path:
    """Create a backup set and return the manifest path.

    ``lancedb_tables`` maps table name -> live table object exposing
    ``create_tag(tag)``; each table is version-tagged with a
    ``backup-<timestamp>-<token>`` tag BEFORE the lancedb tree is copied,
    so the copied generation is the tagged one and restore can
    ``checkout(tag)``.

    The set is built under ``<output>.partial-<token>`` and renamed into
    place when complete. A NON-EMPTY existing output directory is refused
    up front (before the snapshot or any tag exists), so a re-run can
    never merge stale files into a previous set; an existing EMPTY output
    directory (e.g. a wrapper script's pre-created folder) is replaced.
    """
    output_dir = Path(output_dir)
    if output_dir.exists():
        if not output_dir.is_dir():
            raise BackupError(
                f"output path exists and is not a directory: {output_dir}"
            )
        if any(output_dir.iterdir()):
            raise BackupError(
                f"output directory is not empty: {output_dir} — a backup "
                "set must be written to a fresh directory; refusing to "
                "merge into an existing set"
            )
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    staging: Optional[Path] = None
    created_tags: List[tuple] = []

    def _new_staging_path() -> Path:
        while True:
            candidate = output_dir.with_name(
                f"{output_dir.name}.partial-{secrets.token_hex(4)}"
            )
            if not candidate.exists():
                return candidate

    def _fail_after_created_tags() -> None:
        """Roll back the tags this run created; keep staging as evidence
        when that rollback itself fails (#728 review finding: the commit
        seam must not silently orphan tags)."""
        remaining = _rollback_tags(created_tags)
        if remaining:
            logger.error(
                "backup failed and tag rollback also failed: staging "
                "evidence KEPT at %s; remove the live tags manually: %s",
                staging,
                sorted(remaining),
            )
        elif staging is not None:
            try:
                shutil.rmtree(staging)
            except OSError as cleanup_exc:
                logger.warning(
                    "could not remove failed backup staging directory %s; "
                    "leftover retained for operator cleanup: %s",
                    staging,
                    cleanup_exc,
                )

    try:
        for attempt in range(_VECTOR_REF_ATTEMPTS):
            if attempt:
                remaining = _rollback_tags(created_tags)
                if remaining:
                    raise BackupError(f"could not roll back retry tags: {sorted(remaining)}")
                created_tags.clear()
            staging = _new_staging_path()
            if attempt and lancedb_dir is not None and Path(lancedb_dir).exists():
                try:
                    import lancedb

                    live_db = lancedb.connect(str(lancedb_dir))
                    lancedb_tables = {
                        name: live_db.open_table(name)
                        for name in _list_table_names(live_db)
                    }
                    del live_db
                    gc.collect()
                except Exception as exc:  # noqa: BLE001 — fail closed on refresh
                    raise BackupError(
                        f"could not refresh live lancedb tables: {exc}"
                    ) from exc
            try:
                _write_set(
                    staging,
                    lancedb_dir=lancedb_dir,
                    lancedb_tables=lancedb_tables,
                    vault_dirs=vault_dirs,
                    draft_room_dir=draft_room_dir,
                    key_provider=key_provider,
                    created_tags=created_tags,
                )
                break
            except SnapshotCleanupError:
                raise
            except BackupError as exc:
                remaining = _rollback_tags(created_tags)
                if remaining:
                    raise BackupError(f"could not roll back retry tags: {sorted(remaining)}") from exc
                created_tags.clear()
                if attempt + 1 == _VECTOR_REF_ATTEMPTS:
                    raise BackupError(
                        f"vector reference reconciliation exhausted attempts: {exc}"
                    ) from exc
                try:
                    shutil.rmtree(staging)
                except OSError as cleanup_exc:
                    logger.warning(
                        "could not remove failed backup staging directory %s; "
                        "leftover retained for operator cleanup: %s",
                        staging,
                        cleanup_exc,
                    )
                continue
    except BaseException:
        _fail_after_created_tags()
        raise
    # Commit: replace an existing (checked-empty) output directory, then
    # rename the completed staging tree into place. This seam is inside
    # the rollback envelope too: a commit-phase failure (rmdir/replace
    # error — an open handle on the pre-created output dir, an AV lock)
    # must release the created tags rather than orphan them.
    try:
        if output_dir.exists():
            output_dir.rmdir()
        os.replace(staging, output_dir)
    except BaseException:
        _fail_after_created_tags()
        raise
    return output_dir / MANIFEST_NAME



def _list_table_names(db: object) -> list[str]:
    """List all table names via the non-deprecated paginated API (issue #754).

    ``table_names()`` is deprecated in the pinned lancedb; ``list_tables()``
    returns ``ListTablesResponse`` with ``.tables`` and ``.page_token`` (None
    or empty when exhausted). Stops on any falsy token; fails loudly on a
    repeated token.
    """
    names: list[str] = []
    token: str | None = None
    seen: set[str] = set()
    while True:
        response = db.list_tables(page_token=token)
        names.extend(response.tables)
        token = response.page_token
        if not token:
            return names
        if token in seen:
            raise RuntimeError(
                "lancedb list_tables returned a repeated page token; "
                "refusing to loop forever"
            )
        seen.add(token)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s %(message)s"
    )
    parser = argparse.ArgumentParser(
        description="Create a consistent backup set (SQLite + LanceDB + files)"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("backups") / "set",
        help="Directory the backup set is written to",
    )
    parser.add_argument(
        "--lancedb-dir",
        type=Path,
        default=None,
        help="LanceDB directory to include (defaults to settings.lancedb_path)",
    )
    parser.add_argument(
        "--vault-dirs",
        type=Path,
        nargs="*",
        default=None,
        help="Vault directories to include (defaults to settings.vaults_dir children)",
    )
    parser.add_argument(
        "--draft-room-dir",
        type=Path,
        default=None,
        help="Draft-room input directory (defaults to <data_dir>/draft-room)",
    )
    args = parser.parse_args()

    lancedb_dir = args.lancedb_dir or Path(settings.lancedb_path)
    if args.vault_dirs is not None:
        vault_dirs: List[Path] = list(args.vault_dirs)
    else:
        # Discovery must be side-effect free (#727): settings.vaults_dir
        # MKDIRs on read, which would modify the live tree merely by
        # backing it up. Derive the same path without the property.
        vaults_root = Path(settings.data_dir) / "vaults"
        vault_dirs = (
            sorted(p for p in vaults_root.iterdir() if p.is_dir())
            if vaults_root.exists()
            else []
        )
    draft_room = args.draft_room_dir or Path(settings.data_dir) / "draft-room"

    # Table tagging against the LIVE store requires an async connection; for
    # the operator CLI path we tag via the sync lancedb API when available.
    # lancedb.connect() CREATES a missing directory, so only connect when
    # the store already exists (#727: backups must not modify live data
    # beyond creating tags).
    tables: dict = {}
    if lancedb_dir.exists():
        try:
            import lancedb

            db = lancedb.connect(str(lancedb_dir))
            for name in _list_table_names(db):
                tables[name] = db.open_table(name)
        except Exception as exc:  # noqa: BLE001 — tagging must fail closed from CLI
            raise BackupError(f"could not list or open lancedb table {lancedb_dir}: {exc}") from exc

    manifest = create_backup_set(
        args.output,
        lancedb_dir=lancedb_dir,
        lancedb_tables=tables,
        vault_dirs=vault_dirs,
        draft_room_dir=draft_room,
    )
    print(f"Backup set written to {manifest}")


if __name__ == "__main__":
    main()
