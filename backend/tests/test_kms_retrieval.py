"""Tests for KMSRetrievalService (Phase 2 RAG integration).

Verifies vault scoping, archived-status exclusion, kms_enabled gating, FTS
matching against title/body, and KMSEvidence labelling/serialization.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from queue import Empty, Queue

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import settings
from app.models.database import init_db, run_migrations
from app.services.fts_query import FTS_CANDIDATE_CAP
from app.services.kms_retrieval import (
    KMSEvidence,
    KMSRetrievalService,
    build_kms_fts_query,
)
from app.services.kms_store import KMSStore


class _Pool:
    """Minimal connection pool exposing get_connection/release_connection."""

    def __init__(self, db_path):
        self.db_path = db_path
        self._q = Queue(maxsize=5)

    def get_connection(self):
        try:
            return self._q.get_nowait()
        except Empty:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            return conn

    def release_connection(self, conn):
        try:
            self._q.put_nowait(conn)
        except Exception:
            conn.close()

    def close_all(self):
        while True:
            try:
                self._q.get_nowait().close()
            except Empty:
                break


class TestKMSRetrieval(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._db = str(Path(self._tmp) / "app.db")
        init_db(self._db)
        run_migrations(self._db)
        self._pool = _Pool(self._db)
        self.service = KMSRetrievalService(pool=self._pool)
        self._kms_enabled_original = settings.kms_enabled
        settings.kms_enabled = True
        # Seed a vault and entries.
        conn = sqlite3.connect(self._db)
        try:
            # High IDs avoid conflicting with the Default vault auto-inserted by migrations.
            conn.execute("INSERT INTO vaults (id, name) VALUES (100, 'V1')")
            conn.execute("INSERT INTO vaults (id, name) VALUES (200, 'V2')")
            self._insert(conn, 100, "Onboarding Guide", "How to set up zlorptanium access.", "published")
            self._insert(conn, 100, "Archived Note", "Old zlorptanium info.", "archived")
            self._insert(conn, 100, "Draft Note", "Draft zlorptanium details.", "draft")
            self._insert(conn, 200, "Other Vault", "Different zlorptanium entry.", "published")
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        settings.kms_enabled = self._kms_enabled_original
        self._pool.close_all()
        import shutil

        shutil.rmtree(self._tmp, ignore_errors=True)

    def _insert(self, conn, vault_id, title, body, status):
        conn.execute(
            "INSERT INTO kms_entries (vault_id, slug, title, body, summary, tags_json, "
            "source_type, status) VALUES (?, ?, ?, ?, '', '[]', 'manual', ?)",
            (vault_id, title.lower().replace(" ", "-"), title, body, status),
        )

    def test_returns_published_and_draft_excludes_archived(self):
        results = self.service.retrieve("zlorptanium", vault_id=100)
        titles = {r.title for r in results}
        self.assertIn("Onboarding Guide", titles)
        self.assertIn("Draft Note", titles)
        self.assertNotIn("Archived Note", titles)
        # Cross-vault entry must not leak.
        self.assertNotIn("Other Vault", titles)

    def test_labels_assigned_sequentially(self):
        results = self.service.retrieve("zlorptanium", vault_id=100)
        self.assertTrue(results)
        self.assertEqual(results[0].label_placeholder, "K1")
        for i, r in enumerate(results, 1):
            self.assertEqual(r.label_placeholder, f"K{i}")
            self.assertIsInstance(r, KMSEvidence)

    def test_vault_none_returns_empty(self):
        self.assertEqual(self.service.retrieve("zlorptanium", vault_id=None), [])

    def test_disabled_returns_empty(self):
        settings.kms_enabled = False
        self.assertEqual(self.service.retrieve("zlorptanium", vault_id=100), [])

    def test_no_match_returns_empty(self):
        self.assertEqual(self.service.retrieve("nonexistentterm", vault_id=100), [])

    def test_empty_query_returns_empty(self):
        self.assertEqual(self.service.retrieve("!!! ???", vault_id=100), [])

    def test_store_search_candidate_cap_is_vault_scoped(self):
        conn = sqlite3.connect(self._db)
        try:
            conn.execute(
                "INSERT INTO vaults (id, name) VALUES (300, ?)", ("Crowded Vault",)
            )
            conn.executemany(
                "INSERT INTO kms_entries "
                "(vault_id, slug, title, body, summary, tags_json, source_type, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        300,
                        "crowded-" + str(i),
                        "Crowded " + str(i),
                        "vaultstarve " * 12,
                        "",
                        "[]",
                        "manual",
                        "published",
                    )
                    for i in range(FTS_CANDIDATE_CAP + 1)
                ],
            )
            conn.commit()
            store = KMSStore(conn)
            target = store.create_entry(
                vault_id=100,
                title="Vault-local target",
                body="vaultstarve",
                status="published",
            )
            results = store.list_entries(100, search="vaultstarve")
            self.assertEqual([entry.id for entry in results], [target.id])
            self.assertEqual(store.count_entries(100, search="vaultstarve"), 1)
        finally:
            conn.close()

    def test_quorum_uses_shorter_prefix_with_an_independent_term(self):
        conn = sqlite3.connect(self._db)
        try:
            self._insert(conn, 100, "Auth guide", "Service token setup.", "published")
            conn.commit()
        finally:
            conn.close()
        results = self.service.retrieve("auth authentication token", vault_id=100)
        self.assertEqual([result.title for result in results], ["Auth guide"])

    def test_quorum_rejects_equivalent_prefixes_and_one_term(self):
        conn = sqlite3.connect(self._db)
        try:
            self._insert(conn, 100, "Care guide", "General advice.", "published")
            self._insert(conn, 100, "Cafe guide", "General advice.", "published")
            conn.commit()
        finally:
            conn.close()
        for query in ("car care engine", "cafe café unicorn"):
            self.assertEqual(self.service.retrieve(query, vault_id=100), [])

    def test_embedded_acronym_remains_a_store_constraint(self):
        conn = sqlite3.connect(self._db)
        try:
            self._insert(conn, 100, "IT security", "Network details.", "published")
            self._insert(conn, 100, "Physical security", "Door details.", "published")
            conn.commit()
            rows = KMSStore(conn).list_entries(100, search="IT security")
            self.assertEqual([row.title for row in rows], ["IT security"])
        finally:
            conn.close()
        results = self.service.retrieve("IT security", vault_id=100)
        self.assertEqual([result.title for result in results], ["IT security"])

    def test_to_dict_shape(self):
        results = self.service.retrieve("zlorptanium", vault_id=100)
        d = results[0].to_dict()
        for key in ("kms_label", "entry_id", "title", "excerpt", "score", "score_type"):
            self.assertIn(key, d)


class TestBuildKmsFtsQuery(unittest.TestCase):
    def test_strips_punctuation_and_prefixes(self):
        self.assertEqual(build_kms_fts_query("Quarterly-Report!"), "quarterly* report*")

    def test_empty_on_no_tokens(self):
        self.assertEqual(build_kms_fts_query("!!! ???"), "")

    # ── Adversarial / FTS5 injection tests ──────────────────────────────────

    def test_sql_injection_neutralized(self):
        self.assertEqual(
            build_kms_fts_query("'; DROP TABLE kms_entries; --"),
            "drop* table* kms_entries*",
        )

    def test_fts5_boolean_and_neutralized(self):
        self.assertEqual(
            build_kms_fts_query("python AND java"),
            "python* java*",
        )

    def test_fts5_boolean_or_neutralized(self):
        self.assertEqual(
            build_kms_fts_query("python OR java"),
            "python* java*",
        )

    def test_fts5_boolean_not_neutralized(self):
        self.assertEqual(
            build_kms_fts_query("python NOT java"),
            "python* java*",
        )

    def test_fts5_near_neutralized(self):
        self.assertEqual(
            build_kms_fts_query("python NEAR java"),
            "python* near* java*",
        )

    def test_kms_stopwords_are_removed_before_token_cap(self):
        self.assertEqual(
            build_kms_fts_query(
                "what is the and of to in about a an Meridian TLS certificate rotation interval procedure"
            ),
            "meridian* tls* certificate* rotation* interval* procedure*",
        )

    def test_kms_acronyms_and_single_letter_content_remain_searchable(self):
        self.assertEqual(build_kms_fts_query("AT&T"), "at* t*")
        self.assertEqual(build_kms_fts_query("IT"), "it*")
        self.assertEqual(build_kms_fts_query("US"), "us*")
        self.assertEqual(build_kms_fts_query("x"), "x*")
        self.assertEqual(build_kms_fts_query("AND OR NOT"), "")
        self.assertEqual(build_kms_fts_query("WHO IS IT?"), "")
        self.assertEqual(build_kms_fts_query("THE"), "")

    def test_column_qualifier_stripped(self):
        self.assertEqual(
            build_kms_fts_query("title:secret"),
            "title* secret*",
        )

    def test_phrase_query_stripped(self):
        self.assertEqual(
            build_kms_fts_query('"exact phrase"'),
            "exact* phrase*",
        )

    def test_parentheses_stripped(self):
        self.assertEqual(
            build_kms_fts_query("(python OR java)"),
            "python* java*",
        )

    def test_wildcard_abuse_stripped(self):
        # Extra asterisks beyond the one the function adds are stripped by regex
        self.assertEqual(build_kms_fts_query("pyth**"), "pyth*")

    def test_underscore_preserved(self):
        self.assertEqual(build_kms_fts_query("my_field"), "my_field*")

    def test_token_limit_enforced(self):
        input_many = " ".join([f"word{i}" for i in range(15)])
        result = build_kms_fts_query(input_many)
        tokens = result.split()
        self.assertEqual(len(tokens), 8)
        for t in tokens:
            self.assertTrue(t.endswith("*"))

    def test_no_fts5_special_chars_in_output(self):
        import re
        injection_inputs = [
            "'; DROP TABLE kms_entries; --",
            "python AND java",
            "python OR java",
            "python NOT java",
            "python NEAR java",
            "title:secret",
            '"exact phrase"',
            "(python OR java)",
            "pyth**",
        ]
        safe_pattern = re.compile(r"^[a-z0-9_* ]+$")
        for inp in injection_inputs:
            result = build_kms_fts_query(inp)
            self.assertRegex(result, safe_pattern,
                f"Output '{result}' from input '{inp}' contains forbidden characters")


if __name__ == "__main__":
    unittest.main()
