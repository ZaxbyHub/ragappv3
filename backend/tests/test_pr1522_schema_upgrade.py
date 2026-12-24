"""Issue #1500 token survives later canonical files-table rebuilds."""

import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.models.database import (
    init_db,
    migrate_add_files_extraction_diagnostics,
    migrate_add_files_status_cancelled,
    migrate_widen_files_status,
    run_migrations,
)


def _legacy_files_ddl() -> str:
    """Pre-#513 files shape with the newer nullable ingest token present."""
    return """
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
        status TEXT DEFAULT 'pending' CHECK (
            status IN ('pending', 'processing', 'indexed', 'error')
        ),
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


class TestPr1522SchemaUpgrade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pr1522_schema_upgrade_")
        self.db = os.path.join(self.tmp, "app.db")
        init_db(self.db)
        run_migrations(self.db)

    def _regress_to_legacy_shape(self, *, with_token=True):
        conn = sqlite3.connect(self.db)
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            for trigger in (
                "files_search_fts_insert",
                "files_search_fts_delete",
                "files_search_fts_update",
                "files_content_fts_insert",
                "files_content_fts_delete",
                "files_content_fts_update",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.execute("DROP TABLE files")
            ddl = _legacy_files_ddl()
            if not with_token:
                ddl = ddl.replace("        vector_ingest_token TEXT,\n", "")
            conn.execute(ddl)
            conn.execute(
                "INSERT INTO files (vault_id, file_path, file_name, file_size, status) "
                "VALUES (1, 'a', 'a', 1, 'processing')"
            )
            if with_token:
                conn.execute(
                    "UPDATE files SET vector_ingest_token = ?",
                    ("token-kept-through-rebuilds",),
                )
            conn.execute("COMMIT")
        finally:
            conn.close()

    def tearDown(self):
        try:
            os.remove(self.db)
        except OSError:
            pass
        try:
            os.rmdir(self.tmp)
        except OSError:
            pass

    def test_fresh_schema_has_nullable_token(self):
        conn = sqlite3.connect(self.db)
        try:
            columns = {
                row[1]: row for row in conn.execute("PRAGMA table_info(files)")
            }
            self.assertIn("vector_ingest_token", columns)
            self.assertEqual(columns["vector_ingest_token"][3], 0)
        finally:
            conn.close()

    def test_token_survives_both_files_rebuilds_and_repeat_upgrade(self):
        self._regress_to_legacy_shape()
        # Both functions perform real table rebuilds for this legacy CHECK.
        migrate_widen_files_status(self.db)
        self._assert_token("token-kept-through-rebuilds")

        # This migration is ordered between the two status rebuilds in the
        # normal migration sequence and restores the current canonical shape.
        migrate_add_files_extraction_diagnostics(self.db)
        migrate_add_files_status_cancelled(self.db)
        self._assert_token("token-kept-through-rebuilds")

        # Re-running completed upgrades is a no-op and keeps the owner token.
        migrate_widen_files_status(self.db)
        migrate_add_files_extraction_diagnostics(self.db)
        migrate_add_files_status_cancelled(self.db)
        self._assert_token("token-kept-through-rebuilds")

        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "INSERT INTO files (vault_id, file_path, file_name, file_size) "
                "VALUES (1, 'b', 'b', 1)"
            )
            conn.commit()
            token = conn.execute(
                "SELECT vector_ingest_token FROM files WHERE file_name = 'b'"
            ).fetchone()[0]
            self.assertIsNone(token, "legacy/no-token rows must remain valid")
        finally:
            conn.close()

    def test_legacy_schema_without_token_upgrades(self):
        self._regress_to_legacy_shape(with_token=False)
        migrate_widen_files_status(self.db)
        self._assert_token(None)
        migrate_add_files_extraction_diagnostics(self.db)
        migrate_add_files_status_cancelled(self.db)
        self._assert_token(None)

    def _assert_token(self, expected):
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                "SELECT vector_ingest_token FROM files WHERE file_name = 'a'"
            ).fetchone()
            self.assertEqual(row, (expected,))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
