"""Migration/recovery journal for non-destructive storage recovery (issue #512).

Records schema version, migration phase, authoritative index generation, and
recovery outcome for the migrations owned by Workstream C1. Consumers:

- the repaired SQLite migrations (`app.models.database`) call
  ``record_migration_outcome`` at start/succeeded/failed/recovered phases and
  ``invalidate_derived_data`` when a repair rebuilds derived state (the
  explicit schema/claim-source invalidation interface for roadmap slots
  D1/D2);
- the vector-store staging swap (`app.services.vector_store`) calls
  ``publish_index_generation`` on every successful swap (the generation
  publication interface for slot C2);
- startup composes the latest outcomes with the newest unresolved
  failure/recovery (``latest_outcomes_with_signal``) so operators see
  recovery state.

This module deliberately keeps to stdlib sqlite3 so it can be called from any
connection a migration already holds.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# Startup/migration connections must be no more lock-fragile than
# init_db's own connection (issue #700, T1-05-S-05): Python's default
# 5 s busy timeout makes a sibling worker's migration fail with
# "database is locked" during a slow per-start rebuild. database.py and
# lifespan.py import this constant (they already import this module; the
# reverse import would cycle).
MIGRATION_CONNECT_TIMEOUT_SECONDS = 30.0

# Runtime-contract floor for the bundled SQLite library (issue #1393,
# superseding #1178): the job-lease claim path relies on
# ``RETURNING`` (app.services.job_lease), which needs SQLite >= 3.35.
# The CPython 3.11 runtime the repo ships bundles SQLite 3.45.1; anything
# below the floor must fail loudly at startup instead of surfacing as a
# mid-migration syntax error.
SQLITE_RUNTIME_FLOOR = (3, 35, 0)


def assert_sqlite_runtime_floor(
    version_info: tuple[int, ...] | None = None,
) -> tuple[int, int, int]:
    """Return the running SQLite version, failing loudly below the floor.

    ``version_info`` is injectable so CI and image smoke checks can prove
    an incompatible runtime is rejected without downgrading the real
    library. The error names both the actual and the floor versions.
    """
    actual = (
        tuple(sqlite3.sqlite_version_info)
        if version_info is None
        else tuple(version_info)
    )
    if actual < SQLITE_RUNTIME_FLOOR:
        raise RuntimeError(
            f"SQLite runtime {'.'.join(map(str, actual))} is below the "
            f"required floor {'.'.join(map(str, SQLITE_RUNTIME_FLOOR))} "
            "(RETURNING support, issue #559/#1393); refusing to start "
            "on an incompatible SQLite library"
        )
    return actual  # type: ignore[return-value]

logger = logging.getLogger(__name__)

# Bumped whenever the SCHEMA constant in app.models.database changes shape.
# 1 = pre-journal schema (the state before issue #512 added migration_journal).
MIGRATION_SCHEMA_VERSION = 3

MIGRATION_JOURNAL_DDL = """
CREATE TABLE IF NOT EXISTS migration_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    migration_name TEXT NOT NULL,
    phase TEXT NOT NULL,
    outcome TEXT NOT NULL,
    detail TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
;
"""

_PHASES = ("start", "succeeded", "failed", "recovered")
_OUTCOMES = ("ok", "error", "recovered_from_backup", "rebuilt")


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(MIGRATION_JOURNAL_DDL)


def record_migration_outcome(
    conn: sqlite3.Connection,
    *,
    migration_name: str,
    phase: str,
    outcome: str,
    detail: Optional[str] = None,
) -> None:
    """Append one journal row for a migration phase/outcome transition.

    Never raises: journaling must not take a recovering migration down.
    Commit semantics depend on the caller's connection, and both shapes are
    deliberate (issue #699 review): writers on an ``isolation_level = None``
    autocommit connection that journal OUTSIDE ``BEGIN IMMEDIATE`` commit
    immediately, so a rolled-back swap still records its failure; writers
    that journal INSIDE their delete/swap transaction (the destructive-dedup
    count rows) commit atomically with it — the record exists iff the
    destructive work committed, and a failed attempt must journal its
    ``failed`` row on a fresh committed transaction after the rollback.
    Issue #995 adds a sanctioned variant of that in-transaction shape: a
    writer holding one ``BEGIN IMMEDIATE`` may journal ``start`` inside the
    transaction, wrap the data work in a ``SAVEPOINT``, and — on failure —
    ``ROLLBACK TO SAVEPOINT``, journal ``failed`` inside the SAME writer
    transaction, then commit, so the terminal row lands while the data is
    reverted and the write lock is taken exactly once. That terminal row is
    best-effort: if its commit itself fails under contention the row is
    lost — the caller stays fail-soft and retries on the next boot (see
    ``audit_redaction``'s failure handler).
    """
    try:
        _ensure_table(conn)
        conn.execute(
            "INSERT INTO migration_journal (migration_name, phase, outcome, detail)"
            " VALUES (?, ?, ?, ?)",
            (migration_name, phase, outcome, detail),
        )
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        logger.warning("migration_journal: could not record %s/%s: %s", migration_name, phase, exc)


def record_schema_version(
    conn: sqlite3.Connection,
    *,
    schema_version: int = MIGRATION_SCHEMA_VERSION,
) -> None:
    """Record the schema version the database is being brought to.

    Append-only per distinct version: re-running migrations at an unchanged
    version (every startup) adds no row, so the journal records version
    transitions rather than process starts.
    """
    detail = f"schema_version={schema_version}"
    try:
        _ensure_table(conn)
        row = conn.execute(
            "SELECT detail FROM migration_journal"
            " WHERE migration_name = 'schema' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None and row[0] == detail:
            return
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        logger.warning("migration_journal: could not read schema version: %s", exc)
    record_migration_outcome(
        conn,
        migration_name="schema",
        phase="succeeded",
        outcome="ok",
        detail=detail,
    )


def invalidate_derived_data(
    conn: sqlite3.Connection,
    *,
    reason: str,
    migration_name: str = "invalidate_derived_data",
) -> None:
    """Explicit schema/claim-source invalidation interface (slots D1/D2).

    Marks derived state (FTS rows, claim-source projections, cached schema
    views) as invalidated after a repair rebuilt authoritative rows. The row
    is a durable, operator-visible audit marker only: no automated consumer
    currently rebuilds derived state from this signal (issue #699 removed the
    earlier docstring claim to the contrary), so a reader must treat it as
    "derived state was rebuilt/invalidated by this migration", not as a
    trigger.
    """
    record_migration_outcome(
        conn,
        migration_name=migration_name,
        phase="succeeded",
        outcome="rebuilt",
        detail=f"invalidated_derived_data reason={reason}",
    )


def latest_outcomes(sqlite_path: str, *, limit: int = 20) -> list[dict]:
    """Operator-visible tail of the journal (newest first)."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        _ensure_table(conn)
        rows = conn.execute(
            "SELECT id, migration_name, phase, outcome, detail, created_at"
            " FROM migration_journal ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "id": r[0],
                "migration_name": r[1],
                "phase": r[2],
                "outcome": r[3],
                "detail": r[4],
                "created_at": r[5],
            }
            for r in rows
        ]
    finally:
        conn.close()


def latest_outcomes_with_signal(
    sqlite_path: str, *, limit: int = 3
) -> tuple[list[dict], Optional[dict]]:
    """Startup-summary composition (issue #699): the unchanged newest-first
    ``latest_outcomes`` window, plus — only when that window contains no
    failed/recovered row — the newest UNRESOLVED failure-or-recovery row from
    the whole journal (else ``None``). A failed/recovered row is resolved
    when a later ``succeeded`` row exists for the same ``migration_name``;
    resolved rows never surface here, so a boot does not re-warn about a
    failure the next boot already fixed. This keeps a genuine failure visible
    in the startup summary even on databases that still carry routine
    per-boot noise rows written before that noise was eliminated, without
    changing ``latest_outcomes``' ordering contract.
    """
    recent = latest_outcomes(sqlite_path, limit=limit)
    if any(r.get("phase") in ("failed", "recovered") for r in recent):
        return recent, None
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        _ensure_table(conn)
        row = conn.execute(
            "SELECT id, migration_name, phase, outcome, detail, created_at"
            " FROM migration_journal j WHERE phase IN ('failed', 'recovered')"
            " AND NOT EXISTS (SELECT 1 FROM migration_journal r"
            " WHERE r.migration_name = j.migration_name"
            " AND r.phase = 'succeeded' AND r.id > j.id)"
            " ORDER BY j.id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return recent, None
    return recent, {
        "id": row[0],
        "migration_name": row[1],
        "phase": row[2],
        "outcome": row[3],
        "detail": row[4],
        "created_at": row[5],
    }


class IndexSwapJournalError(RuntimeError):
    """Persisted index-swap state is invalid or cannot be safely changed."""


class IndexSwapOwnershipError(RuntimeError):
    """The store cannot provide the supported exclusive owner claim."""


class IndexSwapOwnerBusy(IndexSwapOwnershipError):
    """Another managed swap owner currently holds the sidecar claim."""


_SWAP_PREFIX = "index_swap:"
_SWAP_FACTS = frozenset(("table", "generation", "identity"))
_OWNER_LOCK_NAME = "index_swap.lock"
_OWNER_LOCK_GUARD = threading.Lock()
_OWNER_LOCKS: dict[str, threading.Lock] = {}
_ACTIVE_OWNER_FDS: dict[str, set[int]] = {}


@dataclass(frozen=True)
class IndexSwapOwnerClaim:
    """Writer-only exclusive claim and its durable owner identity."""

    store_path: Path
    lock_path: Path
    file_descriptor: int
    process_lock: threading.Lock
    proof: dict

    def release(self) -> None:
        key = str(self.lock_path)
        with _OWNER_LOCK_GUARD:
            _ACTIVE_OWNER_FDS.get(key, set()).discard(self.file_descriptor)
        _unlock_sidecar(self.file_descriptor)
        os.close(self.file_descriptor)
        self.process_lock.release()

    def __enter__(self) -> "IndexSwapOwnerClaim":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _host_identity() -> str:
    return socket.gethostname().casefold()


def _pid_namespace_identity() -> str | None:
    if os.name == "nt":
        return None
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def _kernel_boot_id() -> str | None:
    if os.name == "nt":
        return None
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None


def _local_filesystem_identity(path: Path) -> dict | None:
    """Return stable local volume identity; reject known remote filesystems."""
    resolved = path.resolve()
    if os.name == "nt":
        text = str(resolved)
        if text.startswith("\\\\"):
            return None
        try:
            return {"kind": "windows-local", "device": int(resolved.stat().st_dev)}
        except OSError:
            return None
    try:
        device = int(resolved.stat().st_dev)
    except OSError:
        return None
    fs_type = None
    try:
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            left, right = line.split(" - ", 1)
            mountpoint = left.split()[4].replace("\\040", " ")
            candidate = Path(mountpoint)
            if resolved == candidate or candidate in resolved.parents:
                if fs_type is None or len(str(candidate)) > len(fs_type[0]):
                    fs_type = (str(candidate), right.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    if fs_type is None:
        return None
    remote = {"9p", "afs", "cifs", "ceph", "coda", "fuse.sshfs", "nfs", "nfs4", "smb3"}
    if fs_type[1].casefold() in remote:
        return None
    return {"kind": "linux-local", "device": device, "filesystem": fs_type[1]}


def _process_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _OWNER_LOCK_GUARD:
        return _OWNER_LOCKS.setdefault(key, threading.Lock())


def _lock_sidecar(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_sidecar(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _lock_is_held(fd: int) -> bool:
    with _OWNER_LOCK_GUARD:
        locally_held = any(fd in descriptors for descriptors in _ACTIVE_OWNER_FDS.values())
    if locally_held:
        return True
    if os.name == "nt":
        return False
    import errno
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            return False
        return True
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


def _claim_proof(store_path: Path, lock_path: Path, fd: int) -> dict:
    stat = os.fstat(fd)
    return {
        "version": 1,
        "managed": True,
        "host": _host_identity(),
        "pid": os.getpid(),
        "boot_id": _kernel_boot_id(),
        "pid_namespace": _pid_namespace_identity(),
        "filesystem": _local_filesystem_identity(store_path),
        "sidecar_path": str(lock_path),
        "sidecar_dev": int(stat.st_dev),
        "sidecar_ino": int(stat.st_ino),
    }


def index_swap_owner_claim(
    store_path, *, timeout: float = 0.0, create: bool = True
) -> IndexSwapOwnerClaim:
    """Acquire the exclusive writer sidecar for a resolved store root.

    The store directory must already exist. A nonnegative timeout of zero is
    a nonblocking claim; readers never use this API.
    """
    root = Path(store_path).resolve()
    if not root.is_dir():
        raise IndexSwapOwnershipError(f"index swap store is not a directory: {root}")
    filesystem = _local_filesystem_identity(root)
    if filesystem is None:
        raise IndexSwapOwnershipError(f"unsupported or unidentified local store: {root}")
    if timeout < 0:
        raise ValueError("timeout must be nonnegative")
    lock_path = root / _OWNER_LOCK_NAME
    local = _process_lock(lock_path)
    deadline = time.monotonic() + timeout
    while not local.acquire(blocking=False):
        if time.monotonic() >= deadline:
            raise IndexSwapOwnerBusy(f"index swap owner is active for {root}")
        time.sleep(min(0.01, max(0, deadline - time.monotonic())))
    fd = None
    try:
        flags = os.O_RDWR
        if create:
            flags |= os.O_CREAT
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            fd = os.open(lock_path, flags, 0o600)
        except FileNotFoundError as exc:
            raise IndexSwapOwnershipError(
                f"index swap owner sidecar does not exist: {lock_path}"
            ) from exc
        if os.name == "nt" and os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            os.fsync(fd)
        while not _lock_sidecar(fd):
            if time.monotonic() >= deadline:
                raise IndexSwapOwnerBusy(f"index swap owner is active for {root}")
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        with _OWNER_LOCK_GUARD:
            _ACTIVE_OWNER_FDS.setdefault(str(lock_path), set()).add(fd)
        return IndexSwapOwnerClaim(
            root, lock_path, fd, local, _claim_proof(root, lock_path, fd)
        )
    except BaseException:
        if fd is not None:
            os.close(fd)
        local.release()
        raise


def _swap_migration_name(store: str, table_name: str, swap_id: int) -> str:
    return f"{_SWAP_PREFIX}{store}:{table_name}:{swap_id}"


def _validate_swap_scope(store: str, table_name: str) -> None:
    if (
        not isinstance(store, str)
        or not store
        or ":" in store
        or not isinstance(table_name, str)
        or not table_name
        or ":" in table_name
    ):
        raise ValueError("index swap store and table names must be nonempty tokens")


def _valid_owner_proof(proof: dict) -> bool:
    if not isinstance(proof, dict) or proof.get("managed") is not True:
        return False
    if proof.get("version") != 1 or isinstance(proof.get("version"), bool):
        return False
    if not isinstance(proof.get("host"), str) or not proof["host"]:
        return False
    if isinstance(proof.get("pid"), bool) or not isinstance(proof.get("pid"), int) or proof["pid"] <= 0:
        return False
    if proof.get("boot_id") is not None and not isinstance(proof.get("boot_id"), str):
        return False
    namespace = proof.get("pid_namespace")
    if namespace is not None and not isinstance(namespace, str):
        return False
    filesystem = proof.get("filesystem")
    if not isinstance(filesystem, dict) or not filesystem:
        return False
    if not isinstance(proof.get("sidecar_path"), str) or not proof["sidecar_path"]:
        return False
    for key in ("sidecar_dev", "sidecar_ino"):
        if isinstance(proof.get(key), bool) or not isinstance(proof.get(key), int):
            return False
    return True


def _swap_event(
    conn: sqlite3.Connection,
    *,
    store: str,
    table_name: str,
    swap_id: int,
    phase: str,
    outcome: str,
    payload: dict | None = None,
    commit: bool = True,
) -> int:
    _validate_swap_scope(store, table_name)
    detail = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"))
    _ensure_table(conn)
    cursor = conn.execute(
        "INSERT INTO migration_journal"
        " (migration_name, phase, outcome, detail) VALUES (?, ?, ?, ?)",
        (_swap_migration_name(store, table_name, swap_id), phase, outcome, detail),
    )
    if commit:
        conn.commit()
    return int(cursor.lastrowid or 0)


def begin_index_swap(
    conn: sqlite3.Connection,
    *,
    store: str,
    table_name: str,
    detail: str | None = None,
    required_facts: tuple[str, ...] = ("table", "generation"),
    owner_claim: IndexSwapOwnerClaim | None = None,
) -> int:
    """Durably announce a swap and its exact facts before canonical mutation."""
    _validate_swap_scope(store, table_name)
    facts = tuple(dict.fromkeys(required_facts))
    if not facts or any(fact not in _SWAP_FACTS for fact in facts):
        raise ValueError("invalid required index swap facts")
    if owner_claim is not None:
        if owner_claim.store_path != owner_claim.store_path.resolve():
            raise IndexSwapOwnershipError("owner claim store path is not resolved")
        if not _lock_is_held(owner_claim.file_descriptor):
            raise IndexSwapOwnershipError("index swap owner claim is not held")
    _ensure_table(conn)
    row = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM migration_journal").fetchone()
    swap_id = int(row[0])
    _swap_event(
        conn,
        store=store,
        table_name=table_name,
        swap_id=swap_id,
        phase="swap_begin",
        outcome="active",
        payload={
            "detail": detail,
            "owner_pid": os.getpid(),
            "owner_host": _host_identity(),
            "owner_namespace": _pid_namespace_identity(),
            "owner_proof": owner_claim.proof if owner_claim is not None else None,
            "required_facts": list(facts),
        },
    )
    return swap_id


def _swap_rows(conn: sqlite3.Connection) -> list[tuple]:
    owns_snapshot = not conn.in_transaction
    try:
        if owns_snapshot:
            conn.execute("BEGIN")
        journal_object = conn.execute(
            "SELECT type FROM sqlite_master WHERE name = 'migration_journal'"
        ).fetchone()
        if journal_object is None:
            return []
        if journal_object[0] != "table":
            raise IndexSwapJournalError("migration journal is not a readable table")

        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(migration_journal)")
        }
        if "migration_name" not in columns:
            raise IndexSwapJournalError(
                "could not determine swap rows in unreadable migration journal"
            )
        if not {"id", "phase", "outcome", "detail"}.issubset(columns):
            relevant = conn.execute(
                "SELECT 1 FROM migration_journal"
                " WHERE substr(migration_name, 1, 11) = ? LIMIT 1",
                (_SWAP_PREFIX,),
            ).fetchone()
            if relevant is not None:
                raise IndexSwapJournalError(
                    "swap rows exist in unreadable migration journal schema"
                )
            return []
        return conn.execute(
            "SELECT id, migration_name, phase, outcome, detail FROM migration_journal"
            " WHERE substr(migration_name, 1, 11) = ? ORDER BY id",
            (_SWAP_PREFIX,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise IndexSwapJournalError(f"could not read swap journal: {exc}") from exc
    finally:
        if owns_snapshot and conn.in_transaction:
            conn.rollback()


def _all_swap_states(conn: sqlite3.Connection) -> dict[tuple[str, str], list[dict]]:
    grouped: dict[tuple[str, str], dict[int, dict]] = {}
    for row_id, name, phase, outcome, raw in _swap_rows(conn):
        try:
            prefix, store, table_name, id_text = str(name).split(":", 3)
            if prefix != "index_swap" or not store or not table_name:
                raise ValueError("invalid swap event name")
            swap_id = int(id_text)
            if swap_id <= 0:
                raise ValueError("invalid swap id")
            payload = json.loads(raw or "{}")
            if not isinstance(payload, dict):
                raise ValueError("event payload must be an object")
            key = (store, table_name)
            markers = grouped.setdefault(key, {})
            if phase == "swap_begin":
                if swap_id in markers or outcome != "active":
                    raise ValueError("duplicate or invalid begin event")
                facts = payload.get("required_facts")
                if (
                    not isinstance(facts, list)
                    or not facts
                    or any(not isinstance(fact, str) or fact not in _SWAP_FACTS for fact in facts)
                    or len(set(facts)) != len(facts)
                ):
                    raise ValueError("invalid required facts")
                owner_pid = payload.get("owner_pid")
                proof = payload.get("owner_proof")
                if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid <= 0:
                    raise ValueError("invalid owner pid")
                if proof is not None and not _valid_owner_proof(proof):
                    raise ValueError("invalid owner proof")
                markers[swap_id] = {
                    "swap_id": swap_id,
                    "store": store,
                    "table_name": table_name,
                    "owner_pid": owner_pid,
                    "owner_host": payload.get("owner_host"),
                    "owner_namespace": payload.get("owner_namespace"),
                    "owner_proof": proof,
                    "preintent_artifact": None,
                    "stage": "swap_started",
                    "active": True,
                    "outcome": None,
                    "required_facts": list(facts),
                    "intent": None,
                    "fact_values": {},
                    "settled_facts": set(),
                    "old_intact": None,
                    "artifact_pending": False,
                    "artifact_retired": False,
                    "event_id": int(row_id),
                }
                continue
            marker = markers.get(swap_id)
            if marker is None:
                raise ValueError("swap event has no matching begin")
            if phase == "replacement_started":
                if outcome != "ok":
                    raise ValueError("invalid replacement event")
                marker["stage"] = "replacement_started"
            elif phase == "preintent_artifact":
                if (
                    outcome != "ok"
                    or marker["owner_proof"] is None
                    or not marker["active"]
                    or marker["stage"] != "swap_started"
                    or marker["intent"] is not None
                    or marker["preintent_artifact"] is not None
                    or set(payload) != {"artifact_id", "stage_table", "schema_sha256"}
                    or not isinstance(payload.get("artifact_id"), str)
                    or not payload["artifact_id"]
                    or payload.get("stage_table") != "chunks_rebuild"
                    or not isinstance(payload.get("schema_sha256"), str)
                    or len(payload["schema_sha256"]) != 64
                ):
                    raise ValueError("invalid pre-intent artifact reservation")
                marker["preintent_artifact"] = payload
            elif phase == "intent":
                if outcome != "ok" or marker["intent"] is not None:
                    raise ValueError("invalid or duplicate intent")
                marker["intent"] = payload
                if marker["preintent_artifact"] is not None and (
                    payload.get("artifact_id")
                    != marker["preintent_artifact"].get("artifact_id")
                    or payload.get("stage_table")
                    != marker["preintent_artifact"].get("stage_table")
                    or payload.get("preintent_schema_sha256")
                    != marker["preintent_artifact"].get("schema_sha256")
                ):
                    raise ValueError("intent differs from pre-intent artifact reservation")
            elif phase == "fact":
                fact = payload.get("fact")
                if outcome != "ok" or fact not in marker["required_facts"] or fact in marker["fact_values"]:
                    raise ValueError("invalid or duplicate fact")
                marker["fact_values"][fact] = payload.get("value")
            elif phase == "old_intact":
                evidence = payload.get("evidence")
                if (
                    outcome != "ok"
                    or set(payload) != {"evidence"}
                    or marker["old_intact"] is not None
                    or marker["intent"] is None
                    or marker["fact_values"]
                    or marker["settled_facts"]
                    or not isinstance(evidence, dict)
                    or set(evidence) != {"canonical_proof", "identity", "generation"}
                    or not isinstance(evidence.get("canonical_proof"), dict)
                    or not isinstance(evidence.get("identity"), dict)
                    or not isinstance(marker["intent"].get("prior_canonical"), dict)
                    or not isinstance(marker["intent"].get("prior_identity"), dict)
                    or "prior_generation" not in marker["intent"]
                    or evidence["canonical_proof"] != marker["intent"]["prior_canonical"]
                    or evidence["identity"] != marker["intent"]["prior_identity"]
                    or evidence["generation"] != marker["intent"]["prior_generation"]
                    or (
                        evidence["generation"] is not None
                        and (
                            isinstance(evidence["generation"], bool)
                            or not isinstance(evidence["generation"], int)
                            or evidence["generation"] <= 0
                        )
                    )
                ):
                    raise ValueError("invalid old-intact resolution")
                marker["old_intact"] = evidence
            elif phase == "old_intact_retirement":
                if (
                    outcome != "ok"
                    or payload
                    or marker["old_intact"] is None
                    or marker["artifact_pending"]
                    or marker["artifact_retired"]
                    or marker["intent"] is None
                ):
                    raise ValueError("invalid old-intact artifact retirement")
                marker["artifact_pending"] = True
            elif phase == "old_intact_retired":
                if (
                    outcome != "ok"
                    or payload
                    or marker["old_intact"] is None
                    or not marker["artifact_pending"]
                    or marker["active"]
                    or marker["artifact_retired"]
                    or marker["intent"] is None
                ):
                    raise ValueError("invalid old-intact artifact retirement completion")
                marker["artifact_pending"] = False
                marker["artifact_retired"] = True
            elif phase == "settlement":
                fact = payload.get("fact")
                if (
                    outcome != "ok"
                    or fact not in marker["required_facts"]
                    or not isinstance(payload.get("evidence"), str)
                    or not payload["evidence"]
                    or fact in marker["settled_facts"]
                ):
                    raise ValueError("invalid or duplicate settlement")
                marker["settled_facts"].add(fact)
            elif phase == "end":
                if outcome not in ("succeeded", "failed", "recovered"):
                    raise ValueError("invalid terminal outcome")
                if marker["active"]:
                    marker["active"] = False
                    marker["outcome"] = outcome
            else:
                raise ValueError(f"unknown swap event phase {phase!r}")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise IndexSwapJournalError(
                f"invalid index swap journal row {row_id}: {exc}"
            ) from exc
    result = {}
    for key, entries in grouped.items():
        ordered = []
        for marker in sorted(entries.values(), key=lambda value: value["event_id"]):
            has_mutation_obligation = (
                marker["intent"] is not None
                if marker["owner_proof"] is not None
                else marker["stage"] == "replacement_started"
            )
            marker["debt"] = (
                set(marker["required_facts"])
                - set(marker["fact_values"])
                - marker["settled_facts"]
                if has_mutation_obligation and marker["old_intact"] is None
                else set()
            )
            ordered.append(marker)
        result[key] = ordered
    return result


def read_index_swap_state(
    conn: sqlite3.Connection, *, store: str, table_name: str
) -> dict:
    """Read exact marker history and all unsettled fact obligations."""
    _validate_swap_scope(store, table_name)
    markers = _all_swap_states(conn).get((store, table_name), [])
    public_markers = [
        {key: value for key, value in marker.items() if key not in ("fact_values", "settled_facts", "debt", "event_id")}
        for marker in markers
    ]
    debts = [
        {
            "swap_id": marker["swap_id"],
            "store": store,
            "table_name": table_name,
            "facts": sorted(marker["debt"]),
        }
        for marker in markers
        if marker["debt"]
    ]
    return {"markers": public_markers, "debts": debts}


def read_index_swap(
    conn: sqlite3.Connection, *, store: str, table_name: str
) -> dict | None:
    """Return only the latest marker, preserving the frozen reader contract."""
    markers = read_index_swap_state(conn, store=store, table_name=table_name)["markers"]
    if not markers or not markers[-1]["active"]:
        return None
    marker = dict(markers[-1])
    marker.pop("intent", None)
    return marker


def read_index_swap_state_path(sqlite_path, *, store: str, table_name: str) -> dict:
    """Read marker state from an existing database without creating state."""
    _validate_swap_scope(store, table_name)
    empty = {"markers": [], "debts": []}
    path = Path(sqlite_path)
    if not path.exists():
        return empty
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(
            uri, uri=True, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS
        )
        try:
            conn.execute("BEGIN")
            journal_object = conn.execute(
                "SELECT type FROM sqlite_master WHERE name = 'migration_journal'"
            ).fetchone()
            if journal_object is None:
                return empty
            if journal_object[0] != "table":
                raise IndexSwapJournalError(
                    "migration journal is not a readable table"
                )

            columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(migration_journal)")
            }
            if "migration_name" not in columns:
                raise IndexSwapJournalError(
                    "could not determine swap rows in unreadable migration journal"
                )
            if not {"id", "phase", "outcome", "detail"}.issubset(columns):
                relevant = conn.execute(
                    "SELECT 1 FROM migration_journal"
                    " WHERE substr(migration_name, 1, 11) = ? LIMIT 1",
                    (_SWAP_PREFIX,),
                ).fetchone()
                if relevant is not None:
                    raise IndexSwapJournalError(
                        "swap rows exist in unreadable migration journal schema"
                    )
                return empty

            return read_index_swap_state(conn, store=store, table_name=table_name)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise IndexSwapJournalError(f"could not read index swap state: {exc}") from exc


def mark_index_swap_replacement_started(
    conn: sqlite3.Connection, *, swap_id: int
) -> None:
    """Durably record that canonical replacement is about to begin."""
    state = _all_swap_states(conn)
    marker = next((item for items in state.values() for item in items if item["swap_id"] == swap_id), None)
    if marker is None:
        raise IndexSwapJournalError(f"unknown index swap {swap_id}")
    if not marker["active"] or marker["stage"] == "replacement_started":
        return
    _swap_event(
        conn, store=marker["store"], table_name=marker["table_name"], swap_id=swap_id,
        phase="replacement_started", outcome="ok",
    )


def record_index_swap_intent(
    conn: sqlite3.Connection, *, swap_id: int, descriptor: dict, commit: bool = True
) -> None:
    marker = _find_swap_marker(conn, swap_id)
    if not marker["active"] or marker["stage"] != "swap_started":
        raise IndexSwapJournalError("mutation intent requires an active pre-replacement marker")
    if not isinstance(descriptor, dict) or not descriptor:
        raise ValueError("managed mutation intent must be a nonempty descriptor")
    _swap_event(
        conn, store=marker["store"], table_name=marker["table_name"], swap_id=swap_id,
        phase="intent", outcome="ok", payload=descriptor, commit=commit,
    )


def record_index_swap_fact(
    conn: sqlite3.Connection, *, swap_id: int, fact: str, value, commit: bool = True
) -> None:
    marker = _find_swap_marker(conn, swap_id)
    if fact not in marker["required_facts"]:
        raise IndexSwapJournalError(f"fact {fact!r} is not required by swap {swap_id}")
    _swap_event(
        conn, store=marker["store"], table_name=marker["table_name"], swap_id=swap_id,
        phase="fact", outcome="ok", payload={"fact": fact, "value": value}, commit=commit,
    )


def settle_index_swap_fact(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    fact: str,
    store: str,
    table_name: str,
    evidence: str,
    commit: bool = True,
) -> None:
    marker = _find_swap_marker(conn, swap_id)
    if (marker["store"], marker["table_name"]) != (store, table_name):
        raise IndexSwapJournalError("settlement scope does not match exact swap id")
    if fact not in marker["required_facts"]:
        raise IndexSwapJournalError(f"fact {fact!r} is not required by swap {swap_id}")
    if fact in marker["fact_values"] or fact in marker["settled_facts"]:
        return
    if not isinstance(evidence, str) or not evidence:
        raise ValueError("settlement requires proof evidence")
    _swap_event(
        conn, store=store, table_name=table_name, swap_id=swap_id,
        phase="settlement", outcome="ok",
        payload={"fact": fact, "evidence": evidence}, commit=commit,
    )


def _find_swap_marker(conn: sqlite3.Connection, swap_id: int) -> dict:
    for markers in _all_swap_states(conn).values():
        for marker in markers:
            if marker["swap_id"] == swap_id:
                return marker
    raise IndexSwapJournalError(f"unknown index swap {swap_id}")


def resolve_index_swap_old_intact(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    owner_claim: IndexSwapOwnerClaim,
    expected_marker: dict,
    descriptor: dict,
    evidence: dict,
) -> None:
    """Record a proven original-canonical intact disposition transactionally.

    The caller must hold ``BEGIN IMMEDIATE`` and retain the matching writer
    claim. Evidence proves canonical and SQLite identity/generation against the
    durable pre-mutation descriptor; this method only checks journal/database
    facts and never mutates the canonical store.
    """
    if not conn.in_transaction:
        raise IndexSwapJournalError("old-intact resolution requires caller transaction")
    marker = _find_swap_marker(conn, swap_id)
    if marker["owner_proof"] is None or marker["intent"] is None:
        raise IndexSwapJournalError("old-intact resolution requires managed intent")
    if not isinstance(descriptor, dict) or marker["intent"] != descriptor:
        raise IndexSwapJournalError("old-intact descriptor differs from persisted intent")
    public = {
        key: value
        for key, value in marker.items()
        if key not in ("fact_values", "settled_facts", "debt", "event_id")
    }
    if public != expected_marker:
        raise IndexSwapJournalError("old-intact marker changed")
    if marker["old_intact"] is not None:
        raise IndexSwapJournalError("old-intact resolution already exists")
    root = Path(store_path).resolve()
    if owner_claim.store_path != root or not _claim_matches_owner(
        root, owner_claim, marker["owner_proof"]
    ):
        raise IndexSwapJournalError("old-intact owner claim is not held or matching")
    required_descriptor = {
        "prior_canonical", "prior_identity", "prior_generation"
    }
    if not required_descriptor.issubset(descriptor):
        raise IndexSwapJournalError("old-intact descriptor lacks original binding")
    if not isinstance(descriptor["prior_identity"], dict):
        raise IndexSwapJournalError("old-intact identity binding is malformed")
    if descriptor["prior_canonical"] is not None and not isinstance(
        descriptor["prior_canonical"], dict
    ):
        raise IndexSwapJournalError("old-intact canonical binding is malformed")
    prior_generation = descriptor["prior_generation"]
    if prior_generation is not None and (
        isinstance(prior_generation, bool)
        or not isinstance(prior_generation, int)
        or prior_generation <= 0
    ):
        raise IndexSwapJournalError("old-intact generation binding is malformed")
    if not isinstance(evidence, dict) or set(evidence) != {
        "canonical_proof", "identity", "generation"
    }:
        raise IndexSwapJournalError("malformed old-intact evidence")
    if (
        evidence["canonical_proof"] is not None
        and not isinstance(evidence["canonical_proof"], dict)
        or not isinstance(evidence["identity"], dict)
        or evidence["canonical_proof"] != descriptor["prior_canonical"]
        or evidence["identity"] != descriptor["prior_identity"]
        or evidence["generation"] != descriptor["prior_generation"]
        or (evidence["generation"] is not None and (
            isinstance(evidence["generation"], bool)
            or not isinstance(evidence["generation"], int)
            or evidence["generation"] <= 0
        ))
    ):
        raise IndexSwapJournalError("old-intact evidence differs from original binding")
    facts = conn.execute(
        "SELECT phase, outcome, detail FROM migration_journal"
        " WHERE migration_name = ? ORDER BY id",
        (_swap_migration_name(marker["store"], marker["table_name"], swap_id),),
    ).fetchall()
    own_fact_values = {}
    for phase, outcome, raw in facts:
        if phase == "fact":
            payload = json.loads(raw or "{}")
            fact = payload.get("fact")
            if fact not in marker["required_facts"] or fact in own_fact_values:
                raise IndexSwapJournalError("conflicting old-intact fact rows")
            own_fact_values[fact] = payload.get("value")
        elif phase == "settlement":
            raise IndexSwapJournalError("old-intact marker already has settlements")
    if own_fact_values:
        raise IndexSwapJournalError("old-intact marker already has published facts")
    identity_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_kv'"
    ).fetchone()
    identity_rows = (
        conn.execute(
            "SELECT key, value FROM settings_kv WHERE key LIKE 'embedding_%'"
        ).fetchall()
        if identity_table is not None
        else []
    )
    identity = dict(identity_rows)
    if identity != evidence["identity"]:
        raise IndexSwapJournalError("current embedding identity differs from old binding")
    latest = conn.execute(
        "SELECT id FROM migration_journal"
        " WHERE migration_name = ? ORDER BY id DESC LIMIT 1",
        (f"index_generation:{marker['store']}:{marker['table_name']}",),
    ).fetchone()
    current_generation = None if latest is None else int(latest[0])
    if current_generation != evidence["generation"]:
        raise IndexSwapJournalError("current generation differs from old binding")
    _swap_event(
        conn,
        store=marker["store"],
        table_name=marker["table_name"],
        swap_id=swap_id,
        phase="old_intact",
        outcome="ok",
        payload={"evidence": evidence},
        commit=False,
    )
    if marker["active"]:
        _swap_event(
            conn,
            store=marker["store"],
            table_name=marker["table_name"],
            swap_id=swap_id,
            phase="end",
            outcome="recovered",
            payload={"old_intact": True},
            commit=False,
        )


def record_index_swap_preintent_artifact(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    owner_claim: IndexSwapOwnerClaim,
    expected_marker: dict,
    artifact_id: str,
    stage_table: str,
    schema_sha256: str,
) -> None:
    """Bind the exact durable schema stage before persisting swap intent."""
    if not conn.in_transaction:
        raise IndexSwapJournalError("pre-intent artifact reservation requires caller transaction")
    marker = _find_swap_marker(conn, swap_id)
    public = {
        key: value
        for key, value in marker.items()
        if key not in ("fact_values", "settled_facts", "debt", "event_id")
    }
    root = Path(store_path).resolve()
    if (
        public != expected_marker
        or marker["owner_proof"] is None
        or not marker["active"]
        or marker["stage"] != "swap_started"
        or marker["intent"] is not None
        or marker["preintent_artifact"] is not None
        or not isinstance(artifact_id, str)
        or not artifact_id
        or stage_table != "chunks_rebuild"
        or not isinstance(schema_sha256, str)
        or len(schema_sha256) != 64
        or owner_claim.store_path != root
        or not _claim_matches_owner(root, owner_claim, marker["owner_proof"])
    ):
        raise IndexSwapJournalError("pre-intent artifact reservation proof is invalid")
    state = read_index_swap_state(
        conn, store=marker["store"], table_name=marker["table_name"]
    )
    debt_ids = {item["swap_id"] for item in state["debts"]}
    for other in state["markers"]:
        if other["swap_id"] == swap_id:
            continue
        other_intent = other.get("intent")
        if (
            isinstance(other_intent, dict)
            and other_intent.get("stage_table") == stage_table
            and (other["active"] or other["swap_id"] in debt_ids)
        ):
            raise IndexSwapJournalError("pre-intent stage name has another unsettled owner")
    _swap_event(
        conn, store=marker["store"], table_name=marker["table_name"],
        swap_id=swap_id, phase="preintent_artifact", outcome="ok",
        payload={
            "artifact_id": artifact_id,
            "stage_table": stage_table,
            "schema_sha256": schema_sha256,
        },
        commit=False,
    )


def retire_old_intact_artifact(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    owner_claim: IndexSwapOwnerClaim,
    expected_marker: dict,
    expected_retiring_ids: tuple[int, ...] = (),
) -> None:
    """Durably mark an exact old-intact artifact safe to reclaim.

    The writer claim, current marker, absence of debt and absence of any other
    active/unsettled reference to the named stage are checked in the caller's
    ``BEGIN IMMEDIATE`` transaction. The pending bit precedes physical deletion;
    completion is recorded only after deletion (or re-entry proves absence).
    """
    if not conn.in_transaction:
        raise IndexSwapJournalError("artifact retirement requires caller transaction")
    marker = _find_swap_marker(conn, swap_id)
    public = {
        key: value
        for key, value in marker.items()
        if key not in ("fact_values", "settled_facts", "debt", "event_id")
    }
    if public != expected_marker:
        raise IndexSwapJournalError("old-intact artifact marker changed")
    root = Path(store_path).resolve()
    if (
        marker["owner_proof"] is None
        or marker["old_intact"] is None
        or marker["artifact_pending"]
        or marker["artifact_retired"]
        or marker["debt"]
        or owner_claim.store_path != root
        or not _claim_matches_owner(root, owner_claim, marker["owner_proof"])
    ):
        raise IndexSwapJournalError("old-intact artifact retirement proof is invalid")
    descriptor = marker["intent"]
    if (
        not isinstance(descriptor, dict)
        or not isinstance(descriptor.get("artifact_id"), str)
        or not descriptor["artifact_id"]
        or descriptor.get("stage_table") not in {"chunks_rebuild", "chunks_dim_rebuild"}
    ):
        raise IndexSwapJournalError("old-intact artifact descriptor is malformed")
    states = read_index_swap_state(
        conn, store=marker["store"], table_name=marker["table_name"]
    )
    debt_ids = {item["swap_id"] for item in states["debts"]}
    retiring_ids = set(expected_retiring_ids) or {swap_id}
    if swap_id not in retiring_ids or any(
        isinstance(value, bool) or not isinstance(value, int) or value <= 0
        for value in retiring_ids
    ):
        raise IndexSwapJournalError("stacked retirement ids are invalid")
    for other in states["markers"]:
        if other["swap_id"] == swap_id:
            continue
        other_intent = other.get("intent")
        same_name = (
            isinstance(other_intent, dict)
            and other_intent.get("stage_table") == descriptor["stage_table"]
        )
        if (
            same_name
            and (
                other["active"]
                or other["swap_id"] in debt_ids
                or (
                    other.get("old_intact") is not None
                    and not other.get("artifact_retired", False)
                    and other["swap_id"] not in retiring_ids
                )
            )
        ):
            raise IndexSwapJournalError("old-intact artifact has another unsettled reference")
    identity_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_kv'"
    ).fetchone()
    identity = (
        dict(conn.execute(
            "SELECT key, value FROM settings_kv WHERE key LIKE 'embedding_%'"
        ).fetchall())
        if identity_table is not None
        else {}
    )
    if identity != marker["old_intact"]["identity"]:
        raise IndexSwapJournalError("current identity differs from old-intact binding")
    latest = conn.execute(
        "SELECT id FROM migration_journal WHERE migration_name = ? ORDER BY id DESC LIMIT 1",
        (f"index_generation:{marker['store']}:{marker['table_name']}",),
    ).fetchone()
    generation = None if latest is None else int(latest[0])
    if generation != marker["old_intact"]["generation"]:
        raise IndexSwapJournalError("current generation differs from old-intact binding")
    _swap_event(
        conn, store=marker["store"], table_name=marker["table_name"],
        swap_id=swap_id, phase="old_intact_retirement", outcome="ok",
        commit=False,
    )


def complete_old_intact_artifact_retirement(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    owner_claim: IndexSwapOwnerClaim,
    expected_marker: dict,
) -> None:
    """Record completion after the exact retired artifact is absent."""
    if not conn.in_transaction:
        raise IndexSwapJournalError("artifact retirement completion requires caller transaction")
    marker = _find_swap_marker(conn, swap_id)
    public = {
        key: value
        for key, value in marker.items()
        if key not in ("fact_values", "settled_facts", "debt", "event_id")
    }
    root = Path(store_path).resolve()
    if (
        public != expected_marker
        or marker["owner_proof"] is None
        or marker["old_intact"] is None
        or not marker["artifact_pending"]
        or marker["artifact_retired"]
        or marker["debt"]
        or owner_claim.store_path != root
        or not _claim_matches_owner(root, owner_claim, marker["owner_proof"])
    ):
        raise IndexSwapJournalError("old-intact artifact retirement completion proof is invalid")
    _swap_event(
        conn, store=marker["store"], table_name=marker["table_name"],
        swap_id=swap_id, phase="old_intact_retired", outcome="ok",
        commit=False,
    )


def end_index_swap(
    conn: sqlite3.Connection, *, swap_id: int, outcome: str = "succeeded"
) -> None:
    """Append the first terminal outcome; never erase outstanding fact debt."""
    if outcome not in ("succeeded", "failed", "recovered"):
        raise ValueError("invalid index swap outcome")
    marker = _find_swap_marker(conn, swap_id)
    if not marker["active"]:
        return
    _swap_event(
        conn, store=marker["store"], table_name=marker["table_name"], swap_id=swap_id,
        phase="end", outcome=outcome,
    )


def end_index_swap_transactional(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    outcome: str = "succeeded",
) -> None:
    """Append END inside a caller-owned transaction; do not commit it."""
    if not conn.in_transaction:
        raise IndexSwapJournalError("transactional swap END requires caller-owned transaction")
    if outcome not in ("succeeded", "failed", "recovered"):
        raise ValueError("invalid index swap outcome")
    marker = _find_swap_marker(conn, swap_id)
    if marker["active"]:
        _swap_event(
            conn,
            store=marker["store"],
            table_name=marker["table_name"],
            swap_id=swap_id,
            phase="end",
            outcome=outcome,
            commit=False,
        )


def _owner_probe_pid(owner_pid: int) -> bool | None:
    if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        if owner_pid == os.getpid():
            return True
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, owner_pid)
            if handle:
                try:
                    exit_code = wintypes.DWORD()
                    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return None
                    return exit_code.value == 259
                finally:
                    kernel32.CloseHandle(handle)
            return False if ctypes.get_last_error() == 87 else True
        except Exception:  # noqa: BLE001 - uncertainty must retain the marker
            return None
    try:
        os.kill(owner_pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _owner_proof_matches(root: Path, proof: dict) -> tuple[bool, int | None]:
    filesystem = _local_filesystem_identity(root)
    boot_id = proof.get("boot_id")
    host_matches = proof.get("host") == _host_identity()
    proof_filesystem = proof.get("filesystem")
    same_supported_filesystem = (
        isinstance(proof_filesystem, dict)
        and filesystem is not None
        and proof_filesystem.get("kind") == filesystem.get("kind")
        and proof_filesystem.get("device") == filesystem.get("device")
        and proof_filesystem.get("filesystem") == filesystem.get("filesystem")
    )
    if (
        proof.get("managed") is not True
        or proof.get("version") != 1
        or not same_supported_filesystem
    ):
        return False, None
    if os.name == "nt":
        if not host_matches:
            return False, None
    elif not boot_id or boot_id != _kernel_boot_id():
        return False, None
    return True, proof.get("pid") if isinstance(proof.get("pid"), int) else None


def _claim_matches_owner(root: Path, claim: IndexSwapOwnerClaim, proof: dict) -> bool:
    matches, _ = _owner_proof_matches(root, proof)
    if not matches or not _lock_is_held(claim.file_descriptor):
        return False
    expected = (proof.get("sidecar_dev"), proof.get("sidecar_ino"))
    actual = (claim.proof.get("sidecar_dev"), claim.proof.get("sidecar_ino"))
    return expected == actual and claim.proof.get("filesystem") == proof.get("filesystem")


def inspect_index_swap_owner(
    store_path, *, marker: dict, owner_claim: IndexSwapOwnerClaim | None = None
) -> str:
    """Return live/dead/unknown using only a nonblocking existing-file probe."""
    root = Path(store_path).resolve()
    proof = marker.get("owner_proof")
    if proof is None:
        if marker.get("stage") != "swap_started":
            return "unknown"
        if marker.get("owner_host") != _host_identity():
            return "unknown"
        if os.name == "nt":
            if marker.get("owner_host") != _host_identity():
                return "unknown"
        elif (
            marker.get("owner_namespace") is None
            or marker.get("owner_namespace") != _pid_namespace_identity()
        ):
            return "unknown"
        alive = _owner_probe_pid(marker.get("owner_pid"))
        return "unknown" if alive is None else "live" if alive else "dead"
    if not isinstance(proof, dict):
        return "unknown"
    if owner_claim is not None:
        return "live" if _claim_matches_owner(root, owner_claim, proof) else "unknown"
    matches, _pid = _owner_proof_matches(root, proof)
    if not matches:
        return "unknown"
    lock_path = root / _OWNER_LOCK_NAME
    try:
        fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    except OSError:
        return "unknown"
    try:
        stat = os.fstat(fd)
        if (int(stat.st_dev), int(stat.st_ino)) != (
            proof.get("sidecar_dev"), proof.get("sidecar_ino")
        ):
            return "unknown"
        with _OWNER_LOCK_GUARD:
            locally_held = bool(_ACTIVE_OWNER_FDS.get(str(lock_path)))
        if locally_held:
            return "live"
        if not _lock_sidecar(fd):
            return "live"
        _unlock_sidecar(fd)
        return "dead"
    finally:
        os.close(fd)


def index_swap_preflight_token(
    conn: sqlite3.Connection, *, swap_id: int
) -> str:
    """Fingerprint the exact active marker before acquiring its writer claim."""
    marker = _find_swap_marker(conn, swap_id)
    if not marker["active"]:
        raise IndexSwapJournalError("cannot fingerprint a terminal swap marker")
    payload = {
        key: (
            sorted(marker[key])
            if key == "settled_facts"
            else marker[key]
        )
        for key in (
            "swap_id", "store", "table_name", "stage", "owner_pid",
            "owner_host", "owner_namespace", "owner_proof", "required_facts",
            "intent", "preintent_artifact", "fact_values", "settled_facts",
        )
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def validate_stale_index_swap_owner(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    owner_claim: IndexSwapOwnerClaim,
    expected_marker: dict | None = None,
    preflight_token: str | None = None,
) -> bool:
    """Validate exact marker ownership while caller retains the writer claim."""
    marker = _find_swap_marker(conn, swap_id)
    if not marker["active"]:
        return False
    public = {key: value for key, value in marker.items() if key not in ("fact_values", "settled_facts", "debt", "event_id")}
    if expected_marker is not None and any(
        public.get(key) != expected_marker.get(key)
        for key in (
            "swap_id", "store", "table_name", "stage", "owner_pid",
            "owner_host", "owner_namespace", "owner_proof",
        )
    ):
        return False
    if preflight_token is not None and index_swap_preflight_token(conn, swap_id=swap_id) != preflight_token:
        return False
    proof = marker["owner_proof"]
    if proof is not None:
        try:
            identity = (owner_claim.proof["sidecar_dev"], owner_claim.proof["sidecar_ino"])
            actual = (proof["sidecar_dev"], proof["sidecar_ino"])
        except (KeyError, TypeError):
            return False
        return identity == actual and _lock_is_held(owner_claim.file_descriptor)
    if marker["stage"] != "swap_started":
        return False
    if os.name == "nt":
        if marker["owner_host"] != _host_identity():
            return False
    elif (
        marker["owner_namespace"] is None
        or marker["owner_namespace"] != _pid_namespace_identity()
    ):
        return False
    return _owner_probe_pid(marker["owner_pid"]) is False


def validate_terminal_index_swap_owner(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    owner_claim: IndexSwapOwnerClaim,
    expected_marker: dict,
    expected_facts: set[str] | frozenset[str],
) -> bool:
    """Validate exact terminal managed state under a matching held claim.

    This is a read-only proof check for a successor transaction. It never
    settles debt, infers owner death from PID, or opens a second lock handle.
    """
    try:
        marker = _find_swap_marker(conn, swap_id)
    except IndexSwapJournalError:
        return False
    if marker["active"] or marker["owner_proof"] is None or marker["intent"] is None:
        return False
    if not isinstance(expected_marker, dict):
        return False
    public = {
        key: value
        for key, value in marker.items()
        if key not in ("fact_values", "settled_facts", "debt", "event_id")
    }
    if public != expected_marker:
        return False
    if isinstance(expected_facts, (str, bytes)):
        return False
    try:
        facts = set(expected_facts)
    except TypeError:
        return False
    if not facts or any(not isinstance(fact, str) for fact in facts):
        return False
    if facts != marker["debt"]:
        return False
    root = Path(store_path).resolve()
    if owner_claim.store_path != root:
        return False
    return _claim_matches_owner(root, owner_claim, marker["owner_proof"])


def validate_stale_replacement_successor(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    owner_claim: IndexSwapOwnerClaim,
    expected_marker: dict,
    preflight_token: str,
) -> bool:
    """Validate a bare interrupted replacement before a managed successor.

    This is deliberately separate from stale pre-drop closure: it never ENDs
    or erases debt, and succeeds only while the caller retains a matching
    writer claim and the exact stale marker is unchanged.
    """
    marker = _find_swap_marker(conn, swap_id)
    if not marker["active"] or marker["stage"] != "replacement_started":
        return False
    if marker["owner_proof"] is not None:
        return False
    public = {
        key: value
        for key, value in marker.items()
        if key not in ("fact_values", "settled_facts", "debt", "event_id")
    }
    if any(
        public.get(key) != expected_marker.get(key)
        for key in (
            "swap_id", "store", "table_name", "stage", "owner_pid",
            "owner_host", "owner_namespace", "owner_proof",
        )
    ):
        return False
    if index_swap_preflight_token(conn, swap_id=swap_id) != preflight_token:
        return False
    if not _lock_is_held(owner_claim.file_descriptor):
        return False
    if owner_claim.store_path != Path(store_path).resolve():
        return False
    if os.name == "nt":
        if marker["owner_host"] != _host_identity():
            return False
    elif (
        marker["owner_host"] != _host_identity()
        or not marker["owner_namespace"]
        or marker["owner_namespace"] != _pid_namespace_identity()
    ):
        return False
    return _owner_probe_pid(marker["owner_pid"]) is False


def close_stale_index_swap(
    conn: sqlite3.Connection,
    *,
    swap_id: int,
    store_path,
    expected_marker: dict | None = None,
    preflight_token: str | None = None,
    owner_claim: IndexSwapOwnerClaim | None = None,
) -> bool:
    """Close one exact dead marker under the writer claim and a fresh DB read."""
    initial = _find_swap_marker(conn, swap_id)
    if not initial["active"]:
        return True
    public = {key: value for key, value in initial.items() if key not in ("fact_values", "settled_facts", "debt", "event_id")}
    if expected_marker is not None and any(
        public.get(key) != expected_marker.get(key)
        for key in (
            "swap_id", "store", "table_name", "stage", "owner_pid",
            "owner_host", "owner_namespace", "owner_proof",
        )
    ):
        return False
    proof = public.get("owner_proof")
    owns_claim = owner_claim is None
    claim = owner_claim
    if proof is not None and owns_claim:
        try:
            # Probe only the exact existing managed sidecar; never materialize
            # a missing/replaced file while attempting stale recovery.
            status = inspect_index_swap_owner(store_path, marker=public)
        except IndexSwapOwnershipError:
            return False
        if status != "dead":
            return False
    elif proof is None and owns_claim and not (Path(store_path) / _OWNER_LOCK_NAME).exists():
        if public.get("stage") != "swap_started":
            return False
        if os.name == "nt":
            if public.get("owner_host") != _host_identity():
                return False
        elif (
            not public.get("owner_namespace")
            or public["owner_namespace"] != _pid_namespace_identity()
        ):
            return False
        if preflight_token is None or _owner_probe_pid(public["owner_pid"]) is not False:
            return False
    try:
        if owns_claim and (proof is not None or (Path(store_path) / _OWNER_LOCK_NAME).exists()):
            claim = index_swap_owner_claim(store_path, timeout=0, create=False)
    except IndexSwapOwnerBusy:
        return False
    except IndexSwapOwnershipError:
        if proof is not None:
            return False
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = _find_swap_marker(conn, swap_id)
        current_public = {key: value for key, value in current.items() if key not in ("fact_values", "settled_facts", "debt", "event_id")}
        if not current["active"] or current_public != public:
            conn.rollback()
            return False
        if owner_claim is not None and not validate_stale_index_swap_owner(
            conn,
            swap_id=swap_id,
            store_path=store_path,
            owner_claim=owner_claim,
            expected_marker=expected_marker,
            preflight_token=preflight_token,
        ):
            conn.rollback()
            return False
        if proof is not None:
            if claim is None or not _claim_matches_owner(
                Path(store_path).resolve(), claim, proof
            ):
                conn.rollback()
                return False
        else:
            if current["stage"] != "swap_started" or preflight_token is None:
                conn.rollback()
                return False
            if index_swap_preflight_token(conn, swap_id=swap_id) != preflight_token:
                conn.rollback()
                return False
            alive = _owner_probe_pid(current["owner_pid"])
            if alive is not False:
                conn.rollback()
                return False
            if claim is not None and not _lock_is_held(claim.file_descriptor):
                conn.rollback()
                return False
        _swap_event(
            conn, store=current["store"], table_name=current["table_name"], swap_id=swap_id,
            phase="end", outcome="recovered", payload={"stale_close": True}, commit=False,
        )
        conn.commit()
        return True
    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.rollback()
        raise IndexSwapJournalError(f"could not close stale index swap {swap_id}: {exc}") from exc
    finally:
        if owns_claim and claim is not None:
            claim.release()


def publish_index_generation(
    conn: sqlite3.Connection,
    *,
    store: str,
    table_name: str,
    detail: str,
    commit: bool = False,
) -> int:
    """Publish the generation; optionally join the caller's transaction."""
    _validate_swap_scope(store, table_name)
    _ensure_table(conn)
    cur = conn.execute(
        "INSERT INTO migration_journal (migration_name, phase, outcome, detail)"
        " VALUES (?, ?, ?, ?)",
        (f"index_generation:{store}:{table_name}", "succeeded", "ok", detail),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid or 0)
