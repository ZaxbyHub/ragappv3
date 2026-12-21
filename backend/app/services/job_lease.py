"""DB-claimed job lease primitive (issue #559).

One claim/heartbeat/janitor/fencing code path for the background-job workers.
A job is either owned by exactly one live lease (the claim statement below
guarantees exclusivity; ``heartbeat`` renews it; fenced writes bound a
worker's authority to the lease it still holds) or settled (terminal, or back
to ``pending`` via ``reclaim_expired``) — never running while owned by
nothing, and never writable by a stale owner.

The claim is a single statement — ``BEGIN IMMEDIATE`` (when the connection is
not already inside a caller-owned transaction) plus
``UPDATE ... WHERE status = 'pending' ... RETURNING *`` — so a second worker
racing for the same row claims nothing instead of relying on a separate
``SELECT`` plus ``rowcount``. Requires SQLite >= 3.35 (RETURNING); the repo
ships the CPython 3.11 runtime whose bundled SQLite is 3.45.1.

Fencing model: ``claim`` and ``reclaim_expired`` each bump
``lease_generation``; the row's current ``worker_id`` plus ``status =
'running'`` guard every write. A worker whose lease was reclaimed (worker
cleared, generation bumped) therefore cannot commit a late write: its
``complete``/``fail``/``heartbeat`` updates match zero rows and return
``False`` without mutating anything.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

# Issue #953: the stable-code vocabulary that may appear in a jobs-table
# ``error`` column written by this codebase. Rows written before the
# redaction work (pre-#951) carry raw ``str(exc)`` text instead; the row
# mappers mask those at read time (``redact_legacy_error_text``) so vault
# readers never see them, while the raw text stays in server logs.
# ``lease_attempt_cap_exceeded`` is the janitor's cap-settle code
# (``_RECLAIM_SQL_TEMPLATE`` below); ``lease_disabled_rollback`` is the
# reverse-sync settle code; ``admission rejected:`` is always followed by
# one of AdmissionRejected.REASONS (a closed set).
_LEGACY_ERROR_STABLE_PREFIXES = (
    "COMPILE_FAILED:",
    "PAYLOAD_MALFORMED:",
    "lease_attempt_cap_exceeded",
    "lease_disabled_rollback",
    # issue #1010: the reindex stall watchdog's settle code — a
    # no-progress release is a stable server-side reason, never a raw
    # exception text.
    "lease_stall_reclaimed",
    "admission rejected:",
)

# PRR-001 review fix: ``attempt_cap_exceeded:`` is a COMPOSITION prefix, not
# a leaf code — the pre-#792 writer wrapped raw ``str(exc)`` in it
# (``f"attempt_cap_exceeded: {error}"``), so a bare prefix match would pass
# those historical rows through byte-identically. It is therefore checked
# remainder-aware: whatever follows must itself be a stable code.
_ATTEMPT_CAP_PREFIX = "attempt_cap_exceeded:"

# PRR-005 review fix: the #562 ingest vocabulary (document_processor.py) is
# part of the same stable-code family — the reindex detail composer emits
# those codes, so a boundary that only knows the wiki/KMS vocabulary would
# destroy them. Imported lazily: document_processor is a heavy module and
# job_lease sits below it in the import graph.
_INGEST_ERROR_STABLE_PREFIXES: tuple[str, ...] = ()


def _ingest_error_prefixes() -> tuple[str, ...]:
    global _INGEST_ERROR_STABLE_PREFIXES
    if not _INGEST_ERROR_STABLE_PREFIXES:
        try:
            from app.services import document_processor as _dp

            _INGEST_ERROR_STABLE_PREFIXES = tuple(
                sorted(
                    value
                    for name, value in vars(_dp).items()
                    if name.startswith("INGEST_ERROR_")
                    and isinstance(value, str)
                    and name != "INGEST_ERROR_MAX_CHARS"
                )
            )
        except Exception:  # pragma: no cover - defensive, keeps the mask safe
            _INGEST_ERROR_STABLE_PREFIXES = ()
    return _INGEST_ERROR_STABLE_PREFIXES


LEGACY_ERROR_REDACTED = (
    "REDACTED_LEGACY_ERROR: pre-redaction failure detail withheld; "
    "see server logs"
)


def _is_stable_error_text(text: str, _depth: int = 0) -> bool:
    """True when ``text`` is a known stable code (never raw exception text)."""
    if not text:
        return True
    if text.startswith(_LEGACY_ERROR_STABLE_PREFIXES):
        return True
    if text.startswith(_ingest_error_prefixes()):
        return True
    if text.startswith(_ATTEMPT_CAP_PREFIX) and _depth < 8:
        # Remainder-aware: only a nested stable code may follow the
        # composition prefix (PRR-001). Bounded depth — a crafted
        # deeply-nested column value must not raise out of the read path.
        return _is_stable_error_text(
            text[len(_ATTEMPT_CAP_PREFIX):].lstrip(), _depth + 1
        )
    return False


def redact_legacy_error_text(error) -> Optional[str]:
    """Mask pre-redaction raw error text on the wiki/KMS job read paths.

    Issue #953: values that are stable codes pass through byte-identically
    (operators keep the codes they can act on); anything else is a
    pre-redaction ``str(exc)`` remnant and is replaced with the marker.
    Read-side only — writers, retries, and the janitor are untouched, and
    the raw detail remains in the server logs.

    PRR-011 review fix: a non-string column value (SQLite is dynamically
    typed; a blob or numeric written by any non-Python writer is
    representable) is masked rather than raising — the read path must not
    become a crash.
    """
    if error is None:
        return None
    if not isinstance(error, str):
        return LEGACY_ERROR_REDACTED
    if not error:
        return error
    if _is_stable_error_text(error):
        return error
    return LEGACY_ERROR_REDACTED


# PRR-002 review fix: the #958 fix narrowed the curator/compiler WRITERS to
# class-only, but historical ``result_json`` payloads still carry the raw
# ``<code>: <Class>: <message>`` strings. Those reach vault readers through
# the verbatim ``result_json`` field, so the read path masks them too —
# the same discipline the ``error`` column gets. Only the three #958 sink
# codes are rewritten; every other payload key/value is preserved and the
# original string is returned byte-identical when nothing needs masking.
_DETAIL_ENTRY_SHAPE = re.compile(r"^(file_id=\d+: )(.*)$", re.DOTALL)

_RESULT_JSON_LEGACY_ERROR_RE = re.compile(
    r"^(transport_error|orchestration_error|persist_error|lint_persist_error"
    r"|ssrf_blocked)"
    r": [A-Za-z_][A-Za-z0-9_.]*: .+$"
)


def _mask_legacy_error_string(value: str) -> str:
    """Drop the message tail from a legacy curator/compiler error string."""
    code, sep, rest = value.partition(": ")
    if not sep:
        return value
    cls, sep2, _msg = rest.partition(": ")
    if not sep2:
        return value
    return f"{code}: {cls}"


def redact_legacy_detail_entry(entry: object) -> str:
    """Mask one ``result["details"]`` entry (the reindex legacy-persist shape).

    PRR-005/PRR-007: the stable-code check runs on the message part AFTER the
    ``file_id=<id>: `` prefix — a composed-clean entry
    (``file_id=5: PARSE_FAILED: ...``) passes byte-identically; an entry
    without that shape, or one whose message part carries no stable code,
    maps to the ``file_id=<id>: <marker>`` form (or the bare marker for
    shape-less entries). Entry count, ordering and result keys are unchanged.
    """
    text = entry if isinstance(entry, str) else str(entry)
    match = _DETAIL_ENTRY_SHAPE.match(text)
    if match is None:
        return redact_legacy_error_text(text) or LEGACY_ERROR_REDACTED
    prefix, message = match.group(1), match.group(2)
    redacted = redact_legacy_error_text(message)
    if not redacted:
        redacted = LEGACY_ERROR_REDACTED
    return f"{prefix}{redacted}"


def redact_legacy_result_json(result_json) -> Optional[str]:
    """Mask pre-redaction raw error strings inside a stored ``result_json``.

    Issue #953/#958 review fix (PRR-002/PRR-007), hardened by issue #819
    (plan-critic R3-1): parses the stored payload and rewrites only the
    reader-visible error strings that still carry raw text — the
    curator/compiler ``errors`` lists (``<code>: <Class>: <msg>``, nested
    under ``curator`` or at the top level) and, for REINDEX result payloads
    (identified at the PAYLOAD level by an integer ``processed`` +
    ``failed`` pair — the composed reindex result shape), every entry of the
    ``details`` list, shaped ``file_id=<id>: <raw str(exc)>`` and shape-less
    raw text alike. Non-reindex payloads (wiki/KMS free-form ``details``,
    operational strings) never enter the details masker and stay
    byte-identical. Rows without a masked entry are returned byte-identical
    so clean payloads never change shape. Non-dict or unparseable payloads
    are returned unchanged (nothing reader-sensitive to mask).
    """
    if not result_json or not isinstance(result_json, str):
        return result_json
    try:
        payload = json.loads(result_json)
    except (TypeError, ValueError, RecursionError):
        return result_json
    if not isinstance(payload, dict):
        return result_json
    # Issue #819: the old ``"error" not in result_json`` substring shortcut
    # returned failed reindex rows raw whenever their serialized form lacked
    # the literal substring — parse always and let the payload-level gate
    # decide what to mask.
    processed = payload.get("processed")
    failed = payload.get("failed")
    is_reindex_payload = isinstance(processed, int) and isinstance(failed, int)

    changed = False
    curator = payload.get("curator")
    # (container, key, masker) — curator errors are nested; reindex details
    # are masked only for the composed reindex result shape; any top-level
    # errors list is on the payload root.
    targets: list = []
    if is_reindex_payload:
        targets.append((payload, "details", redact_legacy_detail_entry))
    if isinstance(curator, dict):
        targets.append((curator, "errors", _mask_legacy_error_string))
    targets.append((payload, "errors", _mask_legacy_error_string))

    for container, key, masker in targets:
        entries = container.get(key)
        if not isinstance(entries, list):
            continue
        if masker is _mask_legacy_error_string:
            masked = [
                masker(entry)
                if isinstance(entry, str)
                and _RESULT_JSON_LEGACY_ERROR_RE.match(entry)
                else entry
                for entry in entries
            ]
        else:
            masked = [
                masker(entry) if isinstance(entry, str) else entry
                for entry in entries
            ]
        if masked != entries:
            container[key] = masked
            changed = True

    if not changed:
        return result_json
    return json.dumps(payload)


_JOBS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    queue TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','running','completed','failed','cancelled')),
    worker_id TEXT,
    lease_generation INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    run_after TIMESTAMP,
    error TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    heartbeat_at TIMESTAMP,
    completed_at TIMESTAMP,
    progress_at TIMESTAMP
)
"""

# Claim path: oldest pending row per queue. run_after gates retry-delay
# delivery (a requeued row is not claimable until its delay elapses).
_JOBS_CLAIM_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_jobs_claim
ON jobs(queue, status, run_after, id)
"""

# Activity polls by compile queue, file trigger and vault. Match the projection
# in _ingest_compile_outcome and exclude malformed legacy payloads.
_JOBS_COMPILE_ACTIVITY_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_jobs_compile_activity
ON jobs(
    queue,
    json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_id'),
    json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.vault_id'),
    id DESC
)
WHERE json_valid(payload_json)
"""

# Janitor path: expired running leases only (partial index keeps it tiny).
_JOBS_HEARTBEAT_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_jobs_expired_lease
ON jobs(status, heartbeat_at) WHERE status = 'running'
"""

# One literal per table shape, fully parameterized: the max_attempts pair is
# NULL when the lease is uncapped, so the CASE branches collapse to a plain
# reclaim. Only allowlisted table/column fragments are interpolated. The
# {error_col} fragment is the table's single error column ("error" on jobs;
# "error_code" on draft_jobs, which splits error into code+message).
# Issue #1010: the expiry predicate is a PARENTHESIZED group with the queue
# filter OUTSIDE it — the age arm (dead heartbeat) ORs with the stall arm
# (live-but-no-progress watermark, present only on shapes that carry a
# progress_at column), so the stall arm can never bypass the queue filter.
# A wedged-but-heartbeating worker matches the stall arm; a dead worker
# matches the age arm; both settle identically (requeue, or cap-fail).
_RECLAIM_SQL_TEMPLATE = """
UPDATE {table}
SET status = CASE
        WHEN ? IS NOT NULL AND attempts >= ? THEN 'failed'
        ELSE 'pending'
    END,
    {error_col} = CASE
        WHEN ? IS NOT NULL AND attempts >= ?
            THEN COALESCE(NULLIF({error_col}, ''), 'lease_attempt_cap_exceeded')
        ELSE {error_col}
    END,
    worker_id = NULL,
    lease_generation = lease_generation + 1,
    {reclaim_started_at_set},
    {reclaim_completed_at_set},
    heartbeat_at = NULL
WHERE {queue_column} = COALESCE(?, {queue_column})
  AND status = 'running'
  AND (
        (heartbeat_at IS NOT NULL AND heartbeat_at < datetime('now', ?))
        {stall_arm}
      )
"""

# The stall arm fragment (issue #1010): interpolated only for shapes whose
# table carries the progress watermark column. The leading OR is part of
# the fragment so shapes without it collapse to today's single predicate.
# Both sides carry millisecond precision: a second-granular datetime('now')
# next to a %f stamp would fire the arm up to a second early (issue #1010).
_STALL_ARM_FRAGMENT = (
    " OR (progress_at IS NOT NULL AND progress_at < "
    "strftime('%Y-%m-%d %H:%M:%f', 'now', ?))"
)


def _reclaim_sql(
    shape: _TableShape,
    table: str,
    stall_arm: str = "",
) -> str:
    return _RECLAIM_SQL_TEMPLATE.format(
        table=table,
        queue_column=shape.queue_column,
        error_col="error_code" if shape.error_set.startswith("error_code") else "error",
        reclaim_started_at_set=shape.reclaim_started_at_set,
        reclaim_completed_at_set=shape.reclaim_completed_at_set,
        stall_arm=stall_arm,
    )


def _jobs_column_names(conn: sqlite3.Connection) -> set[str]:
    """The ``jobs`` table's current column names (pragma table_info)."""
    return {str(row[1]) for row in conn.execute("PRAGMA table_info(jobs)")}


def ensure_jobs_schema(conn: sqlite3.Connection) -> None:
    """Create the shared ``jobs`` table and its indexes if absent.

    Idempotent (``IF NOT EXISTS``) and safe to run on every boot; commits only
    when it opened the transaction itself. Issue #1010: pre-existing
    deployments gain the ``progress_at`` watermark column through a guarded
    ``ALTER TABLE`` (idempotent via pragma table_info — the database.py
    guarded-ALTER precedent); NULL watermark rows simply never match the
    stall arm.
    """
    statements = (
        _JOBS_TABLE_DDL,
        _JOBS_CLAIM_INDEX_DDL,
        _JOBS_HEARTBEAT_INDEX_DDL,
        _JOBS_COMPILE_ACTIVITY_INDEX_DDL,
    )
    owned = not conn.in_transaction
    if owned:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in statements:
            conn.execute(statement)
        if "progress_at" not in _jobs_column_names(conn):
            conn.execute("ALTER TABLE jobs ADD COLUMN progress_at TIMESTAMP")
    except BaseException:
        if owned:
            conn.rollback()
        raise
    if owned:
        conn.commit()


class _TableShape:
    """Column-shape facts the SQL builder may interpolate, per allowlisted table.

    Everything here is a closed set validated in ``JobLease.__init__`` BEFORE
    any SQL string is built; no user-supplied text ever reaches a statement.
    ``error_set`` is the fenced failure write: ``jobs`` carries one ``error``
    column, ``draft_jobs`` splits it into ``error_code``/``error_message``.
    ``enqueue``/``requeue(delay_seconds=...)`` need ``payload_json``/``run_after``
    respectively, which only the ``jobs`` shape has — draft rows are enqueued
    and retried by ``DraftStore``'s native typed columns instead.
    """

    def __init__(
        self,
        *,
        queue_column: str,
        has_run_after: bool,
        error_set: str,
        supports_enqueue: bool,
        reclaim_started_at_set: str = "started_at = NULL",
        # PRR-010: the cap-failed settle stamps completed_at (the boot
        # reconcile and every terminal reader key on it); the pending arm
        # preserves the existing value. Tables without the column no-op.
        reclaim_completed_at_set: str = "completed_at = completed_at",
        # Issue #1010: the stall-arm WHERE fragment, interpolated only for
        # shapes whose table carries the progress_at watermark column; the
        # default empty string collapses the expiry group to the age arm.
        stall_arm: str = "",
        # Issue #1010 review: the claim-time progress reset, interpolated
        # only for shapes whose table carries progress_at. Without it a
        # re-claimed row carries its OLD stale watermark until the run's
        # entry stamp lands, so a janitor sweep or watchdog probe in that
        # claim→stamp window can burn an attempt on a freshly claimed job.
        claim_progress_reset: str = "",
    ) -> None:
        self.queue_column = queue_column
        self.has_run_after = has_run_after
        self.error_set = error_set
        self.supports_enqueue = supports_enqueue
        self.reclaim_started_at_set = reclaim_started_at_set
        self.reclaim_completed_at_set = reclaim_completed_at_set
        self.stall_arm = stall_arm
        self.claim_progress_reset = claim_progress_reset


# The table allowlist (issue #559 stage 4, plan-critic MAJOR-2: one primitive,
# parameterized by target table — no parallel draft-specific claim path).
# Extending this map to a third table is a deliberate act: each entry must
# carry the full column shape and the acceptance-check family must be extended
# with it.
_TABLE_SHAPES: dict[str, _TableShape] = {
    "jobs": _TableShape(
        queue_column="queue",
        has_run_after=True,
        error_set="error = ?,",
        supports_enqueue=True,
        # PRR-010: cap-failed rows carry a completed_at stamp so the #955
        # boot reconcile (completed_at IS NOT NULL) sees them.
        reclaim_completed_at_set=(
            "completed_at = CASE WHEN ? IS NOT NULL AND attempts >= ? "
            "THEN CURRENT_TIMESTAMP ELSE completed_at END"
        ),
        # Issue #1010: jobs carries the progress_at watermark, so its
        # reclaim carries the stall arm and its claim resets the watermark
        # (each attempt's stall baseline is claim-time, never a prior
        # attempt's stale watermark).
        stall_arm=_STALL_ARM_FRAGMENT,
        claim_progress_reset=(
            ", progress_at = strftime('%Y-%m-%d %H:%M:%f', 'now')"
        ),
    ),
    "draft_jobs": _TableShape(
        queue_column="job_type",
        has_run_after=False,
        error_set="error_code = ?,",
        supports_enqueue=False,
        # draft_jobs carries completed_at too (database.py), so it takes the
        # same CASE fragment — the reclaim statement's placeholder count must
        # match its shape's fragments for EVERY allowlisted table.
        reclaim_completed_at_set=(
            "completed_at = CASE WHEN ? IS NOT NULL AND attempts >= ? "
            "THEN CURRENT_TIMESTAMP ELSE completed_at END"
        ),
        # Deadline continuation (issue #516 DRAFT-013): a reclaim must NOT
        # clear started_at — the resumed run keeps burning the original
        # wall-clock budget instead of being re-granted a full timeout.
        reclaim_started_at_set="started_at = started_at",
    ),
}

# Claim ordering and claim-time started_at are allowlisted fragments, not
# free-form SQL.
_CLAIM_ORDERS = ("id ASC", "created_at ASC, id ASC")
_CLAIM_STARTED_AT_MODES = (
    "CURRENT_TIMESTAMP",
    "COALESCE(started_at, CURRENT_TIMESTAMP)",
)


class JobLease:
    """Claim/heartbeat/fence/janitor operations over the shared ``jobs`` table
    (or, parameterized, the ``draft_jobs`` table — same predicates, same
    fencing).

    ``max_attempts=None`` (the default) leaves reclaim uncapped — a lease that
    keeps expiring cycles back to ``pending`` forever. Callers that want the
    durability tax capped (the ingestion janitor passes
    ``settings.jobs_max_attempts``) set it here; a reclaim of a row at/over
    the cap then settles it terminally as ``failed`` with error
    ``lease_attempt_cap_exceeded``.

    The stage-2/4 parameters (all validated against closed allowlists, so no
    caller text reaches the SQL): ``table`` selects the physical table;
    ``claim_order`` preserves each queue's documented claim ordering (draft
    claims oldest-``created_at`` first, ties by id, exactly as the pre-lease
    SELECT ordered them); ``claim_started_at`` lets the draft compile claim
    keep a recovered job's original ``started_at`` (deadline continuation,
    issue #516 DRAFT-013) while every other claim stamps a fresh one.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        reclaim_timeout_seconds: float = 300.0,
        max_attempts: Optional[int] = None,
        table: str = "jobs",
        claim_order: str = "id ASC",
        claim_started_at: str = "CURRENT_TIMESTAMP",
        stall_timeout_seconds: Optional[float] = None,
    ) -> None:
        shape = _TABLE_SHAPES.get(table)
        if shape is None:
            raise ValueError(
                f"JobLease: unsupported table {table!r}; "
                f"allowed: {sorted(_TABLE_SHAPES)}"
            )
        if claim_order not in _CLAIM_ORDERS:
            raise ValueError(
                f"JobLease: unsupported claim_order {claim_order!r}; "
                f"allowed: {list(_CLAIM_ORDERS)}"
            )
        if claim_started_at not in _CLAIM_STARTED_AT_MODES:
            raise ValueError(
                f"JobLease: unsupported claim_started_at {claim_started_at!r}"
            )
        self._conn = conn
        self._reclaim_timeout_seconds = float(reclaim_timeout_seconds)
        self._max_attempts = max_attempts
        self._stall_timeout_seconds = (
            None
            if stall_timeout_seconds is None
            else float(stall_timeout_seconds)
        )
        self._table = table
        self._shape = shape
        self._claim_order = claim_order
        self._claim_started_at = claim_started_at

    @contextmanager
    def _write_txn(self) -> Iterator[bool]:
        """``BEGIN IMMEDIATE`` when we hold the connection's transaction.

        Pooled production connections use sqlite3's default deferred
        isolation (a write opens an implicit transaction), and test
        connections may already sit in a caller-owned transaction; a caller
        that has a transaction open keeps ownership (the single-statement
        writes below are atomic regardless). Yields whether WE own the
        transaction (and therefore commit it).
        """
        if self._conn.in_transaction:
            yield False
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield True
        except BaseException:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def enqueue(
        self,
        queue: str,
        payload: dict[str, Any],
        run_after: Optional[str] = None,
    ) -> int:
        """Insert one pending job; returns its id."""
        if not self._shape.supports_enqueue:
            raise ValueError(
                f"JobLease.enqueue: table {self._table!r} has no "
                "payload_json column; rows there are enqueued by their "
                "own typed store"
            )
        with self._write_txn() as owned:
            cur = self._conn.execute(
                "INSERT INTO jobs (queue, payload_json, run_after) VALUES (?, ?, ?)",
                (queue, json.dumps(payload), run_after),
            )
            job_id = int(cur.lastrowid)
            del owned
        return job_id

    def enqueue_deduped(
        self,
        queue: str,
        payload: dict[str, Any],
        *,
        path_key: str,
    ) -> Optional[int]:
        """Insert one pending job unless an equivalent one is already queued.

        Path-level dedupe window (issue #693 / T1-27-S-05): a path-based
        ingestion item (an email attachment or a scanned file, no ``file_id``
        yet) may be enqueued twice — e.g. an email poller queues an
        attachment and a periodic scan finds the same on-disk file before
        any worker created its ``files`` row. The single INSERT..SELECT..
        WHERE NOT EXISTS statement is atomic, so concurrent enqueues cannot
        both insert. Non-terminal set is exactly ``('pending','running')``
        per the jobs CHECK constraint; terminal rows never hold the slot.

        ``path_key`` must be a normalized form (``os.path.normcase(
        os.path.abspath(...))``) — the payload carries it under
        ``$.path_key`` so producers using different path spellings (relative
        vs resolved) still dedupe.

        Returns the new job id, or ``None`` when an equivalent non-terminal
        job already exists (suppressed — not an error).
        """
        if not self._shape.supports_enqueue:
            raise ValueError(
                f"JobLease.enqueue_deduped: table {self._table!r} has no "
                "payload_json column; rows there are enqueued by their "
                "own typed store"
            )
        with self._write_txn() as owned:
            cur = self._conn.execute(
                """
                INSERT INTO jobs (queue, payload_json)
                SELECT ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM jobs
                    WHERE queue = ?
                      AND status IN ('pending', 'running')
                      AND json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.path_key') = ?
                )
                """,
                (queue, json.dumps(payload), queue, path_key),
            )
            job_id = int(cur.lastrowid) if cur.rowcount > 0 else None
            del owned
        return job_id

    def claim(self, queue: str, worker_id: str) -> Optional[sqlite3.Row]:
        """Atomically claim the oldest claimable pending row of ``queue``.

        Returns the claimed row (``status='running'``, this ``worker_id``,
        generation bumped, heartbeat fresh) or ``None`` when nothing is
        claimable. Never returns a row another worker holds: the single
        statement only flips a still-``pending`` row.
        """
        run_after_clause = (
            "  AND (run_after IS NULL OR run_after <= CURRENT_TIMESTAMP)\n"
            if self._shape.has_run_after
            else ""
        )
        sql = f"""
                UPDATE {self._table}
                SET status = 'running',
                    worker_id = ?,
                    lease_generation = lease_generation + 1,
                    attempts = attempts + 1,
                    started_at = {self._claim_started_at},
                    heartbeat_at = CURRENT_TIMESTAMP{self._shape.claim_progress_reset}
                WHERE id = (
                    SELECT id FROM {self._table}
                    WHERE {self._shape.queue_column} = ?
                      AND status = 'pending'
{run_after_clause}                    ORDER BY {self._claim_order}
                    LIMIT 1
                )
                AND status = 'pending'
                RETURNING *
                """  # nosec B608 - fragments are closed allowlist values
        with self._write_txn():
            cur = self._conn.execute(sql, (worker_id, queue))
            row = cur.fetchone()
        return row

    def attempts_of(self, job_id: int) -> Optional[int]:
        """Read a row's durable attempt counter (``None`` if the row is gone)."""
        row = self._conn.execute(
            f"SELECT attempts FROM {self._table} WHERE id = ?",  # nosec B608 - table is an allowlist value
            (job_id,),
        ).fetchone()
        return int(row[0]) if row is not None else None

    def heartbeat(self, job_id: int, worker_id: str) -> bool:
        """Renew the lease if (and only if) ``worker_id`` still holds it."""
        with self._write_txn():
            cur = self._conn.execute(
                f"UPDATE {self._table} SET heartbeat_at = CURRENT_TIMESTAMP "  # nosec B608 - table is an allowlist value
                "WHERE id = ? AND worker_id = ? AND status = 'running'",
                (job_id, worker_id),
            )
            renewed = cur.rowcount > 0
        return renewed

    def complete(
        self,
        job_id: int,
        worker_id: str,
        result: Optional[dict[str, Any]] = None,
        *,
        lease_generation: Optional[int] = None,
    ) -> bool:
        """Fenced terminal success; ``False`` (and no mutation) when the
        lease was lost or already settled.

        When ``lease_generation`` is set, the UPDATE also checks the claim
        generation so a stale same-worker claim cannot settle a successor.
        """
        payload = json.dumps(result if result is not None else {})
        with self._write_txn():
            generation_clause = (
                " AND lease_generation = ?" if lease_generation is not None else ""
            )
            cur = self._conn.execute(
                f"UPDATE {self._table} SET status = 'completed', result_json = ?, "  # nosec B608 - table is an allowlist value
                "completed_at = CURRENT_TIMESTAMP, heartbeat_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND worker_id = ? AND status = 'running'"
                + generation_clause,
                (payload, job_id, worker_id)
                if lease_generation is None
                else (payload, job_id, worker_id, lease_generation),
            )
            done = cur.rowcount > 0
        return done

    def fail(
        self,
        job_id: int,
        worker_id: str,
        error: str,
        *,
        result: Optional[dict] = None,
        lease_generation: Optional[int] = None,
    ) -> bool:
        """Fenced terminal failure; ``False`` (and no mutation) when the
        lease was lost or already settled.

        Issue #819: ``result`` optionally persists the job's composed
        ``processed/failed/details`` payload into ``result_json`` so a
        terminally failed lease reindex job exposes the same operator
        diagnostics the legacy settlement table records. When ``result`` is
        None (every other caller — ingest, wiki, kms, draft) the UPDATE is
        byte-identical to the historical statement and the column keeps its
        default.
        """
        with self._write_txn():
            generation_clause = (
                " AND lease_generation = ?" if lease_generation is not None else ""
            )
            if result is not None:
                cur = self._conn.execute(
                    f"UPDATE {self._table} SET status = 'failed', "  # nosec B608 - allowlist fragments only
                    f"{self._shape.error_set} result_json = ?, "
                    "completed_at = CURRENT_TIMESTAMP, heartbeat_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND worker_id = ? AND status = 'running'"
                    + generation_clause,
                    (error, json.dumps(result), job_id, worker_id)
                    if lease_generation is None
                    else (error, json.dumps(result), job_id, worker_id, lease_generation),
                )
            else:
                cur = self._conn.execute(
                    f"UPDATE {self._table} SET status = 'failed', {self._shape.error_set} "  # nosec B608 - allowlist fragments only
                    "completed_at = CURRENT_TIMESTAMP, heartbeat_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND worker_id = ? AND status = 'running'"
                    + generation_clause,
                    (error, job_id, worker_id)
                    if lease_generation is None
                    else (error, job_id, worker_id, lease_generation),
                )
            done = cur.rowcount > 0
        return done

    def cancel(
        self,
        job_id: int,
        worker_id: str,
        reason: str = "cancelled",
        *,
        lease_generation: Optional[int] = None,
    ) -> bool:
        """Fenced terminal cancellation (issue #783); ``False`` (and no
        mutation) when the lease was lost or already settled. Mirrors
        ``fail`` but lands ``status='cancelled'`` — a cancelled ingest must
        never be requeued by the retry scheduler."""
        with self._write_txn():
            generation_clause = (
                " AND lease_generation = ?" if lease_generation is not None else ""
            )
            cur = self._conn.execute(
                f"UPDATE {self._table} SET status = 'cancelled', {self._shape.error_set} "  # nosec B608 - allowlist fragments only
                "completed_at = CURRENT_TIMESTAMP, heartbeat_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND worker_id = ? AND status = 'running'"
                + generation_clause,
                (reason, job_id, worker_id)
                if lease_generation is None
                else (reason, job_id, worker_id, lease_generation),
            )
            done = cur.rowcount > 0
        return done

    def requeue(
        self,
        job_id: int,
        worker_id: str,
        delay_seconds: Optional[float] = None,
        error: Optional[str] = None,
        *,
        lease_generation: Optional[int] = None,
    ) -> bool:
        """Fenced retryable-failure requeue: back to ``pending`` with the
        attempts ledger intact. ``delay_seconds`` gates the next claim via
        ``run_after``, computed by SQLite's own clock so the stored format
        matches the claim filter's ``CURRENT_TIMESTAMP`` comparison (a Python
        ISO string with 'T'/timezone would never compare <= CURRENT_TIMESTAMP).
        """
        if delay_seconds is not None and not self._shape.has_run_after:
            raise ValueError(
                f"JobLease.requeue: table {self._table!r} has no run_after "
                "column; requeue it without a delay and let its own store "
                "record retry state"
            )
        offset = (
            f"+{float(delay_seconds)} seconds"
            if delay_seconds is not None
            else None
        )
        run_after_set = (
            "run_after = CASE WHEN ? IS NULL THEN NULL "
            "ELSE datetime('now', ?) END, "
            if self._shape.has_run_after
            else ""
        )
        with self._write_txn():
            generation_clause = (
                " AND lease_generation = ?" if lease_generation is not None else ""
            )
            base_params = (
                (error, offset, offset, job_id, worker_id)
                if self._shape.has_run_after
                else (error, job_id, worker_id)
            )
            cur = self._conn.execute(
                f"UPDATE {self._table} SET status = 'pending', worker_id = NULL, "  # nosec B608 - allowlist fragments only
                f"{self._shape.error_set} "
                f"{run_after_set}"
                "heartbeat_at = NULL "
                "WHERE id = ? AND worker_id = ? AND status = 'running'"
                + generation_clause,
                base_params
                if lease_generation is None
                else base_params + (lease_generation,),
            )
            requeued = cur.rowcount > 0
        return requeued

    def release(
        self,
        job_id: int,
        worker_id: str,
        *,
        lease_generation: Optional[int] = None,
    ) -> bool:
        """Fenced graceful-shutdown release: give the job up immediately
        (back to ``pending``) instead of waiting out the reclaim timeout.

        The attempt this claim burned is refunded (issue #702 / P02-SK2-11):
        a graceful handback is not a failure, so it must not consume durable
        retry budget. Genuine failures settle through ``requeue``/``fail``,
        which keep ``attempts`` by design.
        """
        with self._write_txn():
            generation_clause = (
                " AND lease_generation = ?" if lease_generation is not None else ""
            )
            cur = self._conn.execute(
                f"UPDATE {self._table} SET status = 'pending', worker_id = NULL, "  # nosec B608 - table is an allowlist value
                "lease_generation = lease_generation + 1, "
                "attempts = MAX(attempts - 1, 0), heartbeat_at = NULL "
                "WHERE id = ? AND worker_id = ? AND status = 'running'"
                + generation_clause,
                (job_id, worker_id)
                if lease_generation is None
                else (job_id, worker_id, lease_generation),
            )
            released = cur.rowcount > 0
        return released

    def reclaim_expired(self, queue: Optional[str] = None) -> int:
        """Janitor pass: settle every expired lease in scope.

        Rows whose ``heartbeat_at`` is older than the reclaim timeout go back
        to ``pending`` (generation bumped, worker cleared) — or terminally to
        ``failed`` when this lease was constructed with ``max_attempts`` and
        the row is at/over the cap. Returns the number of rows settled.

        Issue #1010: when constructed with ``stall_timeout_seconds`` on a
        shape carrying the progress watermark, a ``running`` row whose
        ``progress_at`` is older than the stall budget is ALSO settled —
        a live-but-wedged worker (fresh heartbeat, zero per-file progress)
        can no longer hold its lease forever.
        """
        cutoff = f"-{self._reclaim_timeout_seconds} seconds"
        stall_armed = (
            self._stall_timeout_seconds is not None and self._shape.stall_arm
        )
        stall_cutoff = (
            f"-{self._stall_timeout_seconds} seconds" if stall_armed else None
        )
        params = [
            self._max_attempts,
            self._max_attempts,
            self._max_attempts,
            self._max_attempts,
            self._max_attempts,
            self._max_attempts,
            queue,
            cutoff,
        ]
        if stall_cutoff is not None:
            params.append(stall_cutoff)
        sql = _reclaim_sql(
            self._shape,
            self._table,
            stall_arm=_STALL_ARM_FRAGMENT if stall_armed else "",
        )
        with self._write_txn():
            cur = self._conn.execute(sql, params)
            settled = cur.rowcount
        if settled:
            logger.debug(
                "JobLease: reclaimed %d expired lease(s)%s",
                settled,
                f" in {self._shape.queue_column} {queue}" if queue else "",
            )
        return settled
