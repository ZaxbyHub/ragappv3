"""
WikiStore: CRUD operations for all wiki / Knowledge Compiler tables.

All operations are vault-scoped. Slug normalization is enforced on create/update.
FTS search is backed by wiki_pages_fts, wiki_claims_fts, wiki_entities_fts.
"""

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape as _html_unescape
from typing import Any, Iterator, Optional

from app.config import settings
from app.services.document_retrieval import superseded_file_ids_for
from app.services.fts_query import FTS_CANDIDATE_CAP, build_fts_match_query
from app.services.job_lease import (
    JobLease,
    ensure_jobs_schema,
    redact_legacy_error_text,
    redact_legacy_result_json,
)
from app.services.store_utils import decode_json_string_list
from app.services.wiki_source_files import wiki_claim_visibility, wiki_page_visibility

WIKI_QUEUE = "wiki"


class WikiLintSchemaError(sqlite3.OperationalError):
    """The lint findings schema must be upgraded before writing findings."""


def _lease_enabled() -> bool:
    """Stage-2 lease switch (issue #559): env-only, process-start-stable."""
    return bool(getattr(settings, "wiki_kms_job_lease_enabled", False))


def _job_lease(conn: sqlite3.Connection) -> JobLease:
    ensure_jobs_schema(conn)
    return JobLease(
        conn,
        reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
        max_attempts=settings.jobs_max_attempts,
    )

# ---------------------------------------------------------------------------
# DTO dataclasses
# ---------------------------------------------------------------------------

@dataclass
class WikiPage:
    id: int
    vault_id: int
    slug: str
    title: str
    page_type: str
    markdown: str
    summary: str
    status: str
    confidence: float
    created_by: Optional[int]
    created_at: str
    updated_at: str
    last_compiled_at: Optional[str]
    parent_id: Optional[int] = None
    version: int = 1
    claims: list = field(default_factory=list)
    entities: list = field(default_factory=list)
    lint_findings: list = field(default_factory=list)


@dataclass
class WikiClaimSource:
    id: int
    claim_id: int
    source_kind: str
    file_id: Optional[int]
    chunk_id: Optional[str]
    memory_id: Optional[int]
    chat_message_id: Optional[int]
    source_label: Optional[str]
    quote: Optional[str]
    char_start: Optional[int]
    char_end: Optional[int]
    page_number: Optional[int]
    confidence: float
    created_at: str


@dataclass
class WikiClaim:
    id: int
    vault_id: int
    page_id: Optional[int]
    claim_text: str
    claim_type: str
    subject: Optional[str]
    predicate: Optional[str]
    object: Optional[str]
    source_type: str
    status: str
    confidence: float
    created_by: Optional[int]
    # 'deterministic' | 'llm_curator' | None.
    # None for legacy rows pre-PR-C; readers should treat None as
    # "deterministic / unknown".
    created_by_kind: Optional[str]
    created_at: str
    updated_at: str
    sources: list = field(default_factory=list)


@dataclass
class WikiEntity:
    id: int
    vault_id: int
    canonical_name: str
    entity_type: str
    aliases_json: str
    description: str
    page_id: Optional[int]
    created_at: str
    updated_at: str

    @property
    def aliases(self) -> list[str]:
        return decode_json_string_list(self.aliases_json)


@dataclass
class WikiRelation:
    id: int
    vault_id: int
    subject_entity_id: Optional[int]
    predicate: str
    object_entity_id: Optional[int]
    object_text: Optional[str]
    claim_id: Optional[int]
    confidence: float
    created_at: str


@dataclass
class WikiCompileJob:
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


@dataclass
class WikiLintFinding:
    id: int
    vault_id: int
    finding_type: str
    severity: str
    title: str
    details: str
    related_page_ids_json: str
    related_claim_ids_json: str
    status: str
    created_at: str
    updated_at: str
    # Producer provenance (issue #949 / #791): which subsystem wrote the row
    # ('linter' | 'invalidation' | 'compiler' | 'curator' — the table's CHECK
    # vocabulary). Defaulted, not required, to mirror the column's DEFAULT
    # 'linter' so hand-built instances and the reconciler's scoping stay
    # source-compatible; ``update_lint_finding`` never lets callers set it.
    origin: str = "linter"


@dataclass
class WikiPageVersion:
    id: int
    page_id: int
    vault_id: int
    title: str
    markdown: str
    summary: str
    status: str
    confidence: float
    edited_by: Optional[int]
    created_at: str


@dataclass
class WikiPageFile:
    id: int
    page_id: int
    file_id: int
    vault_id: int
    created_at: str
    # AC40 (#515): display name resolved via a LEFT JOIN onto ``files`` so the
    # UI can label attachments without a second round-trip. None when the
    # joined files row is missing (or the row was built without the join).
    filename: Optional[str] = None


@dataclass
class WikiPageLink:
    id: int
    source_page_id: int
    target_page_id: int
    vault_id: int
    link_text: Optional[str]
    created_at: str
    # AC40 (#515): source-page display fields resolved via a LEFT JOIN onto
    # ``wiki_pages`` so backlink rows carry the linking page's title/slug.
    # None when the source page was deleted or the row was built without the
    # join.
    source_title: Optional[str] = None
    source_slug: Optional[str] = None


@dataclass
class WikiActivityEntry:
    id: int
    vault_id: int
    action: str
    target_type: str
    target_id: int
    user_id: Optional[int]
    details_json: str
    created_at: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class PageList(list):
    """``list[WikiPage]`` carrying pagination metadata (AC34 / issue #515).

    Subclasses ``list`` so every existing consumer (iteration, ``len``,
    indexing, equality) is unchanged; the API route reads ``.total`` /
    ``.page`` / ``.per_page`` to expose pagination in the response envelope
    so the UI can offer a Load-more control while a vault grows past one
    page. ``total`` counts rows matching the SAME filtered WHERE clause (no
    LIMIT/OFFSET).
    """

    def __init__(
        self,
        pages: Optional[list] = None,
        *,
        total: int = 0,
        page: int = 1,
        per_page: int = 50,
    ) -> None:
        super().__init__(pages or [])
        self.total = total
        self.page = page
        self.per_page = per_page


def normalize_slug(text: str) -> str:
    """Lowercase, strip special chars, replace whitespace/underscores with hyphens."""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text


def normalize_claim_text(text: str) -> str:
    """Normalize claim text for fuzzy dedup: lowercase, strip punctuation,
    collapse whitespace. Stored in the indexed ``wiki_claims.normalized_text``
    column so near-duplicate claims can be found with a bounded indexed lookup
    instead of a full-table scan (DD-C011)."""
    normalized = re.sub(r"[^\w\s]", "", (text or "").lower().strip())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def promotion_identity_key(text: str) -> str:
    """Identity key for STATUS-LIFT decisions on matched claims (issue #1117).

    ``normalize_claim_text`` (the DD-C011 fuzzy-dedup key) strips ALL
    punctuation, so texts that differ by internal punctuation — "U.S.
    economy shrank" vs "US economy shrank" — share one normalized key.
    Promoting an existing claim on that lossy match conflates distinct
    statements. This key keeps punctuation identity-relevant everywhere
    EXCEPT sentence terminals at the very END of the claim (``!`` and
    ``?``): "Alpha is verified" ≡ "Alpha is verified!" still match (the
    #929 promotion parity pins that arm), while every other variant —
    comma/colon/hyphen/period anywhere, and terminals on INTERIOR tokens
    ("Is it? true" ≠ "Is it true") — compares distinct. Storage dedup
    keeps using ``normalize_claim_text``; only the unverified→active and
    superseded→active lifts consult this key.
    """
    return " ".join((text or "").lower().split()).rstrip("!?")


def _row_to_dict(row: sqlite3.Row) -> dict:
    return dict(row)


def _to_wiki_page(row: sqlite3.Row) -> WikiPage:
    d = _row_to_dict(row)
    return WikiPage(
        id=d["id"],
        vault_id=d["vault_id"],
        slug=d["slug"],
        title=d["title"],
        page_type=d["page_type"],
        markdown=d["markdown"],
        summary=d["summary"] or "",
        status=d["status"],
        confidence=d["confidence"] or 0.0,
        created_by=d.get("created_by"),
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        last_compiled_at=d.get("last_compiled_at"),
        parent_id=d.get("parent_id"),
        version=d.get("version") or 1,
    )


def _to_claim_source(row: sqlite3.Row) -> WikiClaimSource:
    d = _row_to_dict(row)
    return WikiClaimSource(
        id=d["id"],
        claim_id=d["claim_id"],
        source_kind=d["source_kind"],
        file_id=d.get("file_id"),
        chunk_id=d.get("chunk_id"),
        memory_id=d.get("memory_id"),
        chat_message_id=d.get("chat_message_id"),
        source_label=d.get("source_label"),
        quote=d.get("quote"),
        char_start=d.get("char_start"),
        char_end=d.get("char_end"),
        page_number=d.get("page_number"),
        confidence=d.get("confidence") or 0.0,
        created_at=d["created_at"],
    )


def _to_wiki_claim(row: sqlite3.Row) -> WikiClaim:
    d = _row_to_dict(row)
    return WikiClaim(
        id=d["id"],
        vault_id=d["vault_id"],
        page_id=d.get("page_id"),
        claim_text=d["claim_text"],
        claim_type=d.get("claim_type", "fact"),
        subject=d.get("subject"),
        predicate=d.get("predicate"),
        object=d.get("object"),
        source_type=d["source_type"],
        status=d["status"],
        confidence=d.get("confidence") or 0.0,
        created_by=d.get("created_by"),
        created_by_kind=d.get("created_by_kind"),
        created_at=d["created_at"],
        updated_at=d["updated_at"],
    )


def _to_wiki_entity(row: sqlite3.Row) -> WikiEntity:
    d = _row_to_dict(row)
    return WikiEntity(
        id=d["id"],
        vault_id=d["vault_id"],
        canonical_name=d["canonical_name"],
        entity_type=d.get("entity_type", "unknown"),
        aliases_json=d.get("aliases_json") or "[]",
        description=d.get("description") or "",
        page_id=d.get("page_id"),
        created_at=d["created_at"],
        updated_at=d["updated_at"],
    )


def _to_wiki_relation(row: sqlite3.Row) -> WikiRelation:
    d = _row_to_dict(row)
    return WikiRelation(
        id=d["id"],
        vault_id=d["vault_id"],
        subject_entity_id=d.get("subject_entity_id"),
        predicate=d["predicate"],
        object_entity_id=d.get("object_entity_id"),
        object_text=d.get("object_text"),
        claim_id=d.get("claim_id"),
        confidence=d.get("confidence") or 0.0,
        created_at=d["created_at"],
    )


def _to_compile_job(row: sqlite3.Row) -> WikiCompileJob:
    d = _row_to_dict(row)
    return WikiCompileJob(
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


def _compile_job_from_jobs_row(row: sqlite3.Row) -> WikiCompileJob:
    """Map a unified ``jobs`` row (queue='wiki') onto the unchanged DTO."""
    d = _row_to_dict(row)
    # Issue #792 feedback: a payload that is unparseable, or valid JSON that
    # is not an object (scalar, array, or nested deep enough to overflow the
    # parser), degrades to the empty payload — the guard pattern the file's
    # other JSON-column reads (aliases, lint fingerprints) use — so no reader
    # of the vault's job list ever raises on a stored row. (The complete_job
    # result_json parse is different: its input is the caller's own dict,
    # re-dumped in-process, never a stored column read.) The processors
    # settle such rows terminally failed at claim (vault_id is None).
    try:
        payload = json.loads(d.get("payload_json") or "{}")
    except (TypeError, ValueError, RecursionError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return WikiCompileJob(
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


def _to_lint_finding(row: sqlite3.Row) -> WikiLintFinding:
    d = _row_to_dict(row)
    return WikiLintFinding(
        id=d["id"],
        vault_id=d["vault_id"],
        finding_type=d["finding_type"],
        severity=d["severity"],
        title=d["title"],
        details=d.get("details") or "",
        related_page_ids_json=d.get("related_page_ids_json") or "[]",
        related_claim_ids_json=d.get("related_claim_ids_json") or "[]",
        status=d["status"],
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        origin=d["origin"],
    )


def _to_page_version(row: sqlite3.Row) -> WikiPageVersion:
    d = _row_to_dict(row)
    return WikiPageVersion(
        id=d["id"],
        page_id=d["page_id"],
        vault_id=d["vault_id"],
        title=d["title"],
        markdown=d["markdown"],
        summary=d.get("summary") or "",
        status=d["status"],
        confidence=d.get("confidence") or 0.0,
        edited_by=d.get("edited_by"),
        created_at=d["created_at"],
    )


def _to_page_file(row: sqlite3.Row) -> WikiPageFile:
    d = _row_to_dict(row)
    return WikiPageFile(
        id=d["id"],
        page_id=d["page_id"],
        file_id=d["file_id"],
        vault_id=d["vault_id"],
        created_at=d["created_at"],
        filename=d.get("filename"),
    )


def _to_page_link(row: sqlite3.Row) -> WikiPageLink:
    d = _row_to_dict(row)
    return WikiPageLink(
        id=d["id"],
        source_page_id=d["source_page_id"],
        target_page_id=d["target_page_id"],
        vault_id=d["vault_id"],
        link_text=d.get("link_text"),
        created_at=d["created_at"],
        source_title=d.get("source_title"),
        source_slug=d.get("source_slug"),
    )


def _to_activity_entry(row: sqlite3.Row) -> WikiActivityEntry:
    d = _row_to_dict(row)
    return WikiActivityEntry(
        id=d["id"],
        vault_id=d["vault_id"],
        action=d["action"],
        target_type=d["target_type"],
        target_id=d["target_id"],
        user_id=d.get("user_id"),
        details_json=d.get("details_json") or "{}",
        created_at=d["created_at"],
    )


# ---------------------------------------------------------------------------
# WikiStore
# ---------------------------------------------------------------------------

class WikiStore:
    """Vault-scoped CRUD and FTS search for all wiki tables."""

    # SEARCH-003 (#515): chunk any SQL ``IN (...)`` list fed to a store search
    # so it stays under SQLite's default 999 host-variable limit.
    _SQL_IN_CHUNK = 900

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Explicit ``BEGIN IMMEDIATE ... COMMIT/ROLLBACK`` transaction.

        WIKI-010 (#515): multi-statement persistence sequences (claim +
        sources) must commit atomically instead of relying on whatever
        write happens to come next (lint findings, a later job) to flush
        the pending inserts. BEGIN IMMEDIATE takes the write lock up
        front so the block serialises against concurrent writers.

        Precondition: the connection must not already be inside a
        transaction (every store write path commits before returning);
        SQLite would otherwise reject the nested BEGIN. On any exception
        the block rolls back and re-raises, so partial writes never
        become visible to other connections.
        """
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _require_lint_origin(self) -> None:
        columns = self._db.execute("PRAGMA table_info(wiki_lint_findings)").fetchall()
        if not columns:
            raise WikiLintSchemaError("wiki_lint_findings table is missing")
        if not any(column[1] == "origin" for column in columns):
            raise WikiLintSchemaError("wiki_lint_findings schema is missing origin")

    # -----------------------------------------------------------------------
    # Pages
    # -----------------------------------------------------------------------

    def create_page(
        self,
        vault_id: int,
        title: str,
        page_type: str,
        slug: Optional[str] = None,
        markdown: str = "",
        summary: str = "",
        status: str = "draft",
        confidence: float = 0.0,
        created_by: Optional[int] = None,
        parent_id: Optional[int] = None,
        activity_details: Optional[dict] = None,
        commit: bool = True,
    ) -> WikiPage:
        if not slug:
            slug = normalize_slug(title)
        else:
            slug = normalize_slug(slug)
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            """
            INSERT INTO wiki_pages
                (vault_id, slug, title, page_type, markdown, summary, status, confidence, created_by, parent_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (vault_id, slug, title, page_type, markdown, summary, status, confidence, created_by, parent_id, now, now),
        )
        # The page and its page_created activity row (which may carry
        # provenance, e.g. the promoted memory — issue #1168) commit together.
        self.log_activity(
            vault_id,
            "page_created",
            "page",
            cur.lastrowid,  # type: ignore[arg-type]
            user_id=created_by,
            details=activity_details,
            commit=False,
        )
        if commit:
            self._db.commit()
        page = self.get_page(cur.lastrowid)  # type: ignore[arg-type]
        if page:
            # DD-C030: resolve [[slug]] wiki-links in the new page's body so
            # backlinks exist as soon as the page is created.
            if markdown:
                self.sync_page_links(page.id, vault_id, markdown, commit=commit)
        return page  # type: ignore[return-value]

    def get_memory_promotion(self, memory_id: int) -> Optional[dict]:
        row = self._db.execute(
            "SELECT memory_id, page_id, vault_id FROM wiki_memory_promotions WHERE memory_id = ?",
            (memory_id,),
        ).fetchone()
        return dict(row) if row else None

    def _legacy_memory_promotion_pages(
        self, memory_id: int, memory_vault_id: Optional[int], *, limit: Optional[int] = None
    ) -> list:
        sql = """WITH candidates AS (
                 SELECT DISTINCT p.id, p.vault_id
                 FROM wiki_pages p JOIN wiki_activity_log a
                   ON a.target_id = p.id AND a.vault_id = p.vault_id
                 WHERE a.action = 'page_created' AND a.target_type = 'page'
                   AND json_extract(CASE WHEN json_valid(a.details_json)
                                         THEN a.details_json ELSE '{}' END,
                                    '$.source_memory_id') = ?
                   AND json_type(CASE WHEN json_valid(a.details_json)
                                      THEN a.details_json ELSE '{}' END,
                                 '$.source_memory_id') = 'integer'
                   AND (? IS NULL OR p.vault_id = ?)
                 UNION
                 SELECT DISTINCT p.id, p.vault_id
                 FROM wiki_claim_sources s JOIN wiki_claims c ON c.id = s.claim_id
                 JOIN wiki_pages p ON p.id = c.page_id AND p.vault_id = c.vault_id
                 WHERE s.memory_id = ? AND (? IS NULL OR p.vault_id = ?)
                 )
                 SELECT id, vault_id FROM candidates c
                 WHERE NOT EXISTS (
                     SELECT 1 FROM wiki_memory_promotions mp
                     WHERE mp.detached_memory_id = ? AND mp.page_id = c.id
                 )"""
        params = (memory_id, memory_vault_id, memory_vault_id,
                  memory_id, memory_vault_id, memory_vault_id, memory_id)
        if limit is not None:
            sql += " LIMIT ?"
            params += (limit,)
        return self._db.execute(sql, params).fetchall()

    def resolve_memory_promotion(
        self, memory_id: int, memory_vault_id: Optional[int], *, repair: bool = True
    ) -> tuple[Optional[dict], bool]:
        """Resolve legacy evidence under the caller's authorized transaction."""
        existing = self.get_memory_promotion(memory_id)
        if existing:
            return existing, False
        rows = self._legacy_memory_promotion_pages(memory_id, memory_vault_id, limit=2)
        if len(rows) > 1:
            return None, True
        if not rows:
            return None, False
        page_id, vault_id = rows[0][0], rows[0][1]
        if repair:
            self._db.execute(
                "INSERT INTO wiki_memory_promotions(memory_id, page_id, vault_id) VALUES (?, ?, ?)",
                (memory_id, page_id, vault_id),
            )
        return {"memory_id": memory_id, "page_id": page_id, "vault_id": vault_id}, False

    def detach_memory_promotions(
        self, memory_id: int, memory_vault_id: Optional[int], *, keep_vault_id: Optional[int] = None
    ) -> set[int]:
        """Detach source evidence and return affected vault IDs."""
        if not self._db.in_transaction:
            raise RuntimeError("promotion detachment requires a write transaction")
        candidates = {
            (page_id, vault_id)
            for page_id, vault_id in self._legacy_memory_promotion_pages(memory_id, memory_vault_id)
        }
        affected: set[int] = set()
        existing = self.get_memory_promotion(memory_id)
        if existing and existing["vault_id"] != keep_vault_id:
            affected.add(existing["vault_id"])
            if existing["page_id"] is not None:
                candidates.add((existing["page_id"], existing["vault_id"]))
            self._db.execute("DELETE FROM wiki_memory_promotions WHERE memory_id = ?", (memory_id,))
        for page_id, vault_id in candidates:
            if vault_id == keep_vault_id:
                continue
            # Suppress only this source when the memory returns to this vault.
            # Keeping the tombstone's page FK preserves the removed-source marker
            # when the memory is permanently deleted.
            self._db.execute(
                """INSERT INTO wiki_memory_promotions(detached_memory_id, page_id, vault_id)
                   VALUES (?, ?, ?) ON CONFLICT DO NOTHING""",
                (memory_id, page_id, vault_id),
            )
            affected.add(vault_id)
        return affected

    def _has_deleted_legacy_source(self, page_id: int) -> bool:
        """Detect a deleted source only when exact page provenance survives."""
        row = self._db.execute(
            """WITH retained_sources AS (
                   SELECT json_extract(
                              CASE WHEN json_valid(a.details_json) THEN a.details_json ELSE '{}' END,
                              '$.source_memory_id'
                          ) AS memory_id
                   FROM wiki_pages p
                   JOIN wiki_activity_log a ON a.vault_id = p.vault_id AND a.target_id = p.id
                   WHERE p.id = ? AND a.action = 'page_created' AND a.target_type = 'page'
                     AND json_type(CASE WHEN json_valid(a.details_json)
                                        THEN a.details_json ELSE '{}' END,
                                   '$.source_memory_id') = 'integer'
                   UNION ALL
                   SELECT s.memory_id
                   FROM wiki_pages p
                   JOIN wiki_claims c ON c.page_id = p.id AND c.vault_id = p.vault_id
                   JOIN wiki_claim_sources s ON s.claim_id = c.id
                   WHERE p.id = ? AND s.source_kind = 'memory'
               )
               SELECT 1 FROM retained_sources r
               WHERE typeof(r.memory_id) = 'integer' AND r.memory_id > 0
                 AND NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = r.memory_id)
               LIMIT 1""",
            (page_id, page_id),
        ).fetchone()
        return row is not None

    def page_source_memory_missing(self, page_id: int) -> bool:
        row = self._db.execute(
            """SELECT COUNT(*), COUNT(memory_id) FROM wiki_memory_promotions WHERE page_id = ?""",
            (page_id,),
        ).fetchone()
        if row[1] or (not row[0] and not self._has_deleted_legacy_source(page_id)):
            return False
        # A legacy source can still be live even when it has not been repaired.
        # Scope predicates match the legacy resolver and ignore stale evidence
        # for a memory already associated with a different page.
        live = self._db.execute(
            """SELECT 1
               FROM wiki_pages p
               JOIN wiki_activity_log a ON a.target_id = p.id AND a.vault_id = p.vault_id
               JOIN memories m ON m.id = json_extract(
                   CASE WHEN json_valid(a.details_json) THEN a.details_json ELSE '{}' END,
                   '$.source_memory_id')
               WHERE p.id = ? AND a.action = 'page_created' AND a.target_type = 'page'
                 AND json_type(CASE WHEN json_valid(a.details_json)
                                    THEN a.details_json ELSE '{}' END,
                               '$.source_memory_id') = 'integer'
                 AND m.scope IS NOT 'personal' AND (m.vault_id IS NULL OR m.vault_id = p.vault_id)
                 AND NOT EXISTS (
                     SELECT 1 FROM wiki_memory_promotions mp
                     WHERE (mp.memory_id = m.id AND (mp.page_id IS NULL OR mp.page_id != p.id))
                         OR (mp.detached_memory_id = m.id AND mp.page_id = p.id)
                 )
               UNION ALL
               SELECT 1
               FROM wiki_pages p JOIN wiki_claims c ON c.page_id = p.id AND c.vault_id = p.vault_id
               JOIN wiki_claim_sources s ON s.claim_id = c.id
               JOIN memories m ON m.id = s.memory_id AND s.source_kind = 'memory'
               WHERE p.id = ? AND m.scope IS NOT 'personal'
                 AND (m.vault_id IS NULL OR m.vault_id = p.vault_id)
                 AND NOT EXISTS (
                     SELECT 1 FROM wiki_memory_promotions mp
                     WHERE (mp.memory_id = m.id AND (mp.page_id IS NULL OR mp.page_id != p.id))
                         OR (mp.detached_memory_id = m.id AND mp.page_id = p.id)
                 )
               LIMIT 1""",
            (page_id, page_id),
        ).fetchone()
        return live is None

    def get_page(self, page_id: int, load_relations: bool = True) -> Optional[WikiPage]:
        row = self._db.execute(
            "SELECT * FROM wiki_pages WHERE id = ?", (page_id,)
        ).fetchone()
        if not row:
            return None
        page = _to_wiki_page(row)
        if load_relations:
            page.claims = self.list_claims(page.vault_id, page_id=page_id)
            page.entities = self.list_entities(page.vault_id, page_id=page_id)
            page.lint_findings = self.list_lint_findings(page.vault_id, page_id=page_id)
        return page

    def list_pages(
        self,
        vault_id: int,
        page_type: Optional[str] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        per_page: int = 50,
    ) -> PageList:
        """List pages for a vault, most recently updated first.

        AC34 (#515): returns a ``PageList`` — a plain list of pages plus
        ``.total`` counting every row matching the SAME WHERE clause, so the
        route can expose ``total`` for Load-more pagination.
        """
        offset = (page - 1) * per_page
        where = "vault_id = ?"
        params: list[Any] = [vault_id]
        if search:
            ids = self._fts_page_ids(vault_id, search)
            if not ids:
                return PageList([], total=0, page=page, per_page=per_page)
            placeholders = ",".join("?" * len(ids))
            where = f"id IN ({placeholders}) AND vault_id = ?"
            params = [*ids, vault_id]
        if page_type:
            where += " AND page_type = ?"
            params.append(page_type)
        if status:
            where += " AND status = ?"
            params.append(status)
        total = self._db.execute(
            f"SELECT COUNT(*) FROM wiki_pages WHERE {where}",  # nosec B608 — where is built from fixed fragments with bound params
            params,
        ).fetchone()[0]
        rows = self._db.execute(
            f"SELECT * FROM wiki_pages WHERE {where} "  # nosec B608 — see above
            f"ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            [*params, per_page, offset],
        ).fetchall()
        return PageList(
            [_to_wiki_page(r) for r in rows], total=total, page=page, per_page=per_page
        )

    def update_page(
        self,
        page_id: int,
        vault_id: int,
        expected_version: Optional[int] = None,
        edited_by: Optional[int] = None,
        commit: bool = True,
        **kwargs: Any,
    ) -> Optional[WikiPage]:
        """Update page columns; only kwargs present in ``allowed`` are written.

        AC17 (#515) null semantics: an explicitly-passed ``parent_id=None``
        CLEARS the parent (``SET parent_id = NULL``); an ABSENT ``parent_id``
        kwarg leaves it untouched. The route layer decides which is which via
        ``request.model_fields_set`` — the store cannot distinguish them
        itself because a plain ``None`` value in ``**kwargs`` is a deliberate
        "clear" instruction, not a "skip". Same for other nullable columns
        (``summary``); non-nullable columns must never be passed as None.
        """
        allowed = {"title", "page_type", "markdown", "summary", "status", "confidence", "slug", "last_compiled_at", "parent_id"}
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return self.get_page(page_id)

        # DD-C020: optimistic locking. Read current version once and reuse it for
        # both the conflict check and the bump so there is a single read point.
        row = self._db.execute(
            "SELECT version FROM wiki_pages WHERE id = ? AND vault_id = ?",
            (page_id, vault_id),
        ).fetchone()
        if not row:
            return None
        current_version = dict(row)["version"]
        if expected_version is not None and current_version != expected_version:
            raise ValueError(
                f"Version conflict: expected {expected_version}, got {current_version}"
            )

        # DD-C003: snapshot current state before updating
        self.save_version(page_id, vault_id, edited_by=edited_by, commit=False)

        if "title" in updates and "slug" not in updates:
            updates["slug"] = normalize_slug(updates["title"])
        if "slug" in updates:
            updates["slug"] = normalize_slug(updates["slug"])
        updates["updated_at"] = datetime.utcnow().isoformat()
        updates["version"] = current_version + 1
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        # F-005: pin the UPDATE to the version we read so a concurrent writer that
        # already bumped the row cannot be silently clobbered (TOCTOU). The
        # rowcount check turns a lost update into an explicit conflict.
        values = list(updates.values()) + [page_id, vault_id, current_version]
        cur = self._db.execute(
            f"UPDATE wiki_pages SET {set_clause} WHERE id = ? AND vault_id = ? AND version = ?",
            values,
        )
        if cur.rowcount == 0:
            self._db.rollback()
            raise ValueError(
                f"Version conflict: page {page_id} was modified concurrently"
            )
        self.log_activity(vault_id, "page_updated", "page", page_id, user_id=edited_by, commit=False)
        # DD-C030: if the body changed, re-resolve [[slug]] wiki-links inside this
        # same transaction so the save stays atomic.
        if "markdown" in updates:
            self.sync_page_links(page_id, vault_id, updates["markdown"], commit=False)
            # SPEC section 12.6: a page-body change invalidates every Draft Room
            # evidence row carrying this wiki_page_id. Best effort — the hook
            # cannot raise, and the Draft Room re-resolves evidence again before
            # Assemble/Ready regardless.
            from app.services.draft_evidence_freshness import on_wiki_page_changed

            on_wiki_page_changed(
                self._db, page_id=page_id, new_markdown=updates["markdown"]
            )
        if commit:
            self._db.commit()
        return self.get_page(page_id)

    def delete_page(self, page_id: int, vault_id: int, commit: bool = True) -> bool:
        cur = self._db.execute(
            "DELETE FROM wiki_pages WHERE id = ? AND vault_id = ?", (page_id, vault_id)
        )
        deleted = cur.rowcount > 0
        if deleted:
            self.log_activity(vault_id, "page_deleted", "page", page_id, commit=False)
            # SPEC section 12.6 (best effort, cannot raise).
            from app.services.draft_evidence_freshness import on_wiki_page_changed

            on_wiki_page_changed(self._db, page_id=page_id, new_markdown=None)
        if commit:
            self._db.commit()
        return deleted

    def _fts_page_ids(
        self, vault_id: int, query: str, *, hidden_file_ids: set[str] | None = None
    ) -> list[int]:
        """FTS candidate page ids for ``query`` (bm25-ranked, bounded).

        SEARCH-004 (#515): the raw query is tokenized via the shared
        ``fts_query.build_fts_match_query`` helper, so an ordinary hyphenated
        term like ``Model-X`` reaches FTS5 as ``model* x*`` instead of raw
        column-filter syntax that raises ``OperationalError``. The emitted
        tokens always match ``\\w+``, so the MATCH input is structurally safe.

        SEARCH-003 (#515): ids are rank-ordered and capped ONLY to bound the
        SQL ``IN`` list in callers; visible filtering, ordering, and the
        result cap are decided by the caller's SQL over the returned set.
        """
        fts_query = build_fts_match_query(query)
        if not fts_query:
            return []
        if hidden_file_ids:
            visible, params = wiki_page_visibility(hidden_file_ids)
            rows = self._db.execute(
                "SELECT p.id FROM wiki_pages_fts JOIN wiki_pages AS p ON p.id = wiki_pages_fts.rowid "  # nosec B608 - Fixed page visibility predicate. All values are bound.
                f"WHERE wiki_pages_fts MATCH ? AND p.vault_id = ? AND ({visible}) "
                "ORDER BY rank LIMIT ?",
                (fts_query, vault_id, *params, FTS_CANDIDATE_CAP),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT rowid FROM wiki_pages_fts WHERE wiki_pages_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (fts_query, FTS_CANDIDATE_CAP),
            ).fetchall()
        return [r[0] for r in rows]

    # -----------------------------------------------------------------------
    # Entities
    # -----------------------------------------------------------------------

    def upsert_entity(
        self,
        vault_id: int,
        canonical_name: str,
        entity_type: str = "unknown",
        aliases: Optional[list] = None,
        description: str = "",
        page_id: Optional[int] = None,
    ) -> WikiEntity:
        now = datetime.utcnow().isoformat()
        aliases_json = json.dumps(aliases or [])
        existing = self._db.execute(
            "SELECT * FROM wiki_entities WHERE vault_id = ? AND canonical_name = ?",
            (vault_id, canonical_name),
        ).fetchone()
        if existing:
            existing_entity = _to_wiki_entity(existing)
            merged_aliases = list(set(existing_entity.aliases + (aliases or [])))
            # Guard: skip aliases that collide with another entity's canonical_name
            if merged_aliases:
                placeholders = ",".join("?" for _ in merged_aliases)
                conflicts = self._db.execute(
                    f"SELECT canonical_name FROM wiki_entities WHERE vault_id = ? AND id != ? AND lower(canonical_name) IN ({placeholders})",
                    [vault_id, existing_entity.id] + [a.lower() for a in merged_aliases],
                ).fetchall()
                if conflicts:
                    conflict_names = {r[0].lower() for r in conflicts}
                    merged_aliases = [a for a in merged_aliases if a.lower() not in conflict_names]
            merged_json = json.dumps(merged_aliases)
            new_page_id = page_id if page_id is not None else existing_entity.page_id
            new_desc = description or existing_entity.description
            self._db.execute(
                """UPDATE wiki_entities SET aliases_json = ?, description = ?, page_id = ?,
                   entity_type = ?, updated_at = ? WHERE id = ?""",
                (merged_json, new_desc, new_page_id, entity_type, now, existing_entity.id),
            )
            self._db.commit()
            row = self._db.execute("SELECT * FROM wiki_entities WHERE id = ?", (existing_entity.id,)).fetchone()
        else:
            cur = self._db.execute(
                """INSERT INTO wiki_entities
                   (vault_id, canonical_name, entity_type, aliases_json, description, page_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (vault_id, canonical_name, entity_type, aliases_json, description, page_id, now, now),
            )
            self._db.commit()
            row = self._db.execute("SELECT * FROM wiki_entities WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _to_wiki_entity(row)

    def get_entity(self, entity_id: int) -> Optional[WikiEntity]:
        row = self._db.execute("SELECT * FROM wiki_entities WHERE id = ?", (entity_id,)).fetchone()
        return _to_wiki_entity(row) if row else None

    def list_entities(
        self,
        vault_id: int,
        search: Optional[str] = None,
        page_id: Optional[int] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[WikiEntity]:
        # F-012: bound result sets so a large vault cannot return an unbounded list.
        page_clause = ""
        page_params: list[Any] = []
        if limit is not None:
            page_clause = " LIMIT ? OFFSET ?"
            page_params = [limit, offset]
        if search:
            ids = self._fts_entity_ids(vault_id, search)
            if not ids:
                return []
            placeholders = ",".join("?" * len(ids))
            rows = self._db.execute(
                f"SELECT * FROM wiki_entities WHERE id IN ({placeholders}) AND vault_id = ?"
                f" ORDER BY canonical_name{page_clause}",
                [*ids, vault_id, *page_params],
            ).fetchall()
        elif page_id is not None:
            rows = self._db.execute(
                f"SELECT * FROM wiki_entities WHERE vault_id = ? AND page_id = ?"
                f" ORDER BY canonical_name{page_clause}",
                [vault_id, page_id, *page_params],
            ).fetchall()
        else:
            rows = self._db.execute(
                f"SELECT * FROM wiki_entities WHERE vault_id = ?"
                f" ORDER BY canonical_name{page_clause}",
                [vault_id, *page_params],
            ).fetchall()
        return [_to_wiki_entity(r) for r in rows]

    def _fts_entity_ids(self, vault_id: int, query: str) -> list[int]:
        """FTS candidate entity ids for ``query`` — see ``_fts_page_ids``."""
        fts_query = build_fts_match_query(query)
        if not fts_query:
            return []
        rows = self._db.execute(
            "SELECT rowid FROM wiki_entities_fts WHERE wiki_entities_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (fts_query, FTS_CANDIDATE_CAP),
        ).fetchall()
        return [r[0] for r in rows]

    # -----------------------------------------------------------------------
    # Claims
    # -----------------------------------------------------------------------

    def create_claim(
        self,
        vault_id: int,
        claim_text: str,
        source_type: str,
        page_id: Optional[int] = None,
        claim_type: str = "fact",
        subject: Optional[str] = None,
        predicate: Optional[str] = None,
        object: Optional[str] = None,
        status: str = "active",
        confidence: float = 0.0,
        created_by: Optional[int] = None,
        created_by_kind: Optional[str] = None,
        sources: Optional[list] = None,
        commit: bool = True,
    ) -> WikiClaim:
        """Create a claim row (plus optional inline sources).

        ``commit=False`` leaves the write inside the caller's open
        ``store.transaction()`` block so the claim and its subsequent
        ``attach_source`` inserts commit atomically (WIKI-010 / issue #515 —
        the curator's accepted-claim persistence must not expose a committed
        claim whose source row is still pending).
        """
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            """INSERT INTO wiki_claims
               (vault_id, page_id, claim_text, normalized_text, claim_type, subject, predicate, object,
                source_type, status, confidence, created_by, created_by_kind,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (vault_id, page_id, claim_text, normalize_claim_text(claim_text), claim_type,
             subject, predicate, object,
             source_type, status, confidence, created_by, created_by_kind, now, now),
        )
        claim_id = cur.lastrowid
        if sources:
            for src in sources:
                self._attach_source(claim_id, src)  # type: ignore[arg-type]
        if commit:
            self._db.commit()
        return self.get_claim(claim_id)  # type: ignore[return-value]

    def get_claim(self, claim_id: int) -> Optional[WikiClaim]:
        row = self._db.execute("SELECT * FROM wiki_claims WHERE id = ?", (claim_id,)).fetchone()
        if not row:
            return None
        claim = _to_wiki_claim(row)
        claim.sources = self._load_sources(claim_id)
        return claim

    def list_claims(
        self,
        vault_id: int,
        page_id: Optional[int] = None,
        entity: Optional[str] = None,
        search: Optional[str] = None,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[WikiClaim]:
        if search:
            ids = self._fts_claim_ids(vault_id, search)
            if not ids:
                return []
            placeholders = ",".join("?" * len(ids))
            sql = f"SELECT * FROM wiki_claims WHERE id IN ({placeholders}) AND vault_id = ?"
            params: list[Any] = [*ids, vault_id]
        else:
            sql = "SELECT * FROM wiki_claims WHERE vault_id = ?"
            params = [vault_id]
        if page_id is not None:
            sql += " AND page_id = ?"
            params.append(page_id)
        if entity:
            sql += " AND (subject = ? OR object = ?)"
            params += [entity, entity]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC"
        # F-012: bound result sets so a large vault cannot return an unbounded list.
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params += [limit, offset]
        rows = self._db.execute(sql, params).fetchall()
        claims = [_to_wiki_claim(r) for r in rows]
        # F-008: batch-load every claim's sources in a single query instead of
        # firing one SELECT per claim (N+1).
        sources_by_claim = self._load_sources_for([c.id for c in claims])
        for claim in claims:
            claim.sources = sources_by_claim.get(claim.id, [])
        return claims

    def find_claim_by_text(self, vault_id: int, claim_text: str) -> Optional[WikiClaim]:
        """Return an existing claim matching vault + claim_text, or None."""
        row = self._db.execute(
            "SELECT * FROM wiki_claims WHERE vault_id = ? AND claim_text = ? LIMIT 1",
            (vault_id, claim_text),
        ).fetchone()
        if not row:
            return None
        claim = _to_wiki_claim(row)
        claim.sources = self._load_sources(claim.id)
        return claim

    def reactivate_claim(self, claim_id: int) -> bool:
        """Transition a ``superseded`` claim back to ``active``.

        WIKI-006 (#515): when a recompile re-derives a claim whose text is
        unchanged from a still-supported source, the claim is proof again
        and must not stay buried as superseded. The UPDATE's
        ``status = 'superseded'`` predicate makes the check-and-flip atomic,
        so a claim that concurrently reached any other state can never be
        blanket-reactivated. Returns True when the transition committed.

        On a successful flip this also deletes the OPEN invalidation 'stale'
        findings that reference the claim (#794 feedback): the claim is
        active and served again, so a permanently-open "source content
        changed" row would be a false positive. Rows a user already
        dispositioned (resolved/dismissed/acknowledged) are left alone.
        """
        if not self.reactivate_claim_if_superseded(claim_id):
            return False
        self._db.commit()
        return True

    def reactivate_claim_if_superseded(self, claim_id: int) -> bool:
        """No-commit reactivation: atomically flip a superseded claim to
        'active' and, when the flip landed, delete its OPEN invalidation
        'stale' findings (#794). The caller owns the transaction — the
        curator's inline find-or-create calls this inside its SAVEPOINT, and
        ``reactivate_claim`` wraps it with the commit."""
        cur = self._db.execute(
            "UPDATE wiki_claims SET status = 'active', updated_at = ? "
            "WHERE id = ? AND status = 'superseded'",
            (datetime.utcnow().isoformat(), claim_id),
        )
        if cur.rowcount == 0:
            # Nothing transitioned (already active / resolved elsewhere, or
            # the row is gone). Roll back the implicit transaction Python's
            # sqlite3 opened for the 0-row UPDATE so the connection stays clean.
            self._db.rollback()
            return False
        self._db.execute(
            "DELETE FROM wiki_lint_findings WHERE status = 'open' "
            "AND finding_type = 'stale' AND EXISTS ("
            "SELECT 1 FROM json_each(related_claim_ids_json) WHERE value = ?)",
            (claim_id,),
        )
        return True

    def get_claim_sources(self, claim_id: int) -> list[WikiClaimSource]:
        """List a claim's source rows by claim id.

        WIKI-008 (#515): claim-reuse paths must reload provenance by the
        CLAIM ID they already hold. Looking the claim up again by exact
        input text misses normalized-equivalent matches (punctuation /
        whitespace variants) and yields an empty source snapshot, which
        then re-attaches duplicate source rows.
        """
        return self._load_sources(claim_id)

    def update_claim(self, claim_id: int, vault_id: int, **kwargs: Any) -> Optional[WikiClaim]:
        allowed = {"claim_text", "claim_type", "subject", "predicate", "object", "source_type", "status", "confidence", "page_id"}
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return self.get_claim(claim_id)
        if "claim_text" in updates:
            updates["normalized_text"] = normalize_claim_text(updates["claim_text"])
        updates["updated_at"] = datetime.utcnow().isoformat()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [claim_id, vault_id]
        self._db.execute(
            f"UPDATE wiki_claims SET {set_clause} WHERE id = ? AND vault_id = ?", values
        )
        if "claim_text" in updates:
            # SPEC section 12.6: a claim change invalidates evidence rows
            # carrying this wiki_claim_id. Best effort, cannot raise.
            from app.services.draft_evidence_freshness import on_wiki_claim_changed

            on_wiki_claim_changed(
                self._db, claim_id=claim_id, new_claim_text=updates["claim_text"]
            )
        self._db.commit()
        return self.get_claim(claim_id)

    def delete_claim(self, claim_id: int, vault_id: int) -> bool:
        cur = self._db.execute(
            "DELETE FROM wiki_claims WHERE id = ? AND vault_id = ?", (claim_id, vault_id)
        )
        if cur.rowcount > 0:
            # SPEC section 12.6 (best effort, cannot raise).
            from app.services.draft_evidence_freshness import on_wiki_claim_changed

            on_wiki_claim_changed(self._db, claim_id=claim_id, new_claim_text=None)
        self._db.commit()
        return cur.rowcount > 0

    def attach_source(
        self,
        claim_id: int,
        source_kind: str,
        file_id: Optional[int] = None,
        chunk_id: Optional[str] = None,
        memory_id: Optional[int] = None,
        chat_message_id: Optional[int] = None,
        source_label: Optional[str] = None,
        quote: Optional[str] = None,
        char_start: Optional[int] = None,
        char_end: Optional[int] = None,
        page_number: Optional[int] = None,
        confidence: float = 0.0,
    ) -> WikiClaimSource:
        src = {
            "source_kind": source_kind,
            "file_id": file_id,
            "chunk_id": chunk_id,
            "memory_id": memory_id,
            "chat_message_id": chat_message_id,
            "source_label": source_label,
            "quote": quote,
            "char_start": char_start,
            "char_end": char_end,
            "page_number": page_number,
            "confidence": confidence,
        }
        return self._attach_source(claim_id, src)

    def _attach_source(self, claim_id: int, src: dict) -> WikiClaimSource:
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            """INSERT INTO wiki_claim_sources
               (claim_id, source_kind, file_id, chunk_id, memory_id, chat_message_id,
                source_label, quote, char_start, char_end, page_number, confidence, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (claim_id,
             src.get("source_kind"), src.get("file_id"), src.get("chunk_id"),
             src.get("memory_id"), src.get("chat_message_id"), src.get("source_label"),
             src.get("quote"), src.get("char_start"), src.get("char_end"),
             src.get("page_number"), src.get("confidence", 0.0), now),
        )
        row = self._db.execute("SELECT * FROM wiki_claim_sources WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _to_claim_source(row)

    def _load_sources(self, claim_id: int) -> list[WikiClaimSource]:
        rows = self._db.execute(
            "SELECT * FROM wiki_claim_sources WHERE claim_id = ? ORDER BY id", (claim_id,)
        ).fetchall()
        return [_to_claim_source(r) for r in rows]

    def _load_sources_for(self, claim_ids: list[int]) -> dict[int, list[WikiClaimSource]]:
        """Batch-load sources for many claims in one query (avoids N+1)."""
        if not claim_ids:
            return {}
        placeholders = ",".join("?" * len(claim_ids))
        rows = self._db.execute(
            f"SELECT * FROM wiki_claim_sources WHERE claim_id IN ({placeholders}) ORDER BY claim_id, id",
            claim_ids,
        ).fetchall()
        grouped: dict[int, list[WikiClaimSource]] = {}
        for r in rows:
            src = _to_claim_source(r)
            grouped.setdefault(src.claim_id, []).append(src)
        return grouped

    def _fts_claim_ids(
        self, vault_id: int, query: str, *, hidden_file_ids: set[str] | None = None
    ) -> list[int]:
        """FTS candidate claim ids for ``query`` — see ``_fts_page_ids``."""
        fts_query = build_fts_match_query(query)
        if not fts_query:
            return []
        if hidden_file_ids:
            visible, params = wiki_claim_visibility(hidden_file_ids)
            rows = self._db.execute(
                "SELECT c.id FROM wiki_claims_fts JOIN wiki_claims AS c ON c.id = wiki_claims_fts.rowid "  # nosec B608 - Fixed claim visibility predicate. All values are bound.
                f"WHERE wiki_claims_fts MATCH ? AND c.vault_id = ? AND ({visible}) "
                "ORDER BY rank LIMIT ?",
                (fts_query, vault_id, *params, FTS_CANDIDATE_CAP),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT rowid FROM wiki_claims_fts WHERE wiki_claims_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (fts_query, FTS_CANDIDATE_CAP),
            ).fetchall()
        return [r[0] for r in rows]

    # -----------------------------------------------------------------------
    # Relations
    # -----------------------------------------------------------------------

    def create_relation(
        self,
        vault_id: int,
        predicate: str,
        subject_entity_id: Optional[int] = None,
        object_entity_id: Optional[int] = None,
        object_text: Optional[str] = None,
        claim_id: Optional[int] = None,
        confidence: float = 0.0,
    ) -> WikiRelation:
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            """INSERT INTO wiki_relations
               (vault_id, subject_entity_id, predicate, object_entity_id, object_text, claim_id, confidence, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (vault_id, subject_entity_id, predicate, object_entity_id, object_text, claim_id, confidence, now),
        )
        self._db.commit()
        row = self._db.execute("SELECT * FROM wiki_relations WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _to_wiki_relation(row)

    def find_relation(
        self,
        vault_id: int,
        predicate: str,
        subject_entity_id: Optional[int],
        object_entity_id: Optional[int],
    ) -> Optional[WikiRelation]:
        """Return an existing relation matching vault + key triple, or None."""
        row = self._db.execute(
            """SELECT * FROM wiki_relations
               WHERE vault_id = ? AND predicate = ?
                 AND subject_entity_id IS ? AND object_entity_id IS ?
               LIMIT 1""",
            (vault_id, predicate, subject_entity_id, object_entity_id),
        ).fetchone()
        return _to_wiki_relation(row) if row else None

    def list_relations(self, vault_id: int, entity_id: Optional[int] = None) -> list[WikiRelation]:
        if entity_id is not None:
            rows = self._db.execute(
                "SELECT * FROM wiki_relations WHERE vault_id = ? AND (subject_entity_id = ? OR object_entity_id = ?)",
                (vault_id, entity_id, entity_id),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM wiki_relations WHERE vault_id = ?", (vault_id,)
            ).fetchall()
        return [_to_wiki_relation(r) for r in rows]

    # -----------------------------------------------------------------------
    # Compile Jobs
    # -----------------------------------------------------------------------

    def create_job(
        self,
        vault_id: int,
        trigger_type: str,
        trigger_id: Optional[str] = None,
        input_json: Optional[Any] = None,
    ) -> WikiCompileJob:
        if _lease_enabled():
            ensure_jobs_schema(self._db)
            # Stage 2 (issue #559): the unified jobs row IS the wiki compile
            # job. payload_json carries the enqueue-time inputs; result_json
            # stays with complete_job, so the semantic status mapping reads
            # the same structure as before.
            if isinstance(input_json, dict):
                input_json = json.dumps(input_json)
            job_id = _job_lease(self._db).enqueue(
                WIKI_QUEUE,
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
            """INSERT INTO wiki_compile_jobs (vault_id, trigger_type, trigger_id, status, input_json, created_at)
               VALUES (?, ?, ?, 'pending', ?, ?)""",
            (vault_id, trigger_type, trigger_id, input_json or "{}", now),
        )
        self._db.commit()
        row = self._db.execute("SELECT * FROM wiki_compile_jobs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _to_compile_job(row)

    def list_jobs(
        self,
        vault_id: int,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        trigger_type: Optional[str] = None,
        trigger_id: Optional[str] = None,
    ) -> list[WikiCompileJob]:
        if _lease_enabled():
            ensure_jobs_schema(self._db)
            # Unified store (issue #559 stage 2): the same filters run against
            # jobs rows with the domain fields in payload_json. Response
            # shapes are unchanged (AC4) — including migrated history.
            sql = (
                "SELECT * FROM jobs WHERE queue = ? "
                "AND CASE WHEN json_valid(payload_json) "
                "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                "ELSE NULL END = ?"
            )
            params: list[Any] = [WIKI_QUEUE, vault_id]
            if status:
                sql += " AND status = ?"
                params.append(status)
            if trigger_type is not None:
                sql += (
                    " AND CASE WHEN json_valid(payload_json) "
                    "THEN json_extract(payload_json, '$.trigger_type') "
                    "ELSE NULL END = ?"
                )
                params.append(trigger_type)
            if trigger_id is not None:
                sql += (
                    " AND CASE WHEN json_valid(payload_json) "
                    "THEN json_extract(payload_json, '$.trigger_id') "
                    "ELSE NULL END = ?"
                )
                params.append(trigger_id)
            sql += " ORDER BY id DESC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            rows = self._db.execute(sql, params).fetchall()
            return [_compile_job_from_jobs_row(r) for r in rows]
        # F-012: optional bound so callers that only need recent jobs don't pull
        # the vault's entire job history. trigger_type/trigger_id let status
        # endpoints filter in SQL instead of pulling and filtering in Python.
        sql = "SELECT * FROM wiki_compile_jobs WHERE vault_id = ?"
        params = [vault_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        if trigger_type is not None:
            sql += " AND trigger_type = ?"
            params.append(trigger_type)
        if trigger_id is not None:
            sql += " AND trigger_id = ?"
            params.append(trigger_id)
        sql += " ORDER BY created_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._db.execute(sql, params).fetchall()
        return [_to_compile_job(r) for r in rows]

    def get_job(self, job_id: int, vault_id: int) -> Optional[WikiCompileJob]:
        if _lease_enabled():
            ensure_jobs_schema(self._db)
            row = self._db.execute(
                "SELECT * FROM jobs WHERE id = ? AND queue = ? "
                "AND CASE WHEN json_valid(payload_json) "
                "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                "ELSE NULL END = ?",
                (job_id, WIKI_QUEUE, vault_id),
            ).fetchone()
            return _compile_job_from_jobs_row(row) if row else None
        row = self._db.execute(
            "SELECT * FROM wiki_compile_jobs WHERE id = ? AND vault_id = ?",
            (job_id, vault_id),
        ).fetchone()
        return _to_compile_job(row) if row else None

    def claim_next_pending_job(
        self, worker_id: str = "wiki-worker"
    ) -> Optional[WikiCompileJob]:
        """Atomically claim the oldest pending job. Returns the claimed job or None.

        Lease mode (issue #559 stage 2): delegates to the shared ``JobLease``
        single-statement claim — ``BEGIN IMMEDIATE`` + ``UPDATE ... WHERE
        status='pending' ... RETURNING`` — which adds worker fencing, lease
        generation, heartbeat and durable attempts on top of the same
        exactly-one-claimant atomicity. Legacy mode keeps the portable
        single-statement ``UPDATE ... RETURNING`` below.
        """
        if _lease_enabled():
            row = _job_lease(self._db).claim(WIKI_QUEUE, worker_id)
            return _compile_job_from_jobs_row(row) if row else None
        now = datetime.utcnow().isoformat()
        try:
            row = self._db.execute(
                """
                UPDATE wiki_compile_jobs
                SET status = 'running', started_at = ?
                WHERE id = (
                    SELECT id FROM wiki_compile_jobs
                    WHERE status = 'pending'
                    ORDER BY created_at ASC
                    LIMIT 1
                )
                RETURNING *
                """,
                (now,),
            ).fetchone()
            if row:
                self._db.commit()
                return _to_compile_job(row)
            # No pending job matched. Python's sqlite3 opens an implicit transaction
            # for any DML (even a 0-row UPDATE), so roll it back to leave the
            # connection clean rather than holding an open read/write transaction.
            self._db.rollback()
            return None
        except Exception:
            self._db.rollback()
            raise

    def complete_job(
        self, job_id: int, result_json: Any, worker_id: Optional[str] = None
    ) -> bool:
        """Mark job completed. Returns True if the transition committed.

        Lease mode (issue #559 stage 2): the write is fenced — it commits only
        when ``worker_id`` still holds a running lease, so a worker whose job
        was reclaimed (or cancelled) can never mutate the new owner's row.
        ``worker_id`` is required there; the processor always supplies the id
        it claimed with.

        Legacy mode: no-op (returns False) if the job was already cancelled:
        the UPDATE's ``status != 'cancelled'`` predicate is evaluated atomically
        with the write, so a cancellation landing between this method's call
        and its write can never be overwritten (WIKI-004 / issue #515 — the
        previous read-then-write guard raced in exactly that window).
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
            "UPDATE wiki_compile_jobs SET status = 'completed', completed_at = ?, result_json = ? "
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

        Lease mode (issue #559 stage 2): the retry decision moves here —
        below ``jobs_max_attempts`` the job is requeued with exponential
        backoff via the durable ``run_after`` claim gate; at the cap it is
        settled terminally (``attempt_cap_exceeded``). The processor no
        longer schedules detached reset tasks. Legacy mode keeps the old
        ``retry_count`` increment (the processor owns the backoff there).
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
            next_attempts = attempts  # attempts already counts this claim
            settled = True
            if next_attempts >= max(int(settings.jobs_max_attempts), 1):
                settled = lease.fail(
                    job_id,
                    worker_id,
                    f"attempt_cap_exceeded: {error}"[:8000],
                )
            else:
                settled = lease.requeue(
                    job_id,
                    worker_id,
                    delay_seconds=float(2 ** max(next_attempts - 1, 0)),
                    error=error[:8000],
                )
            if not settled:
                # The fenced write was rejected: the lease was lost and the
                # row no longer belongs to this worker. Returning 0 keeps the
                # processor from scheduling a retry or publishing a terminal
                # event for a job it does not own.
                return 0
            return next_attempts
        now = datetime.utcnow().isoformat()
        self._db.execute(
            """UPDATE wiki_compile_jobs
               SET status = 'failed', completed_at = ?, error = ?, retry_count = retry_count + 1
               WHERE id = ? AND status != 'cancelled'""",
            (now, error[:8000], job_id),
        )
        self._db.commit()
        row = self._db.execute(
            "SELECT retry_count FROM wiki_compile_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return dict(row)["retry_count"] if row else 0

    def reset_job_to_pending(self, job_id: int) -> None:
        """Reset a failed job back to pending for auto-retry by the processor.

        Guarded by ``status = 'failed'`` so the auto-retry path cannot clobber a
        job that has since been retried-then-cancelled by the user during the
        processor's backoff window (issue #276 A6-1). The processor only calls
        this immediately after ``fail_job`` set status='failed', so the guard is
        a no-op on the intended path; every sibling state-transition method
        (complete_job, fail_job, cancel_job, retry_job) guards the transition
        the same atomic way — a conditional UPDATE predicate, not a
        read-then-write check that can race (issue #515).
        """
        self._db.execute(
            "UPDATE wiki_compile_jobs SET status = 'pending', started_at = NULL, completed_at = NULL "
            "WHERE id = ? AND status = 'failed'",
            (job_id,),
        )
        self._db.commit()

    def cancel_job(self, job_id: int, vault_id: int, result_json: Optional[Any] = None) -> bool:
        """Cancel a pending or running job. Returns True if cancelled.

        The ``status IN ('pending','running')`` predicate makes the
        check-and-flip atomic, so a job that already reached a terminal state
        (completed / failed / cancelled) can never be resurrected or
        double-terminalised by a late cancel (issue #515).

        ``result_json`` (WIKI-001 / issue #515) lets the worker record WHY a
        job was cancelled — e.g. ``{"cancelled": "wiki_compile_disabled"}``
        when the feature flags went off between enqueue and dispatch — so the
        cancellation is auditable from the job row itself.
        """
        if isinstance(result_json, dict):
            result_json = json.dumps(result_json)
        if _lease_enabled():
            # External cancel stays status-guarded and unfenced (issue #559
            # stage 2): it must beat a running worker's fenced complete, and
            # the worker's next fenced write then fails on status.
            ensure_jobs_schema(self._db)
            # Two complete static literals (no interpolated fragment): the
            # result_json column is only written when the caller supplies a
            # cancellation reason (WIKI-001 / issue #515).
            if result_json:
                cur = self._db.execute(
                    "UPDATE jobs SET status = 'cancelled', completed_at = ?, "
                    "result_json = ? "
                    "WHERE id = ? AND queue = ? "
                    "AND CASE WHEN json_valid(payload_json) "
                    "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                    "ELSE NULL END = ? "
                    "AND status IN ('pending', 'running')",
                    [datetime.utcnow().isoformat(), result_json, job_id, WIKI_QUEUE, vault_id],
                )
            else:
                cur = self._db.execute(
                    "UPDATE jobs SET status = 'cancelled', completed_at = ? "
                    "WHERE id = ? AND queue = ? "
                    "AND CASE WHEN json_valid(payload_json) "
                    "THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER) "
                    "ELSE NULL END = ? "
                    "AND status IN ('pending', 'running')",
                    [datetime.utcnow().isoformat(), job_id, WIKI_QUEUE, vault_id],
                )
            if cur.rowcount == 0:
                self._db.rollback()
                return False
            self._db.commit()
            return True
        set_result = ", result_json = ?" if result_json else ""
        params: list[Any] = [datetime.utcnow().isoformat()]
        if result_json:
            params.append(result_json)
        cur = self._db.execute(
            f"UPDATE wiki_compile_jobs SET status = 'cancelled', completed_at = ?{set_result} "
            f"WHERE id = ? AND vault_id = ? AND status IN ('pending', 'running')",  # nosec B608 — fragments are fixed literals
            [*params, job_id, vault_id],
        )
        if cur.rowcount == 0:
            self._db.rollback()
            return False
        self._db.commit()
        return True

    def retry_job(self, job_id: int, vault_id: int) -> Optional[WikiCompileJob]:
        """Reset a failed job to pending. Returns the updated job or None.

        The ``status = 'failed'`` predicate makes the check-and-flip atomic:
        a job that was concurrently cancelled or completed cannot be reset.
        Issue #956: an operator-initiated retry grants a full fresh attempt
        budget — ``attempts`` resets to 0, so the next
        ``jobs_max_attempts`` claims are real attempts instead of an
        immediate cap-settle. The janitor's reclaim accounting is a
        separate SQL path and is unaffected.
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
                (job_id, WIKI_QUEUE, vault_id),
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
            "UPDATE wiki_compile_jobs SET status = 'pending', error = NULL, started_at = NULL, completed_at = NULL "
            "WHERE id = ? AND vault_id = ? AND status = 'failed'",
            (job_id, vault_id),
        )
        if cur.rowcount == 0:
            self._db.rollback()
            return None
        self._db.commit()
        row = self._db.execute(
            "SELECT * FROM wiki_compile_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return _to_compile_job(row) if row else None

    def reset_running_jobs(self) -> int:
        """Reset any jobs stuck in 'running' to 'pending' on processor startup.

        Returns the number of jobs reset (orphans from a previous crash).
        """
        cur = self._db.execute(
            "UPDATE wiki_compile_jobs SET status = 'pending', started_at = NULL WHERE status = 'running'"
        )
        self._db.commit()
        return cur.rowcount

    def mark_claims_stale_by_file(self, file_id: int, vault_id: int) -> dict:
        """Mark wiki claims stale when their source document is deleted.

        - Claims whose ONLY source was this file are set status='superseded'.
        - Claims with other sources get a 'weak_provenance' lint finding only.
        Returns counts of stale/weak findings created.
        """
        stale_count = 0
        weak_count = 0
        now = datetime.utcnow().isoformat()

        claim_rows = self._db.execute(
            "SELECT DISTINCT c.id, c.claim_text FROM wiki_claim_sources AS s "
            "JOIN wiki_claims AS c ON c.id = s.claim_id "
            "WHERE s.file_id = ? AND c.vault_id = ?",
            (file_id, vault_id),
        ).fetchall()
        if claim_rows:
            self._require_lint_origin()

        for claim_row in claim_rows:
            claim_id = claim_row["id"]
            other_sources = self._db.execute(
                "SELECT COUNT(*) FROM wiki_claim_sources WHERE claim_id = ? AND (file_id != ? OR file_id IS NULL)",
                (claim_id, file_id),
            ).fetchone()[0]
            if other_sources == 0:
                self._db.execute(
                    "UPDATE wiki_claims SET status = 'superseded', updated_at = ? WHERE id = ?",
                    (now, claim_id),
                )
                self._db.execute(
                    """INSERT INTO wiki_lint_findings
                       (vault_id, finding_type, severity, title, details,
                        related_page_ids_json, related_claim_ids_json, status, origin, created_at, updated_at)
                       VALUES (?, 'stale', 'medium', ?, ?, '[]', ?, 'open', 'invalidation', ?, ?)""",
                    (
                        vault_id,
                        f"Claim stale: source document deleted (file_id={file_id})",
                        claim_row["claim_text"][:200],
                        json.dumps([claim_id]),
                        now, now,
                    ),
                )
                stale_count += 1
            else:
                self._db.execute(
                    """INSERT INTO wiki_lint_findings
                       (vault_id, finding_type, severity, title, details,
                        related_page_ids_json, related_claim_ids_json, status, origin, created_at, updated_at)
                       VALUES (?, 'weak_provenance', 'low', ?, ?, '[]', ?, 'open', 'invalidation', ?, ?)""",
                    (
                        vault_id,
                        f"Weak provenance: source document deleted (file_id={file_id})",
                        claim_row["claim_text"][:200],
                        json.dumps([claim_id]),
                        now, now,
                    ),
                )
                weak_count += 1

        # NOTE: do NOT commit here. The caller controls the transaction
        # boundary so that the stale marking can be made atomic with the
        # subsequent DELETE of the source row (file/memory). If this method
        # committed independently and the caller's DELETE later failed and
        # rolled back, the claim would be marked stale while the source row
        # still exists, leaving orphan lint findings (DD-C009 / #108).
        return {"stale": stale_count, "weak_provenance": weak_count}

    def supersede_unrederived_file_claims(
        self,
        file_id: int,
        vault_id: int,
        page_id: int,
        keep_claim_ids: set,
        current_text: str,
    ) -> dict:
        """Supersede claims left behind by a content change on recompile (#794).

        Called from ``WikiCompiler.compile_ingest_job`` after the deterministic
        claims pass: claims whose only file support is a stored quote that is
        verifiably absent from the CURRENT text (and that this run did not
        re-derive) must stop co-serving in retrieval next to their replacements.

        Candidate/keep policy:
        - Candidates are claims with a ``wiki_claim_sources`` row for this
          file, bound to this file's page and this vault. Query-synthesis
          claims carry no page binding and are never touched; neither are
          non-active claims (retrieval serves 'active' only, and unverified /
          contradicted / needs_review rows are not this defect).
        - A claim is KEPT when it was re-derived this run (``keep_claim_ids``,
          which includes normalized-text reuse), or when ANY of its
          document-source quotes for this file still appears in
          ``current_text`` — exact substring first (including the HTML-unescaped
          form of the quote, mirroring the curator acceptance arms), then the
          same normalization used by ``find_claim_by_normalized_text`` with
          token-boundary padding (case / punctuation / whitespace variants,
          without partial-word matches like "Director" inside "Directorate").
        - Undecidable inputs fail open and never supersede: no non-empty quote
          on any source row, a quote that normalizes to the empty string
          (punctuation-only), or whitespace-only/empty ``current_text``.
        - Sole-source claims are set status='superseded' plus one 'stale' lint
          finding; claims with other INDEPENDENT sources stay active with one
          'weak_provenance' finding (the delete-path policy split). Independent
          support means another file, a memory, or a non-echo manual source:
          chat-synthesis usage rows (``source_kind='manual'`` with
          ``source_label='chat_synthesis'``) are usage echoes, not provenance,
          and do not keep a stale document claim alive (#794 feedback F-1).

        Finding lifecycle (#794 feedback round): findings use per-claim titles
        keyed on (vault_id, finding_type, title), and a new row is inserted
        only when NO row with that fingerprint exists in ANY status — a user's
        resolved/dismissed/acknowledged disposition permanently suppresses the
        fingerprint (the ``upsert_lint_findings`` Rule-2 semantics), and
        reactivation via ``reactivate_claim`` deletes the OPEN finding whose
        claim it restored, so a supersede→reactivate→supersede flap produces a
        fresh finding per genuine stale event without resurrection or orphans.

        Deliberate divergences from the delete-path siblings
        (``mark_claims_stale_by_file``/``_by_memory``): this pass gates on
        ``status='active'`` (retrieval-facing claims only), dedupes findings by
        fingerprint, keys findings per claim, and binds ``related_page_ids``
        for page-panel visibility — the siblings fire once at delete time on a
        then-current claim set and keep their original shape.

        Does NOT commit: the caller owns the transaction, same discipline as
        ``mark_claims_stale_by_file`` (DD-C009 / #108).
        """
        superseded_count = 0
        weak_count = 0
        now = datetime.utcnow().isoformat()
        current_text = current_text or ""
        normalized_text = normalize_claim_text(current_text)
        padded_normalized = f" {normalized_text} " if normalized_text else ""

        candidate_rows = self._db.execute(
            "SELECT DISTINCT wcs.claim_id FROM wiki_claim_sources wcs "
            "JOIN wiki_claims c ON c.id = wcs.claim_id "
            "WHERE wcs.file_id = ? AND wcs.claim_id IS NOT NULL "
            "AND c.page_id = ? AND c.vault_id = ?",
            (file_id, page_id, vault_id),
        ).fetchall()

        for row in candidate_rows:
            claim_id = dict(row)["claim_id"]
            if claim_id in keep_claim_ids:
                continue
            claim_row = self._db.execute(
                "SELECT status, claim_text FROM wiki_claims WHERE id = ? AND vault_id = ?",
                (claim_id, vault_id),
            ).fetchone()
            if not claim_row or dict(claim_row)["status"] != "active":
                continue

            quotes = [
                dict(q)["quote"] or ""
                for q in self._db.execute(
                    "SELECT quote FROM wiki_claim_sources WHERE claim_id = ? AND file_id = ?",
                    (claim_id, file_id),
                ).fetchall()
            ]
            file_quotes = [q for q in quotes if q.strip()]
            if not file_quotes:
                # Undecidable provenance — fail open, never supersede on
                # absence of evidence.
                continue
            if not normalized_text:
                # Whitespace-only/empty current text carries no positive
                # evidence about any quote — fail open (feedback F-7).
                continue
            quote_present = False
            has_matchable_absence_evidence = False
            padded_raw = f" {current_text} "
            for q in file_quotes:
                # Token-padded raw containment: a verbatim span that ends
                # mid-word ("Director" inside "Directorate") is not a real
                # span (feedback F-5). Edge padding keeps start/end-of-text
                # spans matchable.
                if f" {q} " in padded_raw:
                    quote_present = True
                    break
                # Curator quotes may be stored XML-escaped (the curator
                # accepts them via its HTML-unescape arm and persists the raw
                # echo) — try the unescaped form before giving up (F-2).
                unescaped = _html_unescape(q)
                if unescaped != q and f" {unescaped} " in padded_raw:
                    quote_present = True
                    break
                # Normalized/token-boundary arm: case, punctuation and
                # whitespace variants count as present.
                nq = normalize_claim_text(q)
                if nq and f" {nq} " in padded_normalized:
                    quote_present = True
                    break
                # A quote that normalizes to "" (punctuation-only) never
                # textually matches anything, so its absence is NOT evidence
                # of a content change (feedback F-6): only a quote with real
                # word content that failed every arm counts as that evidence.
                if nq:
                    has_matchable_absence_evidence = True
            if quote_present:
                continue
            if not has_matchable_absence_evidence:
                # Every absent quote was unmatchable noise — undecidable,
                # fail open.
                continue

            self._require_lint_origin()
            # Independent support only: chat-synthesis usage echoes do not
            # keep a stale document claim co-serving next to its replacement
            # (F-1). Other files, memories and non-echo manual sources do.
            other_sources = self._db.execute(
                "SELECT COUNT(*) FROM wiki_claim_sources WHERE claim_id = ? "
                "AND (file_id != ? OR file_id IS NULL) "
                "AND NOT (source_kind = 'manual' "
                "AND IFNULL(source_label, '') = 'chat_synthesis')",
                (claim_id, file_id),
            ).fetchone()[0]
            claim_text = dict(claim_row)["claim_text"]
            if other_sources == 0:
                # Vault-scoped, atomic check-and-flip (mirrors
                # reactivate_claim's predicate discipline): a claim that
                # concurrently left 'active' is not blanket-superseded.
                flipped = self._db.execute(
                    "UPDATE wiki_claims SET status = 'superseded', updated_at = ? "
                    "WHERE id = ? AND vault_id = ? AND status = 'active'",
                    (now, claim_id, vault_id),
                ).rowcount
                if flipped == 0:
                    continue
                self._insert_recompile_finding_once(
                    vault_id=vault_id,
                    finding_type="stale",
                    severity="medium",
                    title=(
                        f"Claim stale: source content changed in recompile "
                        f"(file_id={file_id}, claim_id={claim_id})"
                    ),
                    details=claim_text[:200],
                    claim_id=claim_id,
                    page_id=page_id,
                    now=now,
                )
                superseded_count += 1
            else:
                self._insert_recompile_finding_once(
                    vault_id=vault_id,
                    finding_type="weak_provenance",
                    severity="low",
                    title=(
                        f"Weak provenance: source content changed in recompile "
                        f"(file_id={file_id}, claim_id={claim_id})"
                    ),
                    details=claim_text[:200],
                    claim_id=claim_id,
                    page_id=page_id,
                    now=now,
                )
                weak_count += 1

        return {"superseded": superseded_count, "weak_provenance": weak_count}

    def _insert_recompile_finding_once(
        self,
        vault_id: int,
        finding_type: str,
        severity: str,
        title: str,
        details: str,
        claim_id: int,
        now: str,
        page_id: Optional[int] = None,
    ) -> None:
        """Insert an invalidation lint finding unless a row with the same
        (vault_id, finding_type, title) fingerprint already exists in ANY
        status (per-claim titles make the fingerprint per-claim; #794).

        No status filter means one stale event surfaces at most once ever per
        claim: a user's resolved/dismissed/acknowledged disposition suppresses
        the fingerprint permanently (Rule-2 semantics), and reactivation
        deletes the OPEN row (see ``reactivate_claim``), so a later genuine
        stale event after a flap is a new fingerprint-free insert."""
        existing = self._db.execute(
            "SELECT 1 FROM wiki_lint_findings WHERE vault_id = ? AND finding_type = ? "
            "AND title = ? LIMIT 1",
            (vault_id, finding_type, title),
        ).fetchone()
        if existing:
            return
        self._db.execute(
            """INSERT INTO wiki_lint_findings
               (vault_id, finding_type, severity, title, details,
                related_page_ids_json, related_claim_ids_json, status, origin, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'open', 'invalidation', ?, ?)""",
            (
                vault_id,
                finding_type,
                severity,
                title,
                details,
                json.dumps([page_id]) if page_id is not None else "[]",
                json.dumps([claim_id]),
                now,
                now,
            ),
        )

    def mark_claims_stale_by_memory(self, memory_id: int, vault_id: int) -> dict:
        """Mark wiki claims stale when their source memory is edited or deleted.

        Same policy as mark_claims_stale_by_file: sole-source → superseded,
        multi-source → weak_provenance lint finding.
        """
        stale_count = 0
        weak_count = 0
        now = datetime.utcnow().isoformat()

        claim_rows = self._db.execute(
            "SELECT DISTINCT c.id, c.claim_text FROM wiki_claim_sources AS s "
            "JOIN wiki_claims AS c ON c.id = s.claim_id "
            "WHERE s.memory_id = ? AND c.vault_id = ?",
            (memory_id, vault_id),
        ).fetchall()
        if claim_rows:
            self._require_lint_origin()

        for claim_row in claim_rows:
            claim_id = claim_row["id"]
            other_sources = self._db.execute(
                "SELECT COUNT(*) FROM wiki_claim_sources WHERE claim_id = ? AND (memory_id != ? OR memory_id IS NULL)",
                (claim_id, memory_id),
            ).fetchone()[0]
            if other_sources == 0:
                self._db.execute(
                    "UPDATE wiki_claims SET status = 'superseded', updated_at = ? WHERE id = ?",
                    (now, claim_id),
                )
                self._db.execute(
                    """INSERT INTO wiki_lint_findings
                       (vault_id, finding_type, severity, title, details,
                        related_page_ids_json, related_claim_ids_json, status, origin, created_at, updated_at)
                       VALUES (?, 'stale', 'medium', ?, ?, '[]', ?, 'open', 'invalidation', ?, ?)""",
                    (
                        vault_id,
                        f"Claim stale: source memory edited/deleted (memory_id={memory_id})",
                        claim_row["claim_text"][:200],
                        json.dumps([claim_id]),
                        now, now,
                    ),
                )
                stale_count += 1
            else:
                self._db.execute(
                    """INSERT INTO wiki_lint_findings
                       (vault_id, finding_type, severity, title, details,
                        related_page_ids_json, related_claim_ids_json, status, origin, created_at, updated_at)
                       VALUES (?, 'weak_provenance', 'low', ?, ?, '[]', ?, 'open', 'invalidation', ?, ?)""",
                    (
                        vault_id,
                        f"Weak provenance: source memory edited/deleted (memory_id={memory_id})",
                        claim_row["claim_text"][:200],
                        json.dumps([claim_id]),
                        now, now,
                    ),
                )
                weak_count += 1

        # NOTE: do NOT commit here. See mark_claims_stale_by_file for the
        # rationale (DD-C009 / #108). The caller controls the transaction
        # boundary so the stale marking is atomic with the subsequent
        # DELETE of the source memory.
        return {"stale": stale_count, "weak_provenance": weak_count}

    def update_lint_finding(self, finding_id: int, vault_id: int, status: str) -> Optional[WikiLintFinding]:
        """Resolve or dismiss a lint finding. Returns updated finding or None."""
        if status not in ("resolved", "dismissed", "acknowledged"):
            raise ValueError(f"Invalid lint finding status: {status!r}")
        self._require_lint_origin()
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            "UPDATE wiki_lint_findings SET status = ?, updated_at = ? WHERE id = ? AND vault_id = ?",
            (status, now, finding_id, vault_id),
        )
        if cur.rowcount == 0:
            self._db.rollback()
            return None
        self._db.commit()
        row = self._db.execute(
            "SELECT * FROM wiki_lint_findings WHERE id = ?", (finding_id,)
        ).fetchone()
        return _to_lint_finding(row) if row else None

    # -----------------------------------------------------------------------
    # Lint Findings
    # -----------------------------------------------------------------------

    def create_lint_finding(
        self,
        vault_id: int,
        finding_type: str,
        title: str,
        severity: str = "medium",
        details: str = "",
        related_page_ids: Optional[list] = None,
        related_claim_ids: Optional[list] = None,
        origin: str = "invalidation",
    ) -> WikiLintFinding:
        """Insert one OPEN lint finding and commit.

        AC35 (#515): callers that re-detect the same issue across runs should
        prefer ``upsert_lint_findings`` (fingerprint-aware, respects
        dismissals); this direct insert is for one-off findings a lint run
        did not detect. The ``origin`` default is therefore 'invalidation' —
        a non-linter marker, so the lint reconciler never auto-resolves rows
        seeded here — and producers that re-detect must call
        ``upsert_lint_findings`` with their own origin instead.

        Note: the invalidation writers (``mark_claims_stale_by_file`` /
        ``mark_claims_stale_by_memory``) do NOT route through this method;
        they issue their own origin-tagged INSERTs. After #791 moved the
        curator onto the upsert path, this method's remaining callers are
        one-off seeders and tests.
        """
        self._require_lint_origin()
        return self._insert_lint_finding_row(
            vault_id=vault_id,
            finding_type=finding_type,
            title=title,
            severity=severity,
            details=details,
            related_page_ids=related_page_ids,
            related_claim_ids=related_claim_ids,
            origin=origin,
            commit=True,
        )

    def ensure_unverified_query_lint_finding(
        self, vault_id: int, claim_id: int, sentence: str,
    ) -> None:
        """Persist the compiler's finding once across job and worker retries."""
        with self.transaction():
            claim = self._db.execute(
                "SELECT 1 FROM wiki_claims WHERE id = ? AND vault_id = ? "
                "AND status = 'unverified' AND source_type = 'chat_synthesis'",
                (claim_id, vault_id),
            ).fetchone()
            if claim is None:
                return

            self._require_lint_origin()
            existing = self._db.execute(
                "SELECT 1 FROM wiki_lint_findings AS finding "
                "WHERE finding.vault_id = ? AND finding.origin = 'compiler' "
                "AND finding.finding_type = 'unsupported_claim' "
                "AND EXISTS (SELECT 1 FROM json_each(finding.related_claim_ids_json) "
                "WHERE value = ?) LIMIT 1",
                (vault_id, claim_id),
            ).fetchone()
            if existing is None:
                self._insert_lint_finding_row(
                    vault_id=vault_id,
                    finding_type="unsupported_claim",
                    severity="low",
                    title="Unverified claim: extracted from query answer with no per-claim citations",
                    details=sentence[:200],
                    related_claim_ids=[claim_id],
                    origin="compiler",
                    commit=False,
                )

    def list_lint_findings(
        self,
        vault_id: int,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        page_id: Optional[int] = None,
    ) -> list[WikiLintFinding]:
        sql = "SELECT * FROM wiki_lint_findings WHERE vault_id = ?"
        params: list[Any] = [vault_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        if severity:
            sql += " AND severity = ?"
            params.append(severity)
        if page_id is not None:
            # Use json_each to check membership — avoids LIKE false-positives where
            # page_id=1 would also match arrays containing 10, 11, 21, etc.
            sql += " AND EXISTS (SELECT 1 FROM json_each(related_page_ids_json) WHERE value = ?)"
            params.append(page_id)
        # Rank order (issue #791): severity is a TEXT column whose values sort
        # lexically (critical < high < low < medium), so a bare DESC renders
        # medium, low, high, critical. Map to ranks first; created_at only
        # breaks ties inside one rank. The CHECK constraint guarantees the
        # four vocabulary values, so the ELSE arm is 'low' by construction.
        sql += (
            " ORDER BY CASE severity WHEN 'critical' THEN 4 WHEN 'high' THEN 3"
            " WHEN 'medium' THEN 2 ELSE 1 END DESC, created_at DESC"
        )
        rows = self._db.execute(sql, params).fetchall()
        return [_to_lint_finding(r) for r in rows]

    def clear_open_findings(self, vault_id: int) -> None:
        self._db.execute(
            "DELETE FROM wiki_lint_findings WHERE vault_id = ? AND status = 'open'", (vault_id,)
        )
        self._db.commit()

    # -----------------------------------------------------------------------
    # Lint finding identity + upsert (AC35 / issue #515)
    # -----------------------------------------------------------------------

    @staticmethod
    def lint_fingerprint(
        finding_type: str, title: str, related_page_ids: Optional[list] = None
    ) -> tuple:
        """Stable identity for a lint finding, derived from existing columns.

        AC35 (#515): ``finding_type`` (the rule) + the sorted related-page-id
        tuple + the normalized title (the message) identify the SAME logical
        finding across lint runs, with no schema change. Severity/details may
        drift without changing identity; whitespace/case differences in the
        title do not either.
        """
        # Issue #791 review: the CHECK constrains related_page_ids_json to a
        # JSON *array*, not to integer elements, so a legacy/hand-edited row
        # could carry a non-castable element. Skip those instead of raising —
        # an exception here would abort the whole reconciliation (and 500 the
        # lint route) over one malformed row.
        pages = set()
        for p in (related_page_ids or []):
            if not p:
                continue
            try:
                pages.add(int(p))
            except (TypeError, ValueError):
                continue
        normalized_title = re.sub(r"\s+", " ", (title or "").strip().lower())
        return (finding_type, tuple(sorted(pages)), normalized_title)

    @staticmethod
    def _row_lint_fingerprint(row: sqlite3.Row) -> tuple:
        d = _row_to_dict(row)
        try:
            page_ids = json.loads(d.get("related_page_ids_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            page_ids = []
        return WikiStore.lint_fingerprint(
            d["finding_type"], d.get("title") or "", page_ids
        )

    def _insert_lint_finding_row(
        self,
        vault_id: int,
        finding_type: str,
        title: str,
        severity: str = "medium",
        details: str = "",
        related_page_ids: Optional[list] = None,
        related_claim_ids: Optional[list] = None,
        origin: str = "linter",
        commit: bool = True,
    ) -> WikiLintFinding:
        """INSERT one open lint finding (shared by create/upsert paths)."""
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            """INSERT INTO wiki_lint_findings
               (vault_id, finding_type, severity, title, details,
                related_page_ids_json, related_claim_ids_json, status, origin, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)""",
            (vault_id, finding_type, severity, title, details,
             json.dumps(related_page_ids or []), json.dumps(related_claim_ids or []),
             origin, now, now),
        )
        if commit:
            self._db.commit()
        row = self._db.execute(
            "SELECT * FROM wiki_lint_findings WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _to_lint_finding(row)

    # Statuses a USER can set through update_lint_finding. 'auto_resolved' is
    # system-only (written by the resolve pass below); rows in any of these
    # user-terminal statuses permanently suppress their fingerprint (#515
    # AC35), while 'auto_resolved' rows reopen on recurrence (issue #791).
    _USER_TERMINAL_LINT_STATUSES = ("dismissed", "resolved", "acknowledged")

    def upsert_lint_findings(
        self, vault_id: int, specs: list, origin: str = "linter"
    ) -> list:
        """Reconcile this run's DETECTED findings against existing rows.

        AC35 (#515): a dismissed/resolved/acknowledged finding must not
        resurrect as a new open row on the next lint run. Instead of
        clear-open-then-recreate, for each DETECTED fingerprint:

        1. an existing open row keeps that row (no duplicate insert);
        2. otherwise, any row in a USER-terminal status (dismissed /
           resolved / acknowledged) suppresses the fingerprint — on purpose,
           regardless of 'auto_resolved' siblings;
        3. otherwise, the NEWEST same-origin 'auto_resolved' row flips back
           to open — recurrence reopens the same row (no per-flap growth);
        4. otherwise a fresh open row is inserted with the caller's origin
           (issue #932 exception: when the rule-3 reopen UPDATE matches zero
           rows — the row left auto_resolved after the snapshot — the
           fingerprint is suppressed entirely, because a concurrent user
           disposition now owns that row).

        ``origin`` records the producing caller ('linter', 'curator', ...).
        The resolve pass — open rows the caller did NOT detect — runs only
        for the linter's own reconciliation (``origin == 'linter'``) and
        only over ``origin='linter'`` rows, flipping them to the
        system-only 'auto_resolved' status: rows the linter did not create
        (invalidation / compiler / curator) are never force-resolved
        (issue #791).

        Returns the open findings representing this run (kept + newly
        created); suppressed fingerprints contribute nothing.
        """
        detected: dict[tuple, dict] = {}
        for spec in specs:
            fp = self.lint_fingerprint(
                spec.get("finding_type", ""),
                spec.get("title", ""),
                spec.get("related_page_ids"),
            )
            detected.setdefault(fp, spec)

        now = datetime.utcnow().isoformat()
        result: list = []
        with self.transaction():
            self._require_lint_origin()
            # Issue #932: the snapshot read lives INSIDE the BEGIN
            # IMMEDIATE so the write lock serializes snapshot + decisions
            # + writes as one unit — a user disposition committed between
            # the (old, pre-transaction) snapshot and this point can no
            # longer be silently overwritten by the UPDATEs below.
            rows = self._db.execute(
                "SELECT * FROM wiki_lint_findings WHERE vault_id = ?", (vault_id,)
            ).fetchall()
            existing_by_fp: dict[tuple, list] = {}
            for row in rows:
                existing_by_fp.setdefault(
                    self._row_lint_fingerprint(row), []
                ).append(row)
            for fp, spec in detected.items():
                matches = existing_by_fp.get(fp)
                if matches:
                    open_rows = [r for r in matches if r["status"] == "open"]
                    if open_rows:
                        # Rule 1: still open — keep the existing row, but
                        # refresh the mutable payload when the new detection
                        # carries different severity/details/related ids
                        # (issue #791 review: the fingerprint does not cover
                        # them, so a growing contradiction would otherwise
                        # keep showing its first-detection payload forever).
                        kept = open_rows[0]
                        if (
                            kept["severity"] != spec.get("severity", "medium")
                            or kept["details"] != spec.get("details", "")
                            or kept["related_page_ids_json"]
                            != json.dumps(spec.get("related_page_ids") or [])
                            or kept["related_claim_ids_json"]
                            != json.dumps(spec.get("related_claim_ids") or [])
                        ):
                            self._db.execute(
                                "UPDATE wiki_lint_findings SET severity = ?,"
                                " details = ?, related_page_ids_json = ?,"
                                " related_claim_ids_json = ?, updated_at = ?"
                                " WHERE id = ? AND vault_id = ?",
                                (
                                    spec.get("severity", "medium"),
                                    spec.get("details", ""),
                                    json.dumps(spec.get("related_page_ids") or []),
                                    json.dumps(spec.get("related_claim_ids") or []),
                                    now,
                                    kept["id"],
                                    vault_id,
                                ),
                            )
                            kept = self._db.execute(
                                "SELECT * FROM wiki_lint_findings WHERE id = ?",
                                (kept["id"],),
                            ).fetchone()
                            if kept is None:
                                # Vanished between the snapshot read and the
                                # UPDATE (same unreachable trigger as rule 3);
                                # fall through instead of crashing.
                                kept = open_rows[0]
                        result.append(_to_lint_finding(kept))
                        continue
                    # Rule 2: a user disposition (dismissed / resolved /
                    # acknowledged) permanently suppresses this fingerprint —
                    # on purpose, even when auto_resolved siblings exist.
                    if any(
                        r["status"] in self._USER_TERMINAL_LINT_STATUSES
                        for r in matches
                    ):
                        continue
                    # Rule 3: only same-origin auto_resolved rows remain —
                    # the issue recurred after this producer auto-resolved
                    # it, so reopen the newest such row instead of growing
                    # a history row per flap. Cross-origin history (e.g. a
                    # curator detection over linter history) falls through
                    # to rule 4.
                    flippable = [
                        r
                        for r in matches
                        if r["status"] == "auto_resolved" and r["origin"] == origin
                    ]
                    if flippable:
                        newest = max(flippable, key=lambda r: (r["created_at"], r["id"]))
                        # Refresh the mutable payload from the new detection
                        # (issue #791 review): identity is the fingerprint, so
                        # severity/details/related ids may legitimately have
                        # changed since the row was auto-resolved — e.g. a
                        # contradiction that gained a third claim. Without
                        # this the reopened row would keep the stale payload.
                        reopened = self._db.execute(
                            "UPDATE wiki_lint_findings SET status = 'open',"
                            " severity = ?, details = ?,"
                            " related_page_ids_json = ?, related_claim_ids_json = ?,"
                            " updated_at = ? WHERE id = ? AND vault_id = ?"
                            " AND status = 'auto_resolved'",
                            (
                                spec.get("severity", "medium"),
                                spec.get("details", ""),
                                json.dumps(spec.get("related_page_ids") or []),
                                json.dumps(spec.get("related_claim_ids") or []),
                                now,
                                newest["id"],
                                vault_id,
                            ),
                        )
                        if reopened.rowcount == 0:
                            # Issue #932 AC7: the row left 'auto_resolved'
                            # after the snapshot (a concurrent user
                            # disposition). Its fingerprint is suppressed by
                            # the user's terminal status — do NOT reopen it
                            # and do NOT fall through to rule 4 (that would
                            # insert a duplicate open row for a fingerprint
                            # the user dismissed).
                            continue
                        fresh = self._db.execute(
                            "SELECT * FROM wiki_lint_findings WHERE id = ?",
                            (newest["id"],),
                        ).fetchone()
                        if fresh is not None:
                            result.append(_to_lint_finding(fresh))
                            continue
                        # The row vanished between the snapshot read and the
                        # UPDATE (a concurrent delete). Fall through to rule 4
                        # rather than crashing the whole reconciliation on an
                        # unguarded re-read.
                # Rule 4: fresh open row for this producer.
                result.append(
                    self._insert_lint_finding_row(
                        vault_id=vault_id,
                        finding_type=spec.get("finding_type", ""),
                        title=spec.get("title", ""),
                        severity=spec.get("severity", "medium"),
                        details=spec.get("details", ""),
                        related_page_ids=spec.get("related_page_ids"),
                        related_claim_ids=spec.get("related_claim_ids"),
                        origin=origin,
                        commit=False,
                    )
                )
            if origin == "linter":
                for row in rows:
                    if (
                        row["status"] == "open"
                        and row["origin"] == "linter"
                        and self._row_lint_fingerprint(row) not in detected
                    ):
                        # Issue #932 AC6: only a row STILL open may
                        # auto-resolve — the predicate makes the snapshot's
                        # assumption hold at write time even if the row's
                        # status changed after the snapshot was taken.
                        self._db.execute(
                            "UPDATE wiki_lint_findings SET status = 'auto_resolved', updated_at = ? "
                            "WHERE id = ? AND vault_id = ? AND status = 'open'",
                            (now, row["id"], vault_id),
                        )
        return result

    # -----------------------------------------------------------------------
    # Global Search
    # -----------------------------------------------------------------------

    def _filter_ids_in_chunks(
        self,
        table: str,
        ids: list[int],
        vault_id: int,
        extra_clauses: str = "",
        extra_params: Optional[list] = None,
    ) -> list[int]:
        """Filter candidate row ids in SQL, chunking the ``IN`` list.

        SEARCH-003 (#515): runs over the FULL FTS candidate set BEFORE any
        LIMIT so the visible cap applies after filtering. The chunking only
        keeps the host-parameter count under SQLite's default 999-variable
        limit; ``table`` / ``extra_clauses`` are internal constants, never
        user input.
        """
        matched: list[int] = []
        params = extra_params or []
        for start in range(0, len(ids), self._SQL_IN_CHUNK):
            chunk = ids[start : start + self._SQL_IN_CHUNK]
            ph = ",".join("?" * len(chunk))
            rows = self._db.execute(
                f"SELECT id FROM {table} WHERE id IN ({ph}) AND vault_id = ?{extra_clauses}",
                [*chunk, vault_id, *params],
            ).fetchall()
            matched.extend(r[0] for r in rows)
        return matched

    def search(
        self,
        vault_id: int,
        query: str,
        limit: int = 20,
        page_type: Optional[str] = None,
        status: Optional[str] = None,
        sort_by: Optional[str] = None,
        *,
        current_only: bool = False,
    ) -> dict:
        """Vault-wide search across pages, claims, and entities.

        SEARCH-003 (#515): the FTS id preselection only bounds the candidate
        pool (bm25-ranked, capped at ``FTS_CANDIDATE_CAP``). Filtering and the
        requested ordering run in SQL over the full candidate set, and LIMIT
        is applied last — a matching row inserted late can never be dropped
        by a pre-cap slice, and the FTS rank order never decides visible
        order.
        """
        hidden = superseded_file_ids_for(self._db, vault_id) if current_only else set()
        page_ids = self._fts_page_ids(vault_id, query, hidden_file_ids=hidden)
        claim_ids = self._fts_claim_ids(vault_id, query, hidden_file_ids=hidden)
        entity_ids = self._fts_entity_ids(vault_id, query)

        pages = []
        if page_ids:
            filter_clauses = ""
            filter_params: list[Any] = []
            if page_type:
                filter_clauses += " AND page_type = ?"
                filter_params.append(page_type)
            if status:
                filter_clauses += " AND status = ?"
                filter_params.append(status)
            matched = self._filter_ids_in_chunks(
                "wiki_pages", page_ids, vault_id, filter_clauses, filter_params
            )
            if matched:
                allowed_sorts = {"updated_at", "created_at", "title", "confidence"}
                order_col = sort_by if sort_by in allowed_sorts else "updated_at"
                order_dir = "ASC" if order_col == "title" else "DESC"
                ph = ",".join("?" * len(matched))
                rows = self._db.execute(
                    f"SELECT * FROM wiki_pages WHERE id IN ({ph}) "
                    f"ORDER BY {order_col} {order_dir} LIMIT ?",
                    [*matched, limit],
                ).fetchall()
                pages = [_to_wiki_page(r) for r in rows]

        claims = []
        if claim_ids:
            matched = self._filter_ids_in_chunks("wiki_claims", claim_ids, vault_id)
            if matched:
                ph = ",".join("?" * len(matched))
                rows = self._db.execute(
                    f"SELECT * FROM wiki_claims WHERE id IN ({ph}) "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    [*matched, limit],
                ).fetchall()
                claims = [_to_wiki_claim(r) for r in rows]

        entities = []
        if entity_ids:
            matched = self._filter_ids_in_chunks("wiki_entities", entity_ids, vault_id)
            if matched:
                ph = ",".join("?" * len(matched))
                rows = self._db.execute(
                    f"SELECT * FROM wiki_entities WHERE id IN ({ph}) "
                    "ORDER BY canonical_name LIMIT ?",
                    [*matched, limit],
                ).fetchall()
                entities = [_to_wiki_entity(r) for r in rows]

        return {"pages": pages, "claims": claims, "entities": entities, "query": query}

    # -----------------------------------------------------------------------
    # Version History (DD-C003)
    # -----------------------------------------------------------------------

    def save_version(
        self,
        page_id: int,
        vault_id: int,
        edited_by: Optional[int] = None,
        commit: bool = True,
    ) -> Optional[WikiPageVersion]:
        """Snapshot current page state into wiki_page_versions before an update."""
        row = self._db.execute(
            "SELECT * FROM wiki_pages WHERE id = ? AND vault_id = ?",
            (page_id, vault_id),
        ).fetchone()
        if not row:
            return None
        d = _row_to_dict(row)
        now = datetime.utcnow().isoformat()
        cur = self._db.execute(
            """INSERT INTO wiki_page_versions
               (page_id, vault_id, title, markdown, summary, status, confidence, edited_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (page_id, vault_id, d["title"], d["markdown"], d.get("summary") or "",
             d["status"], d.get("confidence") or 0.0, edited_by, now),
        )
        if commit:
            self._db.commit()
        vrow = self._db.execute(
            "SELECT * FROM wiki_page_versions WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _to_page_version(vrow)

    def list_versions(self, page_id: int, limit: int = 20) -> list[WikiPageVersion]:
        """List version history for a page, most recent first.

        WIKI-003 (#515): versions saved within the same ``created_at`` second
        tie-break on descending insertion id (autoincrement, so id DESC is the
        insertion-order tie breaker). Without it, ``limit=1`` returned an
        arbitrary same-timestamp sibling — usually the OLDEST version.
        """
        rows = self._db.execute(
            "SELECT * FROM wiki_page_versions WHERE page_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (page_id, limit),
        ).fetchall()
        return [_to_page_version(r) for r in rows]

    # -----------------------------------------------------------------------
    # File Attachments (DD-C019)
    # -----------------------------------------------------------------------

    def attach_file(self, page_id: int, file_id: int, vault_id: int) -> Optional[WikiPageFile]:
        """Attach a file to a wiki page.

        Uses a plain INSERT so a duplicate (page_id, file_id) raises
        ``sqlite3.IntegrityError`` against the UNIQUE constraint. The route layer
        translates that into a 409 — using ``INSERT OR IGNORE`` here would
        silently swallow the conflict and make that 409 handler dead code.
        """
        now = datetime.utcnow().isoformat()
        try:
            self._db.execute(
                """INSERT INTO wiki_page_files (page_id, file_id, vault_id, created_at)
                   VALUES (?, ?, ?, ?)""",
                (page_id, file_id, vault_id, now),
            )
        except sqlite3.IntegrityError:
            self._db.rollback()
            raise
        self._db.commit()
        row = self._db.execute(
            "SELECT * FROM wiki_page_files WHERE page_id = ? AND file_id = ?",
            (page_id, file_id),
        ).fetchone()
        return _to_page_file(row) if row else None

    def detach_file(self, page_id: int, file_id: int, vault_id: int) -> bool:
        """Remove a file attachment from a wiki page."""
        cur = self._db.execute(
            "DELETE FROM wiki_page_files WHERE page_id = ? AND file_id = ? AND vault_id = ?",
            (page_id, file_id, vault_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    def list_page_files(self, page_id: int) -> list[WikiPageFile]:
        """List files attached to a wiki page.

        AC40 (#515): LEFT JOINs ``files`` so each row carries the attachment's
        ``filename`` for display; legacy keys (id/page_id/file_id/vault_id/
        created_at) are unchanged.
        """
        rows = self._db.execute(
            """SELECT pf.*, f.file_name AS filename
               FROM wiki_page_files pf
               LEFT JOIN files f ON f.id = pf.file_id
               WHERE pf.page_id = ?
               ORDER BY pf.created_at""",
            (page_id,),
        ).fetchall()
        return [_to_page_file(r) for r in rows]

    def get_page_by_file(self, vault_id: int, file_id: int) -> Optional[WikiPage]:
        """Return the page a file is associated with in ``wiki_page_files``.

        WIKI-009 (#515): document-page identity on recompile must be
        resolved through the page-file association (stable per file), not
        through a slug derived only from the file_name — two different
        files sharing a name would otherwise collide onto one page. If a
        file is (exceptionally) associated with several pages, the oldest
        association wins for determinism.
        """
        row = self._db.execute(
            "SELECT page_id FROM wiki_page_files WHERE vault_id = ? AND file_id = ? "
            "ORDER BY id LIMIT 1",
            (vault_id, file_id),
        ).fetchone()
        if not row:
            return None
        return self.get_page(row[0], load_relations=False)

    def list_pages_by_file(self, vault_id: int, file_id: int) -> list:
        """ALL pages a file is associated with (entity AND procedure pages).

        Issue #1162: the unqualifying-recompute lifecycle refreshes every
        file-associated page, not just the oldest association — procedure
        pages from a prior revision must go stale with their siblings.
        """
        rows = self._db.execute(
            "SELECT page_id FROM wiki_page_files WHERE vault_id = ? AND file_id = ? "
            "ORDER BY id",
            (vault_id, file_id),
        ).fetchall()
        pages = []
        for row in rows:
            page = self.get_page(row[0], load_relations=False)
            if page is not None:
                pages.append(page)
        return pages

    # -----------------------------------------------------------------------
    # Wiki Links (DD-C030)
    # -----------------------------------------------------------------------

    def sync_page_links(
        self, page_id: int, vault_id: int, markdown: str, commit: bool = True
    ) -> list[WikiPageLink]:
        """Parse [[slug]] and [[slug|display]] from markdown, resolve to page IDs,
        replace old links.

        ``commit=False`` lets a caller (e.g. ``update_page``) fold the link sync
        into its own transaction so the whole save is atomic.
        """
        # Extract all [[...]] wiki-link targets. F-006: support the
        # ``[[slug|display text]]`` form — the part before the pipe is the link
        # target, the part after is the human-readable label.
        raw_targets = re.findall(r"\[\[([^\]]+)\]\]", markdown)
        # (normalized_slug, link_text) pairs in document order.
        parsed: list[tuple[str, str]] = []
        for raw in raw_targets:
            target_part, _, display_part = raw.partition("|")
            slug = normalize_slug(target_part.strip())
            if not slug:
                continue
            link_text = (display_part.strip() or target_part.strip())
            parsed.append((slug, link_text))

        # F-009: resolve every distinct slug in a single query instead of one
        # SELECT per link.
        resolved: list[tuple[int, str]] = []
        unique_slugs = list({slug for slug, _ in parsed})
        if unique_slugs:
            placeholders = ",".join("?" * len(unique_slugs))
            rows_by_slug = {
                r["slug"]: r["id"]
                for r in self._db.execute(
                    f"SELECT id, slug FROM wiki_pages WHERE vault_id = ? AND slug IN ({placeholders})",
                    [vault_id, *unique_slugs],
                ).fetchall()
            }
            for slug, link_text in parsed:
                target_id = rows_by_slug.get(slug)
                if target_id is not None:
                    resolved.append((target_id, link_text))

        # Replace old links for this source page
        self._db.execute(
            "DELETE FROM wiki_page_links WHERE source_page_id = ? AND vault_id = ?",
            (page_id, vault_id),
        )
        now = datetime.utcnow().isoformat()
        for target_id, link_text in resolved:
            if target_id == page_id:
                continue  # skip self-links
            self._db.execute(
                """INSERT OR IGNORE INTO wiki_page_links
                   (source_page_id, target_page_id, vault_id, link_text, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (page_id, target_id, vault_id, link_text, now),
            )
        if commit:
            self._db.commit()

        rows = self._db.execute(
            "SELECT * FROM wiki_page_links WHERE source_page_id = ? AND vault_id = ?",
            (page_id, vault_id),
        ).fetchall()
        return [_to_page_link(r) for r in rows]

    def list_backlinks(self, page_id: int, vault_id: int) -> list[WikiPageLink]:
        """List pages that link TO this page (scoped to the page's vault).

        AC40 (#515): LEFT JOINs ``wiki_pages`` on the SOURCE page so each row
        carries the linking page's ``source_title`` / ``source_slug`` for
        display; legacy keys are unchanged.
        """
        rows = self._db.execute(
            """SELECT pl.*, wp.title AS source_title, wp.slug AS source_slug
               FROM wiki_page_links pl
               LEFT JOIN wiki_pages wp ON wp.id = pl.source_page_id
               WHERE pl.target_page_id = ? AND pl.vault_id = ?
               ORDER BY pl.created_at DESC""",
            (page_id, vault_id),
        ).fetchall()
        return [_to_page_link(r) for r in rows]

    # -----------------------------------------------------------------------
    # Activity Log (DD-C026)
    # -----------------------------------------------------------------------

    def log_activity(
        self,
        vault_id: int,
        action: str,
        target_type: str,
        target_id: int,
        user_id: Optional[int] = None,
        details: Optional[dict] = None,
        commit: bool = True,
    ) -> WikiActivityEntry:
        """Insert an entry into the wiki activity log."""
        now = datetime.utcnow().isoformat()
        details_json = json.dumps(details) if details else "{}"
        cur = self._db.execute(
            """INSERT INTO wiki_activity_log
               (vault_id, action, target_type, target_id, user_id, details_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (vault_id, action, target_type, target_id, user_id, details_json, now),
        )
        if commit:
            self._db.commit()
        row = self._db.execute(
            "SELECT * FROM wiki_activity_log WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _to_activity_entry(row)

    def list_activity(self, vault_id: int, limit: int = 50) -> list[WikiActivityEntry]:
        """List recent activity for a vault."""
        rows = self._db.execute(
            # id DESC tiebreaks equal timestamps: created_at has microsecond
            # resolution only, so same-instant rows otherwise come back in
            # arbitrary (insertion) order instead of newest-first.
            "SELECT * FROM wiki_activity_log WHERE vault_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (vault_id, limit),
        ).fetchall()
        return [_to_activity_entry(r) for r in rows]

    # -----------------------------------------------------------------------
    # Improved Claim Dedup (DD-C011)
    # -----------------------------------------------------------------------

    def find_claim_by_normalized_text(self, vault_id: int, claim_text: str) -> Optional[WikiClaim]:
        """Find a claim by normalized text using the indexed normalized_text column."""
        normalized = normalize_claim_text(claim_text)
        if not normalized:
            return None
        row = self._db.execute(
            "SELECT * FROM wiki_claims WHERE vault_id = ? AND normalized_text = ? LIMIT 1",
            (vault_id, normalized),
        ).fetchone()
        if row is None:
            return None
        claim = _to_wiki_claim(row)
        claim.sources = self._load_sources(claim.id)
        return claim

    # -----------------------------------------------------------------------
    # Bulk Operations (DD-C025)
    # -----------------------------------------------------------------------

    def bulk_update_pages(self, page_ids: list[int], vault_id: int, **kwargs: Any) -> list[WikiPage]:
        """Update multiple pages atomically. Either all succeed or none are committed."""
        results: list[WikiPage] = []
        try:
            for pid in page_ids:
                page = self.update_page(pid, vault_id, commit=False, **kwargs)
                if page:
                    results.append(page)
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return results

    def bulk_delete_pages(self, page_ids: list[int], vault_id: int) -> int:
        """Delete multiple pages atomically. Either all succeed or none are committed."""
        count = 0
        try:
            for pid in page_ids:
                if self.delete_page(pid, vault_id, commit=False):
                    count += 1
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return count
