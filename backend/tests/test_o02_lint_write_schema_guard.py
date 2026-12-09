"""Behavioral contract for writing lint findings on a legacy schema (issue #948 AC1)."""

import sqlite3
from pathlib import Path

import pytest

from app.models.database import run_migrations
from app.services import wiki_store as wiki_store_module
from app.services.wiki_store import WikiStore


def _connection(db_path: Path) -> sqlite3.Connection:
    run_migrations(str(db_path))
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "INSERT INTO files "
        "(id, vault_id, file_path, file_name, file_size, status) "
        "VALUES (1, 1, '/tmp/test.txt', 'test.txt', 100, 'indexed')"
    )
    conn.commit()
    return conn


def test_legacy_lint_schema_error_preserves_caller_transaction(tmp_path):
    conn = _connection(tmp_path / "legacy.db")
    try:
        store = WikiStore(conn)
        claim = store.create_claim(
            vault_id=1,
            claim_text="A sole sourced claim",
            source_type="document",
        )
        store.attach_source(
            claim_id=claim.id,
            source_kind="document",
            file_id=1,
            source_label="file:1",
            confidence=0.9,
        )
        conn.commit()

        # Reproduce a pre-#791 database after the application is already
        # serving it with migrations unavailable or incomplete.
        conn.execute("ALTER TABLE wiki_lint_findings DROP COLUMN origin")
        conn.commit()

        # The caller's transaction already contains a write when the helper
        # discovers the incompatible schema. The caller retains control and
        # rolls that transaction back after catching the named error.
        conn.execute("UPDATE files SET file_name = 'pending-name' WHERE id = 1")
        error_type = getattr(
            wiki_store_module, "WikiLintSchemaError", sqlite3.OperationalError
        )
        with pytest.raises(error_type) as raised:
            store.mark_claims_stale_by_file(file_id=1, vault_id=1)

        assert type(raised.value).__name__ == "WikiLintSchemaError"
        assert str(raised.value) == "wiki_lint_findings schema is missing origin"
        assert conn.in_transaction
        assert (
            conn.execute("SELECT file_name FROM files WHERE id = 1").fetchone()[0]
            == "pending-name"
        )
        assert (
            conn.execute(
                "SELECT status FROM wiki_claims WHERE id = ?", (claim.id,)
            ).fetchone()[0]
            == "active"
        )

        conn.rollback()
        assert (
            conn.execute("SELECT file_name FROM files WHERE id = 1").fetchone()[0]
            == "test.txt"
        )
        assert (
            conn.execute(
                "SELECT status FROM wiki_claims WHERE id = ?", (claim.id,)
            ).fetchone()[0]
            == "active"
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM wiki_lint_findings WHERE vault_id = 1"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()
