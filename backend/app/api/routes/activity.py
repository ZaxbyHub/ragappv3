"""Vault-scoped activity endpoint (issues #1157 / #1158, audit 2026-11-15).

One read answers "what is happening on the vaults I can read" across every
background-job family — the aggregate the Activity tray previously had to
assemble from per-family, per-vault fan-out polling (one 8s tick cost
``2..6 + 2*V + 1 + D + (0|1)`` requests; the tray's polling-budget contract
needs a single request per tick).

Each family window holds at most ``limit`` rows: the LIVE arm
(pending/running) is answered first and the terminal arm fills the
REMAINDER of the window, so live jobs can never be evicted by terminal
history and the per-family bound is exact (r1-critic F-002).

Family sources mirror each family's own readers (lease switches, feature
gates, and the legacy ``interrupted`` → ``failed`` reindex normalization):

- ``ingest``     — ``files`` rows in the two live statuses, with the phase
                   columns the tray renders.
- ``wiki``       — ``jobs`` queue 'wiki' when the lease is on, else
                   ``wiki_compile_jobs``; omitted entirely while the wiki
                   subsystem is disabled (a disabled family contributes zero
                   rows — it never errors the aggregate).
- ``kms``        — the same shape with queue 'kms' / ``kms_compile_jobs``
                   and the KMS master switch.
- ``reindex``    — admins only (issue #1039 kept this family behind the
                   admin gate; the server now does that scoping), including
                   NULL-vault global rows.
- ``draft-room`` — the caller's OWN drafts only (``drafts.created_by``), the
                   same owner boundary the draft-room routes enforce, for
                   every role.

Change token: a SHA-256 digest over the exact bounded per-family row
windows this response would carry (canonical JSON, response order).
``changed=false`` therefore means "the snapshot you can see is
byte-identical" — precise for inserts, status transitions, draft stage
moves, ingest phase/progress moves, title/error edits, and removals, with
every query LIMIT-bounded. Cost note (r1-critic F-003): each family window
is index-assisted on the ``jobs`` queue+status prefix, but the member
vault filter rides ``json_extract(payload_json, '$.vault_id')``, which no
index covers, so the terminal arm's ordering scan grows linearly with the
family queue's accumulated history. The one-request-per-tick design trades
that growth for eliminating the old per-vault fan-out; a terminal-history
retention janitor on the ``jobs`` table is the systemic fix (out of scope
here).
Documented limitations: mutations entirely outside the visible window of an
old snapshot (e.g. a beyond-``limit``-deep historical row's deletion) do
not move the token, and a lease-branch flip can change row representations
(and thus the token) without a semantic change. No per-user salt:
identical visible data intentionally yields identical tokens across roles
(r2 probe: the digest is recomputable from the caller's own response body,
so it discloses nothing the body does not).

The route follows the repo's read-route conventions: no CSRF guard (GET
only) and no rate limit (the tray polls it; ``GET /documents/reindex/jobs``
set the unlimited-read precedent). Every SQL statement below is complete
static text — the vault set is bound as one JSON array consumed through
``json_each(?)`` — so there is no assembled SQL for bandit B608 to flag.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.deps import get_current_active_user, get_db, get_user_accessible_vault_ids
from app.config import settings
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.services.job_lease import ensure_jobs_schema, redact_legacy_error_text

router = APIRouter(prefix="/activity", tags=["activity"])

JobFamily = Literal["ingest", "wiki", "kms", "draft-room", "reindex"]


class ActivityJobResponse(BaseModel):
    """One job row, whatever the family. Family-specific fields are None
    outside their family; ``vault_id`` is None only for admin-visible global
    reindex rows; ``progress_percent`` is a float (SQLite REAL)."""

    family: JobFamily
    id: int
    vault_id: Optional[int] = None
    status: str
    title: str
    created_at: Optional[str] = None
    completed_at: Optional[str] = None
    draft_id: Optional[int] = None
    file_id: Optional[str] = None
    active_stage: Optional[str] = None
    phase: Optional[str] = None
    phase_message: Optional[str] = None
    progress_percent: Optional[float] = None
    processed_units: Optional[int] = None
    total_units: Optional[int] = None
    unit_label: Optional[str] = None
    error: Optional[str] = None
    upload_group_key: Optional[str] = None
    upload_group: Optional[dict[str, Any]] = None
    attempt_number: Optional[int] = None
    attempt_origin: Optional[str] = None
    original_filename: Optional[str] = None
    lease_started_at: Optional[str] = None
    next_retry_at: Optional[str] = None
    retry_ready_now: bool = False
    attempts: Optional[list[dict[str, Any]]] = None
    attempts_partial: Optional[bool] = None
    historical_upload: Optional[bool] = None
    compile: Optional[dict[str, Any]] = None


class ActivityJobsResponse(BaseModel):
    jobs: list[ActivityJobResponse]
    change_token: str
    changed: bool
    upload_history: list[ActivityJobResponse] = Field(default_factory=list)


# --- static SQL ------------------------------------------------------------
#
# Vault membership is ``IN (SELECT CAST(value AS INTEGER) FROM json_each(?))``
# with the caller's vault ids bound as one JSON array parameter; admins (all
# vaults) use the *_ALL variants that omit the membership clause entirely.

# Live-first windows (4.5 review F2): the LIVE arm (pending/running) can
# never be evicted by terminal history; the TERMINAL arm is the newest-N
# history. Live rows are bounded too (a pathological backlog must not be
# unbounded), but independently of the terminal cap.
_JOBS_WIKI_LIVE_ALL = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'wiki' AND status IN ('pending', 'running')
ORDER BY id DESC
LIMIT ?
"""
_JOBS_WIKI_LIVE_VAULT = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'wiki' AND status IN ('pending', 'running')
  AND CASE WHEN json_valid(payload_json)
       THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
       ELSE NULL END IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
_JOBS_WIKI_TERMINAL_ALL = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'wiki' AND status IN ('completed', 'failed', 'cancelled')
ORDER BY id DESC
LIMIT ?
"""
_JOBS_WIKI_TERMINAL_VAULT = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'wiki' AND status IN ('completed', 'failed', 'cancelled')
  AND CASE WHEN json_valid(payload_json)
       THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
       ELSE NULL END IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
_JOBS_KMS_LIVE_ALL = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'kms' AND status IN ('pending', 'running')
ORDER BY id DESC
LIMIT ?
"""
_JOBS_KMS_LIVE_VAULT = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'kms' AND status IN ('pending', 'running')
  AND CASE WHEN json_valid(payload_json)
       THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
       ELSE NULL END IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
_JOBS_KMS_TERMINAL_ALL = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'kms' AND status IN ('completed', 'failed', 'cancelled')
ORDER BY id DESC
LIMIT ?
"""
_JOBS_KMS_TERMINAL_VAULT = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'kms' AND status IN ('completed', 'failed', 'cancelled')
  AND CASE WHEN json_valid(payload_json)
       THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
       ELSE NULL END IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
_WIKI_LEGACY_LIVE_ALL = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM wiki_compile_jobs
WHERE status IN ('pending', 'running')
ORDER BY id DESC
LIMIT ?
"""
_WIKI_LEGACY_LIVE_VAULT = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM wiki_compile_jobs
WHERE status IN ('pending', 'running')
  AND vault_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
_WIKI_LEGACY_TERMINAL_ALL = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM wiki_compile_jobs
WHERE status IN ('completed', 'failed', 'cancelled')
ORDER BY id DESC
LIMIT ?
"""
_WIKI_LEGACY_TERMINAL_VAULT = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM wiki_compile_jobs
WHERE status IN ('completed', 'failed', 'cancelled')
  AND vault_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
_KMS_LEGACY_LIVE_ALL = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM kms_compile_jobs
WHERE status IN ('pending', 'running')
ORDER BY id DESC
LIMIT ?
"""
_KMS_LEGACY_LIVE_VAULT = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM kms_compile_jobs
WHERE status IN ('pending', 'running')
  AND vault_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
_KMS_LEGACY_TERMINAL_ALL = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM kms_compile_jobs
WHERE status IN ('completed', 'failed', 'cancelled')
ORDER BY id DESC
LIMIT ?
"""
_KMS_LEGACY_TERMINAL_VAULT = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM kms_compile_jobs
WHERE status IN ('completed', 'failed', 'cancelled')
  AND vault_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY id DESC
LIMIT ?
"""
# NULL-vault global rows are all-vault by definition: visible to the admins
# who can trigger them, invisible to members (issue #1039 posture) — and the
# family is fetched for admins only, so these variants need no membership
# clause at all (every row, NULL-vault or not). The legacy `interrupted`
# terminal maps to `failed` in BOTH branches, exactly as the reindex list
# route does (documents.py).
_REINDEX_UNIFIED_LIVE_ADMIN = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       status, error, created_at, completed_at
FROM jobs
WHERE queue = 'reindex' AND status IN ('pending', 'running')
ORDER BY id DESC
LIMIT ?
"""
_REINDEX_UNIFIED_TERMINAL_ADMIN = """
SELECT id,
       CASE WHEN json_valid(payload_json)
            THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
            ELSE NULL END AS vault_id,
       CASE WHEN status = 'interrupted' THEN 'failed' ELSE status END AS status,
       error, created_at, completed_at
FROM jobs
WHERE queue = 'reindex'
  AND status IN ('completed', 'failed', 'cancelled', 'interrupted')
ORDER BY id DESC
LIMIT ?
"""
_REINDEX_LEGACY_LIVE_ADMIN = """
SELECT id, vault_id, status, error, created_at, completed_at
FROM document_reindex_jobs
WHERE status IN ('pending', 'running')
ORDER BY id DESC
LIMIT ?
"""
_REINDEX_LEGACY_TERMINAL_ADMIN = """
SELECT id, vault_id,
       CASE WHEN status = 'interrupted' THEN 'failed' ELSE status END AS status,
       error, created_at, completed_at
FROM document_reindex_jobs
WHERE status IN ('completed', 'failed', 'cancelled', 'interrupted')
ORDER BY id DESC
LIMIT ?
"""
# Processing rows rank ahead of pending (r2-critic F-007): a bulk upload's
# oldest rows are the ones already showing progress, and pure created_at
# ordering would let 50 newer pending rows push every processing row out of
# the combined window.
_INGEST_ALL = """
SELECT id, vault_id, file_name, status, phase, phase_message,
       progress_percent, processed_units, total_units, unit_label, created_at
FROM files
WHERE status IN ('pending', 'processing')
ORDER BY CASE WHEN status = 'processing' THEN 0 ELSE 1 END,
         created_at DESC, id DESC
LIMIT ?
"""
_INGEST_VAULT = """
SELECT id, vault_id, file_name, status, phase, phase_message,
       progress_percent, processed_units, total_units, unit_label, created_at
FROM files
WHERE status IN ('pending', 'processing')
  AND vault_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY CASE WHEN status = 'processing' THEN 0 ELSE 1 END,
         created_at DESC, id DESC
LIMIT ?
"""
_DRAFT_OWN_LIVE_ALL = """
SELECT j.id, j.vault_id, j.status, j.active_stage, j.created_at, j.completed_at,
       j.draft_id, d.title AS draft_title
FROM draft_jobs j JOIN drafts d ON d.id = j.draft_id
WHERE d.created_by = ? AND j.status IN ('pending', 'running')
ORDER BY j.id DESC
LIMIT ?
"""
_DRAFT_OWN_LIVE_VAULT = """
SELECT j.id, j.vault_id, j.status, j.active_stage, j.created_at, j.completed_at,
       j.draft_id, d.title AS draft_title
FROM draft_jobs j JOIN drafts d ON d.id = j.draft_id
WHERE d.created_by = ? AND j.status IN ('pending', 'running')
  AND j.vault_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY j.id DESC
LIMIT ?
"""
_DRAFT_OWN_TERMINAL_ALL = """
SELECT j.id, j.vault_id, j.status, j.active_stage, j.created_at, j.completed_at,
       j.draft_id, d.title AS draft_title
FROM draft_jobs j JOIN drafts d ON d.id = j.draft_id
WHERE d.created_by = ? AND j.status IN ('completed', 'failed', 'cancelled')
ORDER BY j.id DESC
LIMIT ?
"""
_DRAFT_OWN_TERMINAL_VAULT = """
SELECT j.id, j.vault_id, j.status, j.active_stage, j.created_at, j.completed_at,
       j.draft_id, d.title AS draft_title
FROM draft_jobs j JOIN drafts d ON d.id = j.draft_id
WHERE d.created_by = ? AND j.status IN ('completed', 'failed', 'cancelled')
  AND j.vault_id IN (SELECT CAST(value AS INTEGER) FROM json_each(?))
ORDER BY j.id DESC
LIMIT ?
"""


def _canonical_token(windows: dict[str, list[dict[str, Any]]]) -> str:
    payload = json.dumps(windows, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ingest_compile_outcome(
    db: sqlite3.Connection,
    family: Literal["wiki", "kms"],
    file_id: int,
    vault_id: int,
    after: str,
    compile_lease: bool,
) -> dict[str, str | None]:
    trigger = f"file:{file_id}"
    article_path = "$.page.id" if family == "wiki" else "$.entry_id"
    if compile_lease:
        query = """
            SELECT status, json_extract(CASE WHEN json_valid(result_json)
                THEN result_json END, '$.skipped') AS skipped,
                json_extract(CASE WHEN json_valid(result_json)
                THEN result_json END, ?) AS article_id,
                json_type(CASE WHEN json_valid(result_json)
                THEN result_json END, ?) AS article_type
            FROM jobs WHERE queue=? AND json_valid(payload_json)
            AND json_extract(CASE WHEN json_valid(payload_json)
                THEN payload_json END, '$.trigger_id')=?
            AND json_extract(CASE WHEN json_valid(payload_json)
                THEN payload_json END, '$.vault_id')=? AND created_at>?
            ORDER BY id DESC LIMIT 1
        """
        args = (article_path, article_path, family, trigger, vault_id, after)
    else:
        query = (
            """
            SELECT status, json_extract(CASE WHEN json_valid(result_json)
                THEN result_json END, '$.skipped') AS skipped,
                json_extract(CASE WHEN json_valid(result_json)
                THEN result_json END, ?) AS article_id,
                json_type(CASE WHEN json_valid(result_json)
                THEN result_json END, ?) AS article_type
            FROM wiki_compile_jobs WHERE trigger_type='ingest' AND trigger_id=? AND vault_id=?
            AND created_at>? ORDER BY id DESC LIMIT 1
            """
            if family == "wiki"
            else """
            SELECT status, json_extract(CASE WHEN json_valid(result_json)
                THEN result_json END, '$.skipped') AS skipped,
                json_extract(CASE WHEN json_valid(result_json)
                THEN result_json END, ?) AS article_id,
                json_type(CASE WHEN json_valid(result_json)
                THEN result_json END, ?) AS article_type
            FROM kms_compile_jobs WHERE trigger_type='ingest' AND trigger_id=? AND vault_id=?
            AND created_at>? ORDER BY id DESC LIMIT 1
            """
        )
        args = (article_path, article_path, trigger, vault_id, after)
    try:
        job = db.execute(query, args).fetchone()
    except sqlite3.OperationalError as exc:
        if not str(exc).startswith("no such table:"):
            raise
        return {"state": "unknown", "url": None}
    if job is None:
        return {"state": "unknown", "url": None}
    if job["status"] in ("pending", "running"):
        return {"state": "waiting", "url": None}
    if job["status"] == "failed":
        return {"state": "failed", "url": None}
    if job["status"] == "cancelled":
        return {"state": "cancelled", "url": None}
    if job["skipped"] == 1:
        return {"state": "skipped", "url": None}
    article_id = job["article_id"]
    if job["article_type"] == "integer" and isinstance(article_id, int) and article_id > 0:
        if family == "wiki":
            article = db.execute(
                "SELECT p.id FROM wiki_pages p JOIN wiki_page_files a "
                "ON a.page_id=p.id AND a.vault_id=p.vault_id "
                "WHERE p.id=? AND p.vault_id=? AND a.file_id=? AND p.status<>'archived'",
                (article_id, vault_id, file_id),
            ).fetchone()
            url = f"/wiki?page={article_id}"
        else:
            article = db.execute(
                "SELECT id FROM kms_entries WHERE id=? AND vault_id=? AND file_id=? AND status<>'archived'",
                (article_id, vault_id, file_id),
            ).fetchone()
            url = f"/kms/{article_id}"
        if article is not None:
            return {"state": "available", "url": url}
    return {"state": "completed_without_article", "url": None}


def _collect_snapshot(
    db: sqlite3.Connection,
    vault_json: Optional[str],
    is_admin: bool,
    caller_id: int,
    limit: int,
    *,
    prepare_schema: bool = True,
) -> tuple[list[ActivityJobResponse], dict[str, list[dict[str, Any]]]]:
    """Collect every family window synchronously. ALWAYS executed through
    asyncio.to_thread (r1-critic F-003): the loop never waits on SQLite."""
    compile_lease = bool(getattr(settings, "wiki_kms_job_lease_enabled", False))
    reindex_lease = bool(getattr(settings, "reindex_job_lease_enabled", False))
    if prepare_schema and (compile_lease or reindex_lease):
        ensure_jobs_schema(db)

    def run(sql: str, params: tuple) -> list[sqlite3.Row]:
        return db.execute(sql, params).fetchall()

    windows: dict[str, list[dict[str, Any]]] = {}
    rows: list[ActivityJobResponse] = []

    def collect(
        family: JobFamily,
        fetched: list[sqlite3.Row],
        build,
    ) -> None:
        window: list[dict[str, Any]] = []
        for r in fetched:
            row = build(r)
            rows.append(row)
            window.append(row.model_dump())
        windows[family] = window

    def fetch_live_terminal(
        live_sql: str,
        terminal_sql: str,
        live_params: tuple,
        terminal_params: tuple,
    ) -> list[sqlite3.Row]:
        # Live-first window (4.5 review F2, remainder semantics per r1-critic
        # F-002): live rows are answered first and the terminal arm fills the
        # REMAINDER of the family window, so live rows can never be evicted by
        # terminal history and the per-family bound is exactly `limit`.
        live = run(live_sql, live_params)
        remaining = limit - len(live)
        if remaining <= 0:
            return list(live)
        # The live and terminal queries are separate autocommit snapshots: a
        # row that settles between them appears in BOTH results, so the id
        # filter below removes the duplicate (and keeps the change token
        # stable). Set hoisted once — r1-review CS-005 disposition.
        # Over-fetch by the live-row count (Stage B reviewer round): a live
        # row that settles between the two reads lands INSIDE the terminal
        # window, and filtering it after a LIMIT-remaining read would leave
        # the remainder underfilled. Fetching up to remaining + |live| newest
        # terminal rows, filtering, then slicing restores the exact bound.
        live_ids = {row["id"] for row in live}
        terminal = [
            r
            for r in run(
                terminal_sql,
                terminal_params[:-1] + (remaining + len(live_ids),),
            )
            if r["id"] not in live_ids
        ][:remaining]
        return live + terminal

    # --- ingest (the documents surface is always on) --------------------------
    ingest = run(
        _INGEST_VAULT if vault_json else _INGEST_ALL,
        (vault_json, limit) if vault_json else (limit,),
    )
    # Preserve the existing live window, then spend any remaining capacity
    # on the caller's own accepted upload/retry history.
    existing_ids = {int(row["id"]) for row in ingest}
    history_by_file: dict[int, sqlite3.Row] = {}
    has_attempts = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_ingest_attempts'"
    ).fetchone()
    has_jobs = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
    ).fetchone()
    historical_uploads: list[sqlite3.Row] = []
    history_extra: list[sqlite3.Row] = []
    history_limit = min(limit, 50)
    if has_attempts:
        own_query = """
            SELECT a.attempt_number, a.origin, a.created_at, a.job_id, a.file_id,
                   source.id AS source_attempt_id, source.original_filename, source.batch_id,
                   f.vault_id, f.file_name, f.status, f.phase, f.phase_message,
                   f.progress_percent, f.processed_units, f.total_units, f.unit_label
            FROM files f
            JOIN file_ingest_attempts a ON a.file_id = f.id AND a.vault_id = f.vault_id
            JOIN file_ingest_attempts source ON source.id = COALESCE(
                (SELECT MAX(u.id) FROM file_ingest_attempts u
                 WHERE u.file_id = f.id AND u.vault_id = f.vault_id AND u.origin = 'upload'),
                a.id)
            WHERE source.actor_id = ?
              AND (? = 0 OR f.status NOT IN ('pending', 'processing'))
              AND (? IS NULL OR f.vault_id IN
                   (SELECT CAST(value AS INTEGER) FROM json_each(?)))
              AND a.id = (SELECT MAX(b.id) FROM file_ingest_attempts b
                          WHERE b.file_id = f.id AND b.vault_id = f.vault_id)
            ORDER BY a.id DESC LIMIT ?
        """
        own = db.execute(own_query, (str(caller_id), 0, vault_json, vault_json, limit)).fetchall()
        terminal = db.execute(own_query, (str(caller_id), 1, vault_json, vault_json, limit + history_limit)).fetchall()
        history_by_file = {int(row["file_id"]): row for row in [*own, *terminal]}
        for row in terminal:
            file_id = int(row["file_id"])
            if file_id in existing_ids:
                continue
            if len(ingest) < limit:
                ingest.append(row)
                existing_ids.add(file_id)
            elif len(history_extra) < history_limit:
                history_extra.append(row)
                existing_ids.add(file_id)
            else:
                break

        remaining_history = limit - len(ingest) + history_limit - len(history_extra)
        if remaining_history > 0:
            historical_uploads = db.execute(
                """
                SELECT a.*, a.original_filename AS file_name,
                       COALESCE(outcome.settled_status, 'unknown') AS status,
                       outcome.id AS final_attempt_id,
                       outcome.attempt_number AS final_attempt_number,
                       outcome.origin AS final_attempt_origin
                FROM file_ingest_attempts a
                JOIN files f ON f.id=a.file_id AND f.vault_id=a.vault_id
                JOIN file_ingest_attempts outcome ON outcome.id = (
                    SELECT MAX(y.id) FROM file_ingest_attempts y
                    WHERE y.file_id=a.file_id AND y.vault_id=a.vault_id AND y.id>=a.id
                    AND y.id < (
                        SELECT MIN(n.id) FROM file_ingest_attempts n
                        WHERE n.file_id=a.file_id AND n.vault_id=a.vault_id
                          AND n.origin='upload' AND n.id>a.id
                    )
                )
                WHERE a.actor_id=? AND a.origin='upload' AND a.batch_id IS NOT NULL
                  AND (? IS NULL OR a.vault_id IN
                    (SELECT CAST(value AS INTEGER) FROM json_each(?)))
                  AND a.id < (SELECT MAX(n.id) FROM file_ingest_attempts n
                    WHERE n.file_id=a.file_id AND n.vault_id=a.vault_id AND n.origin='upload')
                  AND a.id = (SELECT MAX(b.id) FROM file_ingest_attempts b
                    WHERE b.file_id=a.file_id AND b.vault_id=a.vault_id
                      AND b.actor_id=a.actor_id AND b.batch_id=a.batch_id AND b.origin='upload')
                ORDER BY a.id DESC LIMIT ?
                """,
                (str(caller_id), vault_json, vault_json, remaining_history),
            ).fetchall()

    visible_groups: dict[tuple[int, str], int] = {}
    group_totals: dict[tuple[int, str], sqlite3.Row] = {}
    for file_id in existing_ids:
        history = history_by_file.get(file_id)
        if history is not None and history["batch_id"] is not None:
            key = (history["vault_id"], history["batch_id"])
            visible_groups[key] = visible_groups.get(key, 0) + 1

    for historical in historical_uploads:
        key = (historical["vault_id"], historical["batch_id"])
        visible_groups[key] = visible_groups.get(key, 0) + 1

    def add_upload_group(result: ActivityJobResponse, vault_id: int, batch_id: str) -> None:
        key = (vault_id, batch_id)
        result.upload_group_key = hashlib.sha256(f"{vault_id}:{caller_id}:{batch_id}".encode()).hexdigest()
        if key not in group_totals:
            group_totals[key] = db.execute(
                """
                WITH members AS (
                    SELECT a.file_id,
                        CASE WHEN a.id = (SELECT MAX(b.id) FROM file_ingest_attempts b
                            WHERE b.file_id=a.file_id AND b.vault_id=a.vault_id AND b.origin='upload')
                        THEN f.status ELSE (
                            SELECT y.settled_status FROM file_ingest_attempts y
                            WHERE y.file_id=a.file_id AND y.vault_id=a.vault_id AND y.id>=a.id
                            AND y.id < (
                                SELECT MIN(n.id) FROM file_ingest_attempts n
                                WHERE n.file_id=a.file_id AND n.vault_id=a.vault_id
                                  AND n.origin='upload' AND n.id>a.id
                            )
                            ORDER BY y.id DESC LIMIT 1
                        ) END AS status
                    FROM file_ingest_attempts a JOIN files f ON f.id=a.file_id AND f.vault_id=a.vault_id
                    WHERE a.vault_id=? AND a.actor_id=? AND a.batch_id=? AND a.origin='upload'
                )
                SELECT COUNT(DISTINCT file_id) AS total_count,
                       COUNT(DISTINCT CASE WHEN status IN ('error', 'failed', 'partial') THEN file_id END) AS failure_count,
                       COUNT(DISTINCT CASE WHEN status IN ('pending', 'processing') THEN file_id END) AS active_count
                FROM members
                """,
                (vault_id, str(caller_id), batch_id),
            ).fetchone()
        group = group_totals[key]
        result.upload_group = {
            "total_count": group["total_count"],
            "unresolved_failure_count": group["failure_count"],
            "active_count": group["active_count"],
            "partial": visible_groups[key] < group["total_count"],
        }

    def ingest_row(r: sqlite3.Row) -> ActivityJobResponse:
        file_id = int(r["file_id"]) if "file_id" in r.keys() else int(r["id"])
        history = history_by_file.get(file_id)
        result = ActivityJobResponse(
            family="ingest",
            id=file_id,
            vault_id=int(r["vault_id"]),
            status=r["status"],
            title=r["file_name"] or f"Document {file_id}",
            created_at=r["created_at"],
            file_id=str(file_id),
            phase=r["phase"],
            phase_message=r["phase_message"],
            progress_percent=r["progress_percent"],
            processed_units=r["processed_units"],
            total_units=r["total_units"],
            unit_label=r["unit_label"],
        )
        if history is None:
            return result
        result.attempt_number = int(history["attempt_number"])
        result.attempt_origin = history["origin"]
        result.original_filename = history["original_filename"]
        if has_jobs and history["job_id"] is not None:
            timing = db.execute(
                "SELECT status, started_at, run_after, attempts FROM jobs WHERE id=? AND queue='ingestion'",
                (history["job_id"],),
            ).fetchone()
            if timing is not None:
                if timing["status"] == "running":
                    result.lease_started_at = timing["started_at"]
                elif timing["status"] == "pending":
                    result.next_retry_at = timing["run_after"]
                    result.retry_ready_now = timing["attempts"] > 0 and timing["run_after"] is None
        if has_jobs:
            attempt_query = """
                SELECT a.attempt_number, a.origin, a.original_filename, a.created_at,
                    COALESCE(a.settled_status, CASE j.status
                        WHEN 'cancelled' THEN 'cancelled' WHEN 'failed' THEN 'error' END) AS settled_status
                FROM file_ingest_attempts a LEFT JOIN jobs j ON j.id=a.job_id AND j.queue='ingestion'
                WHERE a.file_id=? AND a.vault_id=? AND a.id>=? ORDER BY a.attempt_number DESC LIMIT 11
            """
        else:
            attempt_query = """
                SELECT attempt_number, origin, original_filename, created_at, settled_status
                FROM file_ingest_attempts WHERE file_id=? AND vault_id=? AND id>=?
                ORDER BY attempt_number DESC LIMIT 11
            """
        attempt_rows = db.execute(
            attempt_query, (file_id, history["vault_id"], history["source_attempt_id"])
        ).fetchall()
        result.attempts_partial = len(attempt_rows) > 10
        result.attempts = [
            {
                "attempt_number": row["attempt_number"],
                "origin": row["origin"],
                "original_filename": row["original_filename"],
                "started_at": row["created_at"],
                "status": row["settled_status"] or (
                    r["status"] if row["attempt_number"] == history["attempt_number"] else "unknown"
                ),
                "lease_started_at": result.lease_started_at if row["attempt_number"] == history["attempt_number"] else None,
                "next_retry_at": result.next_retry_at if row["attempt_number"] == history["attempt_number"] else None,
            }
            for row in attempt_rows[:10]
        ]
        result.compile = {}
        if settings.wiki_enabled:
            result.compile["wiki"] = _ingest_compile_outcome(
                db, "wiki", file_id, history["vault_id"], history["created_at"], compile_lease
            )
        if settings.kms_enabled:
            result.compile["kms"] = _ingest_compile_outcome(
                db, "kms", file_id, history["vault_id"], history["created_at"], compile_lease
            )
        if history["batch_id"] is not None:
            add_upload_group(result, history["vault_id"], history["batch_id"])
        return result

    collect(
        "ingest",
        ingest,
        ingest_row,
    )

    windows["upload_history"] = [ingest_row(r).model_dump() for r in history_extra]
    for historical in historical_uploads:
        attempts = db.execute(
            "SELECT attempt_number, origin, original_filename, created_at AS started_at, "
            "COALESCE(settled_status, 'unknown') AS status, NULL AS lease_started_at, NULL AS next_retry_at "
            "FROM file_ingest_attempts WHERE file_id=? AND vault_id=? AND id BETWEEN ? AND ? "
            "ORDER BY attempt_number DESC LIMIT 11",
            (historical["file_id"], historical["vault_id"], historical["id"], historical["final_attempt_id"]),
        ).fetchall()
        old = ActivityJobResponse(
            family="ingest",
            id=historical["file_id"],
            vault_id=historical["vault_id"],
            status=historical["status"],
            title=historical["original_filename"],
            created_at=historical["created_at"],
            file_id=str(historical["file_id"]),
            historical_upload=True,
            attempt_number=historical["final_attempt_number"],
            attempt_origin=historical["final_attempt_origin"],
            original_filename=historical["original_filename"],
            attempts=[dict(attempt) for attempt in attempts[:10]],
            attempts_partial=len(attempts) > 10,
        )
        add_upload_group(old, historical["vault_id"], historical["batch_id"])
        if len(windows["ingest"]) < limit:
            rows.append(old)
            windows["ingest"].append(old.model_dump())
        else:
            windows["upload_history"].append(old.model_dump())

    # --- wiki (feature gate: zero rows while disabled; never an error) --------
    if settings.wiki_enabled:
        if compile_lease:
            wiki = fetch_live_terminal(
                _JOBS_WIKI_LIVE_VAULT if vault_json else _JOBS_WIKI_LIVE_ALL,
                _JOBS_WIKI_TERMINAL_VAULT if vault_json else _JOBS_WIKI_TERMINAL_ALL,
                (vault_json, limit) if vault_json else (limit,),
                (vault_json, limit) if vault_json else (limit,),
            )
        else:
            wiki = fetch_live_terminal(
                _WIKI_LEGACY_LIVE_VAULT if vault_json else _WIKI_LEGACY_LIVE_ALL,
                _WIKI_LEGACY_TERMINAL_VAULT if vault_json else _WIKI_LEGACY_TERMINAL_ALL,
                (vault_json, limit) if vault_json else (limit,),
                (vault_json, limit) if vault_json else (limit,),
            )
        collect(
            "wiki",
            wiki,
            lambda r: ActivityJobResponse(
                family="wiki",
                id=int(r["id"]),
                vault_id=int(r["vault_id"]) if r["vault_id"] is not None else None,
                status=r["status"],
                title="Wiki compile",
                created_at=r["created_at"],
                completed_at=r["completed_at"],
                # 4.5 review F1: the family's read-time mask — pre-#951 rows
                # still carry raw str(exc) in the error column (the family
                # readers mask it at wiki_store.py/kms_store.py read time).
                error=redact_legacy_error_text(r["error"]),
            ),
        )
    else:
        windows["wiki"] = []

    # --- kms (same shape; same gate semantics) --------------------------------
    if settings.kms_enabled:
        if compile_lease:
            kms = fetch_live_terminal(
                _JOBS_KMS_LIVE_VAULT if vault_json else _JOBS_KMS_LIVE_ALL,
                _JOBS_KMS_TERMINAL_VAULT if vault_json else _JOBS_KMS_TERMINAL_ALL,
                (vault_json, limit) if vault_json else (limit,),
                (vault_json, limit) if vault_json else (limit,),
            )
        else:
            kms = fetch_live_terminal(
                _KMS_LEGACY_LIVE_VAULT if vault_json else _KMS_LEGACY_LIVE_ALL,
                _KMS_LEGACY_TERMINAL_VAULT if vault_json else _KMS_LEGACY_TERMINAL_ALL,
                (vault_json, limit) if vault_json else (limit,),
                (vault_json, limit) if vault_json else (limit,),
            )
        collect(
            "kms",
            kms,
            lambda r: ActivityJobResponse(
                family="kms",
                id=int(r["id"]),
                vault_id=int(r["vault_id"]) if r["vault_id"] is not None else None,
                status=r["status"],
                title="KMS recompile",
                created_at=r["created_at"],
                completed_at=r["completed_at"],
                # 4.5 review F1: same family read-time mask as wiki.
                error=redact_legacy_error_text(r["error"]),
            ),
        )
    else:
        windows["kms"] = []

    # --- draft-room (owner boundary for EVERY role) ---------------------------
    draft = fetch_live_terminal(
        _DRAFT_OWN_LIVE_VAULT if vault_json else _DRAFT_OWN_LIVE_ALL,
        _DRAFT_OWN_TERMINAL_VAULT if vault_json else _DRAFT_OWN_TERMINAL_ALL,
        (caller_id, vault_json, limit) if vault_json else (caller_id, limit),
        (caller_id, vault_json, limit) if vault_json else (caller_id, limit),
    )
    collect(
        "draft-room",
        draft,
        lambda r: ActivityJobResponse(
            family="draft-room",
            id=int(r["id"]),
            vault_id=int(r["vault_id"]),
            status=r["status"],
            title=r["draft_title"] or f"Draft {r['draft_id']}",
            created_at=r["created_at"],
            completed_at=r["completed_at"],
            draft_id=int(r["draft_id"]),
            active_stage=r["active_stage"],
        ),
    )

    # --- reindex (admins only, incl. NULL-vault globals) ----------------------
    if is_admin:
        reindex = fetch_live_terminal(
            _REINDEX_UNIFIED_LIVE_ADMIN if reindex_lease else _REINDEX_LEGACY_LIVE_ADMIN,
            _REINDEX_UNIFIED_TERMINAL_ADMIN
            if reindex_lease
            else _REINDEX_LEGACY_TERMINAL_ADMIN,
            (limit,),
            (limit,),
        )
        collect(
            "reindex",
            reindex,
            lambda r: ActivityJobResponse(
                family="reindex",
                id=int(r["id"]),
                vault_id=int(r["vault_id"]) if r["vault_id"] is not None else None,
                status=r["status"],
                title=(
                    f"Embedding reindex (vault {r['vault_id']})"
                    if r["vault_id"] is not None
                    else "Embedding reindex"
                ),
                created_at=r["created_at"],
                completed_at=r["completed_at"],
                error=r["error"],
            ),
        )
    else:
        windows["reindex"] = []
    return rows, windows


@router.get("/jobs", response_model=ActivityJobsResponse)
async def list_activity_jobs(
    change_token: Optional[str] = Query(
        None, description="Token from a prior response; an equal token yields an empty delta."
    ),
    limit: int = Query(50, ge=1, le=500),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
) -> ActivityJobsResponse:
    role = user.get("role", "")
    is_admin = role in ("admin", "superadmin")
    if is_admin:
        vault_json: Optional[str] = None  # admins read all vaults
    else:
        accessible = await get_user_accessible_vault_ids(user, db)
        if not accessible:
            # No readable vaults: a well-formed empty snapshot (an empty
            # window is still a window, so the token stays meaningful).
            token = _canonical_token({})
            return ActivityJobsResponse(
                jobs=[], change_token=token, changed=change_token != token
            )
        vault_json = json.dumps([int(v) for v in accessible])

    # r1-critic F-003: every statement below runs synchronously against
    # SQLite, so the whole collection is executed in one worker thread via
    # asyncio.to_thread — the event loop (chat SSE, other requests) is never
    # blocked by a poll (the repo convention: documents.py's reindex list).
    def _collect() -> tuple[list[ActivityJobResponse], dict[str, list[dict[str, Any]]]]:
        if getattr(settings, "wiki_kms_job_lease_enabled", False) or getattr(settings, "reindex_job_lease_enabled", False):
            ensure_jobs_schema(db)
        owned = not db.in_transaction
        if owned:
            db.execute("BEGIN")
        try:
            return _collect_snapshot(
                db=db,
                vault_json=vault_json,
                is_admin=is_admin,
                caller_id=int(user["id"]),
                limit=limit,
                prepare_schema=False,
            )
        finally:
            if owned and db.in_transaction:
                db.rollback()

    rows, windows = await to_thread_on_connection(db, _collect)


    token = _canonical_token(windows)
    changed = change_token != token
    return ActivityJobsResponse(
        jobs=rows if changed else [],
        upload_history=[ActivityJobResponse.model_validate(value) for value in windows["upload_history"]] if changed else [],
        change_token=token,
        changed=changed,
    )
