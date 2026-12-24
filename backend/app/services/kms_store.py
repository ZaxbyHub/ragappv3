"""
KMSStore: CRUD + FTS search for user-curated Knowledge Management entries,
plus the kms_compile_jobs queue.

All operations are vault-scoped. Slug normalization is enforced on create and
on title/slug updates; slug collisions within a vault are resolved by appending
a numeric suffix. FTS search is backed by kms_entries_fts.

The job methods mirror WikiStore's compile-job API so KMSCompileProcessor can
follow the same poll / claim / complete / fail / retry lifecycle.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from app.config import settings
from app.services.document_retrieval import superseded_file_ids_for
from app.services.fts_query import FTS_CANDIDATE_CAP, build_kms_fts_query
from app.services.job_lease import (
    ensure_jobs_schema,
    redact_legacy_error_text,
    redact_legacy_result_json,
)
from app.services.wiki_store import (
    _job_lease,
    _lease_enabled,
    normalize_slug,
)

KMS_QUEUE = "kms"

_VISIBLE_SOURCE = (
    "(e.source_type != 'document' OR e.file_id IS NULL "
    "OR e.file_id NOT IN (SELECT CAST(value AS INTEGER) FROM json_each(?)))"
)

# ---------------------------------------------------------------------------
# DTO dataclasses
# ---------------------------------------------------------------------------


@dataclass
class KMSEntry:
    id: int
    vault_id: int
    file_id: Optional[int]
    slug: str
    title: str
    body: str
    summary: str
    tags_json: str
    source_type: str
    status: str
    created_by: Optional[int]
    created_at: str
    updated_at: str
    last_compiled_at: Optional[str]
    # Issue #1002: populated (true body length) by the bounded list projection;
    # None on detail reads, which intentionally return the full body.
    body_chars: Optional[int] = None

    @property
    def tags(self) -> list:
        try:
            return json.loads(self.tags_json)
        except (json.JSONDecodeError, TypeError):
            return []


@dataclass
class KMSCompileJob:
    id: int
    vault_id: int
    trigger_type: str
    trigger_id: Optional[str]
    status: str
    error: Optional[str]
    result_json: str
    created_at: str
    started_at: Optional[str]
    completed_at: Optional[str]
    input_json: Optional[str] = None
    retry_count: int = 0


# ---------------------------------------------------------------------------
# Row -> DTO helpers
# ---------------------------------------------------------------------------


def _to_entry(row: sqlite3.Row) -> KMSEntry:
    d = dict(row)
    return KMSEntry(
        id=d["id"],
        vault_id=d["vault_id"],
        file_id=d.get("file_id"),
        slug=d["slug"],
        title=d["title"],
        body=d["body"] or "",
        summary=d["summary"] or "",
        tags_json=d.get("tags_json") or "[]",
        source_type=d["source_type"],
        status=d["status"],
        created_by=d.get("created_by"),
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        last_compiled_at=d.get("last_compiled_at"),
        body_chars=d.get("body_chars"),
    )


def _to_job(row: sqlite3.Row) -> KMSCompileJob:
    d = dict(row)
    return KMSCompileJob(
        id=d["id"],
        vault_id=d["vault_id"],
        trigger_type=d["trigger_type"],
        trigger_id=d.get("trigger_id"),
        status=d["status"],
        # Issue #953: pre-redaction rows pass through the legacy-error mask
        # so the lease-rollback read path never surfaces raw str(exc) text.
        error=redact_legacy_error_text(d.get("error")),
        # PRR-002: result_json gets the same read-time treatment for
        # pre-#958 curator error strings (clean payloads unchanged).
        result_json=redact_legacy_result_json(d.get("result_json") or "{}"),
        created_at=d["created_at"],
        started_at=d.get("started_at"),
        completed_at=d.get("completed_at"),
        input_json=d.get("input_json"),
        retry_count=d.get("retry_count") or 0,
    )


def _compile_job_from_jobs_row(row: sqlite3.Row) -> KMSCompileJob:
    """Map a unified ``jobs`` row (queue='kms') onto the unchanged DTO."""
    d = dict(row)
    # Issue #792 feedback: a payload that is unparseable, or valid JSON that
    # is not an object (scalar, array, or nested deep enough to overflow the
    # parser), degrades to the empty payload — the guard pattern the file's
    # other JSON-column reads (tags) use — so no reader of the vault's job
    # list ever raises on a stored row. The processors settle such rows
    # terminally failed at claim (vault_id is None).
    try:
        payload = json.loads(d.get("payload_json") or "{}")
    except (TypeError, ValueError, RecursionError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return KMSCompileJob(
        id=d["id"],
        vault_id=payload.get("vault_id"),
        trigger_type=payload.get("trigger_type") or "manual",
        trigger_id=payload.get("trigger_id"),
        status=d["status"],
        # Issue #953: rows written before the #951 write-time redaction
        # (and legacy rows the boot sync copies forward) still hold raw
        # str(exc) text; mask it at read time, codes pass through.
        error=redact_legacy_error_text(d.get("error")),
        # PRR-002: result_json gets the same read-time treatment for
        # pre-#958 curator error strings (clean payloads unchanged).
        result_json=redact_legacy_result_json(d.get("result_json") or "{}"),
        created_at=d["created_at"],
        started_at=d.get("started_at"),
        completed_at=d.get("completed_at"),
        input_json=payload.get("input_json"),
        retry_count=d.get("attempts") or 0,
    )


# ---------------------------------------------------------------------------
# KMSStore
# ---------------------------------------------------------------------------


class KMSStore:
    """Vault-scoped CRUD and FTS search for kms_entries + kms_compile_jobs."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row

    # -----------------------------------------------------------------------
    # Slug helpers
    # -----------------------------------------------------------------------

    def _unique_slug(self, vault_id: int, base: str, exclude_id: Optional[int] = None) -> str:
        """Return a vault-unique slug derived from ``base``.

        Appends -2, -3, … on collision. ``exclude_id`` lets an update keep its
        own slug without colliding with itself.
        """
        slug = normalize_slug(base) or "entry"
        candidate = slug
        n = 1
        while True:
            row = self._db.execute(
                "SELECT id FROM kms_entries WHERE vault_id = ? AND slug = ?",
                (vault_id, candidate),
            ).fetchone()
            if row is None or (exclude_id is not None and dict(row)["id"] == exclude_id):
                return candidate
            n += 1
            candidate = f"{slug}-{n}"

    # -----------------------------------------------------------------------
    # Entries
    # -----------------------------------------------------------------------

    def create_entry(
        self,
        vault_id: int,
        title: str,
        body: str = "",
        summary: str = "",
        tags: Optional[list] = None,
        slug: Optional[str] = None,
        file_id: Optional[int] = None,
        source_type: str = "manual",
        status: str = "draft",
        created_by: Optional[int] = None,
    ) -> KMSEntry:
        now = datetime.utcnow().isoformat()
        slug = self._unique_slug(vault_id, slug or title)
        tags_json = json.dumps(tags or [])
        cur = self._db.execute(
            """
            INSERT INTO kms_entries
                (vault_id, file_id, slug, title, body, summary, tags_json,
                 source_type, status, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (vault_id, file_id, slug, title, body, summary, tags_json,
             source_type, status, created_by, now, now),
        )
        self._db.commit()
        return self.get_entry(cur.lastrowid)  # type: ignore[return-value]

    def get_entry(self, entry_id: int) -> Optional[KMSEntry]:
        row = self._db.execute(
            "SELECT * FROM kms_entries WHERE id = ?", (entry_id,)
        ).fetchone()
        return _to_entry(row) if row else None

    def get_entry_by_file(
        self, vault_id: int, file_id: int, source_type: str = "document"
    ) -> Optional[int]:
        """Return the id of the file's entry, or None.

        Issue #1002: id-only. The sole caller (``upsert_document_entry``)
        consumes just ``existing.id`` — a full-row SELECT here materialized the
        whole (potentially multi-megabyte) body for nothing. Full-body reads
        belong to ``get_entry`` (explicit single-entry detail path).
        """
        row = self._db.execute(
            "SELECT id FROM kms_entries WHERE vault_id = ? AND file_id = ? AND source_type = ? LIMIT 1",
            (vault_id, file_id, source_type),
        ).fetchone()
        return int(row["id"]) if row else None

    def list_entries(
        self,
        vault_id: int,
        status: Optional[str] = None,
        tag: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        per_page: int = 50,
        *,
        current_only: bool = False,
    ) -> list[KMSEntry]:
        offset = (page - 1) * per_page
        hidden = superseded_file_ids_for(self._db, vault_id) if current_only else set()
        hidden_file_ids_json = json.dumps(sorted(hidden))
        params: list[Any] = []
        # Issue #1002: the list path never materializes a full body — a
        # multi-megabyte compiled spreadsheet body would otherwise ship in
        # every row of every page. The projection bounds ``body`` to a head
        # window and reports the true length via ``body_chars``; the
        # single-entry detail path (``get_entry``) still returns the full body.
        columns = (
            "id, vault_id, file_id, slug, title, "
            "substr(body, 1, 2048) AS body, length(body) AS body_chars, "
            "summary, tags_json, source_type, status, created_by, "
            "created_at, updated_at, last_compiled_at"
        )
        if search:
            ids = self._fts_entry_ids(
                search, vault_id, status=status, tag=tag, hidden_file_ids_json=hidden_file_ids_json
            )
            if not ids:
                return []
            placeholders = ",".join("?" * len(ids))
            where = f"id IN ({placeholders}) AND vault_id = ?"
            params = [*ids, vault_id]
        else:
            where = "vault_id = ?"
            params = [vault_id]
        sql = f"SELECT {columns} FROM kms_entries AS e WHERE {where}"
        if hidden:
            sql += f" AND {_VISIBLE_SOURCE}"
            params.append(hidden_file_ids_json)
        if status:
            sql += " AND status = ?"
            params.append(status)
        if tag:
            # A persisted cell may hold malformed JSON; CASE yields NULL, so it matches no tag instead of aborting; stored text stays untouched (#1416).
            # Membership test via json_each avoids LIKE false-positives.
            sql += " AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(tags_json) THEN tags_json END) WHERE value = ?)"
            params.append(tag)
        sql += " ORDER BY updated_at DESC LIMIT ? OFFSET ?"
        params += [per_page, offset]
        rows = self._db.execute(sql, params).fetchall()
        return [_to_entry(r) for r in rows]

    def count_entries(
        self,
        vault_id: int,
        status: Optional[str] = None,
        tag: Optional[str] = None,
        search: Optional[str] = None,
        *,
        current_only: bool = False,
    ) -> int:
        hidden = superseded_file_ids_for(self._db, vault_id) if current_only else set()
        hidden_file_ids_json = json.dumps(sorted(hidden))
        params: list[Any] = []
        if search:
            ids = self._fts_entry_ids(
                search, vault_id, status=status, tag=tag, hidden_file_ids_json=hidden_file_ids_json
            )
            if not ids:
                return 0
            placeholders = ",".join("?" * len(ids))
            sql = f"SELECT COUNT(*) FROM kms_entries AS e WHERE id IN ({placeholders}) AND vault_id = ?"
            params = [*ids, vault_id]
        else:
            sql = "SELECT COUNT(*) FROM kms_entries AS e WHERE vault_id = ?"
            params = [vault_id]
        if hidden:
            sql += f" AND {_VISIBLE_SOURCE}"
            params.append(hidden_file_ids_json)
        if status:
            sql += " AND status = ?"
            params.append(status)
        if tag:
            # A persisted cell may hold malformed JSON; CASE yields NULL, so it matches no tag instead of aborting; stored text stays untouched (#1416).
            sql += " AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(tags_json) THEN tags_json END) WHERE value = ?)"
            params.append(tag)
        return int(self._db.execute(sql, params).fetchone()[0])

    def update_entry(
        self, entry_id: int, vault_id: int, commit: bool = True, **kwargs: Any
    ) -> Optional[KMSEntry]:
        allowed = {"title", "body", "summary", "tags", "slug", "status", "last_compiled_at"}
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return self.get_entry(entry_id)
        if "tags" in updates:
            updates["tags_json"] = json.dumps(updates.pop("tags") or [])
        # A provided-but-blank slug must never be persisted: slug is NOT NULL and
        # an empty value would collide on the next blank-slug update. Drop it so it
        # is regenerated from the title (if also being updated) or left unchanged.
        if "slug" in updates and not str(updates["slug"] or "").strip():
            del updates["slug"]
        if "slug" in updates:
            updates["slug"] = self._unique_slug(vault_id, updates["slug"], exclude_id=entry_id)
        elif "title" in updates:
            updates["slug"] = self._unique_slug(vault_id, updates["title"], exclude_id=entry_id)
        updates["updated_at"] = datetime.utcnow().isoformat()
        assignments = [f"{field} = ?" for field in updates]
        values = list(updates.values())

        changes = []
        for field in ("title", "body", "summary"):
            if field not in updates:
                continue
            if field == "summary":
                # The API renders a stored NULL summary as an empty string.
                changes.append("COALESCE(summary, '') IS NOT COALESCE(?, '')")
            else:
                changes.append(f"{field} IS NOT ?")
            values.append(updates[field])

        if changes:
            # Compare text against the row being updated so a concurrent edit
            # cannot race a separate read of whether we should protect it.
            changed_text = " OR ".join(changes)
            assignments.append(
                "content_edited_by_user = CASE "
                f"WHEN source_type = 'document' AND ({changed_text}) THEN 1 "
                "ELSE content_edited_by_user END"
            )
        set_clause = ", ".join(assignments)
        values.extend((entry_id, vault_id))
        # The assignments use allowlisted columns and fixed SQL; all values are bound.
        cur = self._db.execute(
            f"UPDATE kms_entries SET {set_clause} WHERE id = ? AND vault_id = ?",  # nosec B608
            values,
        )
        if cur.rowcount == 0:
            # The 0-row UPDATE opened an implicit transaction on a
            # default-isolation connection; every sibling 0-row path in this
            # store rolls back before returning so the pooled connection is
            # never handed back in-transaction (issue #791).
            self._db.rollback()
            return None
        if "body" in updates:
            # SPEC section 12.6: an entry-body change invalidates Draft Room
            # evidence rows carrying this kms_entry_id. Best effort, cannot raise.
            from app.services.draft_evidence_freshness import on_kms_entry_changed

            on_kms_entry_changed(self._db, entry_id=entry_id, new_body=updates["body"])
        if commit:
            # Issue #1163: commit=False lets the review-queue batch route run
            # every item's update inside ONE transaction_context (all-or-none),
            # mirroring wiki_store's bulk pattern.
            self._db.commit()
        return self.get_entry(entry_id)

    def delete_entry(self, entry_id: int, vault_id: int) -> bool:
        cur = self._db.execute(
            "DELETE FROM kms_entries WHERE id = ? AND vault_id = ?", (entry_id, vault_id)
        )
        if cur.rowcount > 0:
            # SPEC section 12.6 (best effort, cannot raise).
            from app.services.draft_evidence_freshness import on_kms_entry_changed

            on_kms_entry_changed(self._db, entry_id=entry_id, new_body=None)
        self._db.commit()
        return cur.rowcount > 0

    def upsert_document_entry(
        self,
        vault_id: int,
        file_id: int,
        title: str,
        body: str,
        summary: str = "",
    ) -> KMSEntry:
        """Create or update the document-sourced entry for a file (idempotent).

        Used by the compile-on-ingest hook. Refreshes generated text while
        preserving user edits, status and tags. Records every compile.
        """
        now = datetime.utcnow().isoformat()
        existing_id = self.get_entry_by_file(vault_id, file_id, source_type="document")
        if existing_id is not None:
            refreshed = self._db.execute(
                """UPDATE kms_entries
                   SET title = CASE WHEN content_edited_by_user = 0 THEN ? ELSE title END,
                       body = CASE WHEN content_edited_by_user = 0 THEN ? ELSE body END,
                       summary = CASE WHEN content_edited_by_user = 0 THEN ? ELSE summary END,
                       updated_at = CASE WHEN content_edited_by_user = 0 THEN ? ELSE updated_at END,
                       last_compiled_at = ?
                   WHERE id = ?
                   RETURNING content_edited_by_user""",
                (title, body, summary, now, now, existing_id),
            ).fetchone()
            if refreshed is not None and not refreshed[0]:
                # Only a body that actually reached the entry can invalidate
                # Draft Room evidence for it (SPEC section 12.6).
                from app.services.draft_evidence_freshness import on_kms_entry_changed

                on_kms_entry_changed(self._db, entry_id=existing_id, new_body=body)
            self._db.commit()
            return self.get_entry(existing_id)  # type: ignore[return-value]
        slug = self._unique_slug(vault_id, title)
        cur = self._db.execute(
            """INSERT INTO kms_entries
               (vault_id, file_id, slug, title, body, summary, tags_json,
                source_type, status, created_by, created_at, updated_at, last_compiled_at)
               VALUES (?, ?, ?, ?, ?, ?, '[]', 'document', 'draft', NULL, ?, ?, ?)""",
            (vault_id, file_id, slug, title, body, summary, now, now, now),
        )
        self._db.commit()
        return self.get_entry(cur.lastrowid)  # type: ignore[return-value]

    def _fts_entry_ids(
        self,
        query: str,
        vault_id: int,
        *,
        status: Optional[str],
        tag: Optional[str],
        hidden_file_ids_json: str = "[]",
    ) -> list[int]:
        """Return vault-scoped, strictly AND-matched FTS ids.

        Apply vault and explicit list filters before the candidate cap.
        The list and count queries recheck filters after selecting candidates.
        """
        fts_query = build_kms_fts_query(query)
        if not fts_query:
            return []
        try:
            rows = self._db.execute(
                # Fixed source visibility predicate. All values are bound.
                "SELECT kms_entries_fts.rowid "  # nosec B608
                "FROM kms_entries_fts "
                "JOIN kms_entries e ON e.id = kms_entries_fts.rowid "
                "WHERE kms_entries_fts MATCH ? AND e.vault_id = ? "
                f"AND {_VISIBLE_SOURCE} "
                "AND (? IS NULL OR e.status = ?) "
                "AND ( "
                "? IS NULL OR EXISTS ( "
                "SELECT 1 FROM json_each( "
                "CASE WHEN json_valid(e.tags_json) THEN e.tags_json ELSE '[]' END "
                ") WHERE value = ? "
                ") "
                ") "
                "ORDER BY rank "
                "LIMIT ?",
                (
                    fts_query,
                    vault_id,
                    hidden_file_ids_json,
                    status or None,
                    status,
                    tag or None,
                    tag,
                    FTS_CANDIDATE_CAP,
                ),
            ).fetchall()
        except sqlite3.OperationalError:
            # Malformed FTS5 query (unbalanced quotes etc.) — treat as no match.
            return []
        return [r[0] for r in rows]

    # -----------------------------------------------------------------------
    # Compile Jobs (mirror WikiStore lifecycle)
    # -----------------------------------------------------------------------

    def create_job(
        self,
        vault_id: int,
        trigger_type: str,
        trigger_id: Optional[str] = None,
        input_json: Optional[Any] = None,
    ) -> KMSCompileJob:
        if _lease_enabled():
            # Stage 2 (issue #559): the unified jobs row IS the KMS compile
            # job; payload_json carries enqueue inputs, result_json stays with
            # complete_job.
            if isinstance(input_json, dict):
                input_json = json.dumps(input_json)
            job_id = _job_lease(self._db).enqueue(
                KMS_QUEUE,
                {
                    "vault_id": vault_id,
                    "trigger_type": trigger_type,
                    "trigger_id": trigger_id,
                    "input_json": input_json or "{}",
                },
            )
            row = self._db.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return _compile_job_from_jobs_row(row)
        now = datetime.utcnow().isoformat()
        if isinstance(input_json, dict):
            input_json = json.dumps(input_json)
        cur = self._db.execute(
            """INSERT INTO kms_compile_jobs (vault_id, trigger_type, trigger_id, status, input_json, created_at)
               VALUES (?, ?, ?, 'pending', ?, ?)""",
            (vault_id, trigger_type, trigger_id, input_json or "{}", now),
        )
        self._db.commit()
        row = self._db.execute(
            "SELECT * FROM kms_compile_jobs WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _to_job(row)

    def list_jobs(
        self,
        vault_id: int,
        status: Optional[str] = None,
        # Default row bound (#1157 AC3): matches the ROUTE default (50).
        # Unlike WikiStore.list_jobs (whose None means unbounded), the kms
        # store always applies LIMIT — direct callers must pass a concrete
        # int (a Route Query default or None cannot bind to `LIMIT ?`).
        limit: int = 50,
    ) -> list[KMSCompileJob]:
        if _lease_enabled():
            ensure_jobs_schema(self._db)
            sql = (
                "SELECT * FROM jobs WHERE queue = ? "
                "AND CASE WHEN json_valid(payload_json) "
                "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                "ELSE NULL END = ?"
            )
            params: list[Any] = [KMS_QUEUE, vault_id]
            if status:
                sql += " AND status = ?"
                params.append(status)
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(limit)
            rows = self._db.execute(sql, params).fetchall()
            return [_compile_job_from_jobs_row(r) for r in rows]
        if status:
            rows = self._db.execute(
                "SELECT * FROM kms_compile_jobs WHERE vault_id = ? AND status = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (vault_id, status, limit),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM kms_compile_jobs WHERE vault_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (vault_id, limit),
            ).fetchall()
        return [_to_job(r) for r in rows]

    def get_job(self, job_id: int, vault_id: int) -> Optional[KMSCompileJob]:
        if _lease_enabled():
            ensure_jobs_schema(self._db)
            row = self._db.execute(
                "SELECT * FROM jobs WHERE id = ? AND queue = ? "
                "AND CASE WHEN json_valid(payload_json) "
                "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                "ELSE NULL END = ?",
                (job_id, KMS_QUEUE, vault_id),
            ).fetchone()
            return _compile_job_from_jobs_row(row) if row else None
        row = self._db.execute(
            "SELECT * FROM kms_compile_jobs WHERE id = ? AND vault_id = ?",
            (job_id, vault_id),
        ).fetchone()
        return _to_job(row) if row else None

    def claim_next_pending_job(
        self, worker_id: str = "kms-worker"
    ) -> Optional[KMSCompileJob]:
        """Atomically claim the oldest pending job. Returns it or None.

        Lease mode (issue #559 stage 2): the shared ``JobLease``
        single-statement claim replaces this store's legacy two-statement
        ``BEGIN IMMEDIATE`` + SELECT + UPDATE — same exactly-one-claimant
        atomicity plus worker fencing, lease generation, heartbeat and
        durable attempts.
        """
        if _lease_enabled():
            row = _job_lease(self._db).claim(KMS_QUEUE, worker_id)
            return _compile_job_from_jobs_row(row) if row else None
        now = datetime.utcnow().isoformat()
        try:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT * FROM kms_compile_jobs WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            if not row:
                self._db.rollback()
                return None
            job_id = dict(row)["id"]
            self._db.execute(
                "UPDATE kms_compile_jobs SET status = 'running', started_at = ? WHERE id = ?",
                (now, job_id),
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        row = self._db.execute(
            "SELECT * FROM kms_compile_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return _to_job(row) if row else None

    def complete_job(
        self, job_id: int, result_json: Any, worker_id: Optional[str] = None
    ) -> bool:
        """Mark job completed. Returns True if the transition committed.

        Lease mode (issue #559 stage 2): fenced on the claiming worker, so a
        reclaimed (or cancelled) worker can never mutate the new owner's row;
        ``worker_id`` is required there. Legacy mode keeps the atomic
        ``status != 'cancelled'`` predicate (issue #515).
        """
        if isinstance(result_json, dict):
            result_json = json.dumps(result_json)
        if _lease_enabled():
            if worker_id is None:
                raise ValueError(
                    "complete_job requires the claiming worker_id in lease mode"
                )
            return _job_lease(self._db).complete(
                job_id, worker_id, json.loads(result_json or "{}")
            )
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            "UPDATE kms_compile_jobs SET status = 'completed', completed_at = ?, result_json = ? "
            "WHERE id = ? AND status != 'cancelled'",
            (now, result_json or "{}", job_id),
        )
        if cur.rowcount == 0:
            # No transition committed (cancelled, or the row is gone). Roll
            # back the implicit transaction Python's sqlite3 opened for the
            # 0-row UPDATE so the connection is left clean.
            self._db.rollback()
            return False
        self._db.commit()
        return True

    def fail_job(
        self, job_id: int, error: str, worker_id: Optional[str] = None
    ) -> int:
        """Record a failure and return the durable attempt count.

        Lease mode (issue #559 stage 2): requeues with exponential backoff
        below ``jobs_max_attempts`` (durable ``run_after`` claim gate), or
        settles terminally at the cap — the processor schedules nothing.
        """
        if _lease_enabled():
            if worker_id is None:
                raise ValueError(
                    "fail_job requires the claiming worker_id in lease mode"
                )
            lease = _job_lease(self._db)
            attempts = lease.attempts_of(job_id)
            if attempts is None:
                return 0
            if attempts >= max(int(settings.jobs_max_attempts), 1):
                settled = lease.fail(
                    job_id, worker_id, f"attempt_cap_exceeded: {error}"[:2000]
                )
            else:
                settled = lease.requeue(
                    job_id,
                    worker_id,
                    delay_seconds=float(2 ** max(attempts - 1, 0)),
                    error=error[:2000],
                )
            if not settled:
                # Fenced write rejected: lease lost, row not ours. Return 0
                # so the processor schedules nothing for it.
                return 0
            return attempts
        now = datetime.utcnow().isoformat()
        self._db.execute(
            """UPDATE kms_compile_jobs
               SET status = 'failed', completed_at = ?, error = ?, retry_count = retry_count + 1
               WHERE id = ? AND status != 'cancelled'""",
            (now, error[:2000], job_id),
        )
        self._db.commit()
        row = self._db.execute(
            "SELECT retry_count FROM kms_compile_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return dict(row)["retry_count"] if row else 0

    def reset_job_to_pending(self, job_id: int) -> None:
        """Reset a failed job back to pending for auto-retry by the processor.

        Guarded by ``status = 'failed'`` so the auto-retry path cannot clobber a
        job that has since been retried-then-cancelled by the user during the
        processor's backoff window (issue #276 A6-1, mirrors the wiki_store
        fix). The processor only calls this immediately after ``fail_job`` set
        status='failed', so the guard is a no-op on the intended path.
        """
        self._db.execute(
            "UPDATE kms_compile_jobs SET status = 'pending', started_at = NULL, completed_at = NULL "
            "WHERE id = ? AND status = 'failed'",
            (job_id,),
        )
        self._db.commit()

    def cancel_job(self, job_id: int, vault_id: int) -> bool:
        """Cancel a pending or running job. Returns True if cancelled.

        The ``status IN ('pending','running')`` predicate makes the
        check-and-flip atomic, so a job that already reached a terminal state
        (completed / failed / cancelled) can never be resurrected or
        double-terminalised by a late cancel (issue #515). Lease mode
        (issue #559 stage 2) keeps the same predicate against the unified
        row — external cancel stays unfenced and beats a running worker,
        whose next fenced write then fails on status.
        """
        if _lease_enabled():
            ensure_jobs_schema(self._db)
            cur = self._db.execute(
                "UPDATE jobs SET status = 'cancelled', completed_at = ? "
                "WHERE id = ? AND queue = ? "
                "AND CASE WHEN json_valid(payload_json) "
                "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                "ELSE NULL END = ? "
                "AND status IN ('pending', 'running')",
                (datetime.utcnow().isoformat(), job_id, KMS_QUEUE, vault_id),
            )
            if cur.rowcount == 0:
                self._db.rollback()
                return False
            self._db.commit()
            return True
        cur = self._db.execute(
            "UPDATE kms_compile_jobs SET status = 'cancelled', completed_at = ? "
            "WHERE id = ? AND vault_id = ? AND status IN ('pending', 'running')",
            (datetime.utcnow().isoformat(), job_id, vault_id),
        )
        if cur.rowcount == 0:
            self._db.rollback()
            return False
        self._db.commit()
        return True

    def retry_job(self, job_id: int, vault_id: int) -> Optional[KMSCompileJob]:
        """Reset a failed job to pending. Returns the updated job or None.

        The ``status = 'failed'`` predicate makes the check-and-flip atomic:
        a job that was concurrently cancelled or completed cannot be reset.
        Issue #956: an operator-initiated retry grants a full fresh attempt
        budget — ``attempts`` resets to 0 (see WikiStore.retry_job; no KMS
        retry route exists today, the store contract stays in parity).
        """
        if _lease_enabled():
            ensure_jobs_schema(self._db)
            cur = self._db.execute(
                "UPDATE jobs SET status = 'pending', error = NULL, "
                "started_at = NULL, completed_at = NULL, run_after = NULL, "
                "worker_id = NULL, lease_generation = lease_generation + 1, "
                "heartbeat_at = NULL, attempts = 0 "
                "WHERE id = ? AND queue = ? "
                "AND CASE WHEN json_valid(payload_json) "
                "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                "ELSE NULL END = ? "
                "AND status = 'failed'",
                (job_id, KMS_QUEUE, vault_id),
            )
            if cur.rowcount == 0:
                self._db.rollback()
                return None
            self._db.commit()
            row = self._db.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            return _compile_job_from_jobs_row(row) if row else None
        cur = self._db.execute(
            "UPDATE kms_compile_jobs SET status = 'pending', error = NULL, started_at = NULL, completed_at = NULL "
            "WHERE id = ? AND vault_id = ? AND status = 'failed'",
            (job_id, vault_id),
        )
        if cur.rowcount == 0:
            self._db.rollback()
            return None
        self._db.commit()
        row = self._db.execute(
            "SELECT * FROM kms_compile_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return _to_job(row) if row else None

    def reset_running_jobs(self) -> int:
        """Reset jobs stuck in 'running' to 'pending' on processor startup.

        Returns the number of jobs reset (orphans from a previous crash).
        """
        cur = self._db.execute(
            "UPDATE kms_compile_jobs SET status = 'pending', started_at = NULL WHERE status = 'running'"
        )
        self._db.commit()
        return cur.rowcount


__all__ = ["KMSEntry", "KMSCompileJob", "KMSStore"]
