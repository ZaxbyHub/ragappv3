"""Behavioral retry contract for compiler lint persistence (issue #948 AC2)."""

import json
import sqlite3
from pathlib import Path

import pytest

from app.models.database import run_migrations
from app.services.wiki_compiler import WikiCompiler
from app.services.wiki_store import WikiStore

ANSWER = "Justice Sakyi is the AFOMIS Chief."


def _environment(db_path: Path):
    run_migrations(str(db_path))
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.commit()
    store = WikiStore(conn)
    return conn, store, WikiCompiler(conn, store)


def test_unverified_claim_lint_write_is_retried_once_and_keeps_dismissal(tmp_path):
    db_path = tmp_path / "retry.db"
    conn, store, compiler = _environment(db_path)
    try:
        conn.execute("""
            CREATE TRIGGER fail_lint_insert BEFORE INSERT ON wiki_lint_findings
            BEGIN SELECT RAISE(ABORT, 'simulated lint write failure'); END
        """)
        with pytest.raises(
            sqlite3.IntegrityError, match="simulated lint write failure"
        ):
            compiler.compile_query_job(1, {"assistant_answer": ANSWER})
        conn.rollback()
        conn.execute("DROP TRIGGER fail_lint_insert")
        assert (
            conn.execute("SELECT COUNT(*) FROM wiki_lint_findings").fetchone()[0] == 0
        )
        claim = conn.execute("SELECT id, status FROM wiki_claims").fetchone()
        assert claim is not None and claim["status"] == "unverified"

        # Replaying the same job must persist the finding despite the claim now
        # already existing, and further retries must not duplicate that row.
        for _ in range(2):
            compiler.compile_query_job(1, {"assistant_answer": ANSWER})

        rows = conn.execute(
            "SELECT id, status, origin, related_claim_ids_json "
            "FROM wiki_lint_findings WHERE finding_type = 'unsupported_claim'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["origin"] == "compiler"
        assert json.loads(rows[0]["related_claim_ids_json"]) == [claim["id"]]

        store.update_lint_finding(rows[0]["id"], 1, "dismissed")
        compiler.compile_query_job(1, {"assistant_answer": ANSWER})
        after_retry = conn.execute(
            "SELECT id, status, origin, related_claim_ids_json "
            "FROM wiki_lint_findings WHERE finding_type = 'unsupported_claim'"
        ).fetchall()
        assert len(after_retry) == 1
        assert after_retry[0]["id"] == rows[0]["id"]
        assert after_retry[0]["status"] == "dismissed"
        assert after_retry[0]["origin"] == "compiler"
        assert json.loads(after_retry[0]["related_claim_ids_json"]) == [claim["id"]]
    finally:
        conn.close()
