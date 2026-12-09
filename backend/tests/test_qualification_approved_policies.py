"""Approved extraction-policy qualification overlay (issue #1162 AC2, trace
1161-1162-1163-wiki-compiler-review-queue, check C4).

Frozen arm's-length check authored BEFORE any fix exists. The approved owner
decision (November 18, 2026) splits successful-but-unqualifying compiles from
failures and from substantive output:

- successful extraction with ZERO qualifying deterministic items and ZERO
  enabled-curator output derives NO wiki page, NO wiki-page file association
  and NO document-sourced KMS entry, while ``files.parsed_text`` survives
  unchanged (the suppression test below; RED at base, GREEN after the fix —
  the base tree always materializes one page, one association and one entry
  for ordinary prose);
- substantive deterministic extraction still materializes a page plus its
  file association (companion, green at both ends);
- an enabled curator reporting accepted output still materializes a page
  (companion, green at both ends);
- a genuine compile failure path stays a failure, never a silent skip
  (companion, green at both ends).
"""

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import settings
from app.models.database import run_migrations
from app.services.kms_compile_processor import KMSCompileProcessor
from app.services.kms_store import KMSStore
from app.services.wiki_compiler import (
    WikiCompiler,
    extract_entities_from_text,
)
from app.services.wiki_store import WikiStore

# Ordinary prose: no acronyms ("X stands for Y"), no ALL-CAPS-org role claims
# ("Person is the ORG Role"), no possessive-org or pronoun-role patterns. The
# deterministic extractor returns an empty result for it (asserted in the
# suppression test so the premise cannot silently drift).
PLAIN_WEATHER_TEXT = (
    "The morning began overcast and mild across the valley. "
    "A light rain fell through the middle of the day and gathered into "
    "small puddles along the garden path. "
    "By early evening the clouds had begun to break and a quiet sunset "
    "settled over the fields."
)

# Substantive deterministic text: one ALL-CAPS-org role claim.
ROLE_CLAIM_TEXT = "Alice Smith is the AFOMIS Director."

VAULT_ID = 1
FILE_ID = 1


class TestQualificationApprovedPolicies(unittest.TestCase):
    """Hermetic overlay: temp DB + run_migrations, one vault, one file row."""

    def setUp(self):
        self._td = tempfile.mkdtemp()
        db_path = str(Path(self._td) / "test.db")
        run_migrations(db_path)
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "INSERT OR IGNORE INTO vaults (id, name) VALUES (1, 'Test')"
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO files "
            "(id, vault_id, file_path, file_name, file_size, status, parsed_text) "
            "VALUES (1, 1, '/tmp/weather.txt', 'weather.txt', 100, 'indexed', ?)",
            (PLAIN_WEATHER_TEXT,),
        )
        self.conn.commit()
        self.store = WikiStore(self.conn)
        self.compiler = WikiCompiler(self.conn, self.store)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self._td, ignore_errors=True)

    # -- helpers ----------------------------------------------------------

    def _derived_counts(self):
        pages = self.conn.execute(
            "SELECT COUNT(*) AS n FROM wiki_pages WHERE vault_id = ?",
            (VAULT_ID,),
        ).fetchone()["n"]
        associations = self.conn.execute(
            "SELECT COUNT(*) AS n FROM wiki_page_files "
            "WHERE vault_id = ? AND file_id = ?",
            (VAULT_ID, FILE_ID),
        ).fetchone()["n"]
        kms_document_entries = self.conn.execute(
            "SELECT COUNT(*) AS n FROM kms_entries "
            "WHERE vault_id = ? AND source_type = 'document'",
            (VAULT_ID,),
        ).fetchone()["n"]
        return pages, associations, kms_document_entries

    def _parsed_text(self):
        row = self.conn.execute(
            "SELECT parsed_text FROM files WHERE id = ?", (FILE_ID,)
        ).fetchone()
        return dict(row)["parsed_text"]

    def _probe_summary(self):
        pages, associations, entries = self._derived_counts()
        return (
            "approved-policy probe: derived=(wiki_pages=%d, associations=%d, "
            "kms_document_entries=%d) expected=(0,0,0)"
            % (pages, associations, entries)
        )

    # -- the frozen DISCRIMINATING case (#1162 AC2) -----------------------

    def test_successful_empty_extraction_derives_no_records(self):
        """Zero qualifying output: no page, no association, no KMS document
        entry, and files.parsed_text unchanged. RED at base, GREEN after the
        approved suppression policy lands."""
        # Premise guard: the probe text must yield an empty extraction, or
        # this check would be measuring the wrong thing.
        extraction = extract_entities_from_text(PLAIN_WEATHER_TEXT)
        self.assertEqual(extraction.acronyms, [])
        self.assertEqual(extraction.role_claims, [])
        self.assertEqual(extraction.persons, [])

        original_parsed_text = self._parsed_text()
        self.assertEqual(original_parsed_text, PLAIN_WEATHER_TEXT)

        with patch.object(settings, "wiki_llm_curator_enabled", False):
            self.assertFalse(
                settings.wiki_llm_curator_enabled,
                "approved-policy probe: curator must be disabled for the "
                "zero-qualifying-output scenario",
            )
            # Wiki ingest compile, exactly as the ingest enqueue drives it
            # (file_id in input_json, no inline text -> durable parsed_text).
            self.compiler.compile_ingest_job(
                vault_id=VAULT_ID,
                input_json={"file_id": FILE_ID, "vault_id": VAULT_ID},
            )
            # KMS document compile: the per-file path the KMS worker
            # dispatches for an ingest job.
            kms_store = KMSStore(self.conn)
            KMSCompileProcessor._compile_file(
                self.conn, kms_store, VAULT_ID, FILE_ID
            )

        summary = self._probe_summary()
        print(summary)
        pages, associations, entries = self._derived_counts()
        self.assertEqual(pages, 0, summary)
        self.assertEqual(associations, 0, summary)
        self.assertEqual(entries, 0, summary)
        self.assertEqual(
            self._parsed_text(),
            PLAIN_WEATHER_TEXT,
            summary + " — raw source (files.parsed_text) must survive "
            "unchanged when derived records are suppressed",
        )

    # -- mandated companion cases (#1162 issue body) -----------------------

    def test_curator_substantive_output_still_materializes(self):
        """An enabled curator reporting accepted output is substantive: the
        compile must still materialize a wiki page for the file."""
        curator_summary = {
            "errors": [],
            "accepted": 1,
            "rejected": 0,
            "lint": 0,
            "calls": 1,
            "input_chars": len(PLAIN_WEATHER_TEXT),
        }
        with patch.object(
            settings, "wiki_llm_curator_enabled", True
        ), patch.object(
            WikiCompiler,
            "_maybe_run_curator",
            return_value=curator_summary,
        ):
            self.compiler.compile_ingest_job(
                vault_id=VAULT_ID,
                input_json={"file_id": FILE_ID, "vault_id": VAULT_ID},
            )
        pages, associations, _ = self._derived_counts()
        self.assertGreaterEqual(
            pages,
            1,
            "curator-substantive output must materialize a wiki page "
            "(approved-policy probe companion)",
        )
        self.assertGreaterEqual(
            associations,
            1,
            "curator-substantive output must materialize the file "
            "association (approved-policy probe companion)",
        )

    def test_extractor_failure_remains_a_failure(self):
        """A genuine compile failure (file row missing) must raise, not
        silently skip: suppression is only for successful zero-qualifying
        extraction."""
        with patch.object(settings, "wiki_llm_curator_enabled", False):
            with self.assertRaises(ValueError) as ctx:
                self.compiler.compile_ingest_job(
                    vault_id=VAULT_ID,
                    input_json={"file_id": 999, "vault_id": VAULT_ID},
                )
        self.assertIn(
            "not found",
            str(ctx.exception),
            "approved-policy probe companion: the failure path must keep "
            "raising its diagnostic error",
        )

    def test_substantive_deterministic_extraction_still_materializes(self):
        """Qualifying deterministic extraction still materializes a page plus
        its file association."""
        self.conn.execute(
            "UPDATE files SET parsed_text = ? WHERE id = ?",
            (ROLE_CLAIM_TEXT, FILE_ID),
        )
        self.conn.commit()
        extraction = extract_entities_from_text(ROLE_CLAIM_TEXT)
        self.assertGreaterEqual(
            len(extraction.role_claims),
            1,
            "approved-policy probe companion: the role-claim text must "
            "yield deterministic extraction",
        )
        with patch.object(settings, "wiki_llm_curator_enabled", False):
            self.compiler.compile_ingest_job(
                vault_id=VAULT_ID,
                input_json={"file_id": FILE_ID, "vault_id": VAULT_ID},
            )
        pages, associations, _ = self._derived_counts()
        self.assertGreaterEqual(
            pages,
            1,
            "substantive deterministic extraction must materialize a wiki "
            "page (approved-policy probe companion)",
        )
        self.assertGreaterEqual(
            associations,
            1,
            "substantive deterministic extraction must materialize the file "
            "association (approved-policy probe companion)",
        )


# ---------------------------------------------------------------------------
# Issue #1168 AC4 — the approved vault-deletion memory policy.
#
# Maintainer decision, November 18, 2026 (binding; supersedes the PR #1013
# reassign-to-global policy): a confirmed vault deletion DELETES the memories
# scoped to that vault, including migrated Vault memories, and PRESERVES
# Personal memories (a personal memory carrying the vault is detached:
# vault_id set to NULL), already-global memories and other-vault memories.
# Base behaviour (RED): HTTP 200 with every memory of the vault kept and
# re-labelled global (vault_id NULL), so the exact post-delete row set below
# fails.
# ---------------------------------------------------------------------------

POLICY_TARGET = 10
POLICY_OTHER = 20
AUTHOR_A = 3
AUTHOR_B = 4

# id -> (content, vault_id, scope, created_by) for rows written through the
# current schema; MIGRATED_VAULT_MEMORY is written in the pre-migration shape.
TARGET_VAULT_MEMORY = 101
MIGRATED_VAULT_MEMORY = 102
PERSONAL_IN_TARGET = 103
GLOBAL_MEMORY = 104
OTHER_VAULT_MEMORY = 105
PERSONAL_IN_OTHER = 106
PERSONAL_NO_VAULT = 107
_CURRENT_ROWS = {
    TARGET_VAULT_MEMORY: ("orbit target vault note", POLICY_TARGET, "vault", AUTHOR_A),
    PERSONAL_IN_TARGET: ("orbit personal target note", POLICY_TARGET, "personal", AUTHOR_A),
    GLOBAL_MEMORY: ("orbit global note", None, "global", AUTHOR_A),
    OTHER_VAULT_MEMORY: ("orbit other vault note", POLICY_OTHER, "vault", AUTHOR_B),
    PERSONAL_IN_OTHER: ("orbit personal other note", POLICY_OTHER, "personal", AUTHOR_B),
    PERSONAL_NO_VAULT: ("orbit personal anywhere note", None, "personal", AUTHOR_B),
}

# The exact rows that must exist after the confirmed deletion of
# POLICY_TARGET: (id, scope, vault_id).
_EXPECTED_AFTER_DELETE = {
    (PERSONAL_IN_TARGET, "personal", None),
    (GLOBAL_MEMORY, "global", None),
    (OTHER_VAULT_MEMORY, "vault", POLICY_OTHER),
    (PERSONAL_IN_OTHER, "personal", POLICY_OTHER),
    (PERSONAL_NO_VAULT, "personal", None),
}
_EXPECTED_BEFORE_DELETE = _EXPECTED_AFTER_DELETE - {
    (PERSONAL_IN_TARGET, "personal", None)
} | {
    (TARGET_VAULT_MEMORY, "vault", POLICY_TARGET),
    (MIGRATED_VAULT_MEMORY, "vault", POLICY_TARGET),
    (PERSONAL_IN_TARGET, "personal", POLICY_TARGET),
}


class TestVaultDeletionMemoryPolicy(unittest.TestCase):
    """Route-level overlay: real DELETE /api/vaults/{id} on a migrated DB."""

    def setUp(self):
        from unittest.mock import AsyncMock, MagicMock

        from _db_pool import SimpleConnectionPool
        from fastapi.testclient import TestClient

        from app.api.deps import get_current_active_user, get_db, get_vector_store
        from app.main import app

        self._app = app
        self._deps = (get_db, get_vector_store, get_current_active_user)
        self._td = tempfile.mkdtemp()
        self._saved_data_dir = settings.data_dir
        settings.data_dir = Path(self._td)
        self.db_path = str(Path(self._td) / "policy.db")
        self._build_db()

        self.pool = SimpleConnectionPool(self.db_path)

        def override_get_db():
            conn = self.pool.get_connection()
            try:
                yield conn
            finally:
                self.pool.release_connection(conn)

        self.vector_store = MagicMock()
        self.vector_store.delete_by_vault = AsyncMock(return_value=0)
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_vector_store] = lambda: self.vector_store
        app.dependency_overrides[get_current_active_user] = lambda: {
            "id": 1,
            "username": "root",
            "full_name": "Root",
            "role": "superadmin",
            "is_active": True,
            "must_change_password": False,
        }
        self.client = TestClient(app)

    def tearDown(self):
        for dep in self._deps:
            self._app.dependency_overrides.pop(dep, None)
        self.pool.close_all()
        settings.data_dir = self._saved_data_dir
        shutil.rmtree(self._td, ignore_errors=True)

    def _build_db(self):
        """Current schema, then the migrated row written in the pre-#1168
        shape and upgraded by the real boot migration."""
        run_migrations(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            for uid, name in ((1, "root"), (AUTHOR_A, "alice"), (AUTHOR_B, "bob")):
                conn.execute(
                    "INSERT OR IGNORE INTO users (id, username, hashed_password, role, is_active) "
                    "VALUES (?, ?, 'x', ?, 1)",
                    (uid, name, "superadmin" if uid == 1 else "member"),
                )
            conn.execute(
                "INSERT INTO vaults (id, name, description) VALUES (?, 'Target', '')",
                (POLICY_TARGET,),
            )
            conn.execute(
                "INSERT INTO vaults (id, name, description) VALUES (?, 'Other', '')",
                (POLICY_OTHER,),
            )
            # Pre-migration shape: drop the #1168 columns, write the legacy
            # row, and let run_migrations upgrade it (scope -> 'vault').
            # A pre-#1168 database has no created_by index (PR #1300 adds one).
            conn.execute("DROP INDEX IF EXISTS idx_memories_created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN scope")
            conn.execute(
                "INSERT INTO memories (id, content, vault_id) VALUES (?, ?, ?)",
                (MIGRATED_VAULT_MEMORY, "orbit migrated vault note", POLICY_TARGET),
            )
            conn.commit()
        finally:
            conn.close()
        run_migrations(self.db_path)
        # Rows written after the upgrade, through the current schema.
        conn = sqlite3.connect(self.db_path)
        try:
            for mem_id, (content, vault_id, scope, author) in _CURRENT_ROWS.items():
                conn.execute(
                    "INSERT INTO memories (id, content, vault_id, scope, created_by) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (mem_id, content, vault_id, scope, author),
                )
            conn.commit()
        finally:
            conn.close()

    def _row_set(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return {
                (r[0], r[1], r[2])
                for r in conn.execute("SELECT id, scope, vault_id FROM memories")
            }
        finally:
            conn.close()

    def _vault_exists(self, vault_id):
        conn = sqlite3.connect(self.db_path)
        try:
            return (
                conn.execute("SELECT 1 FROM vaults WHERE id = ?", (vault_id,)).fetchone()
                is not None
            )
        finally:
            conn.close()

    def test_confirmed_vault_deletion_applies_approved_memory_policy(self):
        # Premise: the legacy row was migrated as a Vault memory.
        self.assertEqual(self._row_set(), _EXPECTED_BEFORE_DELETE)

        resp = self.client.delete(f"/api/vaults/{POLICY_TARGET}")
        self.assertEqual(resp.status_code, 200, resp.text)

        after = self._row_set()
        print(f"approved-policy probe (#1168 AC4): post-delete rows={sorted(after, key=str)}")
        self.assertEqual(after, _EXPECTED_AFTER_DELETE)
        self.assertFalse(self._vault_exists(POLICY_TARGET))
        # Deleted memories are gone from the lexical index too (no orphaned
        # FTS rows that retrieval could still join).
        conn = sqlite3.connect(self.db_path)
        try:
            fts_ids = {
                r[0]
                for r in conn.execute(
                    "SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'orbit*'"
                )
            }
        finally:
            conn.close()
        self.assertEqual(fts_ids, {row[0] for row in _EXPECTED_AFTER_DELETE})

        # Retrieval control: the preserved, detached personal memory still
        # answers for its author (now in every vault) and nobody else; the
        # global memory still answers for admins; the deleted ones answer
        # for no one.
        from app.services.memory_store import MemoryStore

        store = MemoryStore(self.pool)
        author_hits = {
            r.id
            for r in store.search_memories(
                "orbit", limit=20, vault_id=POLICY_OTHER, user_id=AUTHOR_A
            )
        }
        self.assertEqual(author_hits, {PERSONAL_IN_TARGET, OTHER_VAULT_MEMORY})
        other_hits = {
            r.id
            for r in store.search_memories(
                "orbit", limit=20, vault_id=POLICY_OTHER, user_id=AUTHOR_B
            )
        }
        self.assertEqual(
            other_hits, {OTHER_VAULT_MEMORY, PERSONAL_IN_OTHER, PERSONAL_NO_VAULT}
        )
        admin_hits = {
            r.id
            for r in store.search_memories(
                "orbit", limit=20, vault_id=None, include_global=True, user_id=1
            )
        }
        self.assertEqual(admin_hits, {GLOBAL_MEMORY, OTHER_VAULT_MEMORY})

        # Retry control: a repeated delete is a 404 and changes nothing.
        resp = self.client.delete(f"/api/vaults/{POLICY_TARGET}")
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(self._row_set(), _EXPECTED_AFTER_DELETE)

    def test_failed_deletion_transaction_leaves_every_memory_intact(self):
        """Rollback control: a failure inside the deletion transaction (after
        the memory statements ran) rolls the memory policy back with it."""
        from unittest.mock import patch as _patch

        from app.api.routes import vaults as vaults_module

        before = self._row_set()
        self.assertEqual(before, _EXPECTED_BEFORE_DELETE)
        failing = dict(vaults_module._VAULT_SCOPED_CLEANUP_SQL)
        failing["zz_injected_failure"] = (
            "DELETE FROM table_that_does_not_exist WHERE vault_id = ?"
        )
        with _patch.object(vaults_module, "_VAULT_SCOPED_CLEANUP_SQL", failing):
            resp = self.client.delete(f"/api/vaults/{POLICY_TARGET}")
        self.assertEqual(resp.status_code, 500, resp.text)
        self.assertEqual(self._row_set(), before)
        self.assertTrue(self._vault_exists(POLICY_TARGET))

        # The same deletion, retried without the fault, applies the policy.
        resp = self.client.delete(f"/api/vaults/{POLICY_TARGET}")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._row_set(), _EXPECTED_AFTER_DELETE)

    def test_vault_memory_counts_preview_matches_persisted_delete(self):
        """#1160 AC5 parity: the counts the vault API reports before DELETE
        equal the memories the DELETE actually removes and preserves."""
        resp = self.client.get(f"/api/vaults/{POLICY_TARGET}")
        self.assertEqual(resp.status_code, 200, resp.text)
        preview = resp.json()
        listed = [
            v for v in self.client.get("/api/vaults").json()["vaults"]
            if v["id"] == POLICY_TARGET
        ]
        self.assertEqual(len(listed), 1)
        for field in ("memory_count", "vault_memory_count", "personal_memory_count"):
            self.assertEqual(listed[0][field], preview[field], field)
        self.assertEqual(preview["memory_count"], 3)
        self.assertEqual(
            preview["vault_memory_count"] + preview["personal_memory_count"],
            preview["memory_count"],
        )

        before = {row[0]: row for row in self._row_set()}
        resp = self.client.delete(f"/api/vaults/{POLICY_TARGET}")
        self.assertEqual(resp.status_code, 200, resp.text)
        after = {row[0]: row for row in self._row_set()}

        deleted = set(before) - set(after)
        detached = {
            mem_id
            for mem_id, row in after.items()
            if before[mem_id][2] == POLICY_TARGET and row[2] is None
        }
        self.assertEqual(deleted, {TARGET_VAULT_MEMORY, MIGRATED_VAULT_MEMORY})
        self.assertEqual(detached, {PERSONAL_IN_TARGET})
        self.assertEqual(preview["vault_memory_count"], len(deleted))
        self.assertEqual(preview["personal_memory_count"], len(detached))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
