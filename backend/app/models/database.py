"""
SQLite database initialization and schema for RAGAPPv3.

This module provides the database schema and initialization helper for the application.
"""

import asyncio
import contextvars
import logging
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
from queue import Empty, Full, Queue

from app.config import settings
from app.models.db_lease import ConnectionLease, lease_checkout, unregister_lease
from app.models.migration_journal import (
    MIGRATION_CONNECT_TIMEOUT_SECONDS,
    MIGRATION_JOURNAL_DDL,
    invalidate_derived_data,
    record_migration_outcome,
    record_schema_version,
)
from app.utils.slug import generate_org_slug

logger = logging.getLogger(__name__)

# Draft Room core schema (issue #435, specs/draft-room/SPEC.md section 5).
#
# Private, owner-scoped drafting projects.  Draft inputs live ONLY in these
# tables and under data/draft-room/; they never become `files` rows and never
# enter retrieval, Wiki, KMS, chat, ingestion, embedding, or indexing surfaces.
#
# Defined as its own constant, appended to SCHEMA below and executed verbatim by
# migrate_add_draft_room_core(), so a fresh database and a migrated database
# cannot drift apart.
_DRAFT_ROOM_CORE_DDL = """
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('rewrite','compose')),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
        'draft','queued','running','needs_review','ready','failed','cancelled','archived'
    )),
    tier TEXT NOT NULL DEFAULT 'standard' CHECK (tier IN (
        'standard','high_stakes','sensitive'
    )),
    brief_json TEXT NOT NULL DEFAULT '{}',
    lock_version INTEGER NOT NULL DEFAULT 1,
    ready_revision_id INTEGER,
    ready_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    ready_at TIMESTAMP,
    archived_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_drafts_owner_updated
    ON drafts(created_by, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_drafts_owner_vault_status
    ON drafts(created_by, vault_id, status);

CREATE TABLE IF NOT EXISTS draft_inputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN (
        'manuscript','reference','style','background','challenge'
    )),
    authority TEXT NOT NULL DEFAULT 'unknown' CHECK (authority IN (
        'primary','official','secondary','user_asserted','unknown'
    )),
    as_of_date TEXT,
    original_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    extension TEXT NOT NULL,
    media_type TEXT,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    content_sha256 TEXT NOT NULL,
    storage_relpath TEXT NOT NULL UNIQUE,
    parsed_text TEXT,
    parsed_text_sha256 TEXT,
    parsed_char_count INTEGER CHECK (parsed_char_count IS NULL OR parsed_char_count >= 0),
    parse_status TEXT NOT NULL DEFAULT 'pending' CHECK (parse_status IN (
        'pending','parsing','ready','failed','cancelled'
    )),
    parse_error TEXT,
    locked_spans_json TEXT NOT NULL DEFAULT '[]',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(draft_id, content_sha256)
);
CREATE INDEX IF NOT EXISTS idx_draft_inputs_draft_status
    ON draft_inputs(draft_id, parse_status);

CREATE TABLE IF NOT EXISTS draft_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    parent_revision_id INTEGER REFERENCES draft_revisions(id) ON DELETE SET NULL,
    job_id INTEGER,
    revision_no INTEGER NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('pipeline','manual')),
    content_md TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    sections_json TEXT NOT NULL DEFAULT '[]',
    citations_json TEXT NOT NULL DEFAULT '[]',
    qa_summary_json TEXT NOT NULL DEFAULT '{}',
    fact_status TEXT NOT NULL DEFAULT 'not_run' CHECK (fact_status IN (
        'not_run','running','passed','findings','invalidated'
    )),
    is_current INTEGER NOT NULL DEFAULT 0 CHECK (is_current IN (0,1)),
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(draft_id, revision_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_draft_revisions_one_current
    ON draft_revisions(draft_id) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS idx_draft_revisions_draft_created
    ON draft_revisions(draft_id, created_at DESC);

CREATE TABLE IF NOT EXISTS draft_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    vault_id INTEGER NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
    created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_type TEXT NOT NULL CHECK (job_type IN ('parse_input','compile')),
    input_id INTEGER REFERENCES draft_inputs(id) ON DELETE CASCADE,
    parent_job_id INTEGER REFERENCES draft_jobs(id) ON DELETE SET NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1),
    idempotency_key TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending','running','completed','failed','cancelled'
    )),
    active_stage TEXT,
    input_revision_id INTEGER REFERENCES draft_revisions(id) ON DELETE SET NULL,
    output_revision_id INTEGER REFERENCES draft_revisions(id) ON DELETE SET NULL,
    input_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    brief_snapshot_json TEXT NOT NULL DEFAULT '{}',
    model_snapshot_json TEXT NOT NULL DEFAULT '{}',
    prompt_bundle_version TEXT,
    start_stage TEXT CHECK (start_stage IS NULL OR start_stage IN (
        'research','outline','draft','lint','copy','standards','fact'
    )),
    compile_input_sha256 TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    model_call_count INTEGER NOT NULL DEFAULT 0,
    max_model_calls INTEGER NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    progress_percent REAL NOT NULL DEFAULT 0,
    cancel_requested_at TIMESTAMP,
    heartbeat_at TIMESTAMP,
    -- Lease-ownership columns (issue #559 stage 4): the shared JobLease
    -- primitive targets draft_jobs directly (queue discriminator = job_type),
    -- so fresh-DB DDL and the ALTER migration converge on this same set.
    worker_id TEXT,
    lease_generation INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_draft_jobs_claim
    ON draft_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_draft_jobs_draft_created
    ON draft_jobs(draft_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_draft_jobs_one_active_compile
    ON draft_jobs(draft_id)
    WHERE job_type = 'compile' AND status IN ('pending','running');
CREATE UNIQUE INDEX IF NOT EXISTS idx_draft_jobs_one_active_parse
    ON draft_jobs(input_id)
    WHERE job_type = 'parse_input' AND status IN ('pending','running');
CREATE UNIQUE INDEX IF NOT EXISTS idx_draft_jobs_idempotency
    ON draft_jobs(created_by, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS draft_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    job_id INTEGER REFERENCES draft_jobs(id) ON DELETE SET NULL,
    revision_id INTEGER REFERENCES draft_revisions(id) ON DELETE SET NULL,
    actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    event_type TEXT NOT NULL,
    event_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_draft_events_draft_created
    ON draft_events(draft_id, created_at DESC);
"""

# Draft Room pipeline schema (issue #436, specs/draft-room/SPEC.md section 5.5-5.6).
#
# Compile-pipeline stage checkpoints and retrieved-evidence snapshots.
#
# Defined as its own constant, appended to SCHEMA below and executed verbatim by
# migrate_add_draft_room_pipeline(), so a fresh database and a migrated database
# cannot drift apart.
_DRAFT_ROOM_PIPELINE_DDL = """
CREATE TABLE IF NOT EXISTS draft_job_stages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES draft_jobs(id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK (stage IN (
        'intake','research','outline','draft','lint','copy','standards','fact','assemble'
    )),
    attempt INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending','running','completed','failed','skipped','cancelled'
    )),
    input_sha256 TEXT NOT NULL,
    artifact_json TEXT NOT NULL DEFAULT '{}',
    artifact_sha256 TEXT,
    content_md TEXT,
    candidate_sha256 TEXT,
    semantic_changed INTEGER NOT NULL DEFAULT 0 CHECK (semantic_changed IN (0,1)),
    prompt_id TEXT,
    prompt_version TEXT,
    prompt_sha256 TEXT,
    model_name TEXT,
    temperature REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    error_code TEXT,
    error_message TEXT,
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    UNIQUE(job_id, stage, attempt)
);
CREATE INDEX IF NOT EXISTS idx_draft_job_stages_job
    ON draft_job_stages(job_id, id);

-- NOTE: file_id, wiki_page_id, wiki_claim_id, kms_entry_id are intentionally
-- plain snapshot columns, NOT foreign keys. Evidence rows are durable
-- historical snapshots of what was retrieved at compile time; deleting or
-- mutating the source file/wiki/KMS row later must never cascade-delete or
-- null out the evidence's recorded identity (SPEC.md 5.6). Exactly one
-- identity family is populated per row: draft_input -> draft_input_id;
-- document -> file_id; wiki -> wiki_page_id (+ optional wiki_claim_id);
-- kms -> kms_entry_id. That cross-column exclusivity is enforced by
-- DraftStore at insertion (SQLite CHECK constraints cannot reference the
-- NULL-ness of sibling columns conditionally per source_kind in a way that
-- stays readable here without duplicating the whole enum four times), but the
-- source_kind CHECK and the four partial identity indexes below are enforced
-- in SQL.
CREATE TABLE IF NOT EXISTS draft_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES draft_jobs(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN (
        'draft_input','document','wiki','kms'
    )),
    draft_input_id INTEGER REFERENCES draft_inputs(id) ON DELETE SET NULL,
    file_id INTEGER,
    wiki_page_id INTEGER,
    wiki_claim_id INTEGER,
    kms_entry_id INTEGER,
    chunk_uid TEXT,
    title TEXT NOT NULL,
    passage TEXT NOT NULL,
    passage_sha256 TEXT NOT NULL,
    source_content_sha256 TEXT NOT NULL,
    page_number INTEGER,
    section TEXT,
    retrieval_score REAL,
    authority TEXT NOT NULL DEFAULT 'unknown',
    as_of_date TEXT,
    source_updated_at TEXT,
    source_deleted_at TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(job_id, label),
    CHECK (
        (source_kind = 'draft_input' AND draft_input_id IS NOT NULL
            AND file_id IS NULL AND wiki_page_id IS NULL
            AND wiki_claim_id IS NULL AND kms_entry_id IS NULL)
        OR (source_kind = 'document' AND file_id IS NOT NULL
            AND draft_input_id IS NULL AND wiki_page_id IS NULL
            AND wiki_claim_id IS NULL AND kms_entry_id IS NULL)
        OR (source_kind = 'wiki' AND wiki_page_id IS NOT NULL
            AND draft_input_id IS NULL AND file_id IS NULL
            AND kms_entry_id IS NULL)
        OR (source_kind = 'kms' AND kms_entry_id IS NOT NULL
            AND draft_input_id IS NULL AND file_id IS NULL
            AND wiki_page_id IS NULL AND wiki_claim_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_draft_evidence_job_kind
    ON draft_evidence(job_id, source_kind);
CREATE INDEX IF NOT EXISTS idx_draft_evidence_document_identity
    ON draft_evidence(file_id) WHERE source_kind = 'document';
CREATE INDEX IF NOT EXISTS idx_draft_evidence_wiki_page_identity
    ON draft_evidence(wiki_page_id) WHERE source_kind = 'wiki';
CREATE INDEX IF NOT EXISTS idx_draft_evidence_wiki_claim_identity
    ON draft_evidence(wiki_claim_id) WHERE wiki_claim_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_draft_evidence_kms_identity
    ON draft_evidence(kms_entry_id) WHERE source_kind = 'kms';
"""

# Draft Room factuality schema (issue #436, specs/draft-room/SPEC.md section 5.7).
#
# Factuality tables (claims / claim sources / findings) that sit on top of
# `_DRAFT_ROOM_PIPELINE_DDL`.
#
# Defined as its own constant, appended to SCHEMA below and executed verbatim by
# migrate_add_draft_room_factuality(), so a fresh database and a migrated database
# cannot drift apart.
#
# Issue #517 (DRAFT-010): the claim span columns and their span hash are
# nullable. Every claim used to anchor to exact revision bytes, but a claim
# with no verifiable span (e.g. a paraphrase the checker cannot locate) must
# still be preserved in the ledger, and a non-NULL sentinel span would
# fabricate an anchor the claim does not have — NULL is the honest shape.
# Pre-existing databases are brought to this exact shape by
# migrate_relax_draft_claims_span_not_null(), which re-executes the same
# table definition over a rename-copy swap.
_DRAFT_ROOM_FACTUALITY_DDL = """
CREATE TABLE IF NOT EXISTS draft_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id INTEGER NOT NULL REFERENCES draft_revisions(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    claim_text TEXT NOT NULL,
    claim_sha256 TEXT,
    span_start INTEGER,
    span_end INTEGER,
    claim_type TEXT NOT NULL CHECK (claim_type IN ('factual','quote','opinion')),
    status TEXT NOT NULL CHECK (status IN (
        'supported','contradicted','ambiguous','stale','unsupported','opinion'
    )),
    severity TEXT NOT NULL CHECK (severity IN ('info','warning','blocker')),
    rationale TEXT NOT NULL DEFAULT '',
    retrieval_audit_json TEXT NOT NULL DEFAULT '{}',
    resolution TEXT NOT NULL DEFAULT 'open' CHECK (resolution IN (
        'open','resolved_by_revision','accepted','waived'
    )),
    resolved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    resolved_at TIMESTAMP,
    resolution_note TEXT,
    UNIQUE(revision_id, ordinal)
);

CREATE TABLE IF NOT EXISTS draft_claim_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL REFERENCES draft_claims(id) ON DELETE CASCADE,
    evidence_id INTEGER NOT NULL REFERENCES draft_evidence(id) ON DELETE CASCADE,
    relationship TEXT NOT NULL CHECK (relationship IN ('supports','contradicts','context')),
    exact_quote TEXT NOT NULL,
    passage_start INTEGER,
    passage_end INTEGER,
    lexical_overlap_score REAL CHECK (
        lexical_overlap_score IS NULL OR
        (lexical_overlap_score >= 0 AND lexical_overlap_score <= 1)
    ),
    UNIQUE(claim_id, evidence_id, relationship)
);

CREATE TABLE IF NOT EXISTS draft_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    revision_id INTEGER REFERENCES draft_revisions(id) ON DELETE CASCADE,
    job_id INTEGER REFERENCES draft_jobs(id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN (
        'boilerplate','style','preservation','factuality','quote','conflict','security','operational'
    )),
    severity TEXT NOT NULL CHECK (severity IN ('info','warning','blocker')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
        'open','applied','dismissed','waived','resolved_by_revision'
    )),
    waivable INTEGER NOT NULL DEFAULT 1 CHECK (waivable IN (0,1)),
    message TEXT NOT NULL,
    original_text TEXT,
    suggestion TEXT,
    span_start INTEGER,
    span_end INTEGER,
    span_text_sha256 TEXT,
    resolved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    resolved_at TIMESTAMP,
    resolution_note TEXT,
    waiver_rule_version TEXT,
    waiver_text_sha256 TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_draft_findings_open
    ON draft_findings(draft_id, status, severity);
"""

# Draft Room promotion provenance schema (issue #437, specs/draft-room/SPEC.md
# sections 3.4, 6.4, 9.3).
#
# Records that a draft input or revision was promoted into a normal vault
# document, without ever mutating the source input/revision row itself.
# `file_id` is intentionally a plain snapshot column, NOT a foreign key —
# matching the documented `draft_evidence.file_id` precedent above ("plain
# snapshot columns, NOT foreign keys ... deleting or mutating the source
# file/wiki/KMS row later must never cascade-delete or null out the
# [row]'s recorded identity"): deleting the promoted document later must
# never erase the provenance record of the promotion that created it. A
# provenance table that disappears when the thing it documents is deleted is
# not provenance.
#
# Defined as its own constant, appended to SCHEMA below and executed verbatim by
# migrate_add_draft_room_promotions(), so a fresh database and a migrated
# database cannot drift apart.
#: Split into table/index so the FK-rebuild migration can issue each as its
#: own ``conn.execute()`` inside one explicit transaction — ``executescript``
#: (needed for a multi-statement string) implicitly commits any pending
#: transaction first, which would make an in-progress rebuild's
#: ``ALTER TABLE RENAME`` permanent before the row copy could even run.
_DRAFT_ROOM_PROMOTIONS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS draft_promotions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
    source_type TEXT NOT NULL CHECK (source_type IN ('input','revision')),
    source_id INTEGER NOT NULL,
    source_sha256 TEXT NOT NULL,
    vault_id INTEGER NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    promoted_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""
_DRAFT_ROOM_PROMOTIONS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_draft_promotions_draft
    ON draft_promotions(draft_id);
"""
_DRAFT_ROOM_PROMOTIONS_DDL = _DRAFT_ROOM_PROMOTIONS_TABLE_DDL + _DRAFT_ROOM_PROMOTIONS_INDEX_DDL


# Draft Room evidence-reconciler state (issue #516, DRAFT-002/DRAFT-004).
#
# `draft_reconcile_cursor` is the single-row (id=1) keyset continuation cursor
# for the bounded startup Ready-evidence sweep: a sweep truncated by its
# max-drafts budget resumes after the last draft it scanned on the next run,
# instead of re-reading the same lowest-id Ready prefix forever. The cursor is
# reset to 0 whenever a sweep exhausts the Ready table.
# `draft_reconcile_backlog` records source invalidations whose historical
# evidence pass was truncated by the per-source cap, so the startup reconciler
# can durably continue them instead of silently dropping the remainder.
#
# Defined as its own constant, appended to SCHEMA below and executed verbatim by
# migrate_add_516_draft_reconcile_state(), so a fresh database and a migrated
# database cannot drift apart.
_DRAFT_RECONCILE_STATE_DDL = """
CREATE TABLE IF NOT EXISTS draft_reconcile_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    after_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS draft_reconcile_backlog (
    source_kind TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    next_offset INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (source_kind, source_id)
);
"""


# Multimodal artifact foundation (issue #460, multimodal RAG part 1).
#
# Canonical typed parse units ("atoms"), extracted binary assets, and per-stage
# ingestion progress. All owner tables cascade FROM files(id) so deleting a file
# removes its atoms/assets/stage rows. Asset *bytes* live on disk outside the
# database and require explicit, confined post-commit garbage collection via the
# durable tombstones in `artifact_delete_pending` (see app/services/artifact_store.py).
_MULTIMODAL_ARTIFACT_DDL = """
-- Ordered, typed, versioned parse atoms. UNIQUE(file_id, generation_hash,
-- ordinal) makes reprocessing an unchanged generation idempotent and a changed
-- generation a clean replacement (old-generation rows are retired by the
-- publication seam). atom_id is opaque and stable within one generation.
CREATE TABLE IF NOT EXISTS document_atoms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    atom_id TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    generation_hash TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('title','text','list','image','chart','table','equation','code','unknown')),
    raw_text TEXT,
    page_number INTEGER,
    bbox_json TEXT,
    bbox_coord_system TEXT,
    section_path_json TEXT,
    caption TEXT,
    parent_atom_id TEXT,
    asset_id TEXT,
    metadata_json TEXT,
    warnings_json TEXT,
    parser_fingerprint TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE(file_id, generation_hash, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_document_atoms_file
    ON document_atoms(file_id);
CREATE INDEX IF NOT EXISTS idx_document_atoms_generation
    ON document_atoms(generation_hash);

-- Extracted binary assets. Only validated relative storage paths are persisted;
-- the storage layer resolves them against the configured vault artifact root on
-- every read/delete and rejects traversal / symlink-reparse escapes.
CREATE TABLE IF NOT EXISTS document_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id TEXT NOT NULL,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    generation_hash TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    mime_type TEXT,
    width INTEGER,
    height INTEGER,
    byte_size INTEGER NOT NULL,
    metadata_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE(file_id, generation_hash, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_document_assets_file
    ON document_assets(file_id);

-- Per-stage ingestion/artifact state. `stage` is intentionally a free-form text
-- column so future enrichment stages (multimodal RAG parts 2/3) can be added
-- without a schema replacement; `status` carries the bounded v1 vocabulary.
CREATE TABLE IF NOT EXISTS ingestion_stage_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    atom_id INTEGER REFERENCES document_atoms(id) ON DELETE CASCADE,
    generation_hash TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','running','succeeded','partial','failed_retryable','failed_permanent','skipped_policy','skipped_not_applicable')),
    input_fingerprint TEXT,
    implementation_version TEXT,
    parser_id TEXT,
    model_id TEXT,
    prompt_id TEXT,
    config_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    started_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    completed_at TEXT
);
-- SQLite does not collapse multiple NULLs in a normal unique index, so file-scoped
-- (atom_id IS NULL) and atom-scoped (atom_id IS NOT NULL) identity each get their
-- own partial unique index.
CREATE UNIQUE INDEX IF NOT EXISTS idx_stage_file_scoped
    ON ingestion_stage_states(file_id, generation_hash, stage)
    WHERE atom_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_stage_atom_scoped
    ON ingestion_stage_states(file_id, generation_hash, atom_id, stage)
    WHERE atom_id IS NOT NULL;

-- Durable tombstone for binary asset filesystem cleanup. Rows are inserted in the
-- SAME transaction that removes the owning rows/generation, so a crash after the
-- DB commit cannot leak bytes permanently; a background sweep confincedly unlinks
-- each path and removes the tombstone only after success (or confirmed absence).
CREATE TABLE IF NOT EXISTS artifact_delete_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL,
    vault_id INTEGER NOT NULL,
    rel_path TEXT NOT NULL,
    generation_hash TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_artifact_delete_pending_vault
    ON artifact_delete_pending(vault_id);
"""


# Derived atom-enrichment records (issue #461). Immutable raw atoms are never
# rewritten; generated description/search fields live here, separately, with full
# non-secret provenance/fingerprint. UNIQUE(file_id, generation_hash, atom_id)
# keeps a regenerated description scoped to one atom+generation (old generations
# are retired by the publication seam). error_code/error_message carry bounded,
# safe, content-free codes only -- never raw provider errors, prompts, or content.
_ENRICHMENT_DERIVED_DDL = """
CREATE TABLE IF NOT EXISTS document_atom_enrichments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    atom_id TEXT NOT NULL,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    generation_hash TEXT NOT NULL,
    input_fingerprint TEXT,
    description TEXT,
    retrieval_aids_json TEXT,
    prompt_version TEXT,
    schema_version TEXT,
    impl_version TEXT,
    provider_snapshot_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    proxy_vector_id TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    completed_at TEXT,
    UNIQUE(file_id, generation_hash, atom_id)
);
CREATE INDEX IF NOT EXISTS idx_atom_enrichment_file
    ON document_atom_enrichments(file_id);
"""


# Versioned code/document canvas (issue #509).
#
# Chat-generated output becomes an independently identified, versioned artifact.
# `canvas_artifacts` carries the stable public identity (`artifact_uid`, minted
# server-side as "cav_" + token), the originating chat lineage (session/message/
# turn — message content is NEVER mutated; canvas edits are new version rows),
# and the cited-sources snapshot taken at create time (`source_refs_json`, a
# snapshot rather than a live reference because messages can be truncated or
# deleted). `canvas_versions` is the append-only history: each save, model
# range-edit, or restore appends a new row; nothing is ever updated or deleted,
# so history cannot be destroyed. Both tables cascade FROM their owners
# (chat_sessions / canvas_artifacts) so deleting a session removes its canvas
# data (deliberate data-lifecycle scoping, documented in the #509 release note).
#
# The same constant is executed by migrate_add_canvas_tables(), so a fresh
# database and a migrated database cannot drift apart.
_CANVAS_DDL = """
-- Artifact identity + current-version pointer. `current_version_no` is the
-- optimistic-concurrency counter guarded by append_version's BEGIN IMMEDIATE
-- transaction (UPDATE ... WHERE current_version_no = ? -> rowcount check).
CREATE TABLE IF NOT EXISTS canvas_artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_uid TEXT NOT NULL UNIQUE,
    session_id INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    message_id INTEGER,
    turn_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('code','document')),
    name TEXT NOT NULL,
    language TEXT,
    vault_id INTEGER,
    current_version_no INTEGER NOT NULL DEFAULT 1,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_canvas_artifacts_session
    ON canvas_artifacts(session_id);

-- Append-only version history. UNIQUE(artifact_id, version_no) makes a
-- double-append impossible even under a bug; `origin` distinguishes the create
-- seed, user saves, model range-edits (whose prompt/range metadata lives in
-- `model_edit_json`), and restores (which copy content only — model_edit_json
-- stays NULL so provenance is never fabricated).
CREATE TABLE IF NOT EXISTS canvas_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id INTEGER NOT NULL REFERENCES canvas_artifacts(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    name TEXT,
    content TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('created','user_edit','model_edit','restore')),
    model_edit_json TEXT,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE(artifact_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_canvas_versions_artifact
    ON canvas_versions(artifact_id);
"""


# Database schema definition
_GENERAL_IDENTITY_DDL = """
CREATE TABLE IF NOT EXISTS general_chat_installation (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    namespace TEXT NOT NULL DEFAULT (lower(hex(randomblob(16)))),
    installed_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE TABLE IF NOT EXISTS general_chat_identities (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    generation TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16)))),
    legacy INTEGER NOT NULL DEFAULT 0 CHECK(legacy IN (0,1))
);
-- New accounts cannot claim data addressed to a previously used numeric ID.
CREATE TRIGGER IF NOT EXISTS general_chat_identity_on_user_insert
AFTER INSERT ON users BEGIN
    INSERT OR REPLACE INTO general_chat_identities(user_id) VALUES (NEW.id);
END;
"""


_BASE_SCHEMA = """
-- Vaults table: stores document collection vaults
CREATE TABLE IF NOT EXISTS vaults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT DEFAULT '',
    owner_id INTEGER,
    org_id INTEGER,
    visibility TEXT DEFAULT 'private' CHECK (visibility IN ('private', 'org', 'public')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    enrichment_enabled INTEGER,
    -- NULL = inherit global chunk_enrichment_enabled; 1 = on; 0 = off
    multimodal_provider_enabled INTEGER
    -- NULL = inherit global multimodal_enrichment_enabled; 1 = on; 0 = off
);

-- Files table: stores uploaded file metadata
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    file_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    file_hash TEXT,
    file_size INTEGER NOT NULL,
    file_type TEXT,
    chunk_count INTEGER DEFAULT 0,
    chunks_failed INTEGER NOT NULL DEFAULT 0,
    -- Partial-success marker (issue #513 AC27): 1 = embedding/indexing
    -- completed with at least one failed chunk (chunks_failed > 0); retrievable
    -- content exists and chunk-scoped retry can repair the failures. Written
    -- by BOTH ingest paths on a partial success; the scan/sync path
    -- (process_file) also keeps status 'indexed' (frozen C6) and surfaces
    -- partial state ONLY via this column, while the upload/reindex path
    -- (process_existing_file) additionally lands in status 'partial'
    -- (frozen C27 requires a status-level distinction there).
    partial_embeddings INTEGER NOT NULL DEFAULT 0,
    -- 'cancelled' is the terminal status of a user-cancelled ingest (issue
    -- #783): the cancel route flips a pending/processing row to it and the
    -- worker's between-steps gate lands here on unwind.
    status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'indexed', 'partial', 'error', 'cancelled')),
    error_message TEXT,
    source TEXT DEFAULT 'upload',
    email_subject TEXT,
    email_sender TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    processed_at TIMESTAMP,
    modified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    document_date TEXT,
    supersedes_file_id INTEGER,
    ingestion_version INTEGER DEFAULT 1,
    active_generation_hash TEXT,
    -- Current owner token for generation-scoped stale-vector cleanup (issue #1500).
    -- Nullable for legacy rows and operations without an active ingest token.
    vector_ingest_token TEXT,
    -- Phase-aware progress (status stays in the canonical enum above —
    -- pending/processing/indexed/partial/error; async/queued/parsing/chunking/
    -- embedding live in `phase`).
    phase TEXT,
    phase_message TEXT,
    progress_percent REAL,
    processed_units INTEGER,
    total_units INTEGER,
    unit_label TEXT,
    phase_started_at TIMESTAMP,
    processing_started_at TIMESTAMP,
    wiki_pending INTEGER NOT NULL DEFAULT 0,
    enrichment_status TEXT,
    enrichment_error TEXT,
    enrichment_updated_at TIMESTAMP,
    enrichment_enabled INTEGER,
    -- NULL = inherit vault/global; 1 = on; 0 = off (per-file override)
    -- Structured parse-quality diagnostics (issue #514 PRODUCT-ENH-06): JSON
    -- written by the parse stage via build_extraction_diagnostics (page
    -- coverage, low-content pages, OCR use, tables/captions recovered).
    -- NULL until a diagnostics-aware parse has run for the file. Also added
    -- to existing databases by migrate_add_files_extraction_diagnostics.
    extraction_diagnostics TEXT,
    folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    FOREIGN KEY (vault_id) REFERENCES vaults(id)
);

-- User initiated ingest attempts retain provenance across file retries.
CREATE TABLE IF NOT EXISTS file_ingest_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    vault_id INTEGER NOT NULL REFERENCES vaults(id),
    actor_id TEXT NOT NULL,
    batch_id TEXT,
    original_filename TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('upload', 'retry')),
    attempt_number INTEGER NOT NULL,
    job_id INTEGER,
    settled_status TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(file_id, attempt_number)
);
CREATE INDEX IF NOT EXISTS idx_file_ingest_attempts_batch
    ON file_ingest_attempts(vault_id, actor_id, batch_id);

-- Per-chunk failure records for partial-embedding retry (Issue #396).
-- Unlike files.chunks_failed (an aggregate counter), this table stores the
-- identity + rebuild metadata of each chunk that failed to embed so a
-- chunk-scoped retry can re-embed only the failures without re-parsing.
CREATE TABLE IF NOT EXISTS failed_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    chunk_text TEXT NOT NULL,
    chunk_metadata TEXT NOT NULL,  -- JSON: raw_text, parent_window_*, chunk_position, page_number, chunk_bbox, chunk_scale, chunk_uid, parent_window_text
    error_reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_failed_chunks_file_id ON failed_chunks(file_id);

-- Advisory near-duplicate grouping (issue #513 W26).
-- ADVISORY ONLY: grouping never blocks, deletes, or rejects documents; distinct
-- revisions are always retained. One row per file (file_id UNIQUE); re-ingest
-- replaces the row (idempotent). `centroid` is the L2-normalized mean of the
-- file's current-generation chunk embeddings (float32 BLOB, `dim` dims).
-- `embedding_model` is the settings.embedding_model the centroid was computed
-- under (issue #697): rows are only compared in embedding space with centroids
-- recorded under the same model. NULL marks text-fingerprint rows (dim=256,
-- model-independent) and pre-column legacy rows (stamped by the migration).
-- `group_id` is shared across near-duplicate files in the same vault (cosine
-- of centroids >= settings.near_dup_threshold); `similarity` stores the cosine
-- against the matched row. `embedding_model` is declared LAST so fresh CREATEs
-- and the migration's appends-at-end ALTER TABLE place it at the same ordinal.
-- Also created for existing databases by migrate_add_document_near_dups.
CREATE TABLE IF NOT EXISTS document_near_dups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL UNIQUE,
    centroid BLOB NOT NULL,
    dim INTEGER NOT NULL,
    group_id TEXT,
    similarity REAL,
    computed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    embedding_model TEXT
);
CREATE INDEX IF NOT EXISTS idx_near_dups_vault ON document_near_dups(vault_id);

-- Full-text search index for document list metadata search
CREATE VIRTUAL TABLE IF NOT EXISTS files_search_fts USING fts5(
    file_name,
    file_type,
    status,
    source,
    email_subject,
    email_sender,
    document_date,
    content='files',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS files_search_fts_insert AFTER INSERT ON files BEGIN
    INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
    VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
END;

CREATE TRIGGER IF NOT EXISTS files_search_fts_delete AFTER DELETE ON files BEGIN
    INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
    VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
END;

CREATE TRIGGER IF NOT EXISTS files_search_fts_update AFTER UPDATE ON files BEGIN
    INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
    VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
    INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
    VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
END;

-- Memories table: stores processed document chunks with embeddings
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER,
    content TEXT NOT NULL,
    category TEXT,
    tags TEXT,       -- JSON array of tags
    source TEXT,     -- Source reference
    importance REAL NOT NULL DEFAULT 0.5,
    expires_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    -- Memory scope (issue #1168): 'personal' (used only for its author,
    -- created_by), 'vault' (used for every reader of vault_id) or 'global'
    -- (vault_id NULL, admin-only). NULL is a legacy row not yet backfilled by
    -- migrate_add_memory_scope and is read as vault (vault_id set) or global.
    scope TEXT CHECK (scope IS NULL OR scope IN ('personal', 'vault', 'global')),
    created_by INTEGER  -- author user id (NULL on rows written before #1168)
);

-- Full-text search virtual table for memories content
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content,
    category,
    content='memories',
    content_rowid='id'
);

-- Trigger to keep FTS index in sync with memories table (insert)
CREATE TRIGGER IF NOT EXISTS memories_fts_insert AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, category) VALUES (new.id, new.content, new.category);
END;

-- Trigger to keep FTS index in sync with memories table (delete)
CREATE TRIGGER IF NOT EXISTS memories_fts_delete AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, category) VALUES ('delete', old.id, old.content, old.category);
END;

-- Trigger to keep FTS index in sync with memories table (update)
CREATE TRIGGER IF NOT EXISTS memories_fts_update AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, category) VALUES ('delete', old.id, old.content, old.category);
    INSERT INTO memories_fts(rowid, content, category) VALUES (new.id, new.content, new.category);
END;

-- Chat sessions table: stores conversation sessions
CREATE TABLE IF NOT EXISTS chat_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    user_id INTEGER,
    title TEXT,
    forked_from_session_id INTEGER,
    fork_message_index INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (vault_id) REFERENCES vaults(id)
);

-- Chat messages table: stores individual messages within sessions
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL,
    sources TEXT,    -- JSON array of source references
    memories TEXT,   -- JSON array of memories used (M# labels) — NULL on legacy rows
    mode TEXT,       -- 'instant' | 'thinking' for assistant rows; NULL on legacy/user rows
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
);

-- Index for faster lookups
CREATE INDEX IF NOT EXISTS idx_chat_messages_session_id ON chat_messages(session_id);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_hash_vault_status ON files(file_hash, vault_id, status);
CREATE INDEX IF NOT EXISTS idx_files_vault_id ON files(vault_id);

-- Document actions for auditing admin operations
CREATE TABLE IF NOT EXISTS document_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    user_id TEXT,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    hmac_sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_document_actions_file_id ON document_actions(file_id);

-- Admin feature toggles
CREATE TABLE IF NOT EXISTS admin_toggles (
    feature TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Audit log for toggle changes
CREATE TABLE IF NOT EXISTS audit_toggle_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feature TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    user_id TEXT,
    ip TEXT,
    timestamp TEXT NOT NULL,
    key_version TEXT,
    hmac_sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS security_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    actor_user_id INTEGER,
    actor_username TEXT,
    target_user_id INTEGER,
    target_username TEXT,
    ip_address TEXT,
    user_agent TEXT,
    metadata_json TEXT,
    key_version TEXT NOT NULL,
    hmac_sha256 TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_security_audit_log_event_type ON security_audit_log(event_type);
CREATE INDEX IF NOT EXISTS idx_security_audit_log_actor_user_id ON security_audit_log(actor_user_id);
CREATE INDEX IF NOT EXISTS idx_security_audit_log_target_user_id ON security_audit_log(target_user_id);
CREATE INDEX IF NOT EXISTS idx_security_audit_log_created_at ON security_audit_log(created_at);

-- Secret key metadata for audit hashing
CREATE TABLE IF NOT EXISTS secret_keys (
    version TEXT PRIMARY KEY,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    description TEXT
);

-- System flags for maintenance mode and feature toggles
CREATE TABLE IF NOT EXISTS system_flags (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Settings key-value store for persistence across restarts
CREATE TABLE IF NOT EXISTS settings_kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Users table: stores user accounts for authentication
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    hashed_password TEXT NOT NULL,
    full_name TEXT DEFAULT '',
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('superadmin','admin','member','viewer')),
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_login_at TIMESTAMP,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TIMESTAMP
);

-- Organizations table: stores organization entities
CREATE TABLE IF NOT EXISTS organizations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    description TEXT DEFAULT '',
    slug TEXT UNIQUE,
    created_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (created_by) REFERENCES users(id)
);

-- Organization members table: links users to organizations with roles
CREATE TABLE IF NOT EXISTS org_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('owner','admin','member')),
    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    UNIQUE(org_id, user_id)
);

-- Organization invites table: expiring, resendable, revocable invite tokens
CREATE TABLE IF NOT EXISTS org_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK (role IN ('admin','member')),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by_user_id INTEGER,
    accepted_at TEXT,
    accepted_by_user_id INTEGER,
    revoked_at TEXT,
    FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE CASCADE,
    FOREIGN KEY (created_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY (accepted_by_user_id) REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_org_invites_token_hash ON org_invites(token_hash);

-- Groups table: stores permission groups within organizations
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE CASCADE,
    UNIQUE(org_id, name)
);

-- Group members table: links users to groups
CREATE TABLE IF NOT EXISTS group_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    UNIQUE(group_id, user_id)
);

-- User sessions table: stores refresh tokens for authentication
CREATE TABLE IF NOT EXISTS user_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    refresh_token_hash TEXT NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP,
    ip_address TEXT,
    user_agent TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- Access-token denylist: stores revoked access-token jti values so they
-- can be rejected before their natural expiry (15-min window).
CREATE TABLE IF NOT EXISTS access_token_denylist (
    jti TEXT PRIMARY KEY,
    user_id INTEGER,
    expires_at TEXT,
    revoked_at TEXT NOT NULL
);

-- Index on expires_at for opportunistic cleanup of expired entries
CREATE INDEX IF NOT EXISTS idx_access_token_denylist_expires ON access_token_denylist(expires_at);

-- Service accounts table: rotatable API keys for FR-014
-- Stores sha256 hashes of raw keys (never the plaintext). Raw key returned exactly once at issuance.
CREATE TABLE IF NOT EXISTS service_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_rotated_at TEXT,
    revoked_at TEXT,
    created_by TEXT,
    previous_key_hash TEXT,
    previous_key_expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_service_accounts_key_hash ON service_accounts(key_hash);

-- Indexes for auth tables
CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);
CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
CREATE INDEX IF NOT EXISTS idx_org_members_org_id ON org_members(org_id);
CREATE INDEX IF NOT EXISTS idx_org_members_user_id ON org_members(user_id);
CREATE INDEX IF NOT EXISTS idx_org_members_org_user ON org_members(org_id, user_id);
CREATE INDEX IF NOT EXISTS idx_group_members_group_id ON group_members(group_id);
CREATE INDEX IF NOT EXISTS idx_group_members_user_id ON group_members(user_id);
CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_user_sessions_refresh_hash ON user_sessions(refresh_token_hash);

-- Vault members table: direct user access to vaults
CREATE TABLE IF NOT EXISTS vault_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    permission TEXT NOT NULL DEFAULT 'read' CHECK (permission IN ('read','write','admin')),
    granted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    granted_by INTEGER,
    FOREIGN KEY (vault_id) REFERENCES vaults(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY (granted_by) REFERENCES users(id) ON DELETE SET NULL,
    UNIQUE(vault_id, user_id)
);

-- Vault group access table: group-based access to vaults
CREATE TABLE IF NOT EXISTS vault_group_access (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    permission TEXT NOT NULL DEFAULT 'read' CHECK (permission IN ('read','write','admin')),
    granted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    granted_by INTEGER,
    FOREIGN KEY (vault_id) REFERENCES vaults(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE CASCADE,
    FOREIGN KEY (granted_by) REFERENCES users(id) ON DELETE SET NULL,
    UNIQUE(vault_id, group_id)
);

-- Indexes for vault permission tables
CREATE INDEX IF NOT EXISTS idx_vault_members_vault_id ON vault_members(vault_id);
CREATE INDEX IF NOT EXISTS idx_vault_members_user_id ON vault_members(user_id);
CREATE INDEX IF NOT EXISTS idx_vault_group_access_vault_id ON vault_group_access(vault_id);
CREATE INDEX IF NOT EXISTS idx_vault_group_access_group_id ON vault_group_access(group_id);
CREATE INDEX IF NOT EXISTS idx_users_locked_until ON users(locked_until);
CREATE INDEX IF NOT EXISTS idx_user_sessions_expires ON user_sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_user_id ON chat_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_vault_id ON chat_sessions(vault_id);
CREATE INDEX IF NOT EXISTS idx_memories_vault_id ON memories(vault_id);
CREATE INDEX IF NOT EXISTS idx_memories_created_at ON memories(created_at);

-- ============================================================
-- Wiki / Knowledge Compiler tables
-- ============================================================

CREATE TABLE IF NOT EXISTS wiki_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    parent_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    page_type TEXT NOT NULL CHECK (page_type IN (
        'entity','procedure','system','acronym','qa',
        'contradiction','open_question','overview','manual')),
    markdown TEXT NOT NULL DEFAULT '',
    summary TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
        'draft','verified','stale','needs_review','archived')),
    confidence REAL DEFAULT 0.0,
    version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_compiled_at TIMESTAMP,
    UNIQUE(vault_id, slug)
);


CREATE TABLE IF NOT EXISTS wiki_memory_promotions (
    id INTEGER PRIMARY KEY,
    memory_id INTEGER REFERENCES memories(id) ON DELETE SET NULL,
    page_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
    detached_memory_id INTEGER REFERENCES memories(id) ON DELETE SET NULL,
    vault_id INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wiki_memory_promotions_memory
    ON wiki_memory_promotions(memory_id) WHERE memory_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_wiki_memory_promotions_detached
    ON wiki_memory_promotions(detached_memory_id, page_id) WHERE detached_memory_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_wiki_memory_promotions_page
    ON wiki_memory_promotions(page_id);

CREATE TABLE IF NOT EXISTS wiki_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    canonical_name TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT 'unknown',
    aliases_json TEXT DEFAULT '[]',
    description TEXT DEFAULT '',
    page_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(vault_id, canonical_name)
);

CREATE TABLE IF NOT EXISTS wiki_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    page_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
    claim_text TEXT NOT NULL,
    normalized_text TEXT,
    claim_type TEXT NOT NULL DEFAULT 'fact',
    subject TEXT,
    predicate TEXT,
    object TEXT,
    source_type TEXT NOT NULL CHECK (source_type IN (
        'document','memory','chat_synthesis','manual','mixed')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN (
        'active','contradicted','superseded','unverified','archived','needs_review')),
    confidence REAL DEFAULT 0.0,
    created_by INTEGER,
    -- 'deterministic' | 'llm_curator' | NULL (legacy / unknown).
    -- Distinct from `created_by` (user id) so a curator-authored claim
    -- can still record the operator who promoted/reviewed it.
    created_by_kind TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(vault_id, claim_text)
);

CREATE TABLE IF NOT EXISTS wiki_claim_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL REFERENCES wiki_claims(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL CHECK (source_kind IN (
        'document','memory','chat_message','manual','wiki')),
    file_id INTEGER,
    chunk_id TEXT,
    memory_id INTEGER,
    chat_message_id INTEGER,
    source_label TEXT,
    quote TEXT,
    char_start INTEGER,
    char_end INTEGER,
    page_number INTEGER,
    confidence REAL DEFAULT 0.0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS wiki_relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    subject_entity_id INTEGER REFERENCES wiki_entities(id) ON DELETE CASCADE,
    predicate TEXT NOT NULL,
    object_entity_id INTEGER REFERENCES wiki_entities(id) ON DELETE CASCADE,
    object_text TEXT,
    claim_id INTEGER REFERENCES wiki_claims(id) ON DELETE CASCADE,
    confidence REAL DEFAULT 0.0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(subject_entity_id, predicate, object_entity_id)
);

CREATE TABLE IF NOT EXISTS wiki_compile_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    trigger_type TEXT NOT NULL CHECK (trigger_type IN (
        'ingest','query','memory','manual','settings_reindex')),
    trigger_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending','running','completed','failed','cancelled')),
    error TEXT,
    result_json TEXT DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS wiki_lint_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    finding_type TEXT NOT NULL CHECK (finding_type IN (
        'contradiction','stale','orphan','missing_page',
        'unsupported_claim','duplicate_entity','weak_provenance')),
    severity TEXT NOT NULL DEFAULT 'medium' CHECK (severity IN (
        'low','medium','high','critical')),
    title TEXT NOT NULL,
    details TEXT DEFAULT '',
    related_page_ids_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_type(related_page_ids_json) = 'array'),
    related_claim_ids_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_type(related_claim_ids_json) = 'array'),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
        'open','acknowledged','resolved','dismissed','auto_resolved')),
    -- Producer provenance (issue #791): 'linter' rows are owned by the lint
    -- reconciler (the only origin it may auto-resolve); 'invalidation'
    -- (stale/weak_provenance), 'compiler' (unverified query-answer claims)
    -- and 'curator' rows are never force-resolved by a lint run. Any future
    -- rebuild of this table MUST enumerate this canonical shape, including
    -- the json CHECKs and the five-value status CHECK above.
    origin TEXT NOT NULL DEFAULT 'linter' CHECK (origin IN (
        'linter','invalidation','compiler','curator')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- FTS virtual tables for wiki search
CREATE VIRTUAL TABLE IF NOT EXISTS wiki_pages_fts USING fts5(
    title, summary, markdown,
    content='wiki_pages', content_rowid='id'
);

CREATE VIRTUAL TABLE IF NOT EXISTS wiki_claims_fts USING fts5(
    claim_text, subject, predicate, object,
    content='wiki_claims', content_rowid='id'
);

CREATE VIRTUAL TABLE IF NOT EXISTS wiki_entities_fts USING fts5(
    canonical_name, aliases_json, description,
    content='wiki_entities', content_rowid='id'
);

-- FTS triggers for wiki_pages
CREATE TRIGGER IF NOT EXISTS wiki_pages_fts_insert AFTER INSERT ON wiki_pages BEGIN
    INSERT INTO wiki_pages_fts(rowid, title, summary, markdown) VALUES (new.id, new.title, new.summary, new.markdown);
END;
CREATE TRIGGER IF NOT EXISTS wiki_pages_fts_delete AFTER DELETE ON wiki_pages BEGIN
    INSERT INTO wiki_pages_fts(wiki_pages_fts, rowid, title, summary, markdown) VALUES ('delete', old.id, old.title, old.summary, old.markdown);
END;
CREATE TRIGGER IF NOT EXISTS wiki_pages_fts_update AFTER UPDATE ON wiki_pages BEGIN
    INSERT INTO wiki_pages_fts(wiki_pages_fts, rowid, title, summary, markdown) VALUES ('delete', old.id, old.title, old.summary, old.markdown);
    INSERT INTO wiki_pages_fts(rowid, title, summary, markdown) VALUES (new.id, new.title, new.summary, new.markdown);
END;

-- FTS triggers for wiki_claims
CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_insert AFTER INSERT ON wiki_claims BEGIN
    INSERT INTO wiki_claims_fts(rowid, claim_text, subject, predicate, object) VALUES (new.id, new.claim_text, new.subject, new.predicate, new.object);
END;
CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_delete AFTER DELETE ON wiki_claims BEGIN
    INSERT INTO wiki_claims_fts(wiki_claims_fts, rowid, claim_text, subject, predicate, object) VALUES ('delete', old.id, old.claim_text, old.subject, old.predicate, old.object);
END;
CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_update AFTER UPDATE ON wiki_claims BEGIN
    INSERT INTO wiki_claims_fts(wiki_claims_fts, rowid, claim_text, subject, predicate, object) VALUES ('delete', old.id, old.claim_text, old.subject, old.predicate, old.object);
    INSERT INTO wiki_claims_fts(rowid, claim_text, subject, predicate, object) VALUES (new.id, new.claim_text, new.subject, new.predicate, new.object);
END;

-- FTS triggers for wiki_entities
CREATE TRIGGER IF NOT EXISTS wiki_entities_fts_insert AFTER INSERT ON wiki_entities BEGIN
    INSERT INTO wiki_entities_fts(rowid, canonical_name, aliases_json, description) VALUES (new.id, new.canonical_name, new.aliases_json, new.description);
END;
CREATE TRIGGER IF NOT EXISTS wiki_entities_fts_delete AFTER DELETE ON wiki_entities BEGIN
    INSERT INTO wiki_entities_fts(wiki_entities_fts, rowid, canonical_name, aliases_json, description) VALUES ('delete', old.id, old.canonical_name, old.aliases_json, old.description);
END;
CREATE TRIGGER IF NOT EXISTS wiki_entities_fts_update AFTER UPDATE ON wiki_entities BEGIN
    INSERT INTO wiki_entities_fts(wiki_entities_fts, rowid, canonical_name, aliases_json, description) VALUES ('delete', old.id, old.canonical_name, old.aliases_json, old.description);
    INSERT INTO wiki_entities_fts(rowid, canonical_name, aliases_json, description) VALUES (new.id, new.canonical_name, new.aliases_json, new.description);
END;

-- Indexes for wiki tables
CREATE INDEX IF NOT EXISTS idx_wiki_pages_vault_type_status ON wiki_pages(vault_id, page_type, status);
CREATE INDEX IF NOT EXISTS idx_wiki_pages_vault_slug ON wiki_pages(vault_id, slug);
CREATE INDEX IF NOT EXISTS idx_wiki_entities_vault_name ON wiki_entities(vault_id, canonical_name);
CREATE INDEX IF NOT EXISTS idx_wiki_claims_vault_page_status ON wiki_claims(vault_id, page_id, status);
CREATE INDEX IF NOT EXISTS idx_wiki_claim_sources_claim_id ON wiki_claim_sources(claim_id);
CREATE INDEX IF NOT EXISTS idx_wiki_claim_sources_memory_id ON wiki_claim_sources(memory_id);
CREATE INDEX IF NOT EXISTS idx_wiki_compile_jobs_vault_status ON wiki_compile_jobs(vault_id, status);
CREATE INDEX IF NOT EXISTS idx_wiki_lint_findings_vault_status_severity ON wiki_lint_findings(vault_id, status, severity);

-- Wiki page version history (DD-C003)
CREATE TABLE IF NOT EXISTS wiki_page_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
    vault_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    markdown TEXT NOT NULL DEFAULT '',
    summary TEXT DEFAULT '',
    status TEXT NOT NULL,
    confidence REAL DEFAULT 0.0,
    edited_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_wiki_page_versions_page ON wiki_page_versions(page_id);

-- Wiki page file attachments (DD-C019)
CREATE TABLE IF NOT EXISTS wiki_page_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    vault_id INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(page_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_wiki_page_files_page ON wiki_page_files(page_id);
CREATE INDEX IF NOT EXISTS idx_wiki_page_files_file ON wiki_page_files(file_id);

-- Wiki inter-page links and backlinks (DD-C030)
CREATE TABLE IF NOT EXISTS wiki_page_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
    target_page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
    vault_id INTEGER NOT NULL,
    link_text TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_page_id, target_page_id)
);
CREATE INDEX IF NOT EXISTS idx_wiki_page_links_source ON wiki_page_links(source_page_id);
CREATE INDEX IF NOT EXISTS idx_wiki_page_links_target ON wiki_page_links(target_page_id);

-- Wiki activity log (DD-C026)
CREATE TABLE IF NOT EXISTS wiki_activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN (
        'page_created','page_updated','page_deleted',
        'claim_created','claim_updated','claim_deleted',
        'entity_created','entity_updated',
        'job_completed','job_failed',
        'lint_resolved','lint_dismissed')),
    target_type TEXT NOT NULL CHECK (target_type IN (
        'page','claim','entity','job','lint_finding')),
    target_id INTEGER NOT NULL,
    user_id INTEGER,
    details_json TEXT DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_wiki_activity_log_vault ON wiki_activity_log(vault_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wiki_activity_log_page_created_target
    ON wiki_activity_log(vault_id, target_id)
    WHERE action = 'page_created' AND target_type = 'page';
CREATE INDEX IF NOT EXISTS idx_wiki_activity_log_source_memory
    ON wiki_activity_log(json_extract(
        CASE WHEN json_valid(details_json) THEN details_json ELSE '{}' END, '$.source_memory_id'
    ))
    WHERE action = 'page_created' AND target_type = 'page';

-- ============================================================
-- KMS / Knowledge Management tables (user-curated documentation)
-- ============================================================

CREATE TABLE IF NOT EXISTS kms_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    summary TEXT DEFAULT '',
    tags_json TEXT DEFAULT '[]',
    source_type TEXT NOT NULL DEFAULT 'manual' CHECK (source_type IN (
        'manual','document','import')),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
        'draft','published','archived')),
    created_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_compiled_at TIMESTAMP,
    content_edited_by_user INTEGER NOT NULL DEFAULT 0,
    UNIQUE(vault_id, slug)
);

CREATE TABLE IF NOT EXISTS kms_compile_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    trigger_type TEXT NOT NULL CHECK (trigger_type IN (
        'ingest','manual','settings_reindex')),
    trigger_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending','running','completed','failed','cancelled')),
    error TEXT,
    result_json TEXT DEFAULT '{}',
    input_json TEXT DEFAULT '{}',
    retry_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP
);

-- FTS index over KMS entry content (title + summary + body + tags)
CREATE VIRTUAL TABLE IF NOT EXISTS kms_entries_fts USING fts5(
    title, summary, body, tags_json,
    content='kms_entries', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS kms_entries_fts_insert AFTER INSERT ON kms_entries BEGIN
    INSERT INTO kms_entries_fts(rowid, title, summary, body, tags_json) VALUES (new.id, new.title, new.summary, new.body, new.tags_json);
END;
CREATE TRIGGER IF NOT EXISTS kms_entries_fts_delete AFTER DELETE ON kms_entries BEGIN
    INSERT INTO kms_entries_fts(kms_entries_fts, rowid, title, summary, body, tags_json) VALUES ('delete', old.id, old.title, old.summary, old.body, old.tags_json);
END;
CREATE TRIGGER IF NOT EXISTS kms_entries_fts_update AFTER UPDATE ON kms_entries BEGIN
    INSERT INTO kms_entries_fts(kms_entries_fts, rowid, title, summary, body, tags_json) VALUES ('delete', old.id, old.title, old.summary, old.body, old.tags_json);
    INSERT INTO kms_entries_fts(rowid, title, summary, body, tags_json) VALUES (new.id, new.title, new.summary, new.body, new.tags_json);
END;

CREATE INDEX IF NOT EXISTS idx_kms_entries_vault_status ON kms_entries(vault_id, status);
CREATE INDEX IF NOT EXISTS idx_kms_entries_vault_slug ON kms_entries(vault_id, slug);
CREATE INDEX IF NOT EXISTS idx_kms_entries_file_id ON kms_entries(file_id);
CREATE INDEX IF NOT EXISTS idx_kms_compile_jobs_vault_status ON kms_compile_jobs(vault_id, status);

CREATE TABLE IF NOT EXISTS document_reindex_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER,
    trigger_type TEXT NOT NULL DEFAULT 'manual' CHECK (trigger_type IN ('manual','api','settings_reindex')),
    trigger_id TEXT,
    -- 'interrupted' (issue #513 W12): terminal status assigned at startup/shutdown
    -- to jobs found 'running' — a previous process died mid-job; pending jobs are
    -- re-enqueued separately.
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','completed','failed','cancelled','interrupted')),
    error TEXT,
    result_json TEXT DEFAULT '{}',
    input_json TEXT DEFAULT '{}',
    retry_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_document_reindex_jobs_vault_status ON document_reindex_jobs(vault_id, status);

-- ============================================================
-- Document organization tags (user-curated, vault-scoped)
-- ============================================================

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(vault_id, name),
    FOREIGN KEY (vault_id) REFERENCES vaults(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS document_tags (
    file_id INTEGER NOT NULL,
    tag_id INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (file_id, tag_id),
    FOREIGN KEY (file_id) REFERENCES files(id) ON DELETE CASCADE,
    FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tags_vault ON tags(vault_id);
CREATE INDEX IF NOT EXISTS idx_document_tags_tag_id ON document_tags(tag_id);

-- ============================================================
-- Document folders (user-curated hierarchy, vault-scoped)
-- ============================================================

CREATE TABLE IF NOT EXISTS folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    parent_folder_id INTEGER,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (vault_id) REFERENCES vaults(id) ON DELETE CASCADE,
    FOREIGN KEY (parent_folder_id) REFERENCES folders(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_folders_vault ON folders(vault_id);
CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_folder_id);

-- Pending vector-store chunk deletions: recorded when a document delete could
-- not remove the file's LanceDB chunks so a background sweep can retry and
-- orphaned chunks never stay silently searchable (Issue #219).
CREATE TABLE IF NOT EXISTS vector_delete_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL,
    vault_id INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_vector_delete_pending_file_id ON vector_delete_pending(file_id);
-- NOTE: the idx_files_folder_id index is created by migrate_add_folders(), not
-- here. The files table's executescript path also runs against pre-existing
-- (legacy) databases where files.folder_id may not exist yet; indexing it here
-- would raise "no such column: folder_id" before the migration adds the column.

-- ============================================================
-- Prompt versioning (FR-007)
-- ============================================================

CREATE TABLE IF NOT EXISTS prompt_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    is_active INTEGER NOT NULL DEFAULT 0,
    created_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_prompt_versions_is_active ON prompt_versions(is_active);

-- Per-organization prompt overrides (FR-007 part 2)
CREATE TABLE IF NOT EXISTS prompt_org_overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL UNIQUE,
    version TEXT NOT NULL,
    set_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    set_by TEXT,
    FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_prompt_org_overrides_org_id ON prompt_org_overrides(org_id);

-- A/B experiments for prompt variants (FR-007 part 3)
CREATE TABLE IF NOT EXISTS prompt_ab_experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    control_version TEXT NOT NULL,
    challenger_version TEXT NOT NULL,
    split_pct INTEGER NOT NULL DEFAULT 50
        CHECK (split_pct >= 0 AND split_pct <= 100),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'ended')),
    winner TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    ended_at TEXT
);

-- Per-subject exposure log: one row per unique subject+experiment assignment.
-- subject_key is a deterministic hash of (org_id/user_id/session) so the
-- same subject always gets the same variant (sticky).  Uses INSERT OR IGNORE
-- for idempotent exposure recording (same subject revisiting the same experiment
-- does not double-count).
CREATE TABLE IF NOT EXISTS prompt_ab_exposures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id INTEGER NOT NULL REFERENCES prompt_ab_experiments(id) ON DELETE CASCADE,
    subject_key TEXT NOT NULL,
    assigned_variant TEXT NOT NULL CHECK (assigned_variant IN ('control', 'challenger')),
    exposed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE(experiment_id, subject_key)
);
CREATE INDEX IF NOT EXISTS idx_prompt_ab_exposures_experiment_id ON prompt_ab_exposures(experiment_id);
"""

# The full schema. All operands are static DDL literals defined above with no
# interpolation and no caller input; the concatenation exists so that
# _DRAFT_ROOM_CORE_DDL / _DRAFT_ROOM_PIPELINE_DDL each have exactly one
# definition, shared by SCHEMA and by their respective migrate_add_* functions,
# and therefore cannot drift apart.
# static DDL only
# Quality reports / eval cases (issue #237, PRODUCT-ENH-12): structured
# user-facing quality feedback bound to the immutable message identity and
# provenance available at HEAD, and operator-converted replayable eval cases.
# Also created by migrate_add_quality_reports / migrate_add_quality_eval_cases
# (repo double-definition pattern).
_QUALITY_REPORTS_DDL = """
CREATE TABLE IF NOT EXISTS quality_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    note TEXT,
    turn_id TEXT,
    seq INTEGER,
    config_ref TEXT NOT NULL,
    source_file_hashes TEXT NOT NULL DEFAULT '[]',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_quality_reports_session
    ON quality_reports(session_id, created_at);

CREATE TABLE IF NOT EXISTS quality_eval_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES quality_reports(id) ON DELETE CASCADE,
    query TEXT NOT NULL,
    expected_outcome TEXT NOT NULL,
    provenance TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_quality_eval_cases_report
    ON quality_eval_cases(report_id);
"""

#: The quality idempotency UNIQUE indexes (issue #800) are deliberately NOT
#: part of _QUALITY_REPORTS_DDL/SCHEMA: migrate_add_quality_reports and the
#: schema-convergence step both executescript() the shared DDL, and a legacy
#: database still holding duplicate rows would fail CREATE UNIQUE INDEX
#: before the convergence migration (migrate_add_quality_idempotency_indexes)
#: ever runs. That migration alone owns these indexes — it converges the
#: duplicates (re-parent cases, dedup, delete) BEFORE creating them, and it
#: is idempotent so fresh databases (empty tables) get them on their first
#: run_migrations too.

# Per-turn stream event log (issue #555). Every replayable SSE frame of a
# durable chat turn is persisted here keyed by (session_id, turn_id, seq) so a
# reconnecting client that sends `Last-Event-ID` can be served exactly the
# missed frames. `session_id` is part of the primary key because client-supplied
# turn_ids are unique only within a session (same scoping as
# idx_chat_messages_session_turn_role); `payload` stores the exact SSE data JSON
# the wire carried so initial and replayed frames are byte-identical. Heartbeat
# comments are never logged (they are transport keepalives, not events).
#
# The same constant is executed by migrate_add_chat_stream_events(), so a fresh
# database and a migrated database cannot drift apart (repo double-definition
# pattern).
_CHAT_STREAM_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS chat_stream_events (
    session_id INTEGER NOT NULL,
    turn_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    payload TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, turn_id, seq)
);
"""

# First-run onboarding milestone state (issue #782, UI-ENH-07 stage 2).
# vault_created / upload_indexed / first_question_asked are DERIVED at read
# time from vaults/files/chat rows; this table persists only the two facts no
# other table records — the first citation open and the checklist dismissal.
_USER_ONBOARDING_STATE_DDL = """
CREATE TABLE IF NOT EXISTS user_onboarding_state (
    user_id INTEGER PRIMARY KEY,
    citation_opened_at TEXT,
    checklist_dismissed_at TEXT,
    updated_at TEXT
);
"""

SCHEMA = (
    _BASE_SCHEMA
    + _DRAFT_ROOM_CORE_DDL
    + _DRAFT_ROOM_PIPELINE_DDL
    + _DRAFT_ROOM_FACTUALITY_DDL
    + _DRAFT_ROOM_PROMOTIONS_DDL
    + _DRAFT_RECONCILE_STATE_DDL
    + _MULTIMODAL_ARTIFACT_DDL
    + _ENRICHMENT_DERIVED_DDL
    + _CANVAS_DDL
    + _CHAT_STREAM_EVENTS_DDL
    + _USER_ONBOARDING_STATE_DDL
    # Recovery journal (issue #512): records migration phase/outcome, schema
    # version and authoritative index generation. Defined in
    # app.models.migration_journal and also created by
    # migrate_add_migration_journal (repo double-definition pattern).
    + MIGRATION_JOURNAL_DDL
    + _QUALITY_REPORTS_DDL
    + _GENERAL_IDENTITY_DDL
)  # SCHEMA concatenates module-level DDL literal constants



def init_db(sqlite_path: str) -> None:
    """
    Initialize the SQLite database with the schema.

    Args:
        sqlite_path: Path to the SQLite database file.

    Raises:
        sqlite3.Error: If database initialization fails.
    """
    # Ensure parent directory exists
    db_path = Path(sqlite_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Connect and execute schema
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        migrate_add_user_id_to_chat_sessions(sqlite_path, conn=conn)
        existing_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "files" in existing_tables:
            existing_file_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
            }
            for name, ddl in (
                ("vault_id", "INTEGER NOT NULL DEFAULT 1"),
                ("file_size", "INTEGER DEFAULT 0"),
                ("file_type", "TEXT"),
                ("source", "TEXT NOT NULL DEFAULT 'upload'"),
                ("email_subject", "TEXT"),
                ("email_sender", "TEXT"),
                ("modified_at", "TIMESTAMP DEFAULT NULL"),
                ("document_date", "TEXT"),
                ("supersedes_file_id", "INTEGER"),
                ("ingestion_version", "INTEGER DEFAULT 1"),
                ("wiki_pending", "INTEGER NOT NULL DEFAULT 0"),
                ("enrichment_status", "TEXT"),
                ("enrichment_error", "TEXT"),
                ("enrichment_updated_at", "TIMESTAMP"),
                ("enrichment_enabled", "INTEGER"),
                ("chunks_failed", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in existing_file_cols:
                    conn.execute(f"ALTER TABLE files ADD COLUMN {name} {ddl}")

        # Legacy-schema pre-guards (issue #690, T1-05-K-01): SCHEMA declares
        # indexes over columns that older databases may predate (no ALTER
        # path ever added users.locked_until; memories.vault_id's ALTER lives
        # in migrate_add_vaults, which runs after init_db). ALTER them in
        # before executescript so init_db cannot abort before migration #1.
        if "users" in existing_tables:
            user_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if "locked_until" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN locked_until TIMESTAMP")
        if "memories" in existing_tables:
            memory_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
            }
            if "vault_id" not in memory_cols:
                conn.execute("ALTER TABLE memories ADD COLUMN vault_id INTEGER")

        conn.executescript(SCHEMA)
        migrate_add_general_chat_identities(conn)
        conn.commit()
    finally:
        conn.close()


def migrate_add_general_chat_identities(conn: sqlite3.Connection) -> None:
    """Seed the pre-upgrade population only once, under the same writer lock.

    run_migrations calls init_db on every boot. Reinstalling the trigger or
    re-opening this database must never reclassify a new user as legacy.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not conn.execute("SELECT 1 FROM general_chat_installation").fetchone():
            conn.execute(
                "INSERT OR IGNORE INTO general_chat_identities(user_id, legacy) SELECT id, 1 FROM users"
            )
            conn.execute("INSERT INTO general_chat_installation(singleton) VALUES(1)")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _widen_files_hash_vault_unique_index(conn: sqlite3.Connection) -> None:
    """Create/upgrade ``idx_files_hash_vault_indexed`` to the widened WHERE.

    Issue #693 / T1-05-K2-09: the partial unique index over
    ``(file_hash, vault_id)`` covers ``status IN ('indexed', 'partial')`` so a
    truthfully-partial document owns its content slot exactly like an indexed
    one. Idempotent and cheap on re-runs: a ``sqlite_master`` staleness check
    skips the swap when the index already carries the widened predicate, so
    boots do not rebuild the index. The DROP+CREATE run inside an explicit
    ``BEGIN IMMEDIATE`` because Python 3.11 sqlite3 autocommits DDL outside a
    transaction — a bare DROP followed by a failing CREATE would leave the
    database with no uniqueness at all. On IntegrityError (legacy databases
    holding a partial+indexed pair for one hash+vault) the rollback restores
    the previous index, whose presence is verified afterwards.
    """
    index_name = "idx_files_hash_vault_indexed"
    widened_sql = (
        f"CREATE UNIQUE INDEX {index_name} ON files(file_hash, vault_id) "
        "WHERE file_hash IS NOT NULL AND status IN ('indexed','partial')"
    )
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
        (index_name,),
    ).fetchone()
    current_sql = None
    if row is not None:
        current_sql = row["sql"] if isinstance(row, sqlite3.Row) else row[0]
    if current_sql is not None and "partial" in current_sql:
        return

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"DROP INDEX IF EXISTS {index_name}")
        conn.execute(widened_sql)
        conn.commit()
    except sqlite3.IntegrityError as e:
        conn.rollback()
        surviving = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
            (index_name,),
        ).fetchone()
        logger.warning(
            "Could not widen unique file-hash index to include partial rows "
            "(duplicate hash+vault rows across indexed/partial exist): %s. "
            "%s",
            e,
            "The previous narrow index was preserved."
            if surviving is not None
            else "No index survived; it will be retried on the next boot "
            "after duplicates are removed.",
        )


def _preserve_autoincrement_high_water(
    conn: sqlite3.Connection, backup_table: str, canonical_table: str
) -> None:
    """Keep a rename-rebuild from reissuing AUTOINCREMENT ids (issue #701).

    ``DROP TABLE`` destroys the dropped table's ``sqlite_sequence`` row, and
    a freshly recreated AUTOINCREMENT table starts its counter at
    ``max(copied id)`` — ids of rows deleted before the rebuild would be
    reissued afterward. Call this immediately before the backup DROP —
    inside the rebuild transaction at the main-swap sites, or in the
    autocommit recovery prologue at the stale-backup sites (each statement
    there self-commits, and the preserve-before-drop ordering plus this
    helper's idempotence make crash-resume converge). It raises the
    canonical table's counter to at least the backup's recorded high-water
    mark. ``sqlite_sequence`` is documented as writable by ordinary DML
    (https://sqlite.org/autoinc.html). No-ops when the backup has no
    sequence row (never inserted), no AUTOINCREMENT table exists, the
    stored value is not a usable integer, or the value is outside the
    plausible AUTOINCREMENT range — a corrupt ``seq`` is skipped (the
    pre-#701 behavior) rather than aborting the migration or copying an
    id-exhausting counter onto the canonical table.
    """
    try:
        row = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = ?", (backup_table,)
        ).fetchone()
    except sqlite3.OperationalError:
        return
    if row is None or row[0] is None:
        return
    try:
        high_water = int(row[0])
    except (TypeError, ValueError, OverflowError):
        # Corrupted/unrepresentable seq: skip preservation instead of
        # failing the migration or copying garbage (issue #701 review).
        return
    if not 0 < high_water < 2 ** 62:
        return
    conn.execute(
        "UPDATE sqlite_sequence SET seq = ? WHERE name = ? AND seq < ?",
        (high_water, canonical_table, high_water),
    )
    conn.execute(
        "INSERT INTO sqlite_sequence (name, seq) SELECT ?, ?"
        " WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = ?)",
        (canonical_table, high_water, canonical_table),
    )

def run_migrations(sqlite_path: str) -> None:
    """
    Run database migrations to initialize the schema.

    This function calls init_db to create the database and apply the schema.
    It is intended to be called during application startup to ensure the
    database is properly initialized.

    Args:
        sqlite_path: Path to the SQLite database file.

    Returns:
        None
    """
    init_db(sqlite_path)
    migrate_add_migration_journal(sqlite_path)

    # Shared job-lease table (issue #559): one DB-claimed lease model for the
    # background workers. Idempotent (IF NOT EXISTS), so it converges on fresh
    # and legacy databases alike.
    from app.services.job_lease import ensure_jobs_schema

    _jobs_conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        ensure_jobs_schema(_jobs_conn)
    finally:
        _jobs_conn.close()

    # Migrate refresh token index from non-unique to unique
    _us_journal = "run_migrations_user_sessions_refresh_hash_unique"
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        # Check if a unique index already exists (from prior migration run)
        cursor = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_user_sessions_refresh_hash'"
        )
        row = cursor.fetchone()
        needs_migration = False
        if not row:
            # No index at all — check for duplicate hashes before creating unique index
            dup_cursor = conn.execute(
                "SELECT refresh_token_hash, COUNT(*) as cnt FROM user_sessions GROUP BY refresh_token_hash HAVING cnt > 1"
            )
            if dup_cursor.fetchone():
                needs_migration = True
            # Create unique index directly (with or without dedup)
            conn.execute("DROP INDEX IF EXISTS idx_user_sessions_refresh_hash")
            if needs_migration:
                # Destructive-dedup record (issue #699 AC5 class): count +
                # log + journal row inside the delete's transaction.
                _doomed = conn.execute(
                    "SELECT COUNT(*) FROM user_sessions WHERE id NOT IN ("
                    "SELECT MAX(id) FROM user_sessions GROUP BY refresh_token_hash)"
                ).fetchone()[0]
                logger.info(
                    "run_migrations: deleting %d duplicate user_sessions row(s) "
                    "(unrecoverable; keeping highest id per refresh_token_hash)",
                    _doomed,
                )
                conn.execute(
                    "DELETE FROM user_sessions WHERE id NOT IN (SELECT MAX(id) FROM user_sessions GROUP BY refresh_token_hash)"
                )
                record_migration_outcome(
                    conn, migration_name=_us_journal, phase="succeeded",
                    outcome="ok",
                    detail=f"deduplicated user_sessions rows deleted: {_doomed}",
                )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_sessions_refresh_hash ON user_sessions(refresh_token_hash)"
            )
        elif row[0] and "UNIQUE" not in row[0].upper():
            # Non-unique index exists — migrate to unique
            conn.execute("DROP INDEX IF EXISTS idx_user_sessions_refresh_hash")
            _doomed = conn.execute(
                "SELECT COUNT(*) FROM user_sessions WHERE id NOT IN ("
                "SELECT MAX(id) FROM user_sessions GROUP BY refresh_token_hash)"
            ).fetchone()[0]
            if _doomed:
                logger.info(
                    "run_migrations: deleting %d duplicate user_sessions row(s) "
                    "(unrecoverable; keeping highest id per refresh_token_hash)",
                    _doomed,
                )
            conn.execute(
                "DELETE FROM user_sessions WHERE id NOT IN (SELECT MAX(id) FROM user_sessions GROUP BY refresh_token_hash)"
            )
            record_migration_outcome(
                conn, migration_name=_us_journal, phase="succeeded", outcome="ok",
                detail=f"deduplicated user_sessions rows deleted: {_doomed}",
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_sessions_refresh_hash ON user_sessions(refresh_token_hash)"
            )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        # Issue #699 review (PRR-001): the dedup attempt must end in a
        # terminal journal outcome even when it fails; the rollback discarded
        # any in-transaction count row, so record the failure on its own
        # committed transaction.
        record_migration_outcome(
            conn, migration_name=_us_journal,
            phase="failed", outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        conn.commit()
        raise
    finally:
        conn.close()

    migrate_add_vaults(sqlite_path)
    migrate_add_email_columns(sqlite_path)
    migrate_add_file_metadata_columns(sqlite_path)
    migrate_add_user_org_tables(sqlite_path)
    migrate_add_vault_permission_columns(sqlite_path)
    migrate_vault_paths(sqlite_path)
    migrate_add_org_slug_column(sqlite_path)
    migrate_add_user_id_to_chat_sessions(sqlite_path)
    migrate_add_fork_columns(sqlite_path)
    migrate_add_feedback_column(sqlite_path)
    migrate_add_chat_memories_column(sqlite_path)
    migrate_add_chat_mode_column(sqlite_path)
    migrate_add_memory_embedding_column(sqlite_path)
    migrate_add_memory_retention_columns(sqlite_path)
    migrate_add_memory_scope(sqlite_path)
    migrate_sanitize_existing_chat_messages_once(sqlite_path)
    migrate_add_wiki_tables(sqlite_path)
    migrate_add_wiki_refs_and_job_input(sqlite_path)
    migrate_add_wiki_jobs_retry_count(sqlite_path)
    migrate_add_draft_jobs_lease_columns(sqlite_path)
    migrate_add_kms_tables(sqlite_path)
    migrate_add_kms_content_edit_marker(sqlite_path)
    migrate_add_kms_refs(sqlite_path)
    migrate_add_chat_turn_columns(sqlite_path)
    migrate_add_quality_reports(sqlite_path)
    migrate_add_quality_eval_cases(sqlite_path)
    migrate_add_quality_idempotency_indexes(sqlite_path)
    migrate_add_document_reindex_jobs(sqlite_path)
    migrate_add_tags_tables(sqlite_path)
    migrate_add_folders(sqlite_path)
    migrate_add_files_parsed_text(sqlite_path)
    migrate_add_files_processing_progress(sqlite_path)
    migrate_add_files_enrichment_status(sqlite_path)
    migrate_add_chunks_failed_column(sqlite_path)
    migrate_add_failed_chunks_table(sqlite_path)
    migrate_add_vector_delete_pending(sqlite_path)
    migrate_add_security_audit_log(sqlite_path)
    migrate_add_files_search_fts(sqlite_path)
    migrate_add_files_content_fts(sqlite_path)
    migrate_add_curator_claim_support(sqlite_path)
    migrate_widen_wiki_claim_sources_source_kind(sqlite_path)
    migrate_add_wiki_relations_unique(sqlite_path)
    migrate_add_wiki_page_hierarchy_and_versioning(sqlite_path)
    migrate_add_wiki_supporting_tables(sqlite_path)
    migrate_add_wiki_claims_normalized_text(sqlite_path)
    migrate_add_wiki_claims_unique_claim_text(sqlite_path)
    migrate_add_wiki_memory_promotions(sqlite_path)
    # Issue #721: purge orphaned group_members rows BEFORE the Default-vault
    # orphan backfill below, so the backfill's has-access predicate never
    # counts an orphaned group grant as access.
    migrate_purge_orphaned_group_members(sqlite_path)
    migrate_assign_orphan_users_to_default_vault(sqlite_path)
    migrate_add_wiki_lint_findings_json_check(sqlite_path)
    migrate_add_access_token_denylist(sqlite_path)
    migrate_add_service_accounts(sqlite_path)
    migrate_add_org_invites(sqlite_path)
    migrate_add_vaults_enrichment_toggle(sqlite_path)
    migrate_add_files_enrichment_enabled(sqlite_path)
    migrate_add_prompt_versions(sqlite_path)
    migrate_add_prompt_org_overrides(sqlite_path)
    migrate_add_prompt_ab_experiments(sqlite_path)
    migrate_redact_prompt_created_by(sqlite_path)
    migrate_add_password_changed_at(sqlite_path)
    migrate_add_draft_room_core(sqlite_path)
    migrate_add_draft_room_pipeline(sqlite_path)
    migrate_add_draft_room_factuality(sqlite_path)
    # Issue #517 (DRAFT-010). Registered immediately after the factuality
    # migration that creates draft_claims: it rebuilds the table with nullable
    # span columns on pre-existing databases and is a no-op on fresh ones.
    migrate_relax_draft_claims_span_not_null(sqlite_path)
    migrate_add_draft_room_promotions(sqlite_path)
    migrate_add_516_draft_reconcile_state(sqlite_path)
    migrate_add_multimodal_artifact_tables(sqlite_path)
    migrate_add_atom_enrichment_table(sqlite_path)
    migrate_add_vaults_multimodal_provider(sqlite_path)
    migrate_add_canvas_tables(sqlite_path)
    # Issue #513 (W12/W14/W26). Registered at the END of the column-adding
    # migrations: the files rebuild enumerates the full canonical column set
    # (incl. active_generation_hash from migrate_add_multimodal_artifact_tables
    # and parsed_text from migrate_add_files_parsed_text) and must run after the
    # two files FTS migrations so their triggers can be recreated. The partial
    # unique idx_files_hash_vault_indexed dropped with files_old is recreated
    # by the block immediately below (IntegrityError-tolerant, as before).
    migrate_widen_files_status(sqlite_path)
    migrate_widen_document_reindex_jobs_status(sqlite_path)
    migrate_add_document_near_dups(sqlite_path)
    # Issue #514 (PRODUCT-ENH-06). Registered AFTER migrate_widen_files_status:
    # that rebuild enumerates the full canonical files column set explicitly,
    # so a column-adding migration registered before it would have its column
    # dropped by the rebuild on pre-widen databases. After the rebuild (or its
    # early noop return) the ALTER is durable.
    migrate_add_files_extraction_diagnostics(sqlite_path)
    # Issue #783 (ingest cancel). Registered AFTER
    # migrate_add_files_extraction_diagnostics for the same reason as #514
    # above: this rebuild enumerates the full canonical files column set
    # INCLUDING extraction_diagnostics, and BEFORE the
    # _widen_files_hash_vault_unique_index block below, which recreates the
    # partial unique idx_files_hash_vault_indexed dropped with files_old (the
    # rebuild itself does not recreate that index — matching
    # migrate_widen_files_status's deferral semantics).
    migrate_add_files_status_cancelled(sqlite_path)
    # Issue #1500: run after files rebuild migrations so the nullable token
    # column survives upgrades; cleanup rows cascade with their owning file.
    migrate_add_vector_generation_cleanup(sqlite_path)
    # Per-turn stream event log (issue #555) — the replay source for resumable
    # SSE chat streams. Registered last: purely additive table, no rebuilds.
    migrate_add_chat_stream_events(sqlite_path)
    # Per-user onboarding milestone state (issue #782) — purely additive.
    migrate_add_user_onboarding_state(sqlite_path)
    migrate_add_service_account_rotation_grace(sqlite_path)
    migrate_add_vault_count_indexes(sqlite_path)
    # Lookup indexes for memory provenance / authorship and per-file audit
    # rows. Registered after migrate_widen_wiki_claim_sources_source_kind
    # (its table rebuild recreates only the claim_id index) and
    # migrate_add_memory_scope (which adds memories.created_by).
    migrate_add_memory_lookup_indexes(sqlite_path)
    # Producer provenance + auto_resolved status for wiki lint findings
    # (issue #791): table rebuild, so it runs after every other migration
    # that may create or rebuild wiki_lint_findings.
    migrate_wiki_lint_findings_origin_auto_resolved(sqlite_path)
    # Legacy lint-row backfill (issue #1118): re-evaluate pre-#791 resolved
    # rows and re-label curator-shaped legacy rows. Runs immediately after
    # the origin migration above so the origin column and its CHECK
    # vocabulary exist; naturally idempotent (predicates empty after the
    # first run) and journal-silent on converged boots.
    migrate_wiki_lint_findings_legacy_backfill(sqlite_path)

    # Partial unique index for duplicate hash detection (HIGH-10), widened to
    # treat a `partial` row the same as an `indexed` one (issue #693 /
    # T1-05-K2-09): a truthfully-partial document owns its (file_hash,
    # vault_id) content slot exactly like an indexed one. Wrapped in an
    # explicit transaction because Python 3.11 sqlite3 autocommits DDL outside
    # one — a bare DROP followed by a failing CREATE would leave the database
    # with NO uniqueness. On IntegrityError (legacy databases already holding
    # a partial+indexed pair for one hash+vault) the rollback restores the
    # previous narrow index and we log the same tolerant warning as before.
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        _widen_files_hash_vault_unique_index(conn)
    finally:
        conn.close()

    # Record the schema version the database has been brought to (issue #512
    # recovery journal; see app.models.migration_journal).
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        record_schema_version(conn)
        conn.commit()
    finally:
        conn.close()


def migrate_add_migration_journal(sqlite_path: str) -> None:
    """Migration: add the ``migration_journal`` recovery journal (issue #512).

    The journal records schema version, migration phase/outcome, derived-data
    invalidations and the authoritative vector-index generation. The table is
    also part of the SCHEMA constant (fresh databases get it from init_db);
    this migration exists so the owning DDL has a single definition in
    ``app.models.migration_journal`` and upgraded databases gain the table
    even when only individual migrations are invoked.

    Idempotent — CREATE TABLE IF NOT EXISTS.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute(MIGRATION_JOURNAL_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_vaults(sqlite_path: str) -> None:
    """
    Migration: Add vaults table and vault_id columns to existing databases.

    This migration is idempotent — safe to run multiple times.
    It creates the vaults table, adds vault_id columns to files/memories/
    chat_sessions if missing.  The ALTER TABLE ADD COLUMN statements use
    DEFAULT 1 because SQLite requires a DEFAULT when adding a NOT NULL
    column to a table that may already contain rows.  This is the ONLY
    code path that references vault_id=1 for legacy table upgrades — it
    does NOT create a Default vault row or INSERT any data.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")

        # 1. Create vaults table if not exists
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vaults (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 2. Add vault_id columns if missing (SQLite doesn't support IF NOT EXISTS for columns)
        def _column_exists(table: str, column: str) -> bool:
            cursor = conn.execute(f"PRAGMA table_info({table})")
            return any(row[1] == column for row in cursor.fetchall())

        if not _column_exists("files", "vault_id"):
            conn.execute(
                "ALTER TABLE files ADD COLUMN vault_id INTEGER NOT NULL DEFAULT 1"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_vault_id ON files(vault_id)"
            )

        if not _column_exists("memories", "vault_id"):
            conn.execute("ALTER TABLE memories ADD COLUMN vault_id INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_vault_id ON memories(vault_id)"
            )

        if not _column_exists("chat_sessions", "vault_id"):
            conn.execute(
                "ALTER TABLE chat_sessions ADD COLUMN vault_id INTEGER NOT NULL DEFAULT 1"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_sessions_vault_id ON chat_sessions(vault_id)"
            )

        conn.commit()
    finally:
        conn.close()


def migrate_add_email_columns(sqlite_path: str) -> None:
    """
    Migration: Add email tracking columns to files table.

    Adds source, email_subject, and email_sender columns to track
    documents ingested via email.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")

        def _column_exists(table: str, column: str) -> bool:
            cursor = conn.execute(f"PRAGMA table_info({table})")
            return any(row[1] == column for row in cursor.fetchall())

        # Add source column (track upload, scan, email)
        if not _column_exists("files", "source"):
            conn.execute(
                "ALTER TABLE files ADD COLUMN source TEXT NOT NULL DEFAULT 'upload'"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_files_source ON files(source)")

        # Add email_subject column (nullable)
        if not _column_exists("files", "email_subject"):
            conn.execute("ALTER TABLE files ADD COLUMN email_subject TEXT")

        # Add email_sender column (nullable)
        if not _column_exists("files", "email_sender"):
            conn.execute("ALTER TABLE files ADD COLUMN email_sender TEXT")

        conn.commit()
    finally:
        conn.close()


def migrate_add_file_metadata_columns(sqlite_path: str) -> None:
    """
    Migration: Add file metadata columns to files table.

    Adds file_size, file_type, and modified_at columns that were added to the
    schema but never had ALTER TABLE migrations. Existing rows get safe defaults.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")

        def _column_exists(table: str, column: str) -> bool:
            cursor = conn.execute(f"PRAGMA table_info({table})")
            return any(row[1] == column for row in cursor.fetchall())

        if not _column_exists("files", "file_size"):
            conn.execute("ALTER TABLE files ADD COLUMN file_size INTEGER DEFAULT 0")

        if not _column_exists("files", "file_type"):
            conn.execute("ALTER TABLE files ADD COLUMN file_type TEXT")

        if not _column_exists("files", "modified_at"):
            conn.execute(
                "ALTER TABLE files ADD COLUMN modified_at TIMESTAMP DEFAULT NULL"
            )
        # Backfill whenever rows still lack a value. init_db adds this column
        # ahead of this migration, so the gate above is already closed under
        # run_migrations — and a crash between any ALTER and its backfill
        # leaves NULLs a column-absence gate never repairs (issue #701,
        # T1-05-S-09; chat_messages.seq precedent). created_at is the
        # documented modified_at proxy; rows without created_at stay NULL.
        # The probe-first shape keeps a converged boot free of schema
        # writes; the read cost is one unindexed probe per boot, the same
        # shape as the chat_messages.seq precedent. When a backfill runs,
        # the files_search_fts sync trigger is dropped for the UPDATE and
        # recreated from the identical DDL: modified_at is not an indexed
        # column, so skipping the sync is a semantic no-op, while firing it
        # on rows that predate the FTS index raises FTS5's "database disk
        # image is malformed". The recreate is gated on the FTS table (and
        # its indexed columns) actually existing, so a direct call on a
        # minimal database leaves no dangling trigger behind; run_migrations
        # rebuilds the index later in the boot either way. The whole block
        # runs inside one explicit transaction, so the trigger is never
        # durably absent and a concurrent writer cannot slip into the gap.
        needs_backfill = conn.execute(
            "SELECT 1 FROM files WHERE modified_at IS NULL AND created_at IS"
            " NOT NULL LIMIT 1"
        ).fetchone()
        if needs_backfill:
            fts_ready = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name"
                " = 'files_search_fts'"
            ).fetchone() is not None
            existing_cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(files)").fetchall()
            }
            trigger_recreatable = fts_ready and {
                "file_name",
                "file_type",
                "status",
                "source",
                "email_subject",
                "email_sender",
                "document_date",
            }.issubset(existing_cols)
            conn.execute("BEGIN IMMEDIATE")
            try:
                if trigger_recreatable:
                    conn.execute("DROP TRIGGER IF EXISTS files_search_fts_update")
                conn.execute(
                    "UPDATE files SET modified_at = created_at"
                    " WHERE modified_at IS NULL AND created_at IS NOT NULL"
                )
                if trigger_recreatable:
                    conn.execute(
                        """
                        CREATE TRIGGER IF NOT EXISTS files_search_fts_update AFTER UPDATE ON files BEGIN
                            INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                            VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
                            INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                            VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
                        END
                        """
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

        conn.commit()
    finally:
        conn.close()


def migrate_add_user_org_tables(sqlite_path: str) -> None:
    """
    Migration: Ensure user and organization tables exist.

    Runs the full schema which includes users, organizations,
    groups, and permission tables. Idempotent via CREATE IF NOT EXISTS.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def migrate_add_vault_permission_columns(sqlite_path: str) -> None:
    """
    Migration: Add permission columns to vaults table.

    Adds owner_id, org_id, and visibility columns to support
    the new RBAC permission system.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON")

        cursor = conn.execute("PRAGMA table_info(vaults)")
        columns = [row[1] for row in cursor.fetchall()]

        # Add owner_id column
        if "owner_id" not in columns:
            conn.execute("ALTER TABLE vaults ADD COLUMN owner_id INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vaults_owner_id ON vaults(owner_id)"
            )

        # Add org_id column
        if "org_id" not in columns:
            conn.execute("ALTER TABLE vaults ADD COLUMN org_id INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vaults_org_id ON vaults(org_id)"
            )

        # Add visibility column
        if "visibility" not in columns:
            conn.execute(
                "ALTER TABLE vaults ADD COLUMN visibility TEXT DEFAULT 'private' "
                "CHECK (visibility IN ('private', 'org', 'public'))"
            )
            # Set default visibility for existing vaults
            conn.execute(
                "UPDATE vaults SET visibility = 'private' WHERE visibility IS NULL"
            )

        conn.commit()
    finally:
        conn.close()


def migrate_add_org_slug_column(sqlite_path: str) -> None:
    """Migration: Add slug column to organizations table and add 'owner' to org_members role CHECK."""

    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON")

        # Add slug column to organizations if missing
        cursor = conn.execute("PRAGMA table_info(organizations)")
        columns = [row[1] for row in cursor.fetchall()]

        if "slug" not in columns:
            conn.execute("ALTER TABLE organizations ADD COLUMN slug TEXT")

        # Repair passes run on EVERY invocation (idempotent), not only when the
        # column was just added: databases migrated by the old code already have
        # the column but can hold empty/duplicate slugs, and the fresh schema
        # enforces slug TEXT UNIQUE (issue #690, T1-05-K-06).
        cursor = conn.execute("SELECT id, name FROM organizations")
        for row in cursor.fetchall():
            slug = generate_org_slug(row[1])
            conn.execute(
                "UPDATE organizations SET slug = ? WHERE id = ? AND (slug IS NULL OR slug = '')",
                (slug, row[0]),
            )

        # Deduplicate slugs with guaranteed termination: within each duplicate
        # group the lowest id keeps the slug; every loser gets a rowid-based
        # suffix (unique per row), extended with a counter if that string is
        # itself taken.
        dup_cursor = conn.execute(
            """SELECT slug FROM organizations
               WHERE slug IS NOT NULL
               GROUP BY slug HAVING COUNT(*) > 1"""
        )
        for (dup_slug,) in dup_cursor.fetchall():
            rows = conn.execute(
                "SELECT id, rowid FROM organizations WHERE slug = ? ORDER BY id",
                (dup_slug,),
            ).fetchall()
            for org_id, row_id in rows[1:]:
                candidate = f"{dup_slug}-{row_id}"
                suffix = 1
                while (
                    conn.execute(
                        "SELECT 1 FROM organizations WHERE slug = ?", (candidate,)
                    ).fetchone()
                    is not None
                ):
                    if suffix > 20:
                        raise RuntimeError(
                            "organizations slug dedup failed to converge for"
                            f" org id {org_id}"
                        )
                    suffix += 1
                    candidate = f"{dup_slug}-{row_id}-{suffix}"
                conn.execute(
                    "UPDATE organizations SET slug = ? WHERE id = ?", (candidate, org_id)
                )
                logger.warning(
                    "Deduplicated organization slug: org %d (slug_len=%d -> %d)",
                    org_id,
                    len(dup_slug),
                    len(candidate),
                )
                logger.debug(
                    "Deduplicated organization slug detail: org %d slug %r -> %r",
                    org_id,
                    dup_slug,
                    candidate,
                )

        # Enforce the same uniqueness as the fresh schema's slug TEXT UNIQUE:
        # a partial unique index (multiple NULLs allowed, duplicates rejected)
        # is the exact semantic equivalent of the column constraint.
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_organizations_slug
               ON organizations(slug) WHERE slug IS NOT NULL"""
        )

        conn.commit()
    finally:
        conn.close()


def migrate_vault_paths(sqlite_path: str) -> None:
    """
    Migration: Rename vault directories from sanitized_name to numeric ID.

    One-shot per database (milestone-gated) and collision-guarded (issue #690,
    T1-05-K2-01): a vault whose sanitized name resolves to another vault's
    id-keyed directory — or to a legacy candidate claimed by more than one
    vault — is skipped rather than renamed/merged over the other vault's
    storage. Guards compare lowercased paths so case-insensitive filesystems
    cannot alias two names onto one directory. The gate is set only after a
    run with no per-vault failure, so a partially failed run retries on the
    next boot while a clean run never resolves a path from a name again.

    Reads all vaults from the database, and for each vault, checks if:
    - vaults/{sanitized_name}/ exists but vaults/{id}/ does NOT exist → rename
    - Both exist → merge contents (copy from name-dir to id-dir, then remove name-dir)
    - Only vaults/{id}/ exists → skip (already migrated)

    Uses pathlib.Path for cross-platform compatibility. Idempotent.
    """
    vaults_dir = settings.vaults_dir
    if not vaults_dir.exists():
        return

    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        if migration_flag_done(conn, "migration.vault_paths.done"):
            return

        cursor = conn.execute("SELECT id, name FROM vaults")
        vaults = cursor.fetchall()

        def _sanitize(name: str) -> str:
            return "".join(c if c.isalnum() or c in "-_" else "_" for c in name)

        id_dir_keys = {str(vaults_dir / str(vid)).lower() for vid, _ in vaults}
        name_claims: dict[str, int] = {}
        for _, vault_name in vaults:
            key = str(vaults_dir / _sanitize(vault_name)).lower()
            name_claims[key] = name_claims.get(key, 0) + 1

        had_failure = False
        for vault_id, vault_name in vaults:
            safe_name = _sanitize(vault_name)
            old_path = vaults_dir / safe_name
            new_path = vaults_dir / str(vault_id)
            old_key = str(old_path).lower()

            if old_key == str(new_path).lower():
                logger.warning(
                    "Vault %d name sanitizes to its own id-keyed directory"
                    " (name_len=%d); skipping legacy path migration",
                    vault_id,
                    len(vault_name),
                )
                logger.debug(
                    "Vault %d skipped-migration name: %r", vault_id, vault_name
                )
                continue
            if old_key in id_dir_keys:
                logger.warning(
                    "Vault %d name resolves to another vault's id-keyed"
                    " directory (name_len=%d, path_len=%d); skipping legacy"
                    " path migration",
                    vault_id,
                    len(vault_name),
                    len(str(old_path)),
                )
                logger.debug(
                    "Vault %d name %r resolves to another vault's id-keyed"
                    " directory %s; skipping legacy path migration",
                    vault_id,
                    vault_name,
                    old_path,
                )
                continue
            if name_claims.get(old_key, 0) > 1:
                logger.warning(
                    "Vault %d name resolves to a legacy directory claimed by"
                    " multiple vaults (name_len=%d); skipping legacy path"
                    " migration",
                    vault_id,
                    len(vault_name),
                )
                logger.debug(
                    "Vault %d multi-claim name: %r", vault_id, vault_name
                )
                continue

            try:
                if not old_path.exists() and not new_path.exists():
                    # Neither exists - nothing to do for this vault
                    continue
                elif not old_path.exists() and new_path.exists():
                    # Already migrated - skip
                    continue
                elif old_path.exists() and not new_path.exists():
                    # Rename old to new
                    old_path.rename(new_path)
                    logger.info(
                        f"Migrated vault directory (id {vault_id},"
                        f" safe_name_len={len(safe_name)})"
                    )
                    logger.debug(
                        f"Migrated vault directory: {safe_name} → {vault_id}"
                    )
                elif old_path.exists() and new_path.exists():
                    # Both exist - merge contents
                    shutil.copytree(old_path, new_path, dirs_exist_ok=True)
                    shutil.rmtree(old_path)
                    logger.info(
                        f"Merged vault directory contents (id {vault_id},"
                        f" safe_name_len={len(safe_name)})"
                    )
                    logger.debug(
                        f"Merged vault directory contents:"
                        f" {safe_name} → {vault_id}"
                    )
            except (OSError, shutil.Error) as e:
                had_failure = True
                logger.warning(
                    f"Failed to migrate vault (ID {vault_id},"
                    f" name_len={len(vault_name)}): {type(e).__name__}"
                )
                logger.debug(
                    f"Failed to migrate vault '{vault_name}'"
                    f" (ID {vault_id}): {e}"
                )
                # Continue with other vaults, don't raise

        if not had_failure:
            set_migration_flag(conn, "migration.vault_paths.done")
            conn.commit()
    finally:
        conn.close()


def migrate_add_user_id_to_chat_sessions(
    sqlite_path: str,
    conn: sqlite3.Connection | None = None,
) -> None:
    """Migration: Add owner user_id to chat_sessions for per-user policy checks."""
    owns_connection = conn is None
    conn = conn or sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        table_cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='chat_sessions'"
        )
        if table_cursor.fetchone() is None:
            return

        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(chat_sessions)").fetchall()
        }
        if "user_id" not in columns:
            conn.execute("ALTER TABLE chat_sessions ADD COLUMN user_id INTEGER")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_sessions_user_id "
            "ON chat_sessions(user_id)"
        )
        conn.commit()
    finally:
        if owns_connection:
            conn.close()


def migrate_add_fork_columns(sqlite_path: str) -> None:
    """Migration: Add forked_from_session_id and fork_message_index to chat_sessions."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        cursor = conn.execute("PRAGMA table_info(chat_sessions)")
        columns = {row[1] for row in cursor.fetchall()}
        if "forked_from_session_id" not in columns:
            conn.execute(
                "ALTER TABLE chat_sessions ADD COLUMN forked_from_session_id INTEGER"
            )
        if "fork_message_index" not in columns:
            conn.execute(
                "ALTER TABLE chat_sessions ADD COLUMN fork_message_index INTEGER"
            )
        conn.commit()
    finally:
        conn.close()


def migrate_add_feedback_column(sqlite_path: str) -> None:
    """Migration: Add feedback column to chat_messages table."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [row[1] for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()]
        if "feedback" not in existing_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN feedback TEXT")
        conn.commit()
    finally:
        conn.close()


def migrate_add_chat_memories_column(sqlite_path: str) -> None:
    """Migration: add ``memories`` JSON column to chat_messages table.

    Stores the list of memories used by the assistant when generating each
    message. Persisted as a JSON string for symmetry with ``sources``. Legacy
    rows are left with NULL — the chat route handles both shapes.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [
            row[1]
            for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()
        ]
        if "memories" not in existing_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN memories TEXT")
        conn.commit()
    finally:
        conn.close()


def migrate_add_chat_mode_column(sqlite_path: str) -> None:
    """Migration: add ``mode`` column to chat_messages table.

    Records which chat mode (``instant`` or ``thinking``) generated each
    assistant row so the UI can show a per-message model badge that survives
    reloads. Legacy rows remain NULL.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [
            row[1]
            for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()
        ]
        if "mode" not in existing_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN mode TEXT")
        conn.commit()
    finally:
        conn.close()


_CHAT_HISTORY_SCRUB_JOURNAL_NAME = "migrate_sanitize_existing_chat_messages"


def _scrub_assistant_chat_rows(conn: sqlite3.Connection) -> int:
    """Rewrite assistant ``chat_messages`` rows the sanitizer changes.

    Returns the number of rows rewritten (0 when the table is absent: some
    very old test fixtures call run_migrations on a partially-bootstrapped
    schema). Does not commit; the caller owns the transaction.
    """
    # Import inside the function to avoid cycles during initial schema setup.
    from app.utils.assistant_sanitizer import (
        cleanup_existing_chat_messages_rows,
    )

    cursor = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='chat_messages'"
    )
    if cursor.fetchone() is None:
        return 0
    cursor = conn.execute(
        "SELECT id, content FROM chat_messages WHERE role = 'assistant'"
    )
    cleaned = cleanup_existing_chat_messages_rows(cursor.fetchall())
    for row_id, new_content in cleaned:
        conn.execute(
            "UPDATE chat_messages SET content = ? WHERE id = ?",
            (new_content, row_id),
        )
    if cleaned:
        logger.info(
            "Sanitized %d existing assistant chat_messages rows during migration",
            len(cleaned),
        )
    return len(cleaned)


def migrate_sanitize_existing_chat_messages(sqlite_path: str) -> None:
    """Migration: scrub model thinking/reasoning blocks from previously
    persisted assistant chat_messages rows.

    Ungated: every call re-applies the current sanitizer. Rows whose content
    is unchanged after sanitization are skipped, so a repeat call is a no-op
    for ordinary text (see :func:`sanitize_assistant_content` for the
    contrived inputs a second pass can still change). Uses the same
    canonical sanitizer as the runtime persistence path. Boot runs the
    journal-gated :func:`migrate_sanitize_existing_chat_messages_once`
    instead (issue #1248); this entry point remains for direct callers.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        if _scrub_assistant_chat_rows(conn):
            conn.commit()
    finally:
        conn.close()


def migrate_sanitize_existing_chat_messages_once(sqlite_path: str) -> None:
    """Run the chat-history scrub once per database (issue #1248).

    Re-running the scrub on every boot let any later sanitizer change
    silently rewrite all stored history and cost a full-table read per boot.
    Follows the ``migrate_purge_orphaned_group_members`` precedent: the gate,
    the rewrite and the ``'ok'`` journal row commit in one ``BEGIN
    IMMEDIATE`` transaction, so concurrent startups serialize and the second
    sees the first's row. A failure rolls back, journals ``'error'`` and
    retries on the next boot (the gate matches only ``'ok'``). Rows damaged
    by an earlier sanitizer are not recoverable; the gate only stops further
    rewrites.
    """
    journal_name = _CHAT_HISTORY_SCRUB_JOURNAL_NAME
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("BEGIN IMMEDIATE")
        already = conn.execute(
            "SELECT COUNT(*) FROM migration_journal WHERE migration_name = ? AND outcome = 'ok'",
            (journal_name,),
        ).fetchone()[0]
        if already:
            conn.rollback()
            return
        rewritten = _scrub_assistant_chat_rows(conn)
        conn.execute(
            "INSERT INTO migration_journal (migration_name, phase, outcome, detail)"
            " VALUES (?, ?, ?, ?)",
            (journal_name, "succeeded", "ok", f"assistant rows rewritten: {rewritten}"),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        record_migration_outcome(
            conn,
            migration_name=journal_name,
            phase="failed",
            outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        conn.commit()
        raise
    finally:
        conn.close()


def migrate_add_memory_embedding_column(sqlite_path: str) -> None:
    """Migration: add ``embedding`` and ``embedding_model`` columns to memories.

    Memory embeddings power semantic/hybrid memory retrieval. The embedding
    is stored as a JSON-encoded float list keyed by the model that produced
    it so we can detect stale embeddings if the embedding model changes.
    Both columns are nullable so existing memories still work via FTS5
    fallback when no embedding has been computed yet.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        ]
        if "embedding" not in existing_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN embedding TEXT")
        if "embedding_model" not in existing_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN embedding_model TEXT")
        conn.commit()
    finally:
        conn.close()


def migrate_add_memory_retention_columns(sqlite_path: str) -> None:
    """Migration: add memory retention metadata columns."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        if "importance" not in existing_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN importance REAL NOT NULL DEFAULT 0.5")
        if "expires_at" not in existing_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN expires_at TIMESTAMP")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_memories_expires_at
            ON memories(expires_at)
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_memory_scope(sqlite_path: str) -> None:
    """Migration: add memory ``scope`` + ``created_by`` and backfill scope (issue #1168).

    Pre-existing rows carry no author, so none of them can become personal:
    a row with a vault (``vault_id IS NOT NULL``) becomes a ``'vault'`` memory
    (a "migrated Vault memory" — used for every reader of that vault and
    deleted with it), and a row without one stays ``'global'`` (admin-only,
    unchanged #404 semantics). Idempotent: the ALTERs are column-guarded and
    the backfill only touches ``scope IS NULL`` rows, so a converged database
    is a no-op and writes no journal row.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        if not existing_cols:
            return
        if "scope" not in existing_cols:
            # No CHECK here (fresh databases get it from SCHEMA): an ADD COLUMN
            # carrying a CHECK makes SQLite re-verify every existing row, and
            # that verification fails with "NOT NULL constraint failed" on rows
            # predating an earlier ``ADD COLUMN ... NOT NULL DEFAULT`` (e.g.
            # importance), which would abort boot on upgraded databases. Every
            # write path validates scope via resolve_memory_scope.
            conn.execute("ALTER TABLE memories ADD COLUMN scope TEXT")
        if "created_by" not in existing_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN created_by INTEGER")
        conn.commit()
        pending = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE scope IS NULL"
        ).fetchone()[0]
        if not pending:
            return
        # The backfill changes only ``scope``, which memories_fts does not
        # index, but the AFTER UPDATE FTS trigger would still issue an FTS5
        # 'delete' per row — which errors on a legacy database whose FTS index
        # never held those rows and would abort boot. Suspend that trigger for
        # the backfill and restore its exact stored SQL in the same explicit
        # transaction (Python 3.11 sqlite3 autocommits bare DDL), so a failure
        # rolls back to the original trigger. A failure (the lock error at
        # BEGIN IMMEDIATE included) is journalled as ``failed`` and re-raised.
        trigger_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='memories_fts_update'"
        ).fetchone()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if trigger_row is not None:
                conn.execute("DROP TRIGGER memories_fts_update")
            cursor = conn.execute(
                "UPDATE memories SET scope = CASE WHEN vault_id IS NULL "
                "THEN 'global' ELSE 'vault' END WHERE scope IS NULL"
            )
            if trigger_row is not None:
                conn.execute(trigger_row[0])
            backfilled = int(cursor.rowcount or 0)
            if backfilled:
                logger.info(
                    "migrate_add_memory_scope: backfilled scope on %d legacy memory row(s)",
                    backfilled,
                )
                record_migration_outcome(
                    conn,
                    migration_name="migrate_add_memory_scope",
                    phase="succeeded",
                    outcome="ok",
                    detail=f"legacy memory rows scoped: {backfilled}",
                )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn,
                migration_name="migrate_add_memory_scope",
                phase="failed",
                outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            conn.commit()
            raise
    finally:
        conn.close()


def migrate_add_wiki_tables(sqlite_path: str) -> None:
    """
    Migration: Add wiki / Knowledge Compiler tables for existing databases.

    Idempotent — safe to run multiple times. All tables, FTS virtual tables,
    triggers, and indexes use IF NOT EXISTS guards.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS wiki_pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                page_type TEXT NOT NULL CHECK (page_type IN (
                    'entity','procedure','system','acronym','qa',
                    'contradiction','open_question','overview','manual')),
                markdown TEXT NOT NULL DEFAULT '',
                summary TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                    'draft','verified','stale','needs_review','archived')),
                confidence REAL DEFAULT 0.0,
                created_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_compiled_at TIMESTAMP,
                UNIQUE(vault_id, slug)
            );

            CREATE TABLE IF NOT EXISTS wiki_entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                canonical_name TEXT NOT NULL,
                entity_type TEXT NOT NULL DEFAULT 'unknown',
                aliases_json TEXT DEFAULT '[]',
                description TEXT DEFAULT '',
                page_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(vault_id, canonical_name)
            );

            CREATE TABLE IF NOT EXISTS wiki_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                page_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
                claim_text TEXT NOT NULL,
                claim_type TEXT NOT NULL DEFAULT 'fact',
                subject TEXT,
                predicate TEXT,
                object TEXT,
                source_type TEXT NOT NULL CHECK (source_type IN (
                    'document','memory','chat_synthesis','manual','mixed')),
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN (
                    'active','contradicted','superseded','unverified','archived','needs_review')),
                confidence REAL DEFAULT 0.0,
                created_by INTEGER,
                created_by_kind TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(vault_id, claim_text)
            );

            CREATE TABLE IF NOT EXISTS wiki_claim_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                claim_id INTEGER NOT NULL REFERENCES wiki_claims(id) ON DELETE CASCADE,
                source_kind TEXT NOT NULL CHECK (source_kind IN (
                    'document','memory','chat_message','manual')),
                file_id INTEGER,
                chunk_id TEXT,
                memory_id INTEGER,
                chat_message_id INTEGER,
                source_label TEXT,
                quote TEXT,
                char_start INTEGER,
                char_end INTEGER,
                page_number INTEGER,
                confidence REAL DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS wiki_relations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                subject_entity_id INTEGER REFERENCES wiki_entities(id) ON DELETE CASCADE,
                predicate TEXT NOT NULL,
                object_entity_id INTEGER REFERENCES wiki_entities(id) ON DELETE CASCADE,
                object_text TEXT,
                claim_id INTEGER REFERENCES wiki_claims(id) ON DELETE CASCADE,
                confidence REAL DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS wiki_compile_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                trigger_type TEXT NOT NULL CHECK (trigger_type IN (
                    'ingest','query','memory','manual','settings_reindex')),
                trigger_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                    'pending','running','completed','failed','cancelled')),
                error TEXT,
                result_json TEXT DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                started_at TIMESTAMP,
                completed_at TIMESTAMP
            );

            -- Canonical shape (issue #791): must match the fresh-schema CREATE
            -- and the origin/auto_resolved rebuild migration exactly — the
            -- five-value status CHECK and the origin CHECK included, so any
            -- path that creates the table here lands on the post-#791 shape.
            CREATE TABLE IF NOT EXISTS wiki_lint_findings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                finding_type TEXT NOT NULL CHECK (finding_type IN (
                    'contradiction','stale','orphan','missing_page',
                    'unsupported_claim','duplicate_entity','weak_provenance')),
                severity TEXT NOT NULL DEFAULT 'medium' CHECK (severity IN (
                    'low','medium','high','critical')),
                title TEXT NOT NULL,
                details TEXT DEFAULT '',
                related_page_ids_json TEXT NOT NULL DEFAULT '[]'
                    CHECK (json_type(related_page_ids_json) = 'array'),
                related_claim_ids_json TEXT NOT NULL DEFAULT '[]'
                    CHECK (json_type(related_claim_ids_json) = 'array'),
                status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                    'open','acknowledged','resolved','dismissed','auto_resolved')),
                origin TEXT NOT NULL DEFAULT 'linter' CHECK (origin IN (
                    'linter','invalidation','compiler','curator')),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS wiki_pages_fts USING fts5(
                title, summary, markdown,
                content='wiki_pages', content_rowid='id'
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS wiki_claims_fts USING fts5(
                claim_text, subject, predicate, object,
                content='wiki_claims', content_rowid='id'
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS wiki_entities_fts USING fts5(
                canonical_name, aliases_json, description,
                content='wiki_entities', content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS wiki_pages_fts_insert AFTER INSERT ON wiki_pages BEGIN
                INSERT INTO wiki_pages_fts(rowid, title, summary, markdown) VALUES (new.id, new.title, new.summary, new.markdown);
            END;
            CREATE TRIGGER IF NOT EXISTS wiki_pages_fts_delete AFTER DELETE ON wiki_pages BEGIN
                INSERT INTO wiki_pages_fts(wiki_pages_fts, rowid, title, summary, markdown) VALUES ('delete', old.id, old.title, old.summary, old.markdown);
            END;
            CREATE TRIGGER IF NOT EXISTS wiki_pages_fts_update AFTER UPDATE ON wiki_pages BEGIN
                INSERT INTO wiki_pages_fts(wiki_pages_fts, rowid, title, summary, markdown) VALUES ('delete', old.id, old.title, old.summary, old.markdown);
                INSERT INTO wiki_pages_fts(rowid, title, summary, markdown) VALUES (new.id, new.title, new.summary, new.markdown);
            END;

            CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_insert AFTER INSERT ON wiki_claims BEGIN
                INSERT INTO wiki_claims_fts(rowid, claim_text, subject, predicate, object) VALUES (new.id, new.claim_text, new.subject, new.predicate, new.object);
            END;
            CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_delete AFTER DELETE ON wiki_claims BEGIN
                INSERT INTO wiki_claims_fts(wiki_claims_fts, rowid, claim_text, subject, predicate, object) VALUES ('delete', old.id, old.claim_text, old.subject, old.predicate, old.object);
            END;
            CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_update AFTER UPDATE ON wiki_claims BEGIN
                INSERT INTO wiki_claims_fts(wiki_claims_fts, rowid, claim_text, subject, predicate, object) VALUES ('delete', old.id, old.claim_text, old.subject, old.predicate, old.object);
                INSERT INTO wiki_claims_fts(rowid, claim_text, subject, predicate, object) VALUES (new.id, new.claim_text, new.subject, new.predicate, new.object);
            END;

            CREATE TRIGGER IF NOT EXISTS wiki_entities_fts_insert AFTER INSERT ON wiki_entities BEGIN
                INSERT INTO wiki_entities_fts(rowid, canonical_name, aliases_json, description) VALUES (new.id, new.canonical_name, new.aliases_json, new.description);
            END;
            CREATE TRIGGER IF NOT EXISTS wiki_entities_fts_delete AFTER DELETE ON wiki_entities BEGIN
                INSERT INTO wiki_entities_fts(wiki_entities_fts, rowid, canonical_name, aliases_json, description) VALUES ('delete', old.id, old.canonical_name, old.aliases_json, old.description);
            END;
            CREATE TRIGGER IF NOT EXISTS wiki_entities_fts_update AFTER UPDATE ON wiki_entities BEGIN
                INSERT INTO wiki_entities_fts(wiki_entities_fts, rowid, canonical_name, aliases_json, description) VALUES ('delete', old.id, old.canonical_name, old.aliases_json, old.description);
                INSERT INTO wiki_entities_fts(rowid, canonical_name, aliases_json, description) VALUES (new.id, new.canonical_name, new.aliases_json, new.description);
            END;

            CREATE INDEX IF NOT EXISTS idx_wiki_pages_vault_type_status ON wiki_pages(vault_id, page_type, status);
            CREATE INDEX IF NOT EXISTS idx_wiki_pages_vault_slug ON wiki_pages(vault_id, slug);
            CREATE INDEX IF NOT EXISTS idx_wiki_entities_vault_name ON wiki_entities(vault_id, canonical_name);
            CREATE INDEX IF NOT EXISTS idx_wiki_claims_vault_page_status ON wiki_claims(vault_id, page_id, status);
            CREATE INDEX IF NOT EXISTS idx_wiki_claim_sources_claim_id ON wiki_claim_sources(claim_id);
            CREATE INDEX IF NOT EXISTS idx_wiki_compile_jobs_vault_status ON wiki_compile_jobs(vault_id, status);
            CREATE INDEX IF NOT EXISTS idx_wiki_lint_findings_vault_status_severity ON wiki_lint_findings(vault_id, status, severity);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_wiki_refs_and_job_input(sqlite_path: str) -> None:
    """Migration: add wiki_refs to chat_messages and input_json to wiki_compile_jobs.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_msg_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()
        ]
        if "wiki_refs" not in existing_msg_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN wiki_refs TEXT")

        existing_job_cols = [
            row[1]
            for row in conn.execute("PRAGMA table_info(wiki_compile_jobs)").fetchall()
        ]
        if "input_json" not in existing_job_cols:
            conn.execute(
                "ALTER TABLE wiki_compile_jobs ADD COLUMN input_json TEXT DEFAULT '{}'"
            )
        conn.commit()
    finally:
        conn.close()


def migrate_add_kms_refs(sqlite_path: str) -> None:
    """Migration: add ``kms_refs`` to chat_messages for persisted [K#] citation
    cards (the KMS counterpart to ``wiki_refs``). Idempotent.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_msg_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()
        ]
        if "kms_refs" not in existing_msg_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN kms_refs TEXT")
        conn.commit()
    finally:
        conn.close()


def migrate_add_chat_turn_columns(sqlite_path: str) -> None:
    """Migration: add durable chat turn columns to ``chat_messages`` (issue #507).

    Adds, idempotently:

    - ``seq`` INTEGER — per-session monotonic message order. Backfilled once
      for legacy rows (1..n per session in ``created_at, id`` order) inside a
      single transaction so a partially-numbered state can never persist.
    - ``turn_id`` TEXT — client-generated UUID linking a turn's user+assistant rows.
    - ``status`` TEXT — assistant terminal state: 'complete' | 'partial' |
      'interrupted' | 'failed'. NULL (legacy rows) means complete.
    - ``citation_confidence`` TEXT — JSON object of citation confidence scores.
    - ``unverifiable_claims`` TEXT — JSON array of unverifiable claim strings.
    - ``currency_warnings`` TEXT — JSON array of supersession/currency warning
      strings (issue #510 AC-17: warnings persist across history reloads).
    - ``citation_enforcement`` TEXT — JSON object of the required-citations
      enforcement status (issue #510 UI-004).
    - ``clarification`` TEXT — JSON object of a pending person-pronoun
      clarification (issue #1343 AC4: candidates, pending question and its
      hash), so the follow-up turn can resume after a history reload.
    - ``runner_id`` INTEGER — the user whose request produced the row (PR
      #1300): the author of the turn's personal memories, which every other
      viewer gets redacted. NULL on legacy rows (readers fall back to the
      session owner).

    Columns are intentionally NOT in the SCHEMA constant, matching the
    ``wiki_refs``/``kms_refs``/``feedback`` precedent: ``run_migrations`` runs on
    every connect, so fresh and existing databases both receive them here.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_msg_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()
        ]
        added_seq = False
        if "seq" not in existing_msg_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN seq INTEGER")
            added_seq = True
        for name in (
            "turn_id", "status", "citation_confidence", "unverifiable_claims",
            "currency_warnings", "citation_enforcement", "clarification",
        ):
            if name not in existing_msg_cols:
                try:
                    conn.execute(f"ALTER TABLE chat_messages ADD COLUMN {name} TEXT")  # column names are a fixed literal set, not user input
                except sqlite3.OperationalError as exc:
                    # Another startup may have added this column after our
                    # schema read (same tolerance as published_kms_in_context).
                    if str(exc).lower() != f"duplicate column name: {name}":
                        raise
        if "runner_id" not in existing_msg_cols:
            conn.execute("ALTER TABLE chat_messages ADD COLUMN runner_id INTEGER")
        if "published_kms_in_context" not in existing_msg_cols:
            try:
                conn.execute(
                    "ALTER TABLE chat_messages ADD COLUMN published_kms_in_context INTEGER"
                )
            except sqlite3.OperationalError as exc:
                # Another startup may have added this column after our schema read.
                if str(exc).lower() != "duplicate column name: published_kms_in_context":
                    raise
                current_columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(chat_messages)")
                }
                if "published_kms_in_context" not in current_columns:
                    raise

        # Backfill whenever rows still lack a seq. added_seq alone is not a
        # sufficient guard: ALTER TABLE ADD COLUMN auto-commits outside the
        # backfill transaction, so a process killed between the ALTER and the
        # backfill would otherwise leave an all-NULL seq column that a re-run
        # would never repopulate. Numbering only the NULL rows (after each
        # session's current max) keeps already-numbered rows — including rows
        # written between an interrupted attempt and this re-run — stable.
        needs_backfill = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM chat_messages WHERE seq IS NULL)"
        ).fetchone()[0] == 1
        if added_seq or needs_backfill:
            # One transaction: an interrupted backfill rolls back wholesale.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                WITH null_rows AS (
                    SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY session_id ORDER BY created_at ASC, id ASC
                    ) AS rn
                    FROM chat_messages WHERE seq IS NULL
                )
                UPDATE chat_messages
                SET seq = (
                    SELECT n.rn + COALESCE(
                        (SELECT MAX(m2.seq) FROM chat_messages m2
                          WHERE m2.session_id = chat_messages.session_id
                            AND m2.seq IS NOT NULL
                            AND m2.id NOT IN (SELECT id FROM null_rows)), 0)
                    FROM null_rows n WHERE n.id = chat_messages.id
                )
                WHERE chat_messages.id IN (SELECT id FROM null_rows)
                """
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_messages_session_seq ON chat_messages(session_id, seq)"
        )

        # Issue #553: enforce one durable row per (session, turn, role) so the
        # turn_id-keyed reconcile is idempotent at the storage layer, not just
        # by client discipline. A turn legitimately has TWO rows sharing one
        # turn_id (user + assistant), so the constraint is role-aware; legacy
        # rows (turn_id NULL) are excluded by the partial index and never
        # conflict or get deleted.
        #
        # Pre-existing duplicate (session, turn, role) rows — exactly the
        # double-save defect this PR closes — would make the unique index
        # unbuildable, so the FIRST run (index absent) first collapses each
        # duplicate group to a single survivor, keeping the most informative
        # row: status 'complete' first, then 'interrupted'/'failed', then
        # 'pending'/NULL; ties broken by longest content, then highest id
        # (latest write wins among equals, matching the reconcile's
        # update-in-place semantics). Dropped duplicates are lesser variants
        # of the SAME turn; when same-rank duplicates differ in content the
        # shorter variant is unrecoverable from the server (recovery source:
        # the client transcript that produced the turn). Gating on index
        # existence makes both the scan and the delete one-time per database —
        # later connects only run the idempotent CREATE ... IF NOT EXISTS.
        turn_role_index_exists = any(
            idx_row[1] == "idx_chat_messages_session_turn_role"
            for idx_row in conn.execute("PRAGMA index_list(chat_messages)").fetchall()
        )
        if not turn_role_index_exists:
            # Destructive-dedup record (issue #699 AC5): the deleted-row count
            # is logged and journaled inside the delete's own transaction
            # (committed with this function's single conn.commit() below), so
            # the record exists iff the delete committed. One-time by
            # construction — later connects skip this block via the index
            # probe above and journal nothing.
            _doomed = conn.execute(
                """
                SELECT COUNT(*) FROM chat_messages
                WHERE turn_id IS NOT NULL
                  AND id NOT IN (
                    SELECT id FROM (
                      SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY session_id, turn_id, role
                        ORDER BY (CASE status WHEN 'complete' THEN 3
                                              WHEN 'interrupted' THEN 2
                                              WHEN 'failed' THEN 2
                                              ELSE 1 END) DESC,
                                 LENGTH(COALESCE(content, '')) DESC,
                                 id DESC
                      ) AS rn
                      FROM chat_messages WHERE turn_id IS NOT NULL
                    ) ranked WHERE ranked.rn = 1
                  )
                """
            ).fetchone()[0]
            if _doomed:
                logger.info(
                    "migrate_add_chat_turn_columns: deleting %d duplicate "
                    "chat_messages row(s) (unrecoverable; keeping the most "
                    "informative row per session/turn/role)",
                    _doomed,
                )
            conn.execute(
                """
                DELETE FROM chat_messages
                WHERE turn_id IS NOT NULL
                  AND id NOT IN (
                    SELECT id FROM (
                      SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY session_id, turn_id, role
                        ORDER BY (CASE status WHEN 'complete' THEN 3
                                              WHEN 'interrupted' THEN 2
                                              WHEN 'failed' THEN 2
                                              ELSE 1 END) DESC,
                                 LENGTH(COALESCE(content, '')) DESC,
                                 id DESC
                      ) AS rn
                      FROM chat_messages WHERE turn_id IS NOT NULL
                    ) ranked WHERE ranked.rn = 1
                  )
                """
            )
            record_migration_outcome(
                conn, migration_name="migrate_add_chat_turn_columns",
                phase="succeeded", outcome="ok",
                detail=f"deduplicated chat_messages rows deleted: {_doomed}",
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_messages_session_turn_role
                ON chat_messages(session_id, turn_id, role)
                WHERE turn_id IS NOT NULL
                """
            )
        conn.commit()
    except Exception as exc:
        # Issue #699 review (PRR-001): a failed attempt (lock error at the
        # BEGIN above, a failing backfill or index creation) must leave a
        # terminal journal outcome. The rollback discards the in-transaction
        # dedup count row together with the DML, so the failure row is
        # recorded on its own committed transaction.
        conn.rollback()
        record_migration_outcome(
            conn, migration_name="migrate_add_chat_turn_columns",
            phase="failed", outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        conn.commit()
        raise
    finally:
        conn.close()


def migrate_add_quality_reports(sqlite_path: str) -> None:
    """Migration: create the quality_reports table (issue #237, PRODUCT-ENH-12).

    Executes the same ``_QUALITY_REPORTS_DDL`` block appended to the SCHEMA
    constant, so fresh and migrated databases converge by construction.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.executescript(_QUALITY_REPORTS_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_quality_eval_cases(sqlite_path: str) -> None:
    """Migration: create the quality_eval_cases table (issue #237, PRODUCT-ENH-12).

    Executes the same ``_QUALITY_REPORTS_DDL`` block appended to the SCHEMA
    constant (the DDL carries both tables; the split mirrors the two-table
    registration convention while keeping a single shared DDL constant).
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.executescript(_QUALITY_REPORTS_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_quality_idempotency_indexes(sqlite_path: str) -> None:
    """Migration: unique idempotency indexes for quality reports/cases (issue #800).

    One row per retry identity ``quality_reports(message_id, category)`` and
    one case per ``quality_eval_cases.report_id``. Legacy duplicates are
    converged BEFORE index creation, inside one transaction, preserving
    referential integrity: differing reviewer notes are merged into the
    canonical report first, eval cases owned by duplicate reports are
    re-parented to the canonical (lowest-id) report, then cases are
    deduplicated per report (lowest id survives), then the duplicate reports
    are deleted, then the indexes are created. Rerun-safe: every step is a
    no-op on a converged database.

    Data-loss handling (review F-03; archive table added per user decision
    2026-11-21): convergence keeps the lowest-id row per identity and the rest
    would be irreversible, so:

    * differing ``note`` text on discarded reports is merged into the
      canonical report's note (all distinct non-empty notes, ``' || '``
      separated) so no reviewer commentary is lost;
    * eval cases cannot be merged — the ``report_id`` unique index allows one
      case per report — so the cases the per-report dedup would drop are
      ARCHIVED into ``quality_eval_cases_archive`` (original columns plus
      ``archived_at``) instead of deleted, making the loss reversible;
    * the counts of discarded reports and archived cases are logged and
      journaled via ``record_migration_outcome`` inside the same transaction.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    # Autocommit mode (isolation_level=None) so the up-front DDL commits on its
    # own and a failed-attempt journal row (written after rollback, on the same
    # connection) commits immediately — matching the sibling journaled dedups.
    conn.isolation_level = None
    _journal = "migrate_add_quality_idempotency_indexes"
    try:
        # The archive table must exist before the convergence runs (and on every
        # fresh install), so create it up front — even when the fast path below
        # skips the convergence, an already-migrated DB keeps the empty table.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quality_eval_cases_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL,
                query TEXT NOT NULL,
                expected_outcome TEXT NOT NULL,
                provenance TEXT NOT NULL DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Converged-DB fast path (review RP-004): the migration is transactional
        # (BEGIN IMMEDIATE .. commit), so the two unique indexes existing is a
        # durable proof the data is already converged. Skip the convergence
        # scans entirely on every restart of an already-migrated database —
        # without this, a large legacy DB pays the correlated-subquery scans on
        # every boot. A half-applied run cannot leave the indexes behind (they
        # are created inside the same transaction, before commit), so this
        # early return is safe.
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        if "idx_quality_reports_message_category" in existing and (
            "idx_quality_eval_cases_report_unique" in existing
        ):
            return
        conn.execute("BEGIN IMMEDIATE")
        # 0. Merge reviewer notes from duplicate reports into the canonical
        #    (lowest-id) report of each (message_id, category) identity, so a
        #    discarded report's note is preserved on the row that survives.
        #    The aggregate collects every DISTINCT non-empty note across the
        #    whole identity (canonical included), so a blank/NULL canonical
        #    note does NOT hide a duplicate's sole note — that case is exactly
        #    what the ">1 distinct note" guard got wrong (review r2). Only
        #    canonical rows that HAVE a duplicate are touched, so a converged
        #    database (one report per identity) is a no-op.
        conn.execute(
            """
            UPDATE quality_reports
            SET note = (
                SELECT group_concat(note_val, ' || ')
                FROM (
                    SELECT DISTINCT qr2.note AS note_val
                    FROM quality_reports qr2
                    WHERE qr2.message_id = quality_reports.message_id
                      AND qr2.category = quality_reports.category
                      AND TRIM(qr2.note) != ''
                )
            )
            WHERE id IN (
                SELECT MIN(id) FROM quality_reports GROUP BY message_id, category
            )
            AND (
                SELECT COUNT(*) FROM quality_reports qr3
                WHERE qr3.message_id = quality_reports.message_id
                  AND qr3.category = quality_reports.category
            ) > 1
            """
        )
        # 1. Re-parent eval cases from duplicate reports to the canonical
        #    (lowest-id) report of each (message_id, category) identity.
        #    The SET subquery correlates through the TARGET table's own
        #    report_id (SQLite UPDATE SET expressions may only reference
        #    target-table columns outside their FROM).
        conn.execute(
            """
            UPDATE quality_eval_cases
            SET report_id = (
                SELECT MIN(qr.id)
                FROM quality_reports qr
                JOIN quality_reports dup
                  ON dup.id = quality_eval_cases.report_id
                 AND dup.message_id = qr.message_id
                 AND dup.category = qr.category
            )
            WHERE report_id IN (
                SELECT qr2.id FROM quality_reports qr2
                WHERE qr2.id != (
                    SELECT MIN(qr.id) FROM quality_reports qr
                    WHERE qr.message_id = qr2.message_id
                      AND qr.category = qr2.category
                )
            )
            """
        )
        # Count eval cases discarded by the per-report dedup BELOW (review F-03).
        cases_discarded = conn.execute(
            "SELECT COUNT(*) FROM quality_eval_cases"
            " WHERE id NOT IN ("
            "   SELECT MIN(cec.id) FROM quality_eval_cases cec GROUP BY cec.report_id"
            ")"
        ).fetchone()[0]
        # 2. Archive then deduplicate eval cases per report. The unique index
        #    allows one case per report, so the non-lowest-id cases cannot stay;
        #    instead of deleting them, copy their full content into
        #    quality_eval_cases_archive (reversible) and then delete the copies.
        conn.execute(
            """
            INSERT INTO quality_eval_cases_archive
                (report_id, query, expected_outcome, provenance, created_at)
            SELECT cec.report_id, cec.query, cec.expected_outcome,
                   cec.provenance, cec.created_at
            FROM quality_eval_cases cec
            WHERE cec.id NOT IN (
                SELECT MIN(cec2.id) FROM quality_eval_cases cec2
                GROUP BY cec2.report_id
            )
            """
        )
        conn.execute(
            """
            DELETE FROM quality_eval_cases
            WHERE id NOT IN (
                SELECT MIN(cec.id) FROM quality_eval_cases cec
                GROUP BY cec.report_id
            )
            """
        )
        # Count reports discarded by the dedup BELOW (review F-03).
        reports_discarded = conn.execute(
            "SELECT COUNT(*) FROM quality_reports"
            " WHERE id NOT IN ("
            "   SELECT MIN(id) FROM quality_reports GROUP BY message_id, category"
            ")"
        ).fetchone()[0]
        # 3. Delete duplicate reports (canonical lowest-id rows survive).
        conn.execute(
            """
            DELETE FROM quality_reports
            WHERE id NOT IN (
                SELECT MIN(qr.id) FROM quality_reports qr
                GROUP BY qr.message_id, qr.category
            )
            """
        )
        logger.info(
            "migrate_add_quality_idempotency_indexes: converged quality-report "
            "idempotency duplicates — reports deleted=%d, eval cases archived=%d "
            "(differing notes merged into the surviving canonical report; "
            "archived cases are recoverable from quality_eval_cases_archive)",
            reports_discarded,
            cases_discarded,
        )
        record_migration_outcome(
            conn,
            migration_name="migrate_add_quality_idempotency_indexes",
            phase="succeeded",
            outcome="ok",
            detail=(
                f"deduplicated quality reports: deleted={reports_discarded}, "
                f"eval cases archived={cases_discarded}"
            ),
        )
        # 4. Create the unique indexes on the converged data. Per-statement
        #    execute (NOT executescript — it issues an implicit COMMIT that
        #    would end the transaction before the indexes exist).
        for index_stmt in (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_quality_reports_message_category "
            "ON quality_reports(message_id, category)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_quality_eval_cases_report_unique "
            "ON quality_eval_cases(report_id)",
        ):
            conn.execute(index_stmt)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        # Best-effort failure journal (autocommit mode: this row commits even
        # though the convergence rolled back). record_migration_outcome is
        # itself fail-safe (it catches sqlite3.Error and only warns), so a
        # journaling failure cannot mask the original error; then re-raise so
        # run_migrations' degraded-startup surface is unchanged.
        record_migration_outcome(
            conn,
            migration_name=_journal,
            phase="failed",
            outcome="error",
            detail=f"{type(exc).__name__}: {exc}"[:500],
        )
        raise
    finally:
        conn.close()


def migrate_add_wiki_jobs_retry_count(sqlite_path: str) -> None:
    """Migration: add retry_count to wiki_compile_jobs. Idempotent."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(wiki_compile_jobs)").fetchall()
        ]
        if "retry_count" not in existing_cols:
            conn.execute(
                "ALTER TABLE wiki_compile_jobs ADD COLUMN retry_count INTEGER DEFAULT 0"
            )
        conn.commit()
    finally:
        conn.close()


def migrate_add_draft_jobs_lease_columns(sqlite_path: str) -> None:
    """Migration: add lease-ownership columns to draft_jobs (issue #559 stage 4).

    The shared ``JobLease`` primitive targets ``draft_jobs`` directly (plan
    MAJOR-2: one primitive, parameterized by table — no parallel draft-specific
    claim path), so the table needs the same ownership/fencing columns the
    ``jobs`` table carries. Idempotent per column; converges with the
    ``_DRAFT_ROOM_CORE_DDL`` fresh-DB shape (worker_id TEXT NULL,
    lease_generation 0, attempts 0).
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(draft_jobs)").fetchall()
        ]
        if not existing_cols:
            # Fresh database: _DRAFT_ROOM_CORE_DDL already creates the full
            # shape; init_db runs before migrations in run_migrations.
            return
        if "worker_id" not in existing_cols:
            conn.execute("ALTER TABLE draft_jobs ADD COLUMN worker_id TEXT")
        if "lease_generation" not in existing_cols:
            conn.execute(
                "ALTER TABLE draft_jobs ADD COLUMN lease_generation INTEGER NOT NULL DEFAULT 0"
            )
        if "attempts" not in existing_cols:
            conn.execute(
                "ALTER TABLE draft_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        conn.commit()
    finally:
        conn.close()


def migrate_add_kms_content_edit_marker(sqlite_path: str) -> None:
    """Protect legacy document entries that may contain a manual text edit."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        # Keep the existence check, DDL and backfill under the same write lock.
        # On later boots a status-only save must never trigger this backfill.
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(kms_entries)")}
        if "content_edited_by_user" not in columns:
            conn.execute(
                "ALTER TABLE kms_entries ADD COLUMN content_edited_by_user "
                "INTEGER NOT NULL DEFAULT 0"
            )
            # Legacy updates did not distinguish text edits from status and
            # tag changes. A matching, demonstrably current source can identify
            # metadata-only saves; preserve every row without that evidence.
            unchanged_count = 0
            conn.execute(
                "CREATE TEMP TABLE kms_legacy_unchanged_entry_ids (id INTEGER PRIMARY KEY)"
            )
            required_entry_columns = {
                "vault_id", "file_id", "title", "body", "summary", "source_type",
                "updated_at", "last_compiled_at",
            }
            required_file_columns = {
                "id", "vault_id", "file_name", "parsed_text", "processed_at", "modified_at",
            }
            file_columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
            if required_entry_columns <= columns and required_file_columns <= file_columns:
                try:
                    source_rows = conn.execute(
                        """SELECT k.id, k.file_id, k.title, k.body, k.summary,
                                  f.file_name, f.parsed_text
                           FROM kms_entries AS k
                           JOIN files AS f
                             ON f.id = k.file_id AND f.vault_id = k.vault_id
                           WHERE k.source_type = 'document'
                             AND k.last_compiled_at IS NOT NULL
                             AND k.updated_at > k.last_compiled_at
                             AND julianday(k.updated_at) > julianday(k.last_compiled_at)
                             AND julianday(f.processed_at) <= julianday(k.last_compiled_at)
                             AND julianday(f.modified_at) <= julianday(k.last_compiled_at)"""
                    )
                except sqlite3.Error as source_error:
                    # Missing or unreadable legacy source evidence cannot prove
                    # that an entry is unchanged, so leave it protected below.
                    logger.warning(
                        "KMS legacy edit backfill could not read source evidence (%s)",
                        type(source_error).__name__,
                    )
                else:
                    entry_summary_fn = None
                    source_read_error = None
                    while True:
                        try:
                            source_row = source_rows.fetchone()
                        except sqlite3.Error as source_error:
                            source_read_error = source_error
                            break
                        if source_row is None:
                            break
                        (
                            entry_id,
                            file_id,
                            title,
                            body,
                            summary,
                            file_name,
                            parsed_text,
                        ) = source_row
                        if not isinstance(parsed_text, str) or not parsed_text.strip():
                            continue
                        if title != (file_name or f"Document {file_id}") or body != parsed_text:
                            continue
                        if entry_summary_fn is None:
                            from app.services.content_classifiers import entry_summary

                            entry_summary_fn = entry_summary
                        if summary == entry_summary_fn(parsed_text):
                            conn.execute(
                                "INSERT INTO kms_legacy_unchanged_entry_ids (id) VALUES (?)",
                                (entry_id,),
                            )
                            unchanged_count += 1
                    if source_read_error is not None:
                        logger.warning(
                            "KMS legacy edit backfill could not read source evidence (%s)",
                            type(source_read_error).__name__,
                        )
                        conn.execute("DELETE FROM kms_legacy_unchanged_entry_ids")
                        unchanged_count = 0
            protected = conn.execute(
                """UPDATE kms_entries
                   SET content_edited_by_user = 1
                   WHERE source_type = 'document'
                     AND (
                         last_compiled_at IS NULL
                         OR updated_at IS NULL
                         OR updated_at > last_compiled_at
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM kms_legacy_unchanged_entry_ids AS unchanged
                         WHERE unchanged.id = kms_entries.id
                     )"""
            ).rowcount
            record_migration_outcome(
                conn,
                migration_name="migrate_add_kms_content_edit_marker",
                phase="succeeded",
                outcome="ok",
                detail=(
                    f"protected legacy document entries: {protected}; "
                    f"confirmed unchanged: {unchanged_count}"
                ),
            )
        conn.commit()
    except Exception as exc:
        # Roll back the schema and data changes before committing a failure row.
        conn.rollback()
        record_migration_outcome(
            conn,
            migration_name="migrate_add_kms_content_edit_marker",
            phase="failed",
            outcome="error",
            detail=type(exc).__name__,
        )
        conn.commit()
        raise
    finally:
        conn.close()


def migrate_add_kms_tables(sqlite_path: str) -> None:
    """
    Migration: Add KMS / Knowledge Management tables for existing databases.

    Idempotent — safe to run multiple times. All tables, FTS virtual tables,
    triggers, and indexes use IF NOT EXISTS guards.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS kms_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                summary TEXT DEFAULT '',
                tags_json TEXT DEFAULT '[]',
                source_type TEXT NOT NULL DEFAULT 'manual' CHECK (source_type IN (
                    'manual','document','import')),
                status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                    'draft','published','archived')),
                created_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_compiled_at TIMESTAMP,
                content_edited_by_user INTEGER NOT NULL DEFAULT 0,
                UNIQUE(vault_id, slug)
            );

            CREATE TABLE IF NOT EXISTS kms_compile_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                trigger_type TEXT NOT NULL CHECK (trigger_type IN (
                    'ingest','manual','settings_reindex')),
                trigger_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                    'pending','running','completed','failed','cancelled')),
                error TEXT,
                result_json TEXT DEFAULT '{}',
                input_json TEXT DEFAULT '{}',
                retry_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                started_at TIMESTAMP,
                completed_at TIMESTAMP
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS kms_entries_fts USING fts5(
                title, summary, body, tags_json,
                content='kms_entries', content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS kms_entries_fts_insert AFTER INSERT ON kms_entries BEGIN
                INSERT INTO kms_entries_fts(rowid, title, summary, body, tags_json) VALUES (new.id, new.title, new.summary, new.body, new.tags_json);
            END;
            CREATE TRIGGER IF NOT EXISTS kms_entries_fts_delete AFTER DELETE ON kms_entries BEGIN
                INSERT INTO kms_entries_fts(kms_entries_fts, rowid, title, summary, body, tags_json) VALUES ('delete', old.id, old.title, old.summary, old.body, old.tags_json);
            END;
            CREATE TRIGGER IF NOT EXISTS kms_entries_fts_update AFTER UPDATE ON kms_entries BEGIN
                INSERT INTO kms_entries_fts(kms_entries_fts, rowid, title, summary, body, tags_json) VALUES ('delete', old.id, old.title, old.summary, old.body, old.tags_json);
                INSERT INTO kms_entries_fts(rowid, title, summary, body, tags_json) VALUES (new.id, new.title, new.summary, new.body, new.tags_json);
            END;

            CREATE INDEX IF NOT EXISTS idx_kms_entries_vault_status ON kms_entries(vault_id, status);
            CREATE INDEX IF NOT EXISTS idx_kms_entries_vault_slug ON kms_entries(vault_id, slug);
            CREATE INDEX IF NOT EXISTS idx_kms_entries_file_id ON kms_entries(file_id);
            CREATE INDEX IF NOT EXISTS idx_kms_compile_jobs_vault_status ON kms_compile_jobs(vault_id, status);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_document_reindex_jobs(sqlite_path: str) -> None:
    """
    Migration: Add document_reindex_jobs table for existing databases.

    Idempotent — safe to run multiple times. Table and index use
    IF NOT EXISTS guards.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS document_reindex_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER,
                trigger_type TEXT NOT NULL DEFAULT 'manual' CHECK (trigger_type IN ('manual','api','settings_reindex')),
                trigger_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','completed','failed','cancelled','interrupted')),
                error TEXT,
                result_json TEXT DEFAULT '{}',
                input_json TEXT DEFAULT '{}',
                retry_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                started_at TIMESTAMP,
                completed_at TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_document_reindex_jobs_vault_status ON document_reindex_jobs(vault_id, status);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_tags_tables(sqlite_path: str) -> None:
    """
    Migration: Add document organization tags tables for existing databases.

    Idempotent — safe to run multiple times. Tables and indexes use IF NOT
    EXISTS guards. document_tags rows are removed automatically via ON DELETE
    CASCADE when a file or tag is deleted (foreign keys are enabled on every
    pooled connection).

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                color TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(vault_id, name),
                FOREIGN KEY (vault_id) REFERENCES vaults(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS document_tags (
                file_id INTEGER NOT NULL,
                tag_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (file_id, tag_id),
                FOREIGN KEY (file_id) REFERENCES files(id) ON DELETE CASCADE,
                FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_tags_vault ON tags(vault_id);
            CREATE INDEX IF NOT EXISTS idx_document_tags_tag_id ON document_tags(tag_id);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_folders(sqlite_path: str) -> None:
    """
    Migration: Add document folder hierarchy for existing databases.

    Idempotent — safe to run multiple times. The folders table and indexes use
    IF NOT EXISTS guards; files.folder_id is added only when absent. Deleting a
    folder unfiles its documents (files.folder_id ON DELETE SET NULL) and
    cascade-deletes its subfolders (parent_folder_id ON DELETE CASCADE);
    deleting a vault cascade-deletes all of its folders.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                parent_folder_id INTEGER,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vault_id) REFERENCES vaults(id) ON DELETE CASCADE,
                FOREIGN KEY (parent_folder_id) REFERENCES folders(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_folders_vault ON folders(vault_id);
            CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_folder_id);
        """)
        existing_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        ]
        if "folder_id" not in existing_cols:
            conn.execute(
                "ALTER TABLE files ADD COLUMN folder_id INTEGER "
                "REFERENCES folders(id) ON DELETE SET NULL"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_folder_id ON files(folder_id)"
        )
        conn.commit()
    finally:
        conn.close()


def migrate_add_files_parsed_text(sqlite_path: str) -> None:
    """Migration: add parsed_text to files table for wiki recompile. Idempotent."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        ]
        if "parsed_text" not in existing_cols:
            conn.execute("ALTER TABLE files ADD COLUMN parsed_text TEXT")
        conn.commit()
    finally:
        conn.close()


def migrate_add_files_extraction_diagnostics(sqlite_path: str) -> None:
    """Migration: add the nullable ``extraction_diagnostics`` JSON column to
    the files table (issue #514 PRODUCT-ENH-06).

    Holds the parse-stage diagnostics produced by
    ``app.services.document_extraction.build_extraction_diagnostics`` (page
    coverage, low-content pages, OCR use, tables/captions recovered) so the
    per-file status payload can reveal parse omissions even when embedding
    succeeded. Nullable: rows predating a diagnostics-aware parse stay NULL.

    Must be registered in ``run_migrations`` AFTER ``migrate_widen_files_status``
    (the files rebuild enumerates the canonical column set explicitly and would
    drop a column added before it on pre-widen databases).

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = [
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        ]
        if "extraction_diagnostics" not in existing_cols:
            conn.execute("ALTER TABLE files ADD COLUMN extraction_diagnostics TEXT")
        conn.commit()
    finally:
        conn.close()


def migrate_add_curator_claim_support(sqlite_path: str) -> None:
    """Migration (PR C): widen wiki_claims.status to include 'needs_review'
    and add a TEXT ``created_by_kind`` column that records whether a claim
    came from deterministic extraction or the optional LLM curator.

    SQLite cannot ALTER a CHECK constraint, so we follow the rename-
    recreate-copy pattern. Three subtleties matter:

    1. CRITICAL — SQLite >= 3.26 with the default
       ``legacy_alter_table=OFF`` rewrites the textual FK references in
       *child* tables to follow ``ALTER TABLE … RENAME TO``. After we
       drop ``wiki_claims_old``, those FKs would dangle silently:
       ``wiki_claim_sources.claim_id`` and ``wiki_relations.claim_id``
       would still point at ``wiki_claims_old`` and CASCADE would never
       fire. We set ``legacy_alter_table=ON`` for the duration of the
       swap so child FK references stay textually pointing at
       ``wiki_claims``. Verified post-swap with
       ``PRAGMA foreign_key_check`` and ``foreign_key_list``.

    2. FTS triggers on wiki_claims are dropped before the rename and
       recreated after the swap; the ``wiki_claims_fts`` virtual table
       is repopulated via the standard ``('rebuild')`` command so search
       keeps working.

    3. Recovery — if a previous run died after the rename but before the
       drop, ``wiki_claims_old`` will still exist on disk. The function
       detects that at the top and restores by renaming back, then
       re-runs cleanly. Without this an interrupted migration would
       leave the DB unable to ever finish.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    # Force autocommit so PRAGMA statements take effect outside of an
    # implicit transaction. This matches the behaviour we verified in
    # the SQLite reproduction case at PR-C reviewer time.
    conn.isolation_level = None
    _journal = "migrate_add_curator_claim_support"
    recovered = False
    try:
        # Recovery: if a previous run crashed mid-migration, the old
        # table may still be present alongside (or instead of) the new
        # one. Restore the canonical name before doing anything else.
        old_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wiki_claims_old'"
        ).fetchone()
        new_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wiki_claims'"
        ).fetchone()
        if old_present and not new_present:
            # Crashed after rename but before CREATE TABLE wiki_claims.
            # Restore the original name and let the migration run again.
            logger.warning(
                "migrate_add_curator_claim_support: detected "
                "wiki_claims_old without wiki_claims; restoring."
            )
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute("ALTER TABLE wiki_claims_old RENAME TO wiki_claims")
            conn.execute("PRAGMA legacy_alter_table = OFF")
            recovered = True
            new_present = True
            # The backup no longer exists under its own name — clear the
            # probe so the both-present branch below cannot reference it.
            old_present = None

        # Skip if wiki_claims doesn't exist yet (fresh install path will
        # create it via migrate_add_wiki_tables, which already includes
        # the new schema after this function lands). Journal-silent
        # (issue #699 AC2): nothing was attempted.
        if not new_present:
            return

        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(wiki_claims)").fetchall()
        }
        if "created_by_kind" in existing_cols:
            # Migration already applied. A lingering wiki_claims_old is only
            # safe to drop when the canonical table contains every backup id
            # and at least as many rows (row-identity parity, issue #512
            # DB-001: never delete the only preserved source on a retry).
            # Otherwise the backup is authoritative — restore it and fall
            # through so the main path re-runs on the restored table.
            if old_present:
                dest_count = conn.execute("SELECT COUNT(*) FROM wiki_claims").fetchone()[0]
                backup_count = conn.execute(
                    "SELECT COUNT(*) FROM wiki_claims_old"
                ).fetchone()[0]
                missing_ids = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT id FROM wiki_claims_old"
                    " EXCEPT SELECT id FROM wiki_claims)"
                ).fetchone()[0]
                if dest_count >= backup_count and missing_ids == 0:
                    _preserve_autoincrement_high_water(conn, "wiki_claims_old", "wiki_claims")
                    conn.execute("DROP TABLE IF EXISTS wiki_claims_old")
                    # Journal-silent (issue #699 AC2): a stale backup beside a
                    # complete table is routine disposition, not an attempt.
                    return
                logger.warning(
                    "migrate_add_curator_claim_support: backup holds rows the "
                    "destination lacks; restoring from wiki_claims_old."
                )
                conn.execute("DROP TABLE wiki_claims")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute("ALTER TABLE wiki_claims_old RENAME TO wiki_claims")
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True
                # The backup no longer exists under its own name — clear the
                # probe so the both-present branch below cannot reference it —
                # and fall through: the restored table is old-shaped, so the
                # main swap path below must re-run on it.
                old_present = None
            else:
                # Journal-silent (issue #699 AC2): migration already applied,
                # nothing attempted.
                return

        # Third recovery branch: both tables exist and wiki_claims is the OLD
        # shape (no created_by_kind). The destination is only trusted when it
        # contains every backup id and at least as many rows; a strict subset
        # is a failed partial copy and the backup is authoritative (issue
        # #512 DB-001).
        if old_present:
            dest_count = conn.execute("SELECT COUNT(*) FROM wiki_claims").fetchone()[0]
            backup_count = conn.execute(
                "SELECT COUNT(*) FROM wiki_claims_old"
            ).fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM wiki_claims_old"
                " EXCEPT SELECT id FROM wiki_claims)"
            ).fetchone()[0]
            if dest_count >= backup_count and missing_ids == 0:
                logger.warning(
                    "migrate_add_curator_claim_support: detected stale "
                    "wiki_claims_old alongside pre-PR-C wiki_claims; "
                    "dropping the stale table before re-running migration."
                )
                _preserve_autoincrement_high_water(conn, "wiki_claims_old", "wiki_claims")
                conn.execute("DROP TABLE IF EXISTS wiki_claims_old")
            else:
                logger.warning(
                    "migrate_add_curator_claim_support: detected failed partial "
                    "copy in wiki_claims; restoring authoritative wiki_claims_old."
                )
                conn.execute("DROP TABLE wiki_claims")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute("ALTER TABLE wiki_claims_old RENAME TO wiki_claims")
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True

        # Real work remains (old-shaped table): journal the attempt start only
        # now (issue #699 AC2) — every no-op path above is journal-silent.
        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        # Snapshot row count for parity check.
        before_count = conn.execute("SELECT COUNT(*) FROM wiki_claims").fetchone()[0]

        # Detach FK validation for the duration of the swap and force
        # legacy ALTER behaviour so child-table FK references stay
        # textually pointing at the canonical table name.
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        # Atomicity (issue #512 DB-001): this connection is in autocommit
        # mode (isolation_level = None) and the previous implementation mixed
        # DDL, DML and executescript (which implicitly commits any pending
        # transaction) — a crash mid-copy left a committed empty destination
        # that the retry then destroyed. The whole swap now runs inside ONE
        # explicit BEGIN IMMEDIATE transaction using execute() only, so any
        # failure rolls back to the pre-swap state (backup table included).
        # BEGIN sits INSIDE the try (issue #699 AC1) so a lock error at the
        # transaction open is journaled as a terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Drop FTS triggers — they reference wiki_claims by name.
            for trig in (
                "wiki_claims_fts_insert",
                "wiki_claims_fts_delete",
                "wiki_claims_fts_update",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trig}")

            # Move the old table out of the way.
            conn.execute("ALTER TABLE wiki_claims RENAME TO wiki_claims_old")

            # Create the new table with widened status CHECK + new column.
            conn.execute(
                """
                CREATE TABLE wiki_claims (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vault_id INTEGER NOT NULL,
                    page_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
                    claim_text TEXT NOT NULL,
                    claim_type TEXT NOT NULL DEFAULT 'fact',
                    subject TEXT,
                    predicate TEXT,
                    object TEXT,
                    source_type TEXT NOT NULL CHECK (source_type IN (
                        'document','memory','chat_synthesis','manual','mixed')),
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN (
                        'active','contradicted','superseded','unverified','archived','needs_review')),
                    confidence REAL DEFAULT 0.0,
                    created_by INTEGER,
                    created_by_kind TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            # Copy every column. created_by_kind defaults to NULL on
            # backfill — interpreted by readers as "deterministic /
            # unknown" (the curator path explicitly sets 'llm_curator').
            conn.execute(
                """
                INSERT INTO wiki_claims (
                    id, vault_id, page_id, claim_text, claim_type,
                    subject, predicate, object, source_type, status,
                    confidence, created_by, created_at, updated_at
                )
                SELECT id, vault_id, page_id, claim_text, claim_type,
                       subject, predicate, object, source_type, status,
                       confidence, created_by, created_at, updated_at
                FROM wiki_claims_old
                """
            )

            # Verify row count parity before dropping the old table.
            after_count = conn.execute("SELECT COUNT(*) FROM wiki_claims").fetchone()[0]
            if after_count != before_count:
                # Bail out without dropping the old table so an operator
                # can recover.
                raise RuntimeError(
                    f"migrate_add_curator_claim_support: row-count parity "
                    f"failed ({before_count} -> {after_count}). "
                    f"wiki_claims_old has been preserved."
                )

            _preserve_autoincrement_high_water(conn, "wiki_claims_old", "wiki_claims")
            conn.execute("DROP TABLE wiki_claims_old")

            # Recreate the FTS triggers exactly as in the original schema
            # (individual execute() calls: executescript would commit).
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_insert
                AFTER INSERT ON wiki_claims BEGIN
                    INSERT INTO wiki_claims_fts(rowid, claim_text, subject, predicate, object)
                    VALUES (new.id, new.claim_text, new.subject, new.predicate, new.object);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_delete
                AFTER DELETE ON wiki_claims BEGIN
                    INSERT INTO wiki_claims_fts(wiki_claims_fts, rowid, claim_text, subject, predicate, object)
                    VALUES ('delete', old.id, old.claim_text, old.subject, old.predicate, old.object);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_update
                AFTER UPDATE ON wiki_claims BEGIN
                    INSERT INTO wiki_claims_fts(wiki_claims_fts, rowid, claim_text, subject, predicate, object)
                    VALUES ('delete', old.id, old.claim_text, old.subject, old.predicate, old.object);
                    INSERT INTO wiki_claims_fts(rowid, claim_text, subject, predicate, object)
                    VALUES (new.id, new.claim_text, new.subject, new.predicate, new.object);
                END
                """
            )

            # Repopulate the FTS virtual table from the new wiki_claims.
            conn.execute(
                "INSERT INTO wiki_claims_fts(wiki_claims_fts) VALUES('rebuild')"
            )

            # Re-create vault/page/status index (was on the original
            # table; index is dropped by the rename pattern in some
            # SQLite versions).
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_wiki_claims_vault_page_status "
                "ON wiki_claims(vault_id, page_id, status)"
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            # Restore both PRAGMAs unconditionally; new connections
            # otherwise inherit the legacy_alter_table=ON behaviour
            # which is undesirable for normal traffic.
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")

        # Validate FK integrity post-swap (issue #699 AC4 class, scoped): the
        # swap rebuilt the wiki_claims parent table, so the rows at risk are in
        # its child tables — wiki_claim_sources.claim_id and
        # wiki_relations.claim_id both reference wiki_claims(id). PRAGMA
        # foreign_key_check(T) reports only FKs declared BY T, so each child is
        # checked in table-arg form (behind an existence guard for pre-schema
        # databases); an unrelated pre-existing orphan elsewhere cannot block
        # this migration. Any violation here means we produced a broken DB;
        # fail loudly so an operator notices.
        for child in ("wiki_claims", "wiki_claim_sources", "wiki_relations"):
            child_present = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (child,),
            ).fetchone()
            if not child_present:
                continue
            violations = conn.execute(
                f"PRAGMA foreign_key_check({child})"  # fixed literal names
            ).fetchall()
            if violations:
                record_migration_outcome(
                    conn, migration_name=_journal, phase="failed", outcome="error",
                    detail=f"foreign_key_check({child}) violations: {len(violations)}",
                )
                raise RuntimeError(
                    f"migrate_add_curator_claim_support: "
                    f"foreign_key_check({child}) reported {len(violations)} "
                    f"violation(s) post-swap: {violations[:5]}"
                )

        # The swap rebuilt the claims table and its FTS projection — record
        # the derived-data invalidation and the final outcome.
        invalidate_derived_data(
            conn,
            reason="wiki_claims swap rebuilt claims + FTS (created_by_kind migration)",
            migration_name=_journal,
        )
        if recovered:
            record_migration_outcome(
                conn, migration_name=_journal, phase="recovered",
                outcome="recovered_from_backup",
                detail="wiki_claims restored from wiki_claims_old before swap",
            )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows={before_count}",
        )
    finally:
        conn.close()


def migrate_add_files_processing_progress(sqlite_path: str) -> None:
    """Migration: add phase-aware processing-progress columns to files table.

    files.status stays in the canonical enum
    ('pending','processing','indexed','partial','error' — 'partial' is written
    by the upload/reindex path; the scan path flags partials via the
    partial_embeddings column). All async/queued/parsing/
    chunking/embedding/writing-index detail lives in `phase` and friends.

    Also creates ``idx_files_hash_vault_status`` to back the in-flight
    duplicate check used by the async upload route. Without this index,
    the ``IN ('pending','processing','indexed','partial')`` filter falls back
    to scanning every indexed row and the request-blocking dedup check
    becomes O(indexed_rows) (issue #963 site 4b: the live in-flight filter
    includes 'partial' — the #693-widened content-available state).

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        }
        new_columns = (
            ("phase", "TEXT"),
            ("phase_message", "TEXT"),
            ("progress_percent", "REAL"),
            ("processed_units", "INTEGER"),
            ("total_units", "INTEGER"),
            ("unit_label", "TEXT"),
            ("phase_started_at", "TIMESTAMP"),
            ("processing_started_at", "TIMESTAMP"),
            ("wiki_pending", "INTEGER NOT NULL DEFAULT 0"),
        )
        for name, ddl in new_columns:
            if name not in existing_cols:
                conn.execute(f"ALTER TABLE files ADD COLUMN {name} {ddl}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_hash_vault_status "
            "ON files(file_hash, vault_id, status)"
        )
        conn.commit()
    finally:
        conn.close()


def migrate_add_files_enrichment_status(sqlite_path: str) -> None:
    """Migration: add independent post-index enrichment status columns."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        }
        for name, ddl in (
            ("enrichment_status", "TEXT"),
            ("enrichment_error", "TEXT"),
            ("enrichment_updated_at", "TIMESTAMP"),
        ):
            if name not in existing_cols:
                conn.execute(f"ALTER TABLE files ADD COLUMN {name} {ddl}")
        conn.commit()
    finally:
        conn.close()


def migrate_add_vaults_enrichment_toggle(sqlite_path: str) -> None:
    """Migration: add nullable enrichment_enabled column to vaults table.

    Allows per-vault override of the global chunk_enrichment_enabled setting.
    NULL = inherit global; 1 = on; 0 = off.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(vaults)").fetchall()
        }
        if "enrichment_enabled" not in existing_cols:
            conn.execute("ALTER TABLE vaults ADD COLUMN enrichment_enabled INTEGER")
        conn.commit()
    finally:
        conn.close()


def migrate_add_files_enrichment_enabled(sqlite_path: str) -> None:
    """Migration: add nullable enrichment_enabled column to files table.

    Allows per-file override of the vault/global enrichment setting.
    NULL = inherit vault/global; 1 = on; 0 = off.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        }
        if "enrichment_enabled" not in existing_cols:
            conn.execute("ALTER TABLE files ADD COLUMN enrichment_enabled INTEGER")
        conn.commit()
    finally:
        conn.close()


def migrate_add_vaults_multimodal_provider(sqlite_path: str) -> None:
    """Migration: add nullable multimodal_provider_enabled column to vaults table.

    Per-vault opt-in override for multimodal artifact enrichment (issue #461).
    NULL = inherit global multimodal_enrichment_enabled; 1 = on; 0 = off.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(vaults)").fetchall()
        }
        if "multimodal_provider_enabled" not in existing_cols:
            conn.execute(
                "ALTER TABLE vaults ADD COLUMN multimodal_provider_enabled INTEGER"
            )
        conn.commit()
    finally:
        conn.close()


def migrate_add_chunks_failed_column(sqlite_path: str) -> None:
    """Migration: add files.chunks_failed for partial embedding failures.

    Records how many chunks were dropped because their embeddings failed
    (Issue #221) so 'indexed' documents with silently missing chunks are
    visible to operators and the frontend.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        }
        if "chunks_failed" not in existing_cols:
            conn.execute(
                "ALTER TABLE files ADD COLUMN chunks_failed INTEGER NOT NULL DEFAULT 0"
            )
        conn.commit()
    finally:
        conn.close()


def migrate_add_vector_delete_pending(sqlite_path: str) -> None:
    """Migration: add vector_delete_pending retry-queue table.

    Records file IDs whose LanceDB chunk deletion failed during a document
    delete so a background sweep can retry the delete instead of leaving
    orphaned chunks searchable forever (Issue #219).

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vector_delete_pending (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                vault_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                attempts INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_vector_delete_pending_file_id
            ON vector_delete_pending(file_id)
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_vector_generation_cleanup(sqlite_path: str) -> None:
    """Add generation-scoped stale-vector cleanup state (issue #1500).

    The file owner FK invalidates live cleanup intents in the same transaction
    as document deletion. Legacy whole-file tombstones remain unbound and intact.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        file_cols = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
        if "vector_ingest_token" not in file_cols:
            conn.execute("ALTER TABLE files ADD COLUMN vector_ingest_token TEXT")

        tombstone_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(vector_delete_pending)")
        }
        if "vector_ingest_token" not in tombstone_cols:
            conn.execute(
                "ALTER TABLE vector_delete_pending ADD COLUMN vector_ingest_token TEXT"
            )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS vector_generation_cleanup_pending (
                file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                vault_id INTEGER NOT NULL,
                vector_ingest_token TEXT NOT NULL,
                keep_prefix TEXT NOT NULL,
                live_identity TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                ready_to_finalize INTEGER NOT NULL DEFAULT 0,
                target_status TEXT,
                chunk_count INTEGER,
                chunks_failed INTEGER,
                parsed_text TEXT,
                enrichment_payload TEXT,
                ingest_attempt_id INTEGER
            )
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_failed_chunks_table(sqlite_path: str) -> None:
    """Migration: add failed_chunks table for chunk-scoped retry (Issue #396).

    Stores per-chunk identity + rebuild metadata for chunks that failed to
    embed, so ``DocumentProcessor.retry_failed_chunks`` can re-embed only the
    failures without re-parsing the source file. ``files.chunks_failed`` (added
    by migrate_add_chunks_failed_column) remains the aggregate counter; this
    table is the durable identity store.

    CASCADE on files.id delete keeps the table clean when a document is removed.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS failed_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                chunk_text TEXT NOT NULL,
                chunk_metadata TEXT NOT NULL,
                error_reason TEXT,
                attempts INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_failed_chunks_file_id
            ON failed_chunks(file_id)
            """
        )
        conn.commit()
    finally:
        conn.close()


def migrate_add_access_token_denylist(sqlite_path: str) -> None:
    """Migration: add access_token_denylist table for FR-011 revocable access tokens.

    Stores jti values of revoked access tokens so they can be rejected before
    their natural 15-min expiry. The expires_at column enables opportunistic
    cleanup of expired entries without a separate scheduled job.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS access_token_denylist (
                jti TEXT PRIMARY KEY,
                user_id INTEGER,
                expires_at TEXT,
                revoked_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_access_token_denylist_expires
            ON access_token_denylist(expires_at)
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_service_accounts(sqlite_path: str) -> None:
    """Migration: add service_accounts table for FR-014 rotatable API keys.

    Stores sha256 hashes of raw service-account keys (never the plaintext).
    Raw key is returned exactly once at issuance/rotation and is never stored.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS service_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                scopes TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_rotated_at TEXT,
                revoked_at TEXT,
                created_by TEXT,
                previous_key_hash TEXT,
                previous_key_expires_at TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_service_accounts_key_hash
            ON service_accounts(key_hash)
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_org_invites(sqlite_path: str) -> None:
    """Migration: add org_invites table for FR-012 organization invite flow.

    Stores sha256 hashes of raw invite tokens. Raw token is returned exactly
    once at create/resend and is never stored. Tokens expire, can be resent
    (new token, old invalidated), and can be revoked.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS org_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                org_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL CHECK (role IN ('admin','member')),
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                created_by_user_id INTEGER,
                accepted_at TEXT,
                accepted_by_user_id INTEGER,
                revoked_at TEXT,
                FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE CASCADE,
                FOREIGN KEY (created_by_user_id) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY (accepted_by_user_id) REFERENCES users(id) ON DELETE SET NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_org_invites_token_hash
            ON org_invites(token_hash)
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_security_audit_log(sqlite_path: str) -> None:
    """Migration: add append-only security audit event log."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS security_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                actor_user_id INTEGER,
                actor_username TEXT,
                target_user_id INTEGER,
                target_username TEXT,
                ip_address TEXT,
                user_agent TEXT,
                metadata_json TEXT,
                key_version TEXT NOT NULL,
                hmac_sha256 TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_security_audit_log_event_type
            ON security_audit_log(event_type)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_security_audit_log_actor_user_id
            ON security_audit_log(actor_user_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_security_audit_log_target_user_id
            ON security_audit_log(target_user_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_security_audit_log_created_at
            ON security_audit_log(created_at)
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_files_search_fts(sqlite_path: str) -> None:
    """Create and backfill the document-list metadata FTS index."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        def _drop_files_search_fts() -> None:
            for trigger in (
                "files_search_fts_insert",
                "files_search_fts_delete",
                "files_search_fts_update",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.execute("DROP TABLE IF EXISTS files_search_fts")

        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
        }
        # init_db() may have created FTS triggers before a legacy files table
        # gained newer metadata columns. Drop them before ALTER TABLE so SQLite
        # never has to compile triggers that reference missing OLD/NEW columns.
        if not {
            "file_type",
            "source",
            "email_subject",
            "email_sender",
            "document_date",
        }.issubset(existing_cols):
            _drop_files_search_fts()

        for name, ddl in (
            ("file_type", "TEXT"),
            ("source", "TEXT NOT NULL DEFAULT 'upload'"),
            ("email_subject", "TEXT"),
            ("email_sender", "TEXT"),
            ("document_date", "TEXT"),
            ("supersedes_file_id", "INTEGER"),
            ("ingestion_version", "INTEGER DEFAULT 1"),
        ):
            if name not in existing_cols:
                conn.execute(f"ALTER TABLE files ADD COLUMN {name} {ddl}")

        conn.executescript(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS files_search_fts USING fts5(
                file_name,
                file_type,
                status,
                source,
                email_subject,
                email_sender,
                document_date,
                content='files',
                content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS files_search_fts_insert AFTER INSERT ON files BEGIN
                INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
            END;

            CREATE TRIGGER IF NOT EXISTS files_search_fts_delete AFTER DELETE ON files BEGIN
                INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
            END;

            CREATE TRIGGER IF NOT EXISTS files_search_fts_update AFTER UPDATE ON files BEGIN
                INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
                INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
            END;
            """
        )
        conn.execute("INSERT INTO files_search_fts(files_search_fts) VALUES('rebuild')")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _files_content_fts_complete(conn: sqlite3.Connection) -> bool:
    """True when the ``files_content_fts`` virtual table and all three sync
    triggers exist — the issue #699 AC3 completeness gate. Because #512 made
    creation, triggers, and the backfill ONE transaction, completeness implies
    the backfill finished for any database migrated by that implementation or
    later; a failed attempt rolls the table away so the gate cannot skip a
    half-built index it created. (A pre-#512 database whose creation
    committed but whose backfill never did is NOT detected — see the release
    notes' known-scope section.)
    """
    names = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
        ).fetchall()
    }
    return {
        "files_content_fts",
        "files_content_fts_insert",
        "files_content_fts_delete",
        "files_content_fts_update",
    } <= names


def migrate_add_files_content_fts(sqlite_path: str) -> None:
    """Migration: add ``files_content_fts`` FTS5 index over ``files.parsed_text``.

    This is the document *body* search index — kept separate from
    ``files_search_fts`` (metadata only) so content search can be tuned
    independently of filename/metadata search. Lives in a migration rather
    than the base schema because the indexed column (``parsed_text``) is itself
    added by a migration, so this must run after ``migrate_add_files_parsed_text``.

    The UPDATE trigger is guarded with ``WHEN new.parsed_text IS NOT old.parsed_text``
    so frequent metadata/progress writes during ingestion do not re-index the
    full document body on every row update.

    **Deployment note — one-time rebuild cost:** The first time this migration
    runs (i.e. when ``files_content_fts`` does not yet exist), it executes
    ``INSERT INTO files_content_fts(...) VALUES('rebuild')`` which re-indexes
    all existing ``parsed_text`` values in the files table. For databases with
    many large documents this can take several seconds to a few minutes.
    Subsequent startups are a journal-silent no-op: once the virtual table AND
    all three sync triggers exist (see ``_files_content_fts_complete``), the
    whole creation+backfill sequence is known to have completed for any
    database migrated by the #512-or-later one-transaction implementation, so
    a failure rolls the table away and a retry re-runs everything. (A
    pre-#512 database whose creation committed but whose backfill never did
    is not detected by this gate — see the release notes' known-scope
    section.) The transaction is still OPENED on every call
    (and rolled back on the no-op path) so a lock error at ``BEGIN
    IMMEDIATE`` is journaled as a terminal ``failed`` row (issue #699 AC1).
    Force-reindex remedy (review round): if the index is ever stale while
    complete-shaped (the one drift the gate cannot self-heal), drop the
    virtual table and its three triggers — ``DROP TABLE files_content_fts``
    plus ``DROP TRIGGER`` on ``files_content_fts_insert``/``_delete``/
    ``_update`` — and restart; the gate then re-runs the whole
    creation+backfill sequence. To avoid first-deploy startup latency, run
    the migration manually before bringing up the service:

        python -c "from app.models.database import migrate_add_files_content_fts; \
migrate_add_files_content_fts('/path/to/app.db')"

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    # Autocommit mode so the journal rows below commit immediately and the
    # explicit BEGIN IMMEDIATE below is never nested inside an implicit
    # transaction (issue #512 SEARCH-005).
    conn.isolation_level = None
    _journal = "migrate_add_files_content_fts"
    try:
        complete = _files_content_fts_complete(conn)
        if not complete:
            record_migration_outcome(
                conn, migration_name=_journal, phase="start", outcome="ok"
            )
            existing_cols = [
                row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()
            ]
            if "parsed_text" not in existing_cols:
                # Defensive: normally added by migrate_add_files_parsed_text first.
                conn.execute("ALTER TABLE files ADD COLUMN parsed_text TEXT")

        # Non-destructive retry semantics (issue #512 SEARCH-005): creation and
        # backfill run inside ONE explicit transaction using individual
        # execute() calls (executescript would implicitly commit any pending
        # transaction first and split the operation). A failure anywhere
        # rolls back the virtual table, the triggers AND the backfill, so a
        # retry re-runs the whole sequence instead of silently skipping the
        # backfill because the table now exists. BEGIN sits INSIDE this try
        # (issue #699 AC1) so a lock error at the transaction open itself is
        # journaled as a terminal failed outcome rather than stranding a
        # bare start row.
        try:
            conn.execute("BEGIN IMMEDIATE")
            if complete:
                # Nothing to do (issue #699 AC3): completeness implies the
                # backfill finished. Roll the just-opened transaction back
                # and leave zero journal rows on this boot.
                conn.rollback()
                return
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS files_content_fts USING fts5("
                "parsed_text, content='files', content_rowid='id')"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS files_content_fts_insert AFTER INSERT ON files BEGIN"
                " INSERT INTO files_content_fts(rowid, parsed_text)"
                " VALUES (new.id, new.parsed_text); END"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS files_content_fts_delete AFTER DELETE ON files BEGIN"
                " INSERT INTO files_content_fts(files_content_fts, rowid, parsed_text)"
                " VALUES ('delete', old.id, old.parsed_text); END"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS files_content_fts_update AFTER UPDATE ON files"
                " WHEN new.parsed_text IS NOT old.parsed_text BEGIN"
                " INSERT INTO files_content_fts(files_content_fts, rowid, parsed_text)"
                " VALUES ('delete', old.id, old.parsed_text);"
                " INSERT INTO files_content_fts(rowid, parsed_text)"
                " VALUES (new.id, new.parsed_text); END"
            )
            # Idempotent full rebuild of the external content table, so a
            # first-run failure leaves nothing behind and a retry restores
            # completeness. Runs only when the completeness gate above found
            # the index missing/incomplete (issue #699 AC3).
            conn.execute(
                "INSERT INTO files_content_fts(files_content_fts) VALUES('rebuild')"
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        # The FTS index is derived state that was just (re)built from
        # files.parsed_text — record the invalidation interface event.
        invalidate_derived_data(
            conn,
            reason="files_content_fts created + backfilled from files.parsed_text",
            migration_name=_journal,
        )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok"
        )
    finally:
        conn.close()


def migrate_widen_wiki_claim_sources_source_kind(sqlite_path: str) -> None:
    """Migration: add 'wiki' to the wiki_claim_sources.source_kind CHECK constraint.

    SQLite cannot ALTER a CHECK constraint, so we use the rename-recreate-copy
    pattern. wiki_claim_sources has NO child tables referencing it, NO FTS
    virtual table, and NO triggers — simpler than the wiki_claims rebuild.

    We still set ``legacy_alter_table=ON`` and ``foreign_keys=OFF`` during the
    swap for safety, and validate FK integrity afterwards.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_widen_wiki_claim_sources_source_kind"
    try:
        # Recovery first (issue #512 DB-002): probe the backup BEFORE the
        # canonical-table early return, or a crash-after-rename state can
        # never be restored. Renamed-only → restore the canonical name.
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wiki_claim_sources'"
        ).fetchone()
        old_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wiki_claim_sources_old'"
        ).fetchone()
        recovered = False
        if old_present and not tbl:
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute("ALTER TABLE wiki_claim_sources_old RENAME TO wiki_claim_sources")
            conn.execute("PRAGMA legacy_alter_table = OFF")
            recovered = True
        elif old_present:
            # Both tables exist. The destination is only trusted when it is
            # new-shaped and contains every backup id with at least as many
            # rows; otherwise it is a failed partial copy and the backup is
            # authoritative.
            # The widened 'wiki' enum value lives in the destination's CHECK
            # constraint (CREATE TABLE SQL), not in table_info column names —
            # probe sqlite_master like the lint-migration analog below.
            dest_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='wiki_claim_sources'"
            ).fetchone()
            dest_new_shape = "'wiki'" in (dest_sql_row[0] if dest_sql_row else "")
            dest_count = conn.execute("SELECT COUNT(*) FROM wiki_claim_sources").fetchone()[0]
            backup_count = conn.execute(
                "SELECT COUNT(*) FROM wiki_claim_sources_old"
            ).fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM wiki_claim_sources_old"
                " EXCEPT SELECT id FROM wiki_claim_sources)"
            ).fetchone()[0]
            dest_complete = (
                dest_new_shape
                and dest_count >= backup_count
                and missing_ids == 0
            )
            if not dest_complete:
                conn.execute("DROP TABLE wiki_claim_sources")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute("ALTER TABLE wiki_claim_sources_old RENAME TO wiki_claim_sources")
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True
            else:
                _preserve_autoincrement_high_water(conn, "wiki_claim_sources_old", "wiki_claim_sources")
                conn.execute("DROP TABLE wiki_claim_sources_old")

        # Journal-silent no-op probes (issue #699 AC2): nothing to attempt when
        # the table is absent — the recovery block above runs FIRST so a
        # crash-after-rename state is always dispositioned (issue #512 DB-002).
        if not tbl and not old_present:
            return

        if recovered:
            record_migration_outcome(
                conn, migration_name=_journal, phase="recovered",
                outcome="recovered_from_backup",
                detail="wiki_claim_sources restored from wiki_claim_sources_old",
            )
            invalidate_derived_data(
                conn,
                reason="wiki_claim_sources restored from backup (source_kind widen)",
                migration_name=_journal,
            )

        create_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='wiki_claim_sources'"
        ).fetchone()
        if create_sql and "'wiki'" in create_sql[0]:
            return

        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        before_count = conn.execute("SELECT COUNT(*) FROM wiki_claim_sources").fetchone()[0]

        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        # Atomicity (issue #512 DB-002): the swap runs inside ONE explicit
        # BEGIN IMMEDIATE transaction using execute() only, so a crash or
        # copy failure rolls back to the pre-swap state (backup included)
        # instead of leaving a committed empty destination. BEGIN sits INSIDE
        # the try (issue #699 AC1) so a lock error at the transaction open is
        # journaled as a terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ALTER TABLE wiki_claim_sources RENAME TO wiki_claim_sources_old")

            conn.execute(
                """
                CREATE TABLE wiki_claim_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    claim_id INTEGER NOT NULL REFERENCES wiki_claims(id) ON DELETE CASCADE,
                    source_kind TEXT NOT NULL CHECK (source_kind IN (
                        'document','memory','chat_message','manual','wiki')),
                    file_id INTEGER,
                    chunk_id TEXT,
                    memory_id INTEGER,
                    chat_message_id INTEGER,
                    source_label TEXT,
                    quote TEXT,
                    char_start INTEGER,
                    char_end INTEGER,
                    page_number INTEGER,
                    confidence REAL DEFAULT 0.0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            conn.execute(
                """
                INSERT INTO wiki_claim_sources (
                    id, claim_id, source_kind, file_id, chunk_id, memory_id,
                    chat_message_id, source_label, quote, char_start, char_end,
                    page_number, confidence, created_at
                )
                SELECT id, claim_id, source_kind, file_id, chunk_id, memory_id,
                       chat_message_id, source_label, quote, char_start, char_end,
                       page_number, confidence, created_at
                FROM wiki_claim_sources_old
                """
            )

            after_count = conn.execute("SELECT COUNT(*) FROM wiki_claim_sources").fetchone()[0]
            if after_count != before_count:
                raise RuntimeError(
                    f"migrate_widen_wiki_claim_sources_source_kind: row-count "
                    f"parity failed ({before_count} -> {after_count}). "
                    f"wiki_claim_sources_old has been preserved."
                )

            _preserve_autoincrement_high_water(conn, "wiki_claim_sources_old", "wiki_claim_sources")
            conn.execute("DROP TABLE wiki_claim_sources_old")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_wiki_claim_sources_claim_id "
                "ON wiki_claim_sources(claim_id)"
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")

        violations = conn.execute("PRAGMA foreign_key_check(wiki_claim_sources)").fetchall()
        if violations:
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"foreign_key_check violations: {len(violations)}",
            )
            raise RuntimeError(
                f"migrate_widen_wiki_claim_sources_source_kind: "
                f"foreign_key_check reported {len(violations)} violation(s): "
                f"{violations[:5]}"
            )

        invalidate_derived_data(
            conn,
            reason="wiki_claim_sources rebuilt with widened source_kind CHECK",
            migration_name=_journal,
        )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows={before_count}",
        )
    finally:
        conn.close()


def migrate_widen_files_status(sqlite_path: str) -> None:
    """Migration: widen the files.status CHECK with 'partial' and add the
    ``partial_embeddings`` marker column (issue #513 AC27/W14).

    Status model: an ingest that completes with failed chunks is a truthful
    partial success — the upload/reindex path (``process_existing_file``)
    lands in status ``'partial'``, while the scan/sync path (``process_file``)
    keeps status ``'indexed'`` and flags the partial state via
    ``partial_embeddings = 1`` (``chunks_failed > 0``); frozen checks C6 and
    C27 pin those two contracts respectively. The rebuilt table carries the
    marker column so both representations are queryable; existing rows are
    copied with their status unchanged and the marker derived from
    ``chunks_failed``.

    SQLite cannot ALTER a CHECK constraint, so we use the rename-recreate-copy
    pattern (see ``migrate_widen_wiki_claim_sources_source_kind`` for the simple
    case). ``files`` is the heaviest table to rebuild: it has two
    external-content FTS5 projections (``files_search_fts``,
    ``files_content_fts``) with six triggers, several indexes, and many child
    tables referencing it via FKs. The swap therefore also drops and recreates
    the FTS triggers, rebuilds both FTS projections from the new table, and
    recreates every files index except ``idx_files_hash_vault_indexed`` — that
    partial unique index is intentionally recreated by the
    ``_widen_files_hash_vault_unique_index`` block in ``run_migrations`` that
    runs right after this migration, matching its IntegrityError-tolerant
    semantics (existing duplicate rows must not fail the migration) and its
    issue-#693 widened ``status IN ('indexed','partial')`` predicate.

    Must run AFTER every migration that adds a files column and after the two
    files FTS migrations (registered at the end of ``run_migrations`` for
    exactly that reason): the copy enumerates the full canonical column set
    and the rebuilt table is schema-identical to ``_BASE_SCHEMA``'s files
    definition (including ``partial_embeddings``).

    Recovery (issue #512 DB-002 semantics): a ``files_old`` left behind by a
    crashed run is probed BEFORE the early return, and is only discarded when
    the canonical table is new-shaped and holds every backup id with at least
    as many rows.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_widen_files_status"
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='files'"
        ).fetchone()
        old_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='files_old'"
        ).fetchone()
        recovered = False
        if old_present and not tbl:
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute("ALTER TABLE files_old RENAME TO files")
            conn.execute("PRAGMA legacy_alter_table = OFF")
            recovered = True
        elif old_present:
            dest_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='files'"
            ).fetchone()
            dest_sql_text = dest_sql_row[0] if dest_sql_row else ""
            dest_new_shape = (
                "'partial'" in dest_sql_text
                and "partial_embeddings" in dest_sql_text
            )
            dest_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            backup_count = conn.execute("SELECT COUNT(*) FROM files_old").fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM files_old"
                " EXCEPT SELECT id FROM files)"
            ).fetchone()[0]
            dest_complete = (
                dest_new_shape and dest_count >= backup_count and missing_ids == 0
            )
            if not dest_complete:
                conn.execute("DROP TABLE files")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute("ALTER TABLE files_old RENAME TO files")
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True
            else:
                _preserve_autoincrement_high_water(conn, "files_old", "files")
                conn.execute("DROP TABLE IF EXISTS files_old")

        # Journal-silent no-op probes (issue #699 AC2): nothing to attempt when
        # the table is absent — but the recovery block above runs FIRST so a
        # crash-after-rename state is always dispositioned (issue #512 DB-002).
        if not tbl and not old_present:
            return

        if recovered:
            record_migration_outcome(
                conn, migration_name=_journal, phase="recovered",
                outcome="recovered_from_backup",
                detail="files restored from files_old",
            )
            invalidate_derived_data(
                conn,
                reason="files restored from files_old (status widen recovery)",
                migration_name=_journal,
            )

        create_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='files'"
        ).fetchone()
        if create_sql and "'partial'" in create_sql[0] and (
            "partial_embeddings" in create_sql[0]
        ):
            return

        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        before_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]

        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        # Atomicity (issue #512 semantics): the swap runs inside ONE explicit
        # BEGIN IMMEDIATE transaction using execute() only (executescript would
        # implicitly commit), so a crash or copy failure rolls back to the
        # pre-swap state (files_old included) instead of leaving a committed
        # empty destination. BEGIN sits INSIDE the try (issue #699 AC1) so a
        # lock error at the transaction open is journaled as a terminal failed
        # outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
            if "vector_ingest_token" not in columns:
                conn.execute("ALTER TABLE files ADD COLUMN vector_ingest_token TEXT")
            # Drop the FTS triggers first — they reference files by name and
            # would fire on the copy below.
            for trig in (
                "files_search_fts_insert",
                "files_search_fts_delete",
                "files_search_fts_update",
                "files_content_fts_insert",
                "files_content_fts_delete",
                "files_content_fts_update",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trig}")

            conn.execute("ALTER TABLE files RENAME TO files_old")

            conn.execute(
                """
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vault_id INTEGER NOT NULL,
                    file_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    file_hash TEXT,
                    file_size INTEGER NOT NULL,
                    file_type TEXT,
                    chunk_count INTEGER DEFAULT 0,
                    chunks_failed INTEGER NOT NULL DEFAULT 0,
                    partial_embeddings INTEGER NOT NULL DEFAULT 0,
                    status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'indexed', 'partial', 'error')),
                    error_message TEXT,
                    source TEXT DEFAULT 'upload',
                    email_subject TEXT,
                    email_sender TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    processed_at TIMESTAMP,
                    modified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    document_date TEXT,
                    supersedes_file_id INTEGER,
                    ingestion_version INTEGER DEFAULT 1,
                    active_generation_hash TEXT,
                    vector_ingest_token TEXT,
                    phase TEXT,
                    phase_message TEXT,
                    progress_percent REAL,
                    processed_units INTEGER,
                    total_units INTEGER,
                    unit_label TEXT,
                    phase_started_at TIMESTAMP,
                    processing_started_at TIMESTAMP,
                    wiki_pending INTEGER NOT NULL DEFAULT 0,
                    enrichment_status TEXT,
                    enrichment_error TEXT,
                    enrichment_updated_at TIMESTAMP,
                    enrichment_enabled INTEGER,
                    folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
                    parsed_text TEXT,
                    FOREIGN KEY (vault_id) REFERENCES vaults(id)
                )
                """
            )

            conn.execute(
                """
                INSERT INTO files (
                    id, vault_id, file_path, file_name, file_hash, file_size,
                    file_type, chunk_count, chunks_failed, partial_embeddings,
                    status, error_message,
                    source, email_subject, email_sender, created_at, processed_at,
                    modified_at, document_date, supersedes_file_id,
                    ingestion_version, active_generation_hash, vector_ingest_token,
                    phase,
                    phase_message, progress_percent, processed_units,
                    total_units, unit_label, phase_started_at,
                    processing_started_at, wiki_pending, enrichment_status,
                    enrichment_error, enrichment_updated_at, enrichment_enabled,
                    folder_id, parsed_text
                )
                SELECT
                    id, vault_id, file_path, file_name, file_hash, file_size,
                    file_type, chunk_count, chunks_failed,
                    CASE WHEN chunks_failed > 0 THEN 1 ELSE 0 END,
                    status,
                    error_message,
                    source, email_subject, email_sender, created_at, processed_at,
                    modified_at, document_date, supersedes_file_id,
                    ingestion_version, active_generation_hash, vector_ingest_token,
                    phase,
                    phase_message, progress_percent, processed_units,
                    total_units, unit_label, phase_started_at,
                    processing_started_at, wiki_pending, enrichment_status,
                    enrichment_error, enrichment_updated_at, enrichment_enabled,
                    folder_id, parsed_text
                FROM files_old
                """
            )

            after_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            if after_count != before_count:
                raise RuntimeError(
                    f"migrate_widen_files_status: row-count parity failed "
                    f"({before_count} -> {after_count}). files_old has been preserved."
                )

            # Dropping files_old frees the index names attached to it so the
            # CREATE INDEX IF NOT EXISTS calls below (and the partial unique
            # index block in run_migrations) take effect on the new table.
            _preserve_autoincrement_high_water(conn, "files_old", "files")
            conn.execute("DROP TABLE files_old")
            for index_ddl in (
                "CREATE INDEX IF NOT EXISTS idx_files_status ON files(status)",
                "CREATE INDEX IF NOT EXISTS idx_files_hash_vault_status "
                "ON files(file_hash, vault_id, status)",
                "CREATE INDEX IF NOT EXISTS idx_files_vault_id ON files(vault_id)",
                "CREATE INDEX IF NOT EXISTS idx_files_source ON files(source)",
                "CREATE INDEX IF NOT EXISTS idx_files_folder_id ON files(folder_id)",
            ):
                conn.execute(index_ddl)

            # Recreate the FTS triggers exactly as the original schema defines
            # them (individual execute() calls: executescript would commit).
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_search_fts_insert
                AFTER INSERT ON files BEGIN
                    INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_search_fts_delete
                AFTER DELETE ON files BEGIN
                    INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_search_fts_update
                AFTER UPDATE ON files BEGIN
                    INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
                    INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_content_fts_insert
                AFTER INSERT ON files BEGIN
                    INSERT INTO files_content_fts(rowid, parsed_text)
                    VALUES (new.id, new.parsed_text);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_content_fts_delete
                AFTER DELETE ON files BEGIN
                    INSERT INTO files_content_fts(files_content_fts, rowid, parsed_text)
                    VALUES ('delete', old.id, old.parsed_text);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_content_fts_update
                AFTER UPDATE ON files
                WHEN new.parsed_text IS NOT old.parsed_text BEGIN
                    INSERT INTO files_content_fts(files_content_fts, rowid, parsed_text)
                    VALUES ('delete', old.id, old.parsed_text);
                    INSERT INTO files_content_fts(rowid, parsed_text)
                    VALUES (new.id, new.parsed_text);
                END
                """
            )

            # Re-index both external-content FTS projections from the new table.
            conn.execute(
                "INSERT INTO files_search_fts(files_search_fts) VALUES('rebuild')"
            )
            conn.execute(
                "INSERT INTO files_content_fts(files_content_fts) VALUES('rebuild')"
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")

        # Scoped integrity check (issue #699 AC4 class): the swap rebuilt the
        # files parent table, so the rows at risk are in the child tables
        # referencing files(id) — PRAGMA foreign_key_check(T) reports only FKs
        # declared BY T, so each child is checked in table-arg form (behind an
        # existence guard for pre-schema databases). An unrelated pre-existing
        # orphan anywhere else cannot block this migration.
        for child in (
            "files",
            "document_atoms",
            "document_assets",
            "ingestion_stage_states",
            "document_atom_enrichments",
            "failed_chunks",
            "wiki_page_files",
            "kms_entries",
            "document_tags",
        ):
            child_present = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (child,),
            ).fetchone()
            if not child_present:
                continue
            violations = conn.execute(
                f"PRAGMA foreign_key_check({child})"  # fixed literal names
            ).fetchall()
            if violations:
                record_migration_outcome(
                    conn, migration_name=_journal, phase="failed", outcome="error",
                    detail=f"foreign_key_check({child}) violations: {len(violations)}",
                )
                raise RuntimeError(
                    f"migrate_widen_files_status: foreign_key_check({child}) "
                    f"reported {len(violations)} violation(s) post-swap: "
                    f"{violations[:5]}"
                )

        invalidate_derived_data(
            conn,
            reason="files rebuilt with widened status CHECK (partial)",
            migration_name=_journal,
        )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows={before_count}",
        )
    finally:
        conn.close()


def migrate_add_files_status_cancelled(sqlite_path: str) -> None:
    """Migration: add 'cancelled' to the files.status CHECK (issue #783).

    ``cancelled`` is the terminal status of a user-cancelled document ingest:
    ``POST /documents/{file_id}/cancel`` flips a pending/processing row to it
    and the ingestion worker's between-steps gate lands here on unwind.

    SQLite cannot ALTER a CHECK constraint, so this mirrors
    ``migrate_widen_files_status``'s rename-recreate-copy rebuild (journal
    outcomes, crash-recovery probe, row-count parity, FTS trigger/projection
    rebuild, index recreation) with two deliberate deltas over a naive
    mirror:

    1. The rebuilt table enumerates the CURRENT canonical files column set —
       including ``extraction_diagnostics`` (whose own migration is
       registered before this one precisely because
       ``migrate_widen_files_status``'s hard-coded list predates it), plus
       ``folder_id`` and ``parsed_text``.
    2. The partial unique ``idx_files_hash_vault_indexed`` is NOT recreated
       here: like ``migrate_widen_files_status``, it is recreated by the
       ``_widen_files_hash_vault_unique_index`` block in ``run_migrations``
       (registered a few migrations later, before which no other migration
       touches ``files``; IntegrityError-tolerant semantics preserved).

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_files_status_cancelled"
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='files'"
        ).fetchone()
        old_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='files_old'"
        ).fetchone()
        recovered = False
        if old_present and not tbl:
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute("ALTER TABLE files_old RENAME TO files")
            conn.execute("PRAGMA legacy_alter_table = OFF")
            recovered = True
        elif old_present:
            dest_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='files'"
            ).fetchone()
            dest_sql_text = dest_sql_row[0] if dest_sql_row else ""
            dest_new_shape = "'cancelled'" in dest_sql_text
            dest_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            backup_count = conn.execute("SELECT COUNT(*) FROM files_old").fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM files_old"
                " EXCEPT SELECT id FROM files)"
            ).fetchone()[0]
            dest_complete = (
                dest_new_shape and dest_count >= backup_count and missing_ids == 0
            )
            if not dest_complete:
                conn.execute("DROP TABLE files")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute("ALTER TABLE files_old RENAME TO files")
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True
            else:
                _preserve_autoincrement_high_water(conn, "files_old", "files")
                conn.execute("DROP TABLE IF EXISTS files_old")

        # Journal-silent no-op probes (issue #699 AC2, mirroring
        # migrate_widen_files_status): nothing to attempt when the table is
        # absent — but the recovery block above runs FIRST so a
        # crash-after-rename state is always dispositioned (issue #512 DB-002).
        if not tbl and not old_present:
            return

        if recovered:
            record_migration_outcome(
                conn, migration_name=_journal, phase="recovered",
                outcome="recovered_from_backup",
                detail="files restored from files_old",
            )
            invalidate_derived_data(
                conn,
                reason="files restored from files_old (status cancelled recovery)",
                migration_name=_journal,
            )

        create_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='files'"
        ).fetchone()
        if create_sql and "'cancelled'" in create_sql[0]:
            return

        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        before_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]

        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        # Atomicity (issue #512 semantics, same as migrate_widen_files_status):
        # the swap runs inside ONE explicit BEGIN IMMEDIATE transaction using
        # execute() only, so a crash or copy failure rolls back to the
        # pre-swap state (files_old included). BEGIN sits INSIDE the try
        # (issue #699 AC1) so a lock error at the transaction open is
        # journaled as a terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
            if "vector_ingest_token" not in columns:
                conn.execute("ALTER TABLE files ADD COLUMN vector_ingest_token TEXT")
            for trig in (
                "files_search_fts_insert",
                "files_search_fts_delete",
                "files_search_fts_update",
                "files_content_fts_insert",
                "files_content_fts_delete",
                "files_content_fts_update",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trig}")

            conn.execute("ALTER TABLE files RENAME TO files_old")

            conn.execute(
                """
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vault_id INTEGER NOT NULL,
                    file_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    file_hash TEXT,
                    file_size INTEGER NOT NULL,
                    file_type TEXT,
                    chunk_count INTEGER DEFAULT 0,
                    chunks_failed INTEGER NOT NULL DEFAULT 0,
                    partial_embeddings INTEGER NOT NULL DEFAULT 0,
                    status TEXT DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'indexed', 'partial', 'error', 'cancelled')),
                    error_message TEXT,
                    source TEXT DEFAULT 'upload',
                    email_subject TEXT,
                    email_sender TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    processed_at TIMESTAMP,
                    modified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    document_date TEXT,
                    supersedes_file_id INTEGER,
                    ingestion_version INTEGER DEFAULT 1,
                    active_generation_hash TEXT,
                    vector_ingest_token TEXT,
                    phase TEXT,
                    phase_message TEXT,
                    progress_percent REAL,
                    processed_units INTEGER,
                    total_units INTEGER,
                    unit_label TEXT,
                    phase_started_at TIMESTAMP,
                    processing_started_at TIMESTAMP,
                    wiki_pending INTEGER NOT NULL DEFAULT 0,
                    enrichment_status TEXT,
                    enrichment_error TEXT,
                    enrichment_updated_at TIMESTAMP,
                    enrichment_enabled INTEGER,
                    extraction_diagnostics TEXT,
                    folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
                    parsed_text TEXT,
                    FOREIGN KEY (vault_id) REFERENCES vaults(id)
                )
                """
            )

            conn.execute(
                """
                INSERT INTO files (
                    id, vault_id, file_path, file_name, file_hash, file_size,
                    file_type, chunk_count, chunks_failed, partial_embeddings,
                    status, error_message,
                    source, email_subject, email_sender, created_at, processed_at,
                    modified_at, document_date, supersedes_file_id,
                    ingestion_version, active_generation_hash, vector_ingest_token,
                    phase,
                    phase_message, progress_percent, processed_units,
                    total_units, unit_label, phase_started_at,
                    processing_started_at, wiki_pending, enrichment_status,
                    enrichment_error, enrichment_updated_at, enrichment_enabled,
                    extraction_diagnostics, folder_id, parsed_text
                )
                SELECT
                    id, vault_id, file_path, file_name, file_hash, file_size,
                    file_type, chunk_count, chunks_failed, partial_embeddings,
                    status, error_message,
                    source, email_subject, email_sender, created_at, processed_at,
                    modified_at, document_date, supersedes_file_id,
                    ingestion_version, active_generation_hash, vector_ingest_token,
                    phase,
                    phase_message, progress_percent, processed_units,
                    total_units, unit_label, phase_started_at,
                    processing_started_at, wiki_pending, enrichment_status,
                    enrichment_error, enrichment_updated_at, enrichment_enabled,
                    extraction_diagnostics, folder_id, parsed_text
                FROM files_old
                """
            )

            after_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            if after_count != before_count:
                raise RuntimeError(
                    f"migrate_add_files_status_cancelled: row-count parity "
                    f"failed ({before_count} -> {after_count}). files_old has "
                    f"been preserved."
                )

            _preserve_autoincrement_high_water(conn, "files_old", "files")
            conn.execute("DROP TABLE files_old")
            for index_ddl in (
                "CREATE INDEX IF NOT EXISTS idx_files_status ON files(status)",
                "CREATE INDEX IF NOT EXISTS idx_files_hash_vault_status "
                "ON files(file_hash, vault_id, status)",
                "CREATE INDEX IF NOT EXISTS idx_files_vault_id ON files(vault_id)",
                "CREATE INDEX IF NOT EXISTS idx_files_source ON files(source)",
                "CREATE INDEX IF NOT EXISTS idx_files_folder_id ON files(folder_id)",
            ):
                conn.execute(index_ddl)

            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_search_fts_insert
                AFTER INSERT ON files BEGIN
                    INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_search_fts_delete
                AFTER DELETE ON files BEGIN
                    INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_search_fts_update
                AFTER UPDATE ON files BEGIN
                    INSERT INTO files_search_fts(files_search_fts, rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES ('delete', old.id, old.file_name, old.file_type, old.status, old.source, old.email_subject, old.email_sender, old.document_date);
                    INSERT INTO files_search_fts(rowid, file_name, file_type, status, source, email_subject, email_sender, document_date)
                    VALUES (new.id, new.file_name, new.file_type, new.status, new.source, new.email_subject, new.email_sender, new.document_date);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_content_fts_insert
                AFTER INSERT ON files BEGIN
                    INSERT INTO files_content_fts(rowid, parsed_text)
                    VALUES (new.id, new.parsed_text);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_content_fts_delete
                AFTER DELETE ON files BEGIN
                    INSERT INTO files_content_fts(files_content_fts, rowid, parsed_text)
                    VALUES ('delete', old.id, old.parsed_text);
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS files_content_fts_update
                AFTER UPDATE ON files
                WHEN new.parsed_text IS NOT old.parsed_text BEGIN
                    INSERT INTO files_content_fts(files_content_fts, rowid, parsed_text)
                    VALUES ('delete', old.id, old.parsed_text);
                    INSERT INTO files_content_fts(rowid, parsed_text)
                    VALUES (new.id, new.parsed_text);
                END
                """
            )

            conn.execute(
                "INSERT INTO files_search_fts(files_search_fts) VALUES('rebuild')"
            )
            conn.execute(
                "INSERT INTO files_content_fts(files_content_fts) VALUES('rebuild')"
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")

        # Scoped integrity check (issue #699 AC4 class, same shape as
        # migrate_widen_files_status): the swap rebuilt the files parent
        # table, so the rows at risk are in the child tables referencing
        # files(id) — PRAGMA foreign_key_check(T) reports only FKs declared
        # BY T, so each is checked in table-arg form (behind an existence
        # guard for pre-schema databases). An unrelated pre-existing orphan
        # anywhere else cannot block this migration.
        for child in (
            "files",
            "document_atoms",
            "document_assets",
            "ingestion_stage_states",
            "document_atom_enrichments",
            "failed_chunks",
            "wiki_page_files",
            "kms_entries",
            "document_tags",
        ):
            child_present = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (child,),
            ).fetchone()
            if not child_present:
                continue
            violations = conn.execute(
                f"PRAGMA foreign_key_check({child})"  # fixed literal names
            ).fetchall()
            if violations:
                record_migration_outcome(
                    conn, migration_name=_journal, phase="failed", outcome="error",
                    detail=f"foreign_key_check({child}) violations: {len(violations)}",
                )
                raise RuntimeError(
                    f"migrate_add_files_status_cancelled: foreign_key_check({child}) "
                    f"reported {len(violations)} violation(s) post-swap: "
                    f"{violations[:5]}"
                )

        invalidate_derived_data(
            conn,
            reason="files rebuilt with widened status CHECK (cancelled)",
            migration_name=_journal,
        )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows={before_count}",
        )
    finally:
        conn.close()


def migrate_widen_document_reindex_jobs_status(sqlite_path: str) -> None:
    """Migration: add 'interrupted' to document_reindex_jobs.status CHECK (issue #513 W12).

    SQLite cannot ALTER a CHECK constraint, so we use the rename-recreate-copy
    pattern. document_reindex_jobs has NO child tables referencing it, NO FTS
    virtual table, and NO triggers — the simple case, mirroring
    ``migrate_widen_wiki_claim_sources_source_kind``.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_widen_document_reindex_jobs_status"
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='document_reindex_jobs'"
        ).fetchone()
        old_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='document_reindex_jobs_old'"
        ).fetchone()
        recovered = False
        if old_present and not tbl:
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute(
                "ALTER TABLE document_reindex_jobs_old RENAME TO document_reindex_jobs"
            )
            conn.execute("PRAGMA legacy_alter_table = OFF")
            recovered = True
        elif old_present:
            dest_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table'"
                " AND name='document_reindex_jobs'"
            ).fetchone()
            dest_new_shape = "'interrupted'" in (
                dest_sql_row[0] if dest_sql_row else ""
            )
            dest_count = conn.execute(
                "SELECT COUNT(*) FROM document_reindex_jobs"
            ).fetchone()[0]
            backup_count = conn.execute(
                "SELECT COUNT(*) FROM document_reindex_jobs_old"
            ).fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM document_reindex_jobs_old"
                " EXCEPT SELECT id FROM document_reindex_jobs)"
            ).fetchone()[0]
            dest_complete = (
                dest_new_shape and dest_count >= backup_count and missing_ids == 0
            )
            if not dest_complete:
                conn.execute("DROP TABLE document_reindex_jobs")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute(
                    "ALTER TABLE document_reindex_jobs_old RENAME TO document_reindex_jobs"
                )
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True
            else:
                _preserve_autoincrement_high_water(conn, "document_reindex_jobs_old", "document_reindex_jobs")
                conn.execute("DROP TABLE IF EXISTS document_reindex_jobs_old")

        # Journal-silent no-op probes (issue #699 AC2): nothing to attempt when
        # the table is absent — the recovery block above runs FIRST (issue
        # #512 DB-002 ordering).
        if not tbl and not old_present:
            return

        if recovered:
            record_migration_outcome(
                conn, migration_name=_journal, phase="recovered",
                outcome="recovered_from_backup",
                detail="document_reindex_jobs restored from backup",
            )
            invalidate_derived_data(
                conn,
                reason="document_reindex_jobs restored from backup (status widen)",
                migration_name=_journal,
            )

        create_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='document_reindex_jobs'"
        ).fetchone()
        if create_sql and "'interrupted'" in create_sql[0]:
            return

        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        before_count = conn.execute(
            "SELECT COUNT(*) FROM document_reindex_jobs"
        ).fetchone()[0]

        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        # BEGIN sits INSIDE the try (issue #699 AC1) so a lock error at the
        # transaction open is journaled as a terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "ALTER TABLE document_reindex_jobs RENAME TO document_reindex_jobs_old"
            )
            conn.execute(
                """
                CREATE TABLE document_reindex_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vault_id INTEGER,
                    trigger_type TEXT NOT NULL DEFAULT 'manual' CHECK (trigger_type IN ('manual','api','settings_reindex')),
                    trigger_id TEXT,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','completed','failed','cancelled','interrupted')),
                    error TEXT,
                    result_json TEXT DEFAULT '{}',
                    input_json TEXT DEFAULT '{}',
                    retry_count INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    started_at TIMESTAMP,
                    completed_at TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                INSERT INTO document_reindex_jobs (
                    id, vault_id, trigger_type, trigger_id, status, error,
                    result_json, input_json, retry_count, created_at,
                    started_at, completed_at
                )
                SELECT
                    id, vault_id, trigger_type, trigger_id, status, error,
                    result_json, input_json, retry_count, created_at,
                    started_at, completed_at
                FROM document_reindex_jobs_old
                """
            )
            after_count = conn.execute(
                "SELECT COUNT(*) FROM document_reindex_jobs"
            ).fetchone()[0]
            if after_count != before_count:
                raise RuntimeError(
                    f"migrate_widen_document_reindex_jobs_status: row-count "
                    f"parity failed ({before_count} -> {after_count}). "
                    f"document_reindex_jobs_old has been preserved."
                )
            _preserve_autoincrement_high_water(conn, "document_reindex_jobs_old", "document_reindex_jobs")
            conn.execute("DROP TABLE document_reindex_jobs_old")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_document_reindex_jobs_vault_status "
                "ON document_reindex_jobs(vault_id, status)"
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")

        violations = conn.execute(
            "PRAGMA foreign_key_check(document_reindex_jobs)"
        ).fetchall()
        if violations:
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"foreign_key_check violations: {len(violations)}",
            )
            raise RuntimeError(
                f"migrate_widen_document_reindex_jobs_status: "
                f"foreign_key_check reported {len(violations)} violation(s): "
                f"{violations[:5]}"
            )

        invalidate_derived_data(
            conn,
            reason="document_reindex_jobs rebuilt with widened status CHECK (interrupted)",
            migration_name=_journal,
        )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows={before_count}",
        )
    finally:
        conn.close()


def migrate_add_document_near_dups(sqlite_path: str) -> None:
    """Migration: add document_near_dups table for advisory near-duplicate grouping (issue #513 W26).

    One row per file: the L2-normalized mean of the file's current-generation
    chunk embeddings plus the advisory group_id assigned when the centroid is
    sufficiently similar (cosine >= settings.near_dup_threshold) to another
    centroid in the same vault. The table is also part of _BASE_SCHEMA (fresh
    databases get it from init_db); this migration covers existing installs.

    Issue #697: rows now carry the `embedding_model` the centroid was computed
    under, so centroids are only compared in embedding space with rows recorded
    under the same model. For databases that pre-date the column, this
    migration (a) adds it via a PRAGMA-guarded ALTER TABLE and (b) stamps
    legacy non-fingerprint rows (dim != 256) with the currently-configured
    settings.embedding_model — behavior-preserving vs pre-#697 code, which
    compared those rows regardless of provenance. The stamp is the
    migration-time model, not true provenance: a deployment that switched
    embedding models before upgrading keeps that cohort cross-model comparable
    (identical to before) until the next model change. dim=256 rows stay NULL —
    they are text fingerprints, which are model-independent.

    The ALTER and the backfill run inside ONE explicit BEGIN IMMEDIATE
    transaction (issue #697 review PRR-005): a failure rolls back both, so the
    database never rests in the column-added/rows-unstamped window where the
    reader's `embedding_model = ?` filter would silently exclude legacy rows.
    Attempts journal to migration_journal start/succeeded/failed (PRR-004),
    matching the migrate_widen_* / wiki-claims peer shape; the journal never
    raises, and a failed migration re-raises after journaling so
    run_migrations' existing degraded-startup surface is unchanged.

    Rows are advisory metadata only — nothing in ingestion blocks, deletes, or
    rejects documents based on them.

    Idempotent — safe to run multiple times. Table and index use IF NOT EXISTS
    guards (autocommitted outside the swap transaction, like the peer
    migrations' executescript shape); the ALTER and backfill are guarded on
    the column's presence/values and converge on re-run.
    """
    from app.config import settings as _settings

    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_document_near_dups"
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        # DDL is idempotent and autocommitted OUTSIDE the explicit transaction
        # (executescript would implicitly commit one); only the ALTER + the
        # backfill stamp need atomicity.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_near_dups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL UNIQUE,
                centroid BLOB NOT NULL,
                dim INTEGER NOT NULL,
                group_id TEXT,
                similarity REAL,
                computed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                embedding_model TEXT
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_near_dups_vault "
            "ON document_near_dups(vault_id)"
        )
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(document_near_dups)").fetchall()
        }
        # Journal-silent no-op probe (issue #699 AC2): the column already
        # exists and no legacy fingerprint rows remain to stamp — nothing to
        # attempt, so no start row is written either.
        if "embedding_model" in existing_cols:
            needs_stamp = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM document_near_dups"
                " WHERE embedding_model IS NULL AND dim != 256)"
            ).fetchone()[0] == 1
            if not needs_stamp:
                return
        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        stamped = 0
        # BEGIN sits INSIDE the try (issue #699 AC1) so a lock error at the
        # transaction open is journaled as a terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            if "embedding_model" not in existing_cols:
                # Table pre-dates the #697 column: fresh CREATEs above are
                # no-ops for it, so add the column explicitly (nullable, no
                # default — legacy rows keep NULL until the backfill below
                # stamps them).
                conn.execute(
                    "ALTER TABLE document_near_dups ADD COLUMN embedding_model TEXT"
                )
            cursor = conn.execute(
                "UPDATE document_near_dups SET embedding_model = ? "
                "WHERE embedding_model IS NULL AND dim != ?",
                (_settings.embedding_model, 256),
            )
            stamped = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows stamped={stamped}",
        )
    finally:
        conn.close()


def migrate_add_wiki_relations_unique(sqlite_path: str) -> None:
    """Migration: add UNIQUE constraint on wiki_relations(subject_entity_id, predicate, object_entity_id).

    Deduplicates existing rows first (keeps highest id per triple among rows
    whose key columns are all non-NULL — NULL-keyed rows are exempt, since
    the UNIQUE index treats NULLs as distinct and would accept them), then
    creates a unique index. Idempotent — already-migrated databases return
    before any journaling (issue #699 AC2). The one-time dedup attempt
    journals its deleted-row count on success and a terminal ``failed`` row
    on failure (issue #699 review PRR-001).
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    _journal = "migrate_add_wiki_relations_unique"
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wiki_relations'"
        ).fetchone()
        if not tbl:
            return

        idx = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_wiki_relations_unique_triple'"
        ).fetchone()
        if idx:
            return

        # Destructive-dedup record (issue #699 AC5 class): the deleted-row
        # count is logged and journaled inside the delete's own transaction,
        # so the record exists iff the delete committed. One-time by
        # construction (gated on index absence above).
        # A row is a duplicate only when EVERY key column is non-NULL: the
        # UNIQUE index created below never rejects a row carrying a NULL in
        # any key column (NULLs are distinct under UNIQUE), so NULL-keyed
        # rows are exempt from the dedup entirely (issue #701, T1-05-K2-03).
        doomed_count = conn.execute(
            "SELECT COUNT(*) FROM wiki_relations"
            " WHERE subject_entity_id IS NOT NULL AND predicate IS NOT NULL"
            " AND object_entity_id IS NOT NULL"
            " AND id NOT IN ("
            "SELECT MAX(id) FROM wiki_relations"
            " WHERE subject_entity_id IS NOT NULL AND predicate IS NOT NULL"
            " AND object_entity_id IS NOT NULL"
            " GROUP BY subject_entity_id, predicate, object_entity_id)"
        ).fetchone()[0]
        if doomed_count:
            logger.info(
                "migrate_add_wiki_relations_unique: deleting %d duplicate "
                "wiki_relations row(s) (unrecoverable; keeping highest id per triple)",
                doomed_count,
            )
        conn.execute(
            """DELETE FROM wiki_relations
               WHERE subject_entity_id IS NOT NULL AND predicate IS NOT NULL
               AND object_entity_id IS NOT NULL
               AND id NOT IN (
                SELECT MAX(id) FROM wiki_relations
                WHERE subject_entity_id IS NOT NULL AND predicate IS NOT NULL
                AND object_entity_id IS NOT NULL
                GROUP BY subject_entity_id, predicate, object_entity_id
            )"""
        )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"deduplicated wiki_relations rows deleted: {doomed_count}",
        )
        conn.execute(
            "CREATE UNIQUE INDEX idx_wiki_relations_unique_triple "
            "ON wiki_relations(subject_entity_id, predicate, object_entity_id)"
        )
        conn.commit()
    except Exception as exc:
        # Issue #699 review (PRR-001): a failed attempt (failing dedup DELETE
        # or index creation) must leave a terminal journal outcome. The
        # rollback discards the in-transaction count row together with the
        # DML, so the failure row is recorded on its own committed
        # transaction.
        conn.rollback()
        record_migration_outcome(
            conn, migration_name=_journal,
            phase="failed", outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        conn.commit()
        raise
    finally:
        conn.close()


def migrate_add_wiki_claims_unique_claim_text(sqlite_path: str) -> None:
    """Migration: add UNIQUE constraint on wiki_claims(vault_id, claim_text).

    Deduplicates existing rows first (keeps highest id per vault+claim pair),
    then creates a unique index.  Idempotent.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_wiki_claims_unique_claim_text"
    try:
        # Journal-silent no-op probes (issue #699 AC2): when the table is
        # absent or the unique index already exists there is nothing to
        # attempt, so no start row is written either and a clean boot adds
        # zero journal rows.
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wiki_claims'"
        ).fetchone()
        if not tbl:
            return

        idx = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_wiki_claims_unique_vault_claim'"
        ).fetchone()
        if idx:
            return

        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        # Enable FK enforcement BEFORE the transaction (a PRAGMA issued
        # inside one is a no-op) so the DELETE below runs under the real
        # constraint after the remap, per the sibling precedent in
        # migrate_add_curator_claim_support.
        conn.execute("PRAGMA foreign_keys = ON")
        # TWO tables reference wiki_claims(id) (schema grep, issues #512
        # DB-003 and #699): wiki_claim_sources.claim_id and
        # wiki_relations.claim_id (ON DELETE CASCADE). Guard each existence so
        # a database predating the wiki tables can still be deduplicated.
        sources_present = conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type='table' AND name='wiki_claim_sources'"
        ).fetchone()
        relations_present = conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type='table' AND name='wiki_relations'"
        ).fetchone()
        # Remap dependent rows before deleting duplicates (issue #512 DB-003,
        # extended to wiki_relations by #699): every child row pointing at a
        # doomed twin is re-pointed at the surviving MAX(id) twin first, so no
        # evidence or relation is orphaned (or silently cascade-deleted) by
        # the dedup. The remaps + delete + index run inside ONE explicit
        # transaction; a failure (including the scoped foreign_key_check
        # below) rolls everything back. BEGIN sits INSIDE the try (issue #699
        # AC1) so a lock error at the transaction open is journaled as a
        # terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            if sources_present:
                conn.execute(
                    """UPDATE wiki_claim_sources
                    SET claim_id = (
                        SELECT MAX(keep.id) FROM wiki_claims AS keep
                        WHERE keep.vault_id = (
                            SELECT doomed.vault_id FROM wiki_claims AS doomed
                            WHERE doomed.id = wiki_claim_sources.claim_id
                        )
                        AND keep.claim_text = (
                            SELECT doomed.claim_text FROM wiki_claims AS doomed
                            WHERE doomed.id = wiki_claim_sources.claim_id
                        )
                    )
                    WHERE claim_id NOT IN (
                        SELECT MAX(id) FROM wiki_claims
                        GROUP BY vault_id, claim_text
                    )"""
                )
            if relations_present:
                conn.execute(
                    """UPDATE wiki_relations
                    SET claim_id = (
                        SELECT MAX(keep.id) FROM wiki_claims AS keep
                        WHERE keep.vault_id = (
                            SELECT doomed.vault_id FROM wiki_claims AS doomed
                            WHERE doomed.id = wiki_relations.claim_id
                        )
                        AND keep.claim_text = (
                            SELECT doomed.claim_text FROM wiki_claims AS doomed
                            WHERE doomed.id = wiki_relations.claim_id
                        )
                    )
                    WHERE claim_id NOT IN (
                        SELECT MAX(id) FROM wiki_claims
                        GROUP BY vault_id, claim_text
                    )"""
                )
            # Remove duplicate rows (keep the latest / highest-id per vault+claim pair)
            doomed_count = conn.execute(
                "SELECT COUNT(*) FROM wiki_claims WHERE id NOT IN ("
                "SELECT MAX(id) FROM wiki_claims GROUP BY vault_id, claim_text)"
            ).fetchone()[0]
            conn.execute(
                """DELETE FROM wiki_claims WHERE id NOT IN (
                    SELECT MAX(id) FROM wiki_claims
                    GROUP BY vault_id, claim_text
                )"""
            )
            # Destructive-delete record (issue #699 AC5 class): the count row
            # rides the delete's own transaction, so the record exists iff the
            # delete committed.
            record_migration_outcome(
                conn, migration_name=_journal, phase="succeeded", outcome="ok",
                detail=f"deduplicated wiki_claims rows deleted: {doomed_count}",
            )
            conn.execute(
                "CREATE UNIQUE INDEX idx_wiki_claims_unique_vault_claim "
                "ON wiki_claims(vault_id, claim_text)"
            )
            # Scoped integrity checks (issue #699 AC4): only the child tables
            # whose rows this migration remapped can be orphaned by it —
            # PRAGMA foreign_key_check(T) reports only FKs declared BY T, so
            # an unrelated pre-existing orphan anywhere else in the database
            # cannot block this migration.
            fk_children = ["wiki_claims"] + [
                child
                for child, present in (
                    ("wiki_claim_sources", sources_present),
                    ("wiki_relations", relations_present),
                )
                if present
            ]
            for child in fk_children:
                violations = conn.execute(
                    f"PRAGMA foreign_key_check({child})"  # fixed literal names
                ).fetchall()
                if violations:
                    raise RuntimeError(
                        f"migrate_add_wiki_claims_unique_claim_text: "
                        f"foreign_key_check({child}) reported {len(violations)} "
                        f"violation(s) after dedup: {violations[:5]}"
                    )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        invalidate_derived_data(
            conn,
            reason="wiki_claims deduplicated + claim sources remapped (unique_claim_text)",
            migration_name=_journal,
        )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok"
        )
    finally:
        conn.close()


def migrate_add_wiki_page_hierarchy_and_versioning(sqlite_path: str) -> None:
    """Migration: add parent_id and version columns to wiki_pages. Idempotent."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(wiki_pages)").fetchall()]
        if "parent_id" not in cols:
            conn.execute("ALTER TABLE wiki_pages ADD COLUMN parent_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_wiki_pages_parent ON wiki_pages(parent_id)")
        if "version" not in cols:
            conn.execute("ALTER TABLE wiki_pages ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        conn.commit()
    finally:
        conn.close()


def migrate_add_wiki_supporting_tables(sqlite_path: str) -> None:
    """Migration: add wiki_page_versions, wiki_page_files, wiki_page_links,
    wiki_activity_log tables. Idempotent via IF NOT EXISTS."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS wiki_page_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
                vault_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                markdown TEXT NOT NULL DEFAULT '',
                summary TEXT DEFAULT '',
                status TEXT NOT NULL,
                confidence REAL DEFAULT 0.0,
                edited_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_wiki_page_versions_page ON wiki_page_versions(page_id);

            CREATE TABLE IF NOT EXISTS wiki_page_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                vault_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(page_id, file_id)
            );
            CREATE INDEX IF NOT EXISTS idx_wiki_page_files_page ON wiki_page_files(page_id);
            CREATE INDEX IF NOT EXISTS idx_wiki_page_files_file ON wiki_page_files(file_id);

            CREATE TABLE IF NOT EXISTS wiki_page_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
                target_page_id INTEGER NOT NULL REFERENCES wiki_pages(id) ON DELETE CASCADE,
                vault_id INTEGER NOT NULL,
                link_text TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(source_page_id, target_page_id)
            );
            CREATE INDEX IF NOT EXISTS idx_wiki_page_links_source ON wiki_page_links(source_page_id);
            CREATE INDEX IF NOT EXISTS idx_wiki_page_links_target ON wiki_page_links(target_page_id);

            CREATE TABLE IF NOT EXISTS wiki_activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                action TEXT NOT NULL CHECK (action IN (
                    'page_created','page_updated','page_deleted',
                    'claim_created','claim_updated','claim_deleted',
                    'entity_created','entity_updated',
                    'job_completed','job_failed',
                    'lint_resolved','lint_dismissed')),
                target_type TEXT NOT NULL CHECK (target_type IN (
                    'page','claim','entity','job','lint_finding')),
                target_id INTEGER NOT NULL,
                user_id INTEGER,
                details_json TEXT DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_wiki_activity_log_vault ON wiki_activity_log(vault_id, created_at DESC);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_wiki_memory_promotions(sqlite_path: str) -> None:
    """Add durable promotion identities without altering existing records."""
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.executescript("""
CREATE TABLE IF NOT EXISTS wiki_memory_promotions (
    id INTEGER PRIMARY KEY,
    memory_id INTEGER REFERENCES memories(id) ON DELETE SET NULL,
    page_id INTEGER REFERENCES wiki_pages(id) ON DELETE SET NULL,
    detached_memory_id INTEGER REFERENCES memories(id) ON DELETE SET NULL,
    vault_id INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wiki_memory_promotions_memory
    ON wiki_memory_promotions(memory_id) WHERE memory_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_wiki_memory_promotions_detached
    ON wiki_memory_promotions(detached_memory_id, page_id) WHERE detached_memory_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_wiki_memory_promotions_page
    ON wiki_memory_promotions(page_id);
CREATE INDEX IF NOT EXISTS idx_wiki_activity_log_page_created_target
    ON wiki_activity_log(vault_id, target_id)
    WHERE action = 'page_created' AND target_type = 'page';
CREATE INDEX IF NOT EXISTS idx_wiki_activity_log_source_memory
    ON wiki_activity_log(json_extract(
        CASE WHEN json_valid(details_json) THEN details_json ELSE '{}' END, '$.source_memory_id'
    ))
    WHERE action = 'page_created' AND target_type = 'page';
""")
        conn.commit()
    finally:
        conn.close()


def migrate_add_wiki_claims_normalized_text(sqlite_path: str) -> None:
    """Migration: add normalized_text column + index to wiki_claims and backfill
    existing rows. Idempotent. Mirrors normalize_claim_text in wiki_store."""
    import re

    def _normalize(text) -> str:
        if isinstance(text, bytes):
            # Hostile/corrupt row: decode instead of wedging every boot.
            text = text.decode("utf-8", "replace")
        elif not isinstance(text, str):
            text = "" if text is None else str(text)
        normalized = re.sub(r"[^\w\s]", "", (text or "").lower().strip())
        return re.sub(r"\s+", " ", normalized).strip()

    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(wiki_claims)").fetchall()]
        if "normalized_text" not in cols:
            conn.execute("ALTER TABLE wiki_claims ADD COLUMN normalized_text TEXT")
        # Backfill whenever rows still lack a value: column absence alone is
        # not a sufficient guard — init_db adds this column ahead of this
        # migration on the boot path, and a crash between any ALTER and its
        # backfill would otherwise leave NULL rows a re-run never
        # repopulates (chat_messages.seq precedent; issue #701, T1-05-S-03).
        rows = conn.execute(
            "SELECT id, claim_text FROM wiki_claims WHERE normalized_text IS NULL"
        ).fetchall()
        if rows:
            # Bracket the bulk UPDATE with the wiki_claims_fts sync trigger,
            # mirroring the files_search_fts_update guard in
            # migrate_add_file_metadata_columns: claim_text IS an indexed
            # column, and firing the external-content 'delete' command for a
            # rowid missing from the index raises FTS5's "database disk
            # image is malformed" (the exact drift shape this backfill
            # repairs). The recreate is gated on the FTS table existing, so
            # a direct call on a minimal database leaves no dangling trigger
            # behind. One explicit transaction: the trigger is never
            # durably absent and the backfill is atomic.
            fts_ready = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name"
                " = 'wiki_claims_fts'"
            ).fetchone() is not None
            conn.execute("BEGIN IMMEDIATE")
            try:
                if fts_ready:
                    conn.execute("DROP TRIGGER IF EXISTS wiki_claims_fts_update")
                for claim_id, claim_text in rows:
                    conn.execute(
                        "UPDATE wiki_claims SET normalized_text = ? WHERE id = ?",
                        (_normalize(claim_text), claim_id),
                    )
                if fts_ready:
                    conn.execute(
                        """
                        CREATE TRIGGER IF NOT EXISTS wiki_claims_fts_update AFTER UPDATE ON wiki_claims BEGIN
                            INSERT INTO wiki_claims_fts(wiki_claims_fts, rowid, claim_text, subject, predicate, object) VALUES ('delete', old.id, old.claim_text, old.subject, old.predicate, old.object);
                            INSERT INTO wiki_claims_fts(rowid, claim_text, subject, predicate, object) VALUES (new.id, new.claim_text, new.subject, new.predicate, new.object);
                        END
                        """
                    )
                    # Heal any pre-existing index drift while the sync
                    # trigger is under our control: unlike the files side,
                    # no later run_migrations step rebuilds this index.
                    conn.execute(
                        "INSERT INTO wiki_claims_fts(wiki_claims_fts)"
                        " VALUES('rebuild')"
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wiki_claims_vault_normalized "
            "ON wiki_claims(vault_id, normalized_text)"
        )
        conn.commit()
    finally:
        conn.close()


def get_db_connection(sqlite_path: str) -> sqlite3.Connection:
    """
    Get a connection to the SQLite database.

    Args:
        sqlite_path: Path to the SQLite database file.

    Returns:
        sqlite3.Connection: Database connection with row factory set.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


# Per-attempt pooled-checkout wait budget, in seconds (issue #645).
# get_connection bounds its TOTAL queue wait with a monotonic deadline of
# max_wait_attempts * CHECKOUT_WAIT_SECONDS: each Queue.get waits at most
# min(CHECKOUT_WAIT_SECONDS, remaining-to-deadline), so invalid-connection
# cycling and validation time cannot stretch the checkout past the documented
# ceiling. Shared by get_connection_async, which delegates here.
CHECKOUT_WAIT_SECONDS = 5

# Busy timeout (ms) applied while _validate_connection probes a pooled
# connection (issue #645): bounded so a contended/locked database fails
# validation quickly instead of blocking up to the production busy timeout.
# The connection's original value is restored after the probe.
VALIDATION_BUSY_TIMEOUT_MS = 1000

# Assumed worst case of one _create_connection attempt, used only for test
# margin math and capacity reasoning: sqlite3.connect's default 5 s busy
# timeout bounds LOCK WAITS during open, not disk I/O, so the reserve is an
# assumption rather than an enforced bound — no watchdog wraps a creation
# that has already started (issue #645 final critic round 2/round 5). The
# checkout deadline gates when new bounded work starts; a creation already
# started may run past deadline + reserve under pathological I/O.
CREATE_TIME_RESERVE_SECONDS = 5.0


class SQLiteConnectionPool:
    """
    A connection pool for SQLite databases.

    Manages a pool of reusable SQLite connections to improve performance
    in multi-threaded environments.
    """

    # How long a capacity wait stays reportable by the readiness probe
    # (issue #550). 30s matches one compose healthcheck interval: a caller
    # that was actually forced to wait for a connection marks the pool
    # saturated for a single probe cycle, without flapping on the steady
    # state where all `max_size` connections exist but sit idle in the queue.
    CAPACITY_WAIT_WINDOW_SECONDS = 30.0

    # Bound for the dedicated checkout executor (get_connection_async, #592).
    # Idle threads cost nothing but stack; the bound caps worst-case queueing
    # for a checkout burst behind a saturated pool without letting blocked
    # checkouts multiply unboundedly. Keep well above typical
    # db_pool_max_size so steady-state checkouts never queue behind
    # exhausted-pool waiters.
    CHECKOUT_EXECUTOR_MAX_WORKERS = 16

    def __init__(self, sqlite_path: str, max_size: int = 5):
        """
        Initialize the connection pool.

        Args:
            sqlite_path: Path to the SQLite database file.
            max_size: Maximum number of connections in the pool.
        """
        self.sqlite_path = sqlite_path
        self.max_size = max_size
        self._pool = Queue(maxsize=max_size)
        self._lock = threading.Lock()
        # Dedicated creation mutex (issue #700, T1-06-S-04): serializes
        # _create_connection() I/O WITHOUT holding self._lock, so
        # event-loop-reachable O(1) reads (recent_capacity_wait,
        # _checkout_executor_ready) never block behind mkdir/connect/PRAGMA.
        # Lock ordering is one-way: self._lock may be taken while holding
        # _create_lock, never the reverse.
        self._create_lock = threading.Lock()
        self._created_count = 0
        self._closed = False
        # Dedicated, bounded executor for request-path async checkouts
        # (get_connection_async, issue #592). Lazily created on first use;
        # isolated from the loop's default executor so waiting checkouts can
        # never starve the SQL work of handlers already holding connections.
        self._checkout_executor: ThreadPoolExecutor | None = None
        # Monotonic timestamp of the most recent checkout that found the pool
        # at capacity and had to block (0.0 = never). Read by
        # recent_capacity_wait(); written only via _record_capacity_wait().
        self._last_capacity_wait_at = 0.0

    def _record_capacity_wait(self) -> None:
        """Mark that a checkout was forced to wait for a connection."""
        with self._lock:
            self._last_capacity_wait_at = time.monotonic()

    def recent_capacity_wait(
        self, window_seconds: float = CAPACITY_WAIT_WINDOW_SECONDS
    ) -> bool:
        """True when a checkout blocked on pool capacity within the window.

        In-memory read only (lock-guarded timestamp); never touches a
        connection, so the readiness path can call it without reintroducing
        the pooled-read-on-the-event-loop defect class (issue #549 C02).
        """
        with self._lock:
            last = self._last_capacity_wait_at
        return last > 0.0 and (time.monotonic() - last) <= window_seconds

    def _create_connection(self) -> sqlite3.Connection:
        """
        Create a new SQLite connection with proper settings.

        Returns:
            sqlite3.Connection: A new database connection.

        Raises:
            sqlite3.Error: If connection creation fails.
        """
        # Ensure the parent directory exists: sqlite3.connect cannot create
        # intermediate directories, and a fresh checkout / CI runner without
        # the data dir fails every checkout with "unable to open database
        # file" (the same gap database.py's init flow already covers with
        # mkdir(parents=True); CI hit it order-dependently via the health
        # probe auth dependency, PR #650).
        Path(self.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.sqlite_path, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.execute("PRAGMA foreign_keys = ON;")
            return conn
        except (sqlite3.Error, OSError):
            conn.close()
            raise

    def _validate_connection(self, conn: sqlite3.Connection) -> bool:
        """
        Validate that a connection is still alive and usable.

        The probe temporarily reduces the connection's busy timeout to
        VALIDATION_BUSY_TIMEOUT_MS so a contended or locked database fails
        validation in bounded time instead of blocking up to the production
        busy timeout; the original value is restored on every exit path, so
        healthy checkouts hand out connections with the production
        busy_timeout intact (issue #645).

        Args:
            conn: The connection to validate.

        Returns:
            bool: True if the connection is valid, False otherwise.
        """
        try:
            row = conn.execute("PRAGMA busy_timeout").fetchone()
            original_busy_timeout = row[0] if row is not None else None
        except sqlite3.Error:
            original_busy_timeout = None
        try:
            if original_busy_timeout is not None:
                conn.execute(f"PRAGMA busy_timeout={VALIDATION_BUSY_TIMEOUT_MS}")
            conn.execute("SELECT 1")
            conn.execute("PRAGMA foreign_keys = ON")
            return True
        except (sqlite3.DatabaseError, sqlite3.OperationalError):
            # Rollback any failed transaction state
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            return False
        except sqlite3.Error:
            return False
        finally:
            if original_busy_timeout is not None:
                try:
                    conn.execute(f"PRAGMA busy_timeout={original_busy_timeout}")
                except sqlite3.Error:
                    # A connection too broken to accept the restore must not be
                    # handed out with the 1000 ms probe timeout still set (the
                    # caller discards invalid connections and retries; PR #650
                    # review finding PRR-D).
                    return False

    def _fail_checkout(self, max_wait_attempts: int):
        """Emit the pool_exhausted event and raise.

        Every "could not obtain a connection" exit routes through here
        (issue #700, T1-06-K-02) so the structured event fires on every
        checkout failure mode. This deliberately does NOT touch the
        capacity-wait signal: recent_capacity_wait means a caller was
        FORCED TO WAIT FOR CAPACITY (issue #550), and several of the exits
        routed here (invalid-idle cycling, entry-gate refusal) happen with
        free slots — stamping them would flip /healthz to a false
        "saturated" 503 (issue #700 review, PRR-004). Capacity stamping
        stays at the single pre-blocking-get site below. Always raises
        RuntimeError.
        """
        # Structured event (observability): a pool_exhausted event means the pool
        # could not satisfy a checkout within the wait budget. This surfaces the
        # #301/#302 capacity class of problem at runtime — e.g. a route still
        # pinning connections across a stream, or db_pool_max_size undersized.
        logger.warning(
            "pool_exhausted sqlite_path=%s max_size=%d created=%d wait_attempts=%d",
            self.sqlite_path,
            self.max_size,
            self._created_count,
            max_wait_attempts,
        )
        raise RuntimeError(
            f"Could not obtain a connection from the pool after {max_wait_attempts} attempts"
        )

    def get_connection(
        self,
        max_wait_attempts: int = 3,
        *,
        deadline: float | None = None,
    ) -> sqlite3.Connection:
        """
        Get a connection from the pool.

        If the pool has available connections, returns one from the pool.
        Otherwise, creates a new connection if under max_size limit.
        Validates connections before returning them.

        Args:
            max_wait_attempts: Maximum number of wait attempts when pool is at capacity.
            deadline: Pre-minted monotonic deadline for the whole checkout
                (issue #700, T1-06-S-01). get_connection_async passes the
                deadline it minted at REQUEST time so time queued in the
                checkout executor counts against the caller's budget; when
                None, it is minted here (sync callers, unchanged since #645).

        Returns:
            sqlite3.Connection: A database connection.

        Raises:
            RuntimeError: If the pool has been closed or max wait attempts exhausted.
        """
        if self._closed:
            raise RuntimeError("Connection pool has been closed")

        # Total-wait budget (issue #645): bound the whole WAIT LOOP — not
        # just each Queue.get — so invalid-connection cycling and validation
        # time cannot stretch the wait past max_wait_attempts *
        # CHECKOUT_WAIT_SECONDS. The budget bounds waiting, not validation:
        # a checkout that finds a free connection can still run one final
        # validation probe past the deadline before returning.
        if deadline is None:
            deadline = time.monotonic() + max_wait_attempts * CHECKOUT_WAIT_SECONDS

        attempts = 0
        while attempts < max_wait_attempts:
            # Re-check on every iteration (#592 review PRR-004): the checkout
            # runs on a checkout-executor thread, so close_all() on another
            # thread can flip _closed while this worker is inside the wait
            # loop. Without the re-check the worker could still create a
            # fresh connection from a closed pool.
            if self._closed:
                raise RuntimeError("Connection pool has been closed")
            # Try to get an existing connection from the pool
            try:
                conn = self._pool.get_nowait()
                # Validate the connection before returning it
                if self._validate_connection(conn):
                    return conn
                else:
                    # Connection is invalid, decrement count and try again
                    with self._lock:
                        self._created_count -= 1
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                    # Cycling through invalid idle connections must not extend
                    # the checkout past the nominal budget (#645 final critic):
                    # without this check N slow-failing validations stretch the
                    # checkout to N x probe-time regardless of the deadline.
                    if time.monotonic() >= deadline:
                        self._fail_checkout(max_wait_attempts)
                    continue
            except Empty:
                pass

            # No available connections, try to create a new one if under limit.
            # Entry-gate: once the deadline has passed, no NEW bounded work
            # starts — refuse instead (#645 final critic round 2). A creation
            # already started is bounded by its own worst case (the reserve),
            # so the composed checkout ceiling is deadline + reserve.
            if time.monotonic() >= deadline:
                self._fail_checkout(max_wait_attempts)
            should_create = False
            with self._lock:
                if self._created_count < self.max_size:
                    self._created_count += 1
                    should_create = True

            if should_create:
                # Creation runs under the DEDICATED creation mutex, not
                # self._lock (issue #700, T1-06-S-04): the shared lock stays
                # O(1)-bookkeeping-only so event-loop reads never block
                # behind creation I/O. Serialization under _create_lock is
                # what keeps the #262 count invariant airtight and preserves
                # the #645 turn-taking refusal: a creator queued behind an
                # earlier one re-checks its deadline only once its turn
                # arrives.
                with self._create_lock:
                    if time.monotonic() >= deadline:
                        with self._lock:
                            self._created_count -= 1
                        self._fail_checkout(max_wait_attempts)
                    try:
                        conn = self._create_connection()
                    except BaseException:
                        # Return this creator's slot on EVERY non-success exit
                        # — sqlite3.Error/OSError and anything else — so the
                        # count never leaks, then re-raise the original error
                        # (issue #262; broader than the old
                        # except (sqlite3.Error, OSError), which leaked the
                        # slot on non-sqlite exceptions).
                        with self._lock:
                            self._created_count -= 1
                        raise
                # A creation can complete after another thread's close_all():
                # the creation mutex is not shared with the pool lock, so
                # close_all no longer serializes behind in-flight creation
                # (issue #700 review, PRR-005). A connection minted by an
                # already-closed pool must never reach the caller.
                if self._closed:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                    with self._lock:
                        self._created_count -= 1
                    raise RuntimeError("Connection pool has been closed")
                return conn

            # If at max capacity, block until a connection is available.
            # Reaching this line means every connection is checked out and
            # the caller is about to wait on the queue — record the wait so
            # the readiness probe can report saturation (issue #550).
            self._record_capacity_wait()
            # Wait at most one attempt's budget, and never past the overall
            # deadline; a clamped-to-zero remaining lets this get fail fast
            # once the budget is spent (issue #645).
            remaining = max(0.0, deadline - time.monotonic())
            try:
                conn = self._pool.get(timeout=min(CHECKOUT_WAIT_SECONDS, remaining))
                # Validate the connection before returning it
                if self._validate_connection(conn):
                    return conn
                else:
                    # Connection is invalid, decrement count and try again
                    with self._lock:
                        self._created_count -= 1
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                    # Same budget enforcement as the get_nowait path above
                    # (#645 final critic): invalid-connection cycling must not
                    # extend the checkout past the nominal budget.
                    if time.monotonic() >= deadline:
                        self._fail_checkout(max_wait_attempts)
                    continue
            except Empty:
                # Timeout occurred, increment attempts and retry
                attempts += 1
                continue

        # Max attempts exhausted
        self._fail_checkout(max_wait_attempts)

    def _checkout_executor_ready(self) -> ThreadPoolExecutor:
        """Return the checkout executor, or raise if the pool is closed.

        The closed check and the lazy creation happen under the SAME lock that
        close_all holds while flipping ``_closed`` and unpublishing the
        executor, so a post-shutdown checkout can never lazily create an
        unowned executor (orphaned live threads; #592 final-critic round 2).
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("Connection pool has been closed")
            if self._checkout_executor is None:
                self._checkout_executor = ThreadPoolExecutor(
                    max_workers=self.CHECKOUT_EXECUTOR_MAX_WORKERS,
                    thread_name_prefix="pool-checkout",
                )
            return self._checkout_executor

    async def get_connection_async(self, max_wait_attempts: int = 3) -> sqlite3.Connection:
        """
        Off-loop checkout for request-path coroutines (issue #592).

        Runs the blocking :meth:`get_connection` on a DEDICATED bounded executor
        rather than the event loop's default executor. Under pool exhaustion the
        waiting checkouts would otherwise occupy default-executor workers and
        starve the SQL work of handlers already holding connections: those
        holders could not run or release, the pool would stay exhausted, and
        queued checkouts would mass-fail after the wait budget (the release
        starvation convoy demonstrated by the #592 final-critic probe). With a
        dedicated executor, holders always progress on the default executor,
        free their slots, and queued checkouts drain behind them; the bound
        (CHECKOUT_EXECUTOR_MAX_WORKERS) caps worst-case queue latency without
        adding spurious failures.

        Args:
            max_wait_attempts: Passed through to :meth:`get_connection`.

        Returns:
            sqlite3.Connection: A database connection.

        Raises:
            RuntimeError: If the pool has been closed or max wait attempts exhausted.
        """
        # Mint the caller's deadline at REQUEST time (issue #700,
        # T1-06-S-01): the checkout runs on a bounded executor
        # (CHECKOUT_EXECUTOR_MAX_WORKERS); if the worker minted the deadline,
        # time queued in the executor's work queue would be invisible to it
        # and N concurrent waiters would queue in ~ceil(N/workers) rounds,
        # growing per-caller wall time without bound. The pre-minted deadline
        # is inert against the closed-pool remap below (a closed pool raises
        # regardless of the deadline).
        deadline = time.monotonic() + max_wait_attempts * CHECKOUT_WAIT_SECONDS
        executor = self._checkout_executor_ready()
        try:
            # Submit directly (not loop.run_in_executor) so the completion
            # callback below can observe the worker's outcome: cancelling the
            # awaiting task cancels run_in_executor's asyncio wrapper even
            # while the worker keeps running, which would hide the acquired
            # connection from any cancellation handling (#592 review PRR-003).
            # Run in a copy of the caller's context: submit() does not
            # propagate contextvars, so the worker's pool_exhausted event
            # would otherwise lose the request_id (PR #1293 R-002).
            work = executor.submit(
                contextvars.copy_context().run,
                partial(self.get_connection, max_wait_attempts, deadline=deadline),
            )
        except RuntimeError as exc:
            # A cross-thread close_all() can shut the executor down between
            # _checkout_executor_ready() and the submit (#592 review PRR-005);
            # surface the pool-closed contract instead of the executor's
            # generic "cannot schedule new futures after shutdown".
            if self._closed:
                raise RuntimeError("Connection pool has been closed") from exc
            raise
        # Cancellation-completion handling (#592 review PRR-003): if the
        # awaiting task is cancelled after the worker already checked out a
        # connection, the handler's finally never runs and the connection
        # would leak with _created_count permanently inflated. Detach a
        # done-callback on the CONCURRENT future (never cancelled once the
        # worker is running) that returns the connection to the pool.
        try:
            return await asyncio.wrap_future(work)
        except asyncio.CancelledError:
            def _release_if_acquired() -> None:
                try:
                    conn = work.result()
                except BaseException:
                    return
                try:
                    self.release_connection(conn)
                except Exception:  # noqa: BLE001 — teardown must not mask the cancel
                    logger.warning(
                        "pool_cancelled_release_failed sqlite_path=%s",
                        self.sqlite_path,
                        exc_info=True,
                    )

            work.add_done_callback(lambda _f: _release_if_acquired())
            raise

    def new_lease(self, conn: sqlite3.Connection) -> ConnectionLease:
        """Create the per-checkout lease that gates this connection's release.

        The caller publishes the lease for its request scope through
        ``app.models.db_lease.lease_checkout`` (which calls ``register_lease``)
        and releases through
        ``ConnectionLease.release_when_idle`` instead of calling
        ``release_connection`` directly, so a worker thread still using the
        connection cannot be undercut by the release (issue #1292).
        """
        return ConnectionLease(self, conn)

    def _discard_connection(self, conn: sqlite3.Connection, *, reason: str) -> None:
        """Close an unusable handle and free its pool slot exactly once.

        Used when a release cannot prove the handle is transaction-free: a
        rolled-back-but-still-dirty or uninspectable connection must never be
        handed to the next borrower (issue #1292, AC2). The created-count
        decrement is in ``finally`` so a failing ``close()`` cannot inflate it.
        """
        logger.warning(
            "pool_release_discarded sqlite_path=%s reason=%s",
            self.sqlite_path,
            reason,
        )
        try:
            conn.close()
        except sqlite3.Error:
            logger.warning(
                "pool_release_discard_close_failed sqlite_path=%s", self.sqlite_path
            )
        finally:
            with self._lock:
                if self._created_count > 0:
                    self._created_count -= 1
                else:
                    logger.warning(
                        "pool_release_discard_count_underflow sqlite_path=%s",
                        self.sqlite_path,
                    )

    def release_connection(self, conn: sqlite3.Connection) -> None:
        """
        Release a connection back to the pool.

        A connection holding an open transaction is rolled back first, so no
        borrower can inherit another handler's uncommitted work (issue #548):
        the next caller's commit() would otherwise durably persist the
        abandoned rows, and the PRAGMA foreign_keys re-issued by
        _validate_connection silently no-ops inside the stale transaction.
        The warning is the signal that some call site still leaks.

        Args:
            conn: The connection to release back to the pool.

        This method never raises (issue #700, S03-SK2-05): ~100 call sites
        release from bare ``finally`` blocks, so a raise here would mask the
        caller's own in-flight exception AND leak the connection.
        """
        if self._closed:
            # After close_all() the pool queue is drained and unpublished;
            # returning the connection would strand it open in a dead pool.
            # Close it instead, and never raise.
            logger.warning(
                "pool_release_after_close sqlite_path=%s", self.sqlite_path
            )
            try:
                conn.close()
            except sqlite3.Error:
                logger.warning(
                    "pool_release_after_close sqlite_path=%s close_failed=1",
                    self.sqlite_path,
                )
            return

        # The guard must never raise: a raise here would bypass the
        # pool-full close below and, in get_db's bare finally, mask the
        # handler's original exception. in_transaction access is wrapped
        # separately from rollback() because it raises ProgrammingError on
        # an already-closed connection.
        try:
            dirty = conn.in_transaction
        except sqlite3.Error:
            # An uninspectable (closed/corrupt) handle cannot be proven clean, so
            # it must not be requeued (issue #1292, AC2).
            self._discard_connection(conn, reason="uninspectable")
            return
        if dirty:
            logger.warning(
                "pool_release_rollback sqlite_path=%s dirty_release=1",
                self.sqlite_path,
            )
            try:
                conn.rollback()
            except sqlite3.Error:
                logger.warning(
                    "pool_release_rollback sqlite_path=%s rollback_failed=1",
                    self.sqlite_path,
                )
                self._discard_connection(conn, reason="rollback_failed")
                return
            try:
                still_dirty = conn.in_transaction
            except sqlite3.Error:
                self._discard_connection(conn, reason="uninspectable_after_rollback")
                return
            if still_dirty:
                self._discard_connection(conn, reason="still_dirty_after_rollback")
                return

        try:
            self._pool.put_nowait(conn)
        except Full:
            # Pool is full, close the connection. close() is wrapped so the
            # never-raise contract is strict (issue #700 review, PRR-005).
            try:
                conn.close()
            except sqlite3.Error:
                logger.warning(
                    "pool_release_close_failed sqlite_path=%s", self.sqlite_path
                )

    def close_all(self) -> None:
        """
        Close all connections in the pool.

        This closes all pooled connections and prevents further use of the pool.
        """
        with self._lock:
            self._closed = True
            # Close all connections in the pool using while True/except Empty pattern
            while True:
                try:
                    conn = self._pool.get_nowait()
                    conn.close()
                except Empty:
                    break
            # Unpublish the executor under the same lock that set _closed, so
            # a racing _checkout_executor_ready() either sees the closed pool
            # and raises, or got the (about-to-be-shutdown) executor before the
            # flip — it can never publish a fresh one after shutdown.
            executor = self._checkout_executor
            self._checkout_executor = None
        # wait=False: an in-flight checkout finishes on its own; get_connection
        # re-checks _closed on every wait-loop iteration AND after connection
        # creation completes (see the loop guard and the post-create guard
        # above) and re-raises RuntimeError("Connection pool has been closed")
        # to its awaiter instead of returning a connection from a closed pool.
        if executor is not None:
            executor.shutdown(wait=False)

    @contextmanager
    def connection(self):
        """
        Context manager for getting and releasing a connection.

        Automatically releases the connection back to the pool when done.

        Example:
            with pool.connection() as conn:
                cursor = conn.execute("SELECT * FROM table")
                results = cursor.fetchall()
        """
        conn = None
        try:
            conn = self.get_connection()
            yield conn
        finally:
            if conn is not None:
                try:
                    self.release_connection(conn)
                except (RuntimeError, sqlite3.Error):
                    # Ignore release errors to avoid masking original exception
                    pass

    @asynccontextmanager
    async def connection_async(self, max_wait_attempts: int = 3):
        """
        Async context manager for getting and releasing a connection.

        Async variant of connection(): the blocking checkout runs on the pool's
        dedicated checkout executor (get_connection_async) so callers can stay on
        the event loop without blocking it (#645).

        Automatically releases the connection back to the pool when done.

        Example:
            async with pool.connection_async() as conn:
                cursor = await asyncio.to_thread(conn.execute, "SELECT * FROM table")
                results = cursor.fetchall()
        """
        conn = None
        lease = None
        try:
            conn = await self.get_connection_async(max_wait_attempts)
            # Issue #1292: lease the checkout so a worker thread still using it
            # defers the release instead of racing it. Every request path that
            # takes this context manager is therefore covered without the caller
            # having to do anything.
            try:
                lease = lease_checkout(self, conn)
            except BaseException:
                # ``lease_checkout`` already released the raw checkout; clearing
                # ``conn`` keeps the finally below from releasing it a second
                # time (issue #1292 review, PC-2).
                conn = None
                raise
            yield conn
        finally:
            if conn is not None:
                try:
                    if lease is not None:
                        unregister_lease(conn)
                        lease.release_when_idle()
                    else:
                        self.release_connection(conn)
                except (RuntimeError, sqlite3.Error):
                    # Ignore release errors to avoid masking original exception
                    pass


# Global pool cache for singleton pattern
_pool_cache: dict[str, SQLiteConnectionPool] = {}
_pool_cache_lock = threading.Lock()


def get_pool(sqlite_path: str, max_size: int = 5) -> SQLiteConnectionPool:
    """
    Get or create a connection pool for the given sqlite path.

    This function implements a singleton pattern, returning the same
    pool instance for the same sqlite_path.

    Args:
        sqlite_path: Path to the SQLite database file.
        max_size: Maximum number of connections in the pool. Only honored on the
            FIRST call for a given path; later calls return the cached pool.

    Returns:
        SQLiteConnectionPool: A connection pool instance.

    Note:
        Because the cache keys only on ``sqlite_path``, a request for a LARGER
        ``max_size`` than the cached pool's size cannot be satisfied (the
        ``Queue(maxsize=...)`` is fixed at construction). When this happens we
        log a warning so the silent-seeding class of bug (issue #302, where an
        early caller cached a smaller default) is observable. We intentionally
        do NOT raise — several callers legitimately request smaller sizes
        (document_processor/file_watcher) — and we do NOT resize, which is
        impossible post-construction.
    """
    global _pool_cache

    with _pool_cache_lock:
        cached = _pool_cache.get(sqlite_path)
        if cached is not None and cached._closed:
            # Issue #1292: a previous lifespan closed this pool; reusing it would
            # hand out connections from a dead pool (every checkout raises).
            # Drop the cache entry and build a fresh pool for the new lifespan.
            logger.warning(
                "get_pool: sqlite_path=%s cached pool is closed; replacing it "
                "for the new lifespan",
                sqlite_path,
            )
            _pool_cache.pop(sqlite_path, None)
            cached = None
        if cached is None:
            cached = SQLiteConnectionPool(sqlite_path, max_size)
            _pool_cache[sqlite_path] = cached
        elif max_size > cached.max_size:
            logger.warning(
                "get_pool: sqlite_path=%s already cached at max_size=%d; "
                "requested max_size=%d ignored (singleton cannot resize). "
                "Seed the pool at the intended size at startup. See issue #302.",
                sqlite_path,
                cached.max_size,
                max_size,
            )
        return cached


@contextmanager
def transaction_context(conn: sqlite3.Connection):
    """Context manager for database transactions.

    Usage:
        with transaction_context(conn):
            conn.execute("INSERT ...")
            conn.execute("UPDATE ...")
        # Automatically commits on success, rolls back on exception

    Takes the write lock upfront (BEGIN IMMEDIATE): a DEFERRED begin here
    turned read-then-write sequences (validate preconditions, then write)
    into snapshot upgrades that fail with SQLITE_BUSY_SNAPSHOT — which
    busy_timeout does not retry — whenever another connection committed
    between the in-transaction read and the first write (issue #721 review).

    Args:
        conn: SQLite database connection

    Yields:
        The connection object (for convenience)

    Raises:
        Any exception that occurs during the transaction (after rollback)
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# Migration-milestone marker storage (issue #690). Same DDL as the
# system_flags table in _BASE_SCHEMA (double-definition pattern, like
# MIGRATION_JOURNAL_DDL) so marker reads/writes are schema-safe even on a
# degraded boot or a test schema that never created the table.
_SYSTEM_FLAGS_DDL = """
CREATE TABLE IF NOT EXISTS system_flags (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def migration_flag_done(conn: sqlite3.Connection, name: str) -> bool:
    """Return True when the named migration milestone marker exists.

    Execute-only contract: never commits, rolls back, or closes — the caller
    owns the transaction.
    """
    conn.execute(_SYSTEM_FLAGS_DDL)
    row = conn.execute(
        "SELECT 1 FROM system_flags WHERE name = ?", (name,)
    ).fetchone()
    return row is not None


def set_migration_flag(conn: sqlite3.Connection, name: str) -> None:
    """Record the named migration milestone marker (idempotent).

    Execute-only contract: never commits, rolls back, or closes — the caller
    owns the transaction, so a marker written beside other statements is
    atomic with them.
    """
    conn.execute(_SYSTEM_FLAGS_DDL)
    conn.execute(
        "INSERT OR IGNORE INTO system_flags (name, value, reason)"
        " VALUES (?, 1, 'migration milestone')",
        (name,),
    )


def migrate_purge_orphaned_group_members(sqlite_path: str) -> None:
    """
    Migration: purge orphaned group_members rows (issue #721).

    A group_members row is orphaned when its user is no longer a member of
    the group's organization. The runtime fixes in this issue stop producing
    such rows (removal-side cleanups in organizations.py/users.py plus the
    reader-side org predicate in authz_policy.py); this one-off removes the
    rows legacy databases already hold so group-membership listings stop
    showing them. Runs BEFORE migrate_assign_orphan_users_to_default_vault so
    the Default-vault backfill never counts an orphaned group grant as access.

    Destructive and journaled (#699 AC5 precedent): purged rows are NOT
    recoverable from the journal — the count + detail recorded in the journal
    row are the only trace. The gate, the count, the DELETE, and the journal
    row all run inside one BEGIN IMMEDIATE transaction: concurrent worker
    startups serialize (the second sees the first's 'ok' row and exits), the
    journaled count is the DELETE's own rowcount from the same snapshot, and
    a failed journal INSERT rolls the DELETE back so the count is never lost
    (issue #721 review F-007/F-023/F-030). Journal-gated on a prior succeeded
    run; a converged boot is a no-op that journals nothing.
    """
    journal_name = "migrate_purge_orphaned_group_members"
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        # BEGIN IMMEDIATE: gate + count + DELETE + journal row commit as one
        # unit and concurrent startups serialize behind the write lock
        # (issue #721 review F-030).
        conn.execute("BEGIN IMMEDIATE")
        already = conn.execute(
            "SELECT COUNT(*) FROM migration_journal WHERE migration_name = ? AND outcome = 'ok'",
            (journal_name,),
        ).fetchone()[0]
        if already:
            conn.rollback()
            return

        _doomed = conn.execute(
            """SELECT COUNT(*) FROM group_members gm
                JOIN groups g ON g.id = gm.group_id
                WHERE NOT EXISTS (
                    SELECT 1 FROM org_members om
                    WHERE om.org_id = g.org_id AND om.user_id = gm.user_id
                )"""
        ).fetchone()[0]
        if _doomed:
            logger.info(
                "run_migrations: deleting %d orphaned group_members row(s) "
                "(unrecoverable; user no longer in the group's organization)",
                _doomed,
            )
            deleted = conn.execute(
                """DELETE FROM group_members WHERE id IN (
                    SELECT gm.id FROM group_members gm
                    JOIN groups g ON g.id = gm.group_id
                    WHERE NOT EXISTS (
                        SELECT 1 FROM org_members om
                        WHERE om.org_id = g.org_id AND om.user_id = gm.user_id
                    ))"""
            ).rowcount
        else:
            deleted = 0
        # Direct INSERT rather than record_migration_outcome: that helper
        # never raises, so a failed journal INSERT would commit the DELETE
        # while losing the only trace of it. Here a journal failure rolls the
        # DELETE back too and the whole purge retries on the next boot with
        # its count intact (issue #721 review F-007/F-023).
        conn.execute(
            "INSERT INTO migration_journal (migration_name, phase, outcome, detail)"
            " VALUES (?, ?, ?, ?)",
            (journal_name, "succeeded", "ok", f"orphaned group_members rows deleted: {deleted}"),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        # Terminal journal outcome even on failure (#699 PRR-001 precedent):
        # the rollback discarded the in-transaction row, so record on its own
        # committed transaction. The journal gate above only matches outcome
        # 'ok', so a failed attempt retries on the next boot.
        record_migration_outcome(
            conn,
            migration_name=journal_name,
            phase="failed",
            outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        conn.commit()
        raise
    finally:
        conn.close()


def migrate_assign_orphan_users_to_default_vault(sqlite_path: str) -> None:
    """
    Migration: Assign existing users without vault access to the Default vault.

    One-time per user (issue #690, S03-SK-01): a user who already holds any
    vault membership, has access through a group grant or an owning
    organization, was previously granted by this backfill (handled marker),
    or was removed from a membership through the app (removal marker) is
    skipped. The markers make membership removals durable across restarts —
    the old blanket ``zero rows == orphan`` predicate resurrected every
    removed membership on each boot.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(_SYSTEM_FLAGS_DDL)

        # Find the Default vault ID
        cursor = conn.execute("SELECT id FROM vaults WHERE name = ?", ("Default",))
        row = cursor.fetchone()
        if not row:
            # Create Default vault if it doesn't exist
            cursor = conn.execute(
                "INSERT INTO vaults (name, description) VALUES (?, ?)",
                ("Default", "Default vault for all users"),
            )
            default_vault_id = cursor.lastrowid
        else:
            default_vault_id = row[0]

        # Users with no membership through ANY path and no grant/removal
        # marker: the only population this one-time backfill may grant.
        candidate_sql = """
            SELECT u.id FROM users u
            WHERE u.id NOT IN (SELECT DISTINCT user_id FROM vault_members)
              AND u.id NOT IN (
                  SELECT gm.user_id FROM group_members gm
                  JOIN vault_group_access vga ON vga.group_id = gm.group_id)
              AND u.id NOT IN (
                  SELECT om.user_id FROM org_members om
                  JOIN vaults ov ON ov.org_id = om.org_id)
              AND NOT EXISTS (SELECT 1 FROM system_flags f
                              WHERE f.name =
                                  'migration.orphan_backfill.handled.' || u.id)
              AND NOT EXISTS (SELECT 1 FROM system_flags f
                              WHERE f.name =
                                  'vault_members.removed.user.' || u.id)
        """
        candidate_ids = [r[0] for r in conn.execute(candidate_sql).fetchall()]
        for user_id in candidate_ids:
            conn.execute(
                "INSERT OR IGNORE INTO vault_members (vault_id, user_id, permission)"
                " VALUES (?, ?, 'read')",
                (default_vault_id, user_id),
            )
            # Handled marker in the same transaction as the grant: a later
            # removal of the granted row can never be undone by a rerun.
            conn.execute(
                "INSERT OR IGNORE INTO system_flags (name, value, reason)"
                " VALUES (?, 1, 'orphan backfill grant marker')",
                (f"migration.orphan_backfill.handled.{user_id}",),
            )
        conn.commit()
        if candidate_ids:
            logger.info(
                "Orphan users assigned to Default vault (%d users)",
                len(candidate_ids),
            )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def migrate_add_wiki_lint_findings_json_check(sqlite_path: str) -> None:
    """
    Migration: Add CHECK constraints to wiki_lint_findings JSON columns.

    Ensures related_page_ids_json and related_claim_ids_json always contain
    valid JSON arrays, preventing json_each() errors from NULL or malformed
    values. SQLite does not support ALTER TABLE ADD CONSTRAINT, so the table
    is recreated with the CHECK constraints.

    Idempotent — if the CHECK constraints already exist (new databases), the
    function exits early after detecting them in the schema SQL.

    Normalisation: any pre-existing value that is not a valid JSON array
    (NULL, empty string, JSON null, objects, scalars, malformed JSON) is
    silently coerced to '[]' during the backfill.  Uses json_valid() as the
    outer guard so that truly malformed text (which would raise an
    OperationalError inside json_type()) is handled safely.
    """
    # Use autocommit mode so we can wrap DDL + DML in a single explicit
    # transaction.  Python's sqlite3 with the default isolation_level=''
    # auto-commits DDL statements (RENAME, CREATE TABLE) outside any
    # implicit transaction, which would leave the database in a broken
    # half-migrated state if the INSERT later fails.  Matches the pattern
    # used by migrate_add_curator_claim_support and
    # migrate_widen_wiki_claim_sources.
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_wiki_lint_findings_json_check"
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        recovered = False

        # Recovery prologue: if a prior run crashed after RENAME but before
        # COMMIT, _wiki_lint_findings_old may be present alongside an empty
        # (or absent) wiki_lint_findings.  Restore the canonical name so the
        # rest of the migration can proceed correctly.
        old_present = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='_wiki_lint_findings_old'"
        ).fetchone()
        new_present = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='wiki_lint_findings'"
        ).fetchone()

        if old_present and not new_present:
            # Crashed after RENAME before CREATE TABLE; rename back and retry.
            logger.warning(
                "migrate_add_wiki_lint_findings_json_check: detected "
                "_wiki_lint_findings_old without wiki_lint_findings; restoring."
            )
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute(
                "ALTER TABLE _wiki_lint_findings_old "
                "RENAME TO wiki_lint_findings"
            )
            conn.execute("PRAGMA legacy_alter_table = OFF")
            recovered = True
            old_present = None
        elif old_present and new_present:
            # Both tables exist: a prior run failed mid-copy. The destination
            # is only trusted when it is new-shaped and contains every backup
            # id with at least as many rows; a strict subset is a failed
            # partial copy and the backup is authoritative (issue #512 DB-001
            # lint analog — never drop the only preserved source on a retry).
            dest_sql = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name='wiki_lint_findings'"
            ).fetchone()[0]
            dest_new_shape = "json_type(related_page_ids_json)" in (dest_sql or "")
            dest_count = conn.execute(
                "SELECT COUNT(*) FROM wiki_lint_findings"
            ).fetchone()[0]
            backup_count = conn.execute(
                "SELECT COUNT(*) FROM _wiki_lint_findings_old"
            ).fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM _wiki_lint_findings_old"
                " EXCEPT SELECT id FROM wiki_lint_findings)"
            ).fetchone()[0]
            if dest_new_shape and dest_count >= backup_count and missing_ids == 0:
                logger.warning(
                    "migrate_add_wiki_lint_findings_json_check: detected stale "
                    "_wiki_lint_findings_old alongside complete wiki_lint_findings; "
                    "dropping stale table."
                )
                _preserve_autoincrement_high_water(conn, "_wiki_lint_findings_old", "wiki_lint_findings")
                conn.execute("DROP TABLE _wiki_lint_findings_old")
            else:
                logger.warning(
                    "migrate_add_wiki_lint_findings_json_check: detected failed "
                    "partial copy in wiki_lint_findings; restoring authoritative "
                    "_wiki_lint_findings_old."
                )
                conn.execute("DROP TABLE wiki_lint_findings")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute(
                    "ALTER TABLE _wiki_lint_findings_old "
                    "RENAME TO wiki_lint_findings"
                )
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True
            old_present = None

        # Check if the table exists at all
        row = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='wiki_lint_findings'"
        ).fetchone()
        # Journal-silent no-op probes (issue #699 AC2): nothing to attempt —
        # the recovery prologue above has already dispositioned any backup
        # state (issue #512 DB-001 ordering).
        if not row:
            return
        if "json_type(related_page_ids_json)" in row[0]:
            return

        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        # Snapshot row count for the parity check.
        before_count = conn.execute(
            "SELECT COUNT(*) FROM wiki_lint_findings"
        ).fetchone()[0]

        # Wrap the entire RENAME → CREATE → INSERT → DROP sequence in one
        # explicit BEGIN IMMEDIATE transaction using execute() only
        # (executescript would implicitly commit any pending transaction),
        # matching the issue #512 DB-001 pattern. BEGIN sits INSIDE the try
        # (issue #699 AC1) so a lock error at the transaction open is
        # journaled as a terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "ALTER TABLE wiki_lint_findings RENAME TO _wiki_lint_findings_old"
            )
            conn.execute("""
                CREATE TABLE wiki_lint_findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vault_id INTEGER NOT NULL,
                    finding_type TEXT NOT NULL CHECK (finding_type IN (
                        'contradiction','stale','orphan','missing_page',
                        'unsupported_claim','duplicate_entity','weak_provenance')),
                    severity TEXT NOT NULL DEFAULT 'medium' CHECK (severity IN (
                        'low','medium','high','critical')),
                    title TEXT NOT NULL,
                    details TEXT DEFAULT '',
                    related_page_ids_json TEXT NOT NULL DEFAULT '[]'
                        CHECK (json_type(related_page_ids_json) = 'array'),
                    related_claim_ids_json TEXT NOT NULL DEFAULT '[]'
                        CHECK (json_type(related_claim_ids_json) = 'array'),
                    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                        'open','acknowledged','resolved','dismissed')),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # Normalise: any value that is not a valid JSON array (NULL, empty
            # string, JSON null, object, scalar, or malformed JSON) is coerced
            # to '[]'.  json_valid() is used as the outer guard because
            # json_type() raises OperationalError on malformed JSON (e.g.
            # 'not-json'), while json_valid() returns 0 without raising for all
            # invalid inputs.
            conn.execute("""
                INSERT INTO wiki_lint_findings
                    (id, vault_id, finding_type, severity, title, details,
                     related_page_ids_json, related_claim_ids_json,
                     status, created_at, updated_at)
                SELECT
                    id, vault_id, finding_type, severity, title, details,
                    CASE WHEN json_valid(related_page_ids_json)
                              AND json_type(related_page_ids_json) = 'array'
                         THEN related_page_ids_json ELSE '[]' END,
                    CASE WHEN json_valid(related_claim_ids_json)
                              AND json_type(related_claim_ids_json) = 'array'
                         THEN related_claim_ids_json ELSE '[]' END,
                    status, created_at, updated_at
                FROM _wiki_lint_findings_old
            """)
            # Verify row parity before dropping the backup (the transaction
            # rolls back to the pre-swap state — backup included — on any
            # failure, so this raise is belt-and-braces for the log message).
            after_count = conn.execute(
                "SELECT COUNT(*) FROM wiki_lint_findings"
            ).fetchone()[0]
            if after_count != before_count:
                raise RuntimeError(
                    f"migrate_add_wiki_lint_findings_json_check: row-count parity "
                    f"failed ({before_count} -> {after_count}). "
                    f"_wiki_lint_findings_old has been preserved."
                )
            _preserve_autoincrement_high_water(conn, "_wiki_lint_findings_old", "wiki_lint_findings")
            conn.execute("DROP TABLE _wiki_lint_findings_old")
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_wiki_lint_findings_vault_status_severity
                ON wiki_lint_findings(vault_id, status, severity)
            """)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        logger.info("Added CHECK constraints to wiki_lint_findings JSON columns")

        # Scoped integrity check (issue #699 AC4 class): wiki_lint_findings
        # declares no FKs and nothing references it, so the table-arg form is
        # vacuous BY CONSTRUCTION — kept (rather than dropped) for shape
        # parity with the sibling migrations and so an unrelated pre-existing
        # orphan elsewhere in the database can never block this migration.
        violations = conn.execute(
            "PRAGMA foreign_key_check(wiki_lint_findings)"
        ).fetchall()
        if violations:
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"foreign_key_check(wiki_lint_findings) violations: {len(violations)}",
            )
            raise RuntimeError(
                f"migrate_add_wiki_lint_findings_json_check: "
                f"foreign_key_check(wiki_lint_findings) reported "
                f"{len(violations)} violation(s) post-swap: {violations[:5]}"
            )

        invalidate_derived_data(
            conn,
            reason="wiki_lint_findings rebuilt with JSON CHECK constraints",
            migration_name=_journal,
        )
        if recovered:
            record_migration_outcome(
                conn, migration_name=_journal, phase="recovered",
                outcome="recovered_from_backup",
                detail="wiki_lint_findings restored from _wiki_lint_findings_old",
            )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows={before_count}",
        )
    finally:
        conn.close()


def migrate_wiki_lint_findings_origin_auto_resolved(sqlite_path: str) -> None:
    """
    Migration: add producer provenance and a system auto-resolve status to
    wiki_lint_findings (issue #791).

    - New ``origin`` column ('linter' / 'invalidation' / 'compiler' /
      'curator'): the lint reconciler may only auto-resolve ``origin='linter'``
      rows, so invalidation (stale/weak_provenance), compiler (unverified
      query-answer claims) and curator rows are never force-resolved by a
      lint run that did not create them.
    - Status vocabulary gains ``auto_resolved`` — the value the reconciler
      writes, distinct from every user disposition (resolved/dismissed/
      acknowledged), so a recurring issue can reopen while user dispositions
      keep suppressing.

    Backfill: the compile_query_job writer is identified by its fixed title
    prefix ("Unverified claim: extracted from query answer..."); stale and
    weak_provenance rows are invalidation-only; everything else backfills as
    'linter'. Legacy curator rows carrying linter-emitted finding_types are
    data-indistinguishable from linter rows and backfill as 'linter' — the
    same resolvability they have today, disclosed in issue #791's plan.
    Legacy rows with status='resolved' written by the pre-#791 reconciler are
    equally indistinguishable from user resolves and stay user-terminal.

    SQLite cannot ALTER a column's CHECK, so the table is recreated — modeled
    on migrate_add_wiki_lint_findings_json_check (journal, recovery prologue
    for a stale/partial ``_wiki_lint_findings_old``, row-count parity, and
    autoincrement high-water preservation). Idempotent: exits early when the
    schema already carries the origin CHECK.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_wiki_lint_findings_origin_auto_resolved"
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        # The recovery and schema probes must observe the same writer snapshot
        # as the swap. A second startup sees the committed, upgraded schema.
        conn.execute("BEGIN IMMEDIATE")
        recovered = False

        # Recovery prologue: disposition a leftover backup table the same way
        # migrate_add_wiki_lint_findings_json_check does (that migration shares
        # the _wiki_lint_findings_old name; run-order dispositions its own
        # leftovers before this one runs).
        old_present = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='_wiki_lint_findings_old'"
        ).fetchone()
        new_present = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='wiki_lint_findings'"
        ).fetchone()

        if old_present and not new_present:
            logger.warning(
                "migrate_wiki_lint_findings_origin_auto_resolved: detected "
                "_wiki_lint_findings_old without wiki_lint_findings; restoring."
            )
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute(
                "ALTER TABLE _wiki_lint_findings_old "
                "RENAME TO wiki_lint_findings"
            )
            conn.execute("PRAGMA legacy_alter_table = OFF")
            recovered = True
            old_present = None
        elif old_present and new_present:
            dest_sql = conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name='wiki_lint_findings'"
            ).fetchone()[0]
            dest_new_shape = "CHECK (origin IN" in (dest_sql or "")
            dest_count = conn.execute(
                "SELECT COUNT(*) FROM wiki_lint_findings"
            ).fetchone()[0]
            backup_count = conn.execute(
                "SELECT COUNT(*) FROM _wiki_lint_findings_old"
            ).fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM _wiki_lint_findings_old"
                " EXCEPT SELECT id FROM wiki_lint_findings)"
            ).fetchone()[0]
            if dest_new_shape and dest_count >= backup_count and missing_ids == 0:
                logger.warning(
                    "migrate_wiki_lint_findings_origin_auto_resolved: detected "
                    "stale _wiki_lint_findings_old alongside complete "
                    "wiki_lint_findings; dropping stale table."
                )
                _preserve_autoincrement_high_water(
                    conn, "_wiki_lint_findings_old", "wiki_lint_findings"
                )
                conn.execute("DROP TABLE _wiki_lint_findings_old")
            else:
                logger.warning(
                    "migrate_wiki_lint_findings_origin_auto_resolved: detected "
                    "failed partial copy in wiki_lint_findings; restoring "
                    "authoritative _wiki_lint_findings_old."
                )
                conn.execute("DROP TABLE wiki_lint_findings")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute(
                    "ALTER TABLE _wiki_lint_findings_old "
                    "RENAME TO wiki_lint_findings"
                )
                conn.execute("PRAGMA legacy_alter_table = OFF")
                recovered = True
            old_present = None

        row = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='wiki_lint_findings'"
        ).fetchone()
        # Journal-silent no-op probes (issue #699 AC2).
        if not row or "CHECK (origin IN" in row[0]:
            # The backup recovery above may have made changes.
            conn.commit()
            return

        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        before_count = conn.execute(
            "SELECT COUNT(*) FROM wiki_lint_findings"
        ).fetchone()[0]

        conn.execute(
            "ALTER TABLE wiki_lint_findings RENAME TO _wiki_lint_findings_old"
        )
        # Canonical shape (must match the fresh-schema CREATE exactly,
        # including both json CHECKs — the json_check migration's own
        # idempotence marker greps for json_type(related_page_ids_json)):
        # 5-value status CHECK + origin CHECK.
        conn.execute("""
            CREATE TABLE wiki_lint_findings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                finding_type TEXT NOT NULL CHECK (finding_type IN (
                    'contradiction','stale','orphan','missing_page',
                    'unsupported_claim','duplicate_entity','weak_provenance')),
                severity TEXT NOT NULL DEFAULT 'medium' CHECK (severity IN (
                    'low','medium','high','critical')),
                title TEXT NOT NULL,
                details TEXT DEFAULT '',
                related_page_ids_json TEXT NOT NULL DEFAULT '[]'
                    CHECK (json_type(related_page_ids_json) = 'array'),
                related_claim_ids_json TEXT NOT NULL DEFAULT '[]'
                    CHECK (json_type(related_claim_ids_json) = 'array'),
                status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                    'open','acknowledged','resolved','dismissed','auto_resolved')),
                origin TEXT NOT NULL DEFAULT 'linter' CHECK (origin IN (
                    'linter','invalidation','compiler','curator')),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            INSERT INTO wiki_lint_findings
                (id, vault_id, finding_type, severity, title, details,
                 related_page_ids_json, related_claim_ids_json,
                 status, origin, created_at, updated_at)
            SELECT
                id, vault_id, finding_type, severity, title, details,
                related_page_ids_json, related_claim_ids_json,
                status,
                CASE
                    WHEN title LIKE 'Unverified claim: extracted from query answer%'
                        THEN 'compiler'
                    WHEN finding_type IN ('stale','weak_provenance')
                        THEN 'invalidation'
                    ELSE 'linter'
                END,
                created_at, updated_at
            FROM _wiki_lint_findings_old
        """)
        after_count = conn.execute(
            "SELECT COUNT(*) FROM wiki_lint_findings"
        ).fetchone()[0]
        if after_count != before_count:
            raise RuntimeError(
                f"migrate_wiki_lint_findings_origin_auto_resolved: "
                f"row-count parity failed ({before_count} -> {after_count})."
            )
        _preserve_autoincrement_high_water(
            conn, "_wiki_lint_findings_old", "wiki_lint_findings"
        )
        conn.execute("DROP TABLE _wiki_lint_findings_old")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_wiki_lint_findings_vault_status_severity
            ON wiki_lint_findings(vault_id, status, severity)
        """)
        violations = conn.execute(
            "PRAGMA foreign_key_check(wiki_lint_findings)"
        ).fetchall()
        if violations:
            raise RuntimeError(
                f"migrate_wiki_lint_findings_origin_auto_resolved: "
                f"foreign_key_check(wiki_lint_findings) reported "
                f"{len(violations)} violation(s): {violations[:5]}"
            )

        invalidate_derived_data(
            conn,
            reason="wiki_lint_findings rebuilt with origin and auto_resolved",
            migration_name=_journal,
        )
        if recovered:
            record_migration_outcome(
                conn, migration_name=_journal, phase="recovered",
                outcome="recovered_from_backup",
                detail="wiki_lint_findings restored from _wiki_lint_findings_old",
            )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok",
            detail=f"rows={before_count}",
        )
        conn.commit()
        logger.info("Added origin provenance and auto_resolved status to wiki_lint_findings")
    except Exception as exc:
        conn.rollback()
        record_migration_outcome(
            conn, migration_name=_journal, phase="failed", outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        raise
    finally:
        conn.close()


# Legacy cohort boundary for the wiki-lint backfill (issue #1118): rows
# created before this instant predate the #791 reconciler semantics (PR
# #930 / f9105acc, merged 2026-10-16T10:16Z), which introduced the
# origin vocabulary and the system-only auto_resolved status. Midnight at
# the START of that ship day is the conservative boundary: every row with
# created_at before it predates the 10:16Z merge; rows created later on
# 2026-10-16 (post-merge) fall outside the cohort, as they should.
_LEGACY_LINT_CUTOFF = "2026-10-16T00:00:00Z"


def migrate_wiki_lint_findings_legacy_backfill(sqlite_path: str) -> None:
    """
    Migration: re-evaluate legacy resolved lint rows and re-label legacy
    curator-produced rows (issue #1118, maintainer decision "backfill
    needed" 2026-11-12 on the PR #1113 body's #935 items 5+6).

    Two plain UPDATEs over the pre-_LEGACY_LINT_CUTOFF cohort — no DDL, no
    table rebuild (origin keeps its existing CHECK vocabulary; 'curator' is
    already a legal value):

    1. Truthful origin re-label FIRST (runs before the status UPDATE, which
       advances updated_at): legacy rows backfilled as origin='linter' by
       migrate_wiki_lint_findings_origin_auto_resolved that were actually
       produced by the curator are identifiable by the two curator-exclusive
       signals (the "Curator"-prefixed title shape every curator emitter
       writes, and details JSON carrying subtype "curator"). Re-labeling
       them to origin='curator' restores same-origin rule-3 reopening for
       curator detections. Keyed to legacy CREATION only — a mislabeled row
       the linter resolve pass or an open-row payload refresh touched after
       the cutoff is still mislabeled and still repaired. Linter-shaped
       legacy rows are data-indistinguishable and stay 'linter' (disclosed
       boundary, see the #791 migration docstring above).
    2. Legacy re-evaluation SECOND: a 'resolved' row whose created_at AND
       updated_at both predate the cutoff was resolved under the pre-#791
       reconciler semantics and is indistinguishable from a user resolve;
       the backfill flips it to the system-only, rule-3-reopenable
       'auto_resolved' so a recurring detection reopens it instead of being
       permanently suppressed by rule 2. Both timestamps are required
       (conservative): a resolved row touched after the cutoff had recent
       interaction and stays user-terminal. dismissed/acknowledged are
       user-only vocabulary and never flip; post-cutoff rows never flip.

    Timestamps are compared with julianday() because the column carries two
    writer formats (schema default CURRENT_TIMESTAMP 'YYYY-MM-DD HH:MM:SS'
    vs store writers' isoformat with 'T' and optional microseconds) — raw
    lexical comparison misclassifies same-day space-format rows. NULL or
    unparseable values are excluded from the cohort (conservative: not
    legacy).

    Lagging-upgrade installs (final-critic B-2): a database that kept
    running the pre-#791 reconciler AFTER 2026-10-16 holds legacy rows
    dated after the constant. The upgrade instant is recorded per-database
    by the origin migration's journal row, so the EFFECTIVE cutoff is the
    LATER of the constant and that row's created_at (a fresh database
    writes no such row — its schema carries origin from the start and the
    origin migration early-returns without journaling — so the constant
    applies and the cutoff-value pin holds).

    Idempotence is NATURAL, not journal-gated (issue-tracer plan-critic
    round 1): the predicates match zero rows after the first run. Journal
    contract: a direct journal INSERT — not record_migration_outcome, which
    never raises — written in the SAME BEGIN IMMEDIATE transaction as the
    mutations, and ONLY when the invocation actually mutated rows
    (test_b10_journal_noise_guard's clean-second-boot contract: a converged
    boot journals nothing). A journal INSERT failure rolls the mutations
    back so they retry intact on the next boot (purge-migration F-007
    precedent).
    """
    journal_name = "migrate_wiki_lint_findings_legacy_backfill"
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Effective cutoff (lagging-upgrade installs): the later of the
        # constant and the origin migration's own succeeded journal row —
        # rows the pre-#791 reconciler wrote before THAT instant are legacy
        # even when the constant has passed.
        effective_cutoff = _LEGACY_LINT_CUTOFF
        upgrade_row = conn.execute(
            "SELECT created_at FROM migration_journal "
            "WHERE migration_name = 'migrate_wiki_lint_findings_origin_auto_resolved' "
            "AND outcome = 'ok' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if (
            upgrade_row
            and upgrade_row[0]
            and conn.execute(
                "SELECT julianday(?) > julianday(?)",
                (upgrade_row[0], _LEGACY_LINT_CUTOFF),
            ).fetchone()[0]
        ):
            effective_cutoff = upgrade_row[0]
        relabeled = conn.execute(
            """
            UPDATE wiki_lint_findings SET origin = 'curator'
            WHERE origin = 'linter'
              AND created_at IS NOT NULL
              AND julianday(created_at) IS NOT NULL
              AND julianday(created_at) < julianday(?)
              AND (
                  title LIKE 'Curator %'
                  OR (json_valid(details)
                      AND json_extract(details, '$.subtype') = 'curator')
              )
            """,
            (effective_cutoff,),
        ).rowcount
        reevaluated = conn.execute(
            """
            UPDATE wiki_lint_findings
            SET status = 'auto_resolved', updated_at = CURRENT_TIMESTAMP
            WHERE status = 'resolved'
              AND created_at IS NOT NULL AND updated_at IS NOT NULL
              AND julianday(created_at) IS NOT NULL
              AND julianday(updated_at) IS NOT NULL
              AND julianday(created_at) < julianday(?)
              AND julianday(updated_at) < julianday(?)
            """,
            (effective_cutoff, effective_cutoff),
        ).rowcount
        if relabeled or reevaluated:
            if relabeled:
                logger.info(
                    "run_migrations: re-labeled %d legacy curator-shaped "
                    "wiki_lint_findings row(s) origin linter->curator "
                    "(issue #1118 backfill)",
                    relabeled,
                )
            if reevaluated:
                logger.info(
                    "run_migrations: re-evaluated %d legacy resolved "
                    "wiki_lint_findings row(s) to auto_resolved "
                    "(issue #1118 backfill)",
                    reevaluated,
                )
            # Direct INSERT (record_migration_outcome never raises, so a
            # journal failure must roll the mutations back with it).
            conn.execute(
                "INSERT INTO migration_journal"
                " (migration_name, phase, outcome, detail)"
                " VALUES (?, ?, ?, ?)",
                (
                    journal_name,
                    "succeeded",
                    "ok",
                    f"legacy backfill: origin relabeled={relabeled}, "
                    f"resolved re-evaluated={reevaluated}",
                ),
            )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        record_migration_outcome(
            conn,
            migration_name=journal_name,
            phase="failed",
            outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        conn.commit()
        raise
    finally:
        conn.close()


def migrate_add_prompt_versions(sqlite_path: str) -> None:
    """
    Migration: Add prompt_versions table for FR-007 prompt versioning.

    Idempotent — uses CREATE TABLE IF NOT EXISTS and does nothing
    if the table already exists with the correct schema.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS prompt_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                version TEXT NOT NULL UNIQUE,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                is_active INTEGER NOT NULL DEFAULT 0,
                created_by TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_prompt_versions_is_active
                ON prompt_versions(is_active);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_prompt_org_overrides(sqlite_path: str) -> None:
    """
    Migration: Add prompt_org_overrides table for FR-007 part 2.

    Per-organization prompt override: an org can override which prompt_version
    it uses. Non-overriding orgs keep the global active version.

    Idempotent — uses CREATE TABLE IF NOT EXISTS.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS prompt_org_overrides (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                org_id INTEGER NOT NULL UNIQUE,
                version TEXT NOT NULL,
                set_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                set_by TEXT,
                FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_prompt_org_overrides_org_id
                ON prompt_org_overrides(org_id);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_add_prompt_ab_experiments(sqlite_path: str) -> None:
    """
    Migration: Add prompt_ab_experiments and prompt_ab_exposures tables for FR-007 part 3.

    A/B experiments allow safe rollout of new prompt versions: traffic is split
    deterministically (sticky per subject) between a control and challenger version,
    exposures are recorded, and an experiment can be ended by declaring a winner.

    Idempotent — uses CREATE TABLE IF NOT EXISTS.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS prompt_ab_experiments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                control_version TEXT NOT NULL,
                challenger_version TEXT NOT NULL,
                split_pct INTEGER NOT NULL DEFAULT 50
                    CHECK (split_pct >= 0 AND split_pct <= 100),
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'ended')),
                winner TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                ended_at TEXT
            );

            CREATE TABLE IF NOT EXISTS prompt_ab_exposures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                experiment_id INTEGER NOT NULL
                    REFERENCES prompt_ab_experiments(id) ON DELETE CASCADE,
                subject_key TEXT NOT NULL,
                assigned_variant TEXT NOT NULL
                    CHECK (assigned_variant IN ('control', 'challenger')),
                exposed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                UNIQUE(experiment_id, subject_key)
            );
            CREATE INDEX IF NOT EXISTS idx_prompt_ab_exposures_experiment_id
                ON prompt_ab_exposures(experiment_id);
        """)
        conn.commit()
    finally:
        conn.close()


def migrate_redact_prompt_created_by(sqlite_path: str) -> None:
    """
    Migration: redact admin bearer tokens persisted as prompt_versions.created_by.

    The pre-fix prompts create route wrote the verified admin token itself into
    the durable ``created_by`` column (issue #709 / T1-01-K-01), so the secret
    outlived token rotation in every copy of the database. Legacy rows are
    redacted to the non-secret scope fingerprint the route now records.

    Legacy values are detected two ways (review finding: rotated tokens are
    format-detectable): the pre-fix route was the ONLY writer before this
    change, so every ``created_by`` that is neither NULL/empty nor a 16-hex
    fingerprint is a leaked token — including rows written under previously
    rotated tokens. Documented edge: a hand-configured admin token that is
    itself exactly 16 lowercase hex chars would be indistinguishable from a
    fingerprint; the configured generator emits 64-char urlsafe tokens.

    Scope note: ``audit_toggle_log.user_id`` (the other class-(a) writer, fixed
    at the route in the same change) is deliberately NOT rewritten HERE — its
    ``hmac_sha256`` covers ``user_id``, so rewriting rows inside a plain
    migration would break audit integrity verification. It is rewritten by the
    startup service ``app.services.audit_redaction`` (issue #894), which has
    the runtime key: a row that still verifies under its recorded key version
    is re-attributed and re-signed over the redacted identity, so it keeps
    verifying; a row it CANNOT verify (tampered, or signed under a key
    version that is gone) becomes a tombstone that keeps its stored digest,
    so it carries no valid digest. New audit rows carry the fingerprint.

    Idempotent: re-runs match nothing (rewritten values are fingerprints).
    Journals start/succeeded outcomes (issue #699 pattern) so an operator can
    prove the scrub ran.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    from app.config import settings
    from app.models.migration_journal import record_migration_outcome
    from app.security import admin_scope_fingerprint

    token = getattr(settings, "admin_secret_token", "")
    if not token:
        # No admin token configured (e.g. USERS_ENABLED=False deployments):
        # nothing to match, nothing to redact.
        return
    fingerprint = admin_scope_fingerprint(token)
    # A fingerprint is exactly 16 lowercase hex chars (sha256 hexdigest[:16]).
    # Anything else non-empty is legacy token material by elimination.
    fingerprint_glob = "[0-9a-f]" * 16
    # Autocommit: the failed journal row must survive a rollback of the data
    # work (issue #699 journal contract; see the _us_journal block).
    conn = sqlite3.connect(
        sqlite_path,
        timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS,
        isolation_level=None,
    )
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        table_exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='prompt_versions'"
        ).fetchone()
        work_remains = table_exists is not None and conn.execute(
            "SELECT 1 FROM prompt_versions WHERE created_by = ? "
            "OR (created_by IS NOT NULL AND created_by != '' "
            "    AND created_by NOT GLOB ?) LIMIT 1",
            (token, fingerprint_glob),
        ).fetchone()
        if work_remains is None:
            # Journal-silent no-op path (issue #699 AC2): clean boots and
            # already-redacted databases write no rows.
            return
        record_migration_outcome(
            conn,
            migration_name="migrate_redact_prompt_created_by",
            phase="start",
            outcome="ok",
        )
        cur = conn.execute(
            "UPDATE prompt_versions SET created_by = ? "
            "WHERE created_by = ? "
            "OR (created_by IS NOT NULL AND created_by != '' "
            "    AND created_by NOT GLOB ?)",
            (fingerprint, token, fingerprint_glob),
        )
        if cur.rowcount:
            logger.info(
                "Redacted %d prompt_versions.created_by row(s) that held "
                "admin token material (issue #709).",
                cur.rowcount,
            )
        record_migration_outcome(
            conn,
            migration_name="migrate_redact_prompt_created_by",
            phase="succeeded",
            outcome="ok",
            detail=f"redacted_rows={cur.rowcount}",
        )
    except Exception as exc:
        record_migration_outcome(
            conn,
            migration_name="migrate_redact_prompt_created_by",
            phase="failed",
            outcome="error",
            detail=f"{type(exc).__name__}: {exc}",
        )
        raise
    finally:
        conn.close()

def migrate_add_password_changed_at(sqlite_path: str) -> None:
    """
    Migration: add users.password_changed_at epoch column for FR-007.

    Real password-change events (change_password, admin_reset_password) bump this
    column to datetime.now(timezone.utc).timestamp(). get_current_active_user in
    deps.py rejects access tokens issued before this epoch.

    Idempotent — uses PRAGMA table_info to check column existence first.
    Existing rows get the default value 0 (never changed); tokens with iat > 0
    remain valid until the user next changes their password.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        cursor = conn.execute("PRAGMA table_info(users)")
        existing_cols = {row[1] for row in cursor.fetchall()}
        if "password_changed_at" not in existing_cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN password_changed_at REAL NOT NULL DEFAULT 0"
            )
            conn.commit()
    finally:
        conn.close()


def migrate_add_draft_room_core(sqlite_path: str) -> None:
    """
    Migration: create the Draft Room core tables (issue #435, SPEC.md section 5).

    Creates `drafts`, `draft_inputs`, `draft_revisions`, `draft_jobs`, and
    `draft_events` together with every CHECK constraint, uniqueness rule,
    foreign key, and partial index in the specification.

    Executes ``_DRAFT_ROOM_CORE_DDL`` — the exact same constant that is appended
    to ``SCHEMA`` — so a database created by ``init_db`` and a legacy database
    upgraded by this migration converge on an identical schema.  Every statement
    is ``CREATE ... IF NOT EXISTS``, so repeat execution is a no-op and existing
    data is preserved.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_DRAFT_ROOM_CORE_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_draft_room_pipeline(sqlite_path: str) -> None:
    """
    Migration: create the Draft Room pipeline tables (issue #436, SPEC.md 5.5-5.6).

    Creates `draft_job_stages` and `draft_evidence` together with every CHECK
    constraint, uniqueness rule, foreign key, and partial index in the
    specification.

    Executes ``_DRAFT_ROOM_PIPELINE_DDL`` — the exact same constant that is
    appended to ``SCHEMA`` — so a database created by ``init_db`` and a legacy
    database upgraded by this migration converge on an identical schema. Every
    statement is ``CREATE ... IF NOT EXISTS``, so repeat execution is a no-op
    and existing data is preserved.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_DRAFT_ROOM_PIPELINE_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_draft_room_factuality(sqlite_path: str) -> None:
    """
    Migration: create the Draft Room factuality tables (issue #436, SPEC.md 5.7).

    Creates `draft_claims`, `draft_claim_sources`, and `draft_findings` together
    with every CHECK constraint, uniqueness rule, foreign key, and partial index
    in the specification.

    Executes ``_DRAFT_ROOM_FACTUALITY_DDL`` — the exact same constant that is
    appended to ``SCHEMA`` — so a database created by ``init_db`` and a legacy
    database upgraded by this migration converge on an identical schema. Every
    statement is ``CREATE ... IF NOT EXISTS``, so repeat execution is a no-op
    and existing data is preserved.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_DRAFT_ROOM_FACTUALITY_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_relax_draft_claims_span_not_null(sqlite_path: str) -> None:
    """Migration (issue #517, DRAFT-010): make ``draft_claims``'s span columns
    and span hash nullable so a claim with no verifiable span persists as
    NULL rows instead of being dropped or handed a fabricated anchor.

    ``claim_sha256``/``span_start``/``span_end`` shipped NOT NULL because
    every claim was expected to anchor to exact revision bytes (SPEC 5.7).
    SQLite cannot ALTER a NOT NULL constraint away, so pre-existing databases
    follow the rename-recreate-copy pattern of
    ``migrate_add_curator_claim_support``. Three subtleties carry over:

    1. CRITICAL — with ``legacy_alter_table=OFF`` (the default), SQLite
       rewrites the textual FK references in *child* tables to follow
       ``ALTER TABLE … RENAME TO``. After the swap ``draft_claim_sources.
       claim_id`` would still point at ``draft_claims_old`` and CASCADE would
       never fire, so ``legacy_alter_table=ON`` is set for the duration of
       the swap. Verified post-swap with ``PRAGMA foreign_key_check``.
    2. Recovery — a run that died mid-swap leaves ``draft_claims_old``
       behind. The canonical-name restore plus the row-identity parity check
       (issue #512 DB-001: never delete the only preserved source on a
       retry) make a retry converge instead of destroying data.
    3. Atomicity — the whole swap runs inside ONE explicit BEGIN IMMEDIATE
       transaction using ``execute()`` only (``executescript`` would commit
       implicitly and make the RENAME permanent before the copy could run),
       so a crash mid-copy rolls back to the pre-swap state.

    Fresh databases already get the relaxed shape from
    ``_DRAFT_ROOM_FACTUALITY_DDL`` (this function's CREATE mirrors that
    constant's ``draft_claims`` definition; the table below is the shared
    shape both paths must converge on) and the migration is a no-op.

    Idempotent — safe to run multiple times.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    # Autocommit so PRAGMAs take effect outside an implicit transaction,
    # matching migrate_add_curator_claim_support.
    conn.isolation_level = None
    _journal = "migrate_relax_draft_claims_span_not_null"
    try:
        # Recovery: if a previous run crashed after the rename but before the
        # CREATE, only the backup exists. Restore the canonical name first.
        old_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='draft_claims_old'"
        ).fetchone()
        new_present = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='draft_claims'"
        ).fetchone()
        if old_present and not new_present:
            logger.warning(
                "migrate_relax_draft_claims_span_not_null: detected "
                "draft_claims_old without draft_claims; restoring."
            )
            conn.execute("PRAGMA legacy_alter_table = ON")
            conn.execute("ALTER TABLE draft_claims_old RENAME TO draft_claims")
            conn.execute("PRAGMA legacy_alter_table = OFF")
            new_present = True
            # The backup no longer exists under its own name — clear the
            # probe so the branches below cannot reference it.
            old_present = None

        # Journal-silent no-op probe (issue #699 AC2): nothing to attempt.
        if not new_present:
            return

        def _relaxed() -> bool:
            notnull = {
                row[1]: int(row[3])
                for row in conn.execute("PRAGMA table_info(draft_claims)").fetchall()
            }
            return all(
                notnull.get(col) == 0
                for col in ("claim_sha256", "span_start", "span_end")
            )

        if _relaxed():
            if old_present:
                # Migration already applied; a lingering backup is only safe
                # to drop when the canonical table holds every backup id and
                # at least as many rows. Otherwise the backup is
                # authoritative — restore it and re-run the swap on it.
                dest_count = conn.execute(
                    "SELECT COUNT(*) FROM draft_claims"
                ).fetchone()[0]
                backup_count = conn.execute(
                    "SELECT COUNT(*) FROM draft_claims_old"
                ).fetchone()[0]
                missing_ids = conn.execute(
                    "SELECT COUNT(*) FROM (SELECT id FROM draft_claims_old"
                    " EXCEPT SELECT id FROM draft_claims)"
                ).fetchone()[0]
                if dest_count >= backup_count and missing_ids == 0:
                    _preserve_autoincrement_high_water(conn, "draft_claims_old", "draft_claims")
                    conn.execute("DROP TABLE IF EXISTS draft_claims_old")
                    # Journal-silent (issue #699 AC2): stale backup beside a
                    # complete table is routine disposition, not an attempt.
                    return
                logger.warning(
                    "migrate_relax_draft_claims_span_not_null: backup holds "
                    "rows the destination lacks; restoring from "
                    "draft_claims_old."
                )
                conn.execute("DROP TABLE draft_claims")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute("ALTER TABLE draft_claims_old RENAME TO draft_claims")
                conn.execute("PRAGMA legacy_alter_table = OFF")
            else:
                # Journal-silent (issue #699 AC2): migration already applied,
                # nothing attempted.
                return
        elif old_present:
            # Both tables exist and the canonical one still has the old
            # shape: either a stale duplicate from an interrupted run or a
            # failed partial copy. Same parity rule decides which survives.
            dest_count = conn.execute(
                "SELECT COUNT(*) FROM draft_claims"
            ).fetchone()[0]
            backup_count = conn.execute(
                "SELECT COUNT(*) FROM draft_claims_old"
            ).fetchone()[0]
            missing_ids = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM draft_claims_old"
                " EXCEPT SELECT id FROM draft_claims)"
            ).fetchone()[0]
            if dest_count >= backup_count and missing_ids == 0:
                logger.warning(
                    "migrate_relax_draft_claims_span_not_null: detected stale "
                    "draft_claims_old alongside pre-migration draft_claims; "
                    "dropping the stale table before re-running migration."
                )
                _preserve_autoincrement_high_water(conn, "draft_claims_old", "draft_claims")
                conn.execute("DROP TABLE IF EXISTS draft_claims_old")
            else:
                logger.warning(
                    "migrate_relax_draft_claims_span_not_null: detected failed "
                    "partial copy in draft_claims; restoring authoritative "
                    "draft_claims_old."
                )
                conn.execute("DROP TABLE draft_claims")
                conn.execute("PRAGMA legacy_alter_table = ON")
                conn.execute("ALTER TABLE draft_claims_old RENAME TO draft_claims")
                conn.execute("PRAGMA legacy_alter_table = OFF")

        # Real work remains (old-shaped table): journal the attempt start only
        # now (issue #699 AC2) — every no-op path above is journal-silent.
        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        before_count = conn.execute(
            "SELECT COUNT(*) FROM draft_claims"
        ).fetchone()[0]

        # Detach FK validation for the duration of the swap and force legacy
        # ALTER behaviour so draft_claim_sources' FK reference stays
        # textually pointing at the canonical table name.
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("PRAGMA legacy_alter_table = ON")
        # BEGIN sits INSIDE the try (issue #699 AC1) so a lock error at the
        # transaction open is journaled as a terminal failed outcome.
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ALTER TABLE draft_claims RENAME TO draft_claims_old")

            # Same shape as _DRAFT_ROOM_FACTUALITY_DDL's draft_claims — the
            # only change is the three nullable span columns.
            conn.execute(
                """
                CREATE TABLE draft_claims (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    revision_id INTEGER NOT NULL REFERENCES draft_revisions(id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL,
                    claim_text TEXT NOT NULL,
                    claim_sha256 TEXT,
                    span_start INTEGER,
                    span_end INTEGER,
                    claim_type TEXT NOT NULL CHECK (claim_type IN ('factual','quote','opinion')),
                    status TEXT NOT NULL CHECK (status IN (
                        'supported','contradicted','ambiguous','stale','unsupported','opinion'
                    )),
                    severity TEXT NOT NULL CHECK (severity IN ('info','warning','blocker')),
                    rationale TEXT NOT NULL DEFAULT '',
                    retrieval_audit_json TEXT NOT NULL DEFAULT '{}',
                    resolution TEXT NOT NULL DEFAULT 'open' CHECK (resolution IN (
                        'open','resolved_by_revision','accepted','waived'
                    )),
                    resolved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    resolved_at TIMESTAMP,
                    resolution_note TEXT,
                    UNIQUE(revision_id, ordinal)
                )
                """
            )

            conn.execute(
                """
                INSERT INTO draft_claims (
                    id, revision_id, ordinal, claim_text, claim_sha256,
                    span_start, span_end, claim_type, status, severity,
                    rationale, retrieval_audit_json, resolution, resolved_by,
                    resolved_at, resolution_note
                )
                SELECT id, revision_id, ordinal, claim_text, claim_sha256,
                       span_start, span_end, claim_type, status, severity,
                       rationale, retrieval_audit_json, resolution, resolved_by,
                       resolved_at, resolution_note
                FROM draft_claims_old
                """
            )

            # Row-identity parity before dropping the only preserved copy.
            after_count = conn.execute(
                "SELECT COUNT(*) FROM draft_claims"
            ).fetchone()[0]
            if after_count != before_count:
                raise RuntimeError(
                    "migrate_relax_draft_claims_span_not_null: row-count "
                    f"parity failed ({before_count} -> {after_count}). "
                    "draft_claims_old has been preserved."
                )

            _preserve_autoincrement_high_water(conn, "draft_claims_old", "draft_claims")
            conn.execute("DROP TABLE draft_claims_old")
            conn.commit()
        except Exception as exc:
            conn.rollback()
            record_migration_outcome(
                conn, migration_name=_journal, phase="failed", outcome="error",
                detail=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            # Restore both PRAGMAs unconditionally; new connections otherwise
            # inherit legacy_alter_table=ON behaviour.
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")

        # Scoped integrity check (issue #699 AC4 class): the swap rebuilt the
        # draft_claims parent table, so the rows at risk are in its child
        # draft_claim_sources (claim_id REFERENCES draft_claims(id)). PRAGMA
        # foreign_key_check(T) reports only FKs declared BY T, so the child is
        # checked in table-arg form (behind an existence guard); an unrelated
        # pre-existing orphan elsewhere cannot block this migration. Any
        # violation here means the swap produced a broken DB; fail loudly.
        sources_present = conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type='table' AND name='draft_claim_sources'"
        ).fetchone()
        for child in ("draft_claims", "draft_claim_sources"):
            # Issue #699 review (PRR-002): draft_claims re-declares outbound
            # FKs (revision_id, resolved_by) that base's whole-DB check used
            # to cover; the rebuilt table itself stays in the scoped set.
            if child == "draft_claim_sources" and not sources_present:
                continue
            violations = conn.execute(
                f"PRAGMA foreign_key_check({child})"  # fixed literal names
            ).fetchall()
            if violations:
                record_migration_outcome(
                    conn, migration_name=_journal, phase="failed", outcome="error",
                    detail=(
                        f"foreign_key_check({child}) violations: "
                        f"{len(violations)}"
                    ),
                )
                raise RuntimeError(
                    "migrate_relax_draft_claims_span_not_null: "
                    f"foreign_key_check({child}) reported "
                    f"{len(violations)} violation(s) post-swap: {violations[:5]}"
                )

        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok"
        )
    finally:
        conn.close()


def migrate_add_draft_room_promotions(sqlite_path: str) -> None:
    """
    Migration: create the Draft Room promotion provenance table (issue #437,
    SPEC.md sections 3.4, 6.4, 9.3).

    Creates `draft_promotions`, recording that a draft input or revision was
    promoted into a normal vault document (the new `files` row), together
    with every CHECK constraint, foreign key, and index in the specification.
    `file_id` is a plain snapshot column (see `_DRAFT_ROOM_PROMOTIONS_DDL`'s
    comment) — NOT a foreign key on `files(id)` — so deleting the promoted
    document later can never erase the provenance record of the promotion
    that created it.

    An earlier revision of this migration shipped `file_id` as `REFERENCES
    files(id) ON DELETE CASCADE`. SQLite has no `ALTER TABLE ... DROP
    CONSTRAINT`, so `CREATE TABLE IF NOT EXISTS` alone would silently leave
    that old, cascading shape in place on any database that already ran it.
    This function detects that shape via `PRAGMA foreign_key_list` and
    rebuilds the table, copying every existing row across.

    The whole rebuild (rename, index drop, recreate, row copy, old-table
    drop) runs inside one explicit `BEGIN IMMEDIATE` transaction, issuing
    each DDL statement individually via `conn.execute()` rather than
    `conn.executescript()` — SQLite fully supports transactional DDL when
    statements are executed this way, but `executescript()` implicitly
    commits any pending transaction first, which would make the
    `ALTER TABLE RENAME` and index drop permanent before the row copy could
    even run. If any step fails (including a legacy row that violates the
    current schema's CHECK constraint), the whole transaction rolls back
    and the database is left exactly as it was before this call — the old
    FK'd table, still indexed, untouched — so a retry (or, for a genuinely
    unmigratable row, an operator fixing the data first) starts from a
    clean, known state rather than a stranded intermediate one. No
    "resume a partial rebuild" logic is needed because a partial rebuild
    can no longer exist on disk.

    A fresh database, a never-migrated legacy database, and a database that
    already ran the old FK-having shape all converge on the identical
    current schema.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = OFF;")
        table_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'draft_promotions'"
        ).fetchone()
        needs_rebuild = False
        if table_row is not None:
            fk_rows = conn.execute("PRAGMA foreign_key_list(draft_promotions)").fetchall()
            needs_rebuild = any(
                fk_row[2] == "files" and fk_row[3] == "file_id" for fk_row in fk_rows
            )
        if needs_rebuild:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "ALTER TABLE draft_promotions RENAME TO draft_promotions_legacy_fk"
                )
                # SQLite index names are global, not scoped per-table:
                # `ALTER TABLE RENAME` does NOT rename the index bound to it,
                # so `idx_draft_promotions_draft` now belongs to
                # `draft_promotions_legacy_fk`. Left alone, the CREATE INDEX
                # below would silently no-op (the name is still taken), and
                # then dropping `draft_promotions_legacy_fk` would take that
                # index away entirely, leaving the new table with none. Drop
                # it explicitly first so CREATE INDEX actually runs against
                # the new table.
                conn.execute("DROP INDEX IF EXISTS idx_draft_promotions_draft")
                conn.execute(_DRAFT_ROOM_PROMOTIONS_TABLE_DDL)
                conn.execute(_DRAFT_ROOM_PROMOTIONS_INDEX_DDL)
                conn.execute(
                    "INSERT INTO draft_promotions "
                    "(id, draft_id, source_type, source_id, source_sha256, vault_id, "
                    "file_id, filename, promoted_by, created_at) "
                    "SELECT id, draft_id, source_type, source_id, source_sha256, "
                    "vault_id, file_id, filename, promoted_by, created_at "
                    "FROM draft_promotions_legacy_fk"
                )
                _preserve_autoincrement_high_water(conn, "draft_promotions_legacy_fk", "draft_promotions")
                conn.execute("DROP TABLE draft_promotions_legacy_fk")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            conn.execute("PRAGMA foreign_keys = ON;")
            return
        conn.executescript(_DRAFT_ROOM_PROMOTIONS_DDL)
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON;")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def migrate_add_516_draft_reconcile_state(sqlite_path: str) -> None:
    """Migration: add the Draft Room evidence-reconciler state tables (issue
    #516, DRAFT-002/DRAFT-004).

    Creates ``draft_reconcile_cursor`` (the persisted keyset continuation
    cursor for the bounded startup Ready-evidence sweep) and
    ``draft_reconcile_backlog`` (durable continuations for source
    invalidations whose historical evidence pass was truncated by the
    per-source cap). See ``_DRAFT_RECONCILE_STATE_DDL``.

    Executes the exact same constant that is appended to ``SCHEMA`` — so a
    database created by ``init_db`` and a legacy database upgraded by this
    migration converge on an identical schema (repo double-definition
    convention). Every statement is ``CREATE TABLE IF NOT EXISTS``, so repeat
    execution is a no-op and existing data is preserved.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_DRAFT_RECONCILE_STATE_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_multimodal_artifact_tables(sqlite_path: str) -> None:
    """
    Migration: create the multimodal RAG artifact foundation tables (issue #460).

    Creates `document_atoms`, `document_assets`, `ingestion_stage_states`, and
    the durable `artifact_delete_pending` tombstone table, plus the
    `files.active_generation_hash` column that records which source generation is
    currently the authoritative one for a file.

    Executes ``_MULTIMODAL_ARTIFACT_DDL`` — the exact same constant appended to
    ``SCHEMA`` — so a database created by ``init_db`` and a legacy database
    upgraded by this migration converge on an identical schema. Every statement
    is ``CREATE ... IF NOT EXISTS`` and the column add is guarded by
    ``PRAGMA table_info``, so repeat execution is a no-op and existing data is
    preserved.

    Args:
        sqlite_path: Path to the SQLite database file.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        # Add files.active_generation_hash for databases created before this PR.
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(files)").fetchall()
        }
        if "active_generation_hash" not in columns:
            conn.execute(
                "ALTER TABLE files ADD COLUMN active_generation_hash TEXT"
            )
        conn.executescript(_MULTIMODAL_ARTIFACT_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_atom_enrichment_table(sqlite_path: str) -> None:
    """Migration: add the document_atom_enrichments derived table (issue #461).

    Idempotent (``CREATE ... IF NOT EXISTS``); existing data is preserved.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_ENRICHMENT_DERIVED_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_chat_stream_events(sqlite_path: str) -> None:
    """Migration: add the per-turn stream event log (issue #555).

    Creates ``chat_stream_events`` — the replay source for resumable SSE chat
    streams. Executes ``_CHAT_STREAM_EVENTS_DDL`` — the exact same constant
    appended to ``SCHEMA`` — so a database created by ``init_db`` and a legacy
    database upgraded by this migration converge on an identical schema
    (double-definition convention). Purely additive: ``CREATE TABLE IF NOT
    EXISTS``, no existing data touched; rollback is a plain revert (the table
    is simply unused afterward).
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.executescript(_CHAT_STREAM_EVENTS_DDL)
        conn.commit()
    finally:
        conn.close()


def migrate_add_user_onboarding_state(sqlite_path: str) -> None:
    """Migration: add per-user onboarding milestone state (issue #782).

    Creates ``user_onboarding_state`` — one row per user holding the two
    first-run facts no other table records (first citation open, checklist
    dismissal). The other three milestones are derived at read time from
    vaults/files/chat rows, so no backfill exists or is needed.

    Executes ``_USER_ONBOARDING_STATE_DDL`` — the exact same constant appended
    to ``SCHEMA`` — so a database created by ``init_db`` and a legacy database
    upgraded by this migration converge on an identical schema
    (double-definition convention). Purely additive: ``CREATE TABLE IF NOT
    EXISTS``, no existing data touched; rollback is a plain revert.

    Attempts journal to migration_journal start/succeeded/failed, matching the
    migrate_add_document_near_dups peer shape; the journal never raises, and a
    failed migration re-raises after journaling.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_user_onboarding_state"
    try:
        # Journal-silent no-op probe (issue #699 AC2): purely additive DDL —
        # when the table already exists there is nothing to attempt, so a
        # clean boot writes no journal rows.
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='user_onboarding_state'"
        ).fetchone()
        if tbl:
            return
        record_migration_outcome(
            conn, migration_name=_journal, phase="start", outcome="ok"
        )
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(_USER_ONBOARDING_STATE_DDL)
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok"
        )
    except Exception:
        record_migration_outcome(
            conn, migration_name=_journal, phase="failed", outcome="error"
        )
        raise
    finally:
        conn.close()


def migrate_add_service_account_rotation_grace(sqlite_path: str) -> None:
    """Migration: service-account rotation grace columns (issue #724).

    Adds ``previous_key_hash`` / ``previous_key_expires_at`` (nullable) so a
    rotation whose response was never delivered stays recoverable: the
    previous key remains valid until the new key is first used or the grace
    TTL expires. Purely additive ``ALTER TABLE ADD COLUMN`` for legacy
    databases; fresh databases get the columns from ``SCHEMA`` already
    (double-definition convention). Journal-silent no-op when the columns
    already exist, matching the migrate_add_user_onboarding_state peer.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_service_account_rotation_grace"
    try:
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(service_accounts)").fetchall()
        }
        if "previous_key_hash" in cols and "previous_key_expires_at" in cols:
            return
        if "previous_key_hash" not in cols:
            conn.execute(
                "ALTER TABLE service_accounts ADD COLUMN previous_key_hash TEXT"
            )
        if "previous_key_expires_at" not in cols:
            conn.execute(
                "ALTER TABLE service_accounts ADD COLUMN previous_key_expires_at TEXT"
            )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok"
        )
    except Exception:
        record_migration_outcome(
            conn, migration_name=_journal, phase="failed", outcome="error"
        )
        raise
    finally:
        conn.close()


def migrate_add_vault_count_indexes(sqlite_path: str) -> None:
    """Migration: vault_id indexes for the vault counts query (issue #723).

    The counts rewrite in ``_VAULT_WITH_COUNTS_SQL`` uses three correlated
    scalar subqueries on ``files.vault_id`` and ``chat_sessions.vault_id``;
    SQLite auto-indexed the old LEFT JOIN form but never auto-indexes
    correlated subqueries, and fresh installs get no vault_id-leading index
    on those two tables from the base DDL. Purely additive
    ``CREATE INDEX IF NOT EXISTS`` — journal-silent no-op when present,
    matching the migrate_add_user_onboarding_state peer.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_vault_count_indexes"
    try:
        have = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name IN "
                "('idx_files_vault_id', 'idx_chat_sessions_vault_id')"
            ).fetchall()
        }
        if have == {"idx_files_vault_id", "idx_chat_sessions_vault_id"}:
            return
        if "idx_files_vault_id" not in have:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_files_vault_id ON files(vault_id)"
            )
        if "idx_chat_sessions_vault_id" not in have:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_sessions_vault_id "
                "ON chat_sessions(vault_id)"
            )
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok"
        )
    except Exception:
        record_migration_outcome(
            conn, migration_name=_journal, phase="failed", outcome="error"
        )
        raise
    finally:
        conn.close()


# Index name -> DDL for migrate_add_memory_lookup_indexes.
_MEMORY_LOOKUP_INDEXES = {
    "idx_wiki_claim_sources_memory_id": (
        "CREATE INDEX IF NOT EXISTS idx_wiki_claim_sources_memory_id "
        "ON wiki_claim_sources(memory_id)"
    ),
    "idx_document_actions_file_id": (
        "CREATE INDEX IF NOT EXISTS idx_document_actions_file_id "
        "ON document_actions(file_id)"
    ),
    "idx_memories_created_by": (
        "CREATE INDEX IF NOT EXISTS idx_memories_created_by ON memories(created_by)"
    ),
}


def migrate_add_memory_lookup_indexes(sqlite_path: str) -> None:
    """Migration: single-column lookup indexes (PR #1300 review).

    ``wiki_claim_sources(memory_id)`` serves the published-to-wiki check on a
    memory re-scope and the memory delete/edit claim invalidation;
    ``document_actions(file_id)`` the per-file uploader lookup;
    ``memories(created_by)`` the per-user personal-memory delete on user
    deletion. ``idx_memories_created_by`` is not in SCHEMA because a
    pre-#1168 database has no ``created_by`` column when SCHEMA runs (it is
    added by migrate_add_memory_scope). Purely additive ``CREATE INDEX IF
    NOT EXISTS`` — journal-silent no-op when all are present, matching
    migrate_add_vault_count_indexes.
    """
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    conn.isolation_level = None
    _journal = "migrate_add_memory_lookup_indexes"
    try:
        have = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        missing = [name for name in _MEMORY_LOOKUP_INDEXES if name not in have]
        if not missing:
            return
        for name in missing:
            conn.execute(_MEMORY_LOOKUP_INDEXES[name])
        record_migration_outcome(
            conn, migration_name=_journal, phase="succeeded", outcome="ok"
        )
    except Exception:
        record_migration_outcome(
            conn, migration_name=_journal, phase="failed", outcome="error"
        )
        raise
    finally:
        conn.close()


def lookup_service_account(conn, key_hash: str):
    """Shared service-account key lookup with rotation grace (issue #724).

    Single round trip over the primary and the previous (rotation-grace)
    hash: ``WHERE key_hash = ? OR previous_key_hash = ?``. Returns
    ``(row, via_previous)`` where row is ``(id, name, scopes, revoked_at)``
    and via_previous is True when the match was the previous key inside its
    grace window (an expired grace reads as no match). A NEW-key match
    retires the grace columns conditionally (``previous_key_hash IS NOT
    NULL`` guard: no write on the steady-state hot path). Both live
    validators (security.require_service_account and
    deps.get_current_user_or_service_account) resolve through this helper.
    """
    from datetime import datetime as _dt
    from datetime import timezone as _tz

    # Issue #724 review (F-4): under a degraded boot (migrations_ok=False)
    # the rotation-grace columns may not exist; fall back to the pre-grace
    # 4-column shape (treated as no grace) instead of OperationalError-500ing
    # every service-account authentication. (Historically this mirrored the
    # _fetch_user_row_with_pwc no-such-column convention; #798 AC3 removed
    # that convention on the password path, so the two degraded-boot
    # philosophies now deliberately differ — service accounts fail soft
    # here, password users fail fast in deps.py.)
    try:
        row = conn.execute(
            "SELECT id, name, scopes, revoked_at, key_hash, previous_key_hash, "
            "previous_key_expires_at FROM service_accounts "
            "WHERE key_hash = ? OR previous_key_hash = ?",
            (key_hash, key_hash),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such column" not in str(exc).lower():
            raise
        row = conn.execute(
            "SELECT id, name, scopes, revoked_at, key_hash, "
            "NULL AS previous_key_hash, NULL AS previous_key_expires_at "
            "FROM service_accounts WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
    if row is None:
        return None, False
    sa_id, name, scopes, revoked_at, current_hash, prev_hash, prev_expires = row
    if prev_hash is not None and prev_hash == key_hash:
        if prev_expires is None:
            return (sa_id, name, scopes, revoked_at), True
        try:
            grace_end = _dt.fromisoformat(prev_expires)
        except ValueError:
            return None, False
        if grace_end.tzinfo is None:
            grace_end = grace_end.replace(tzinfo=_tz.utc)
        if _dt.now(_tz.utc) > grace_end:
            return None, False
        return (sa_id, name, scopes, revoked_at), True
    if prev_hash is not None:
        conn.execute(
            "UPDATE service_accounts SET previous_key_hash = NULL, "
            "previous_key_expires_at = NULL "
            "WHERE id = ? AND previous_key_hash IS NOT NULL",
            (sa_id,),
        )
        conn.commit()
    return (sa_id, name, scopes, revoked_at), False


def migrate_add_canvas_tables(sqlite_path: str) -> None:
    conn = sqlite3.connect(sqlite_path, timeout=MIGRATION_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.executescript(_CANVAS_DDL)
        conn.commit()
    finally:
        conn.close()
