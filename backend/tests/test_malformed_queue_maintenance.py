"""Regression for malformed compile payloads during lease rollback.

A corrupt pending source must not abort reverse sync or prevent a valid
pending source from reaching the legacy table. It must also remain untouched.
"""
from __future__ import annotations

import json
import sqlite3

from app.config import settings
from app.models.database import SQLiteConnectionPool, run_migrations
from app.services.background_tasks import BackgroundProcessor
from app.services.job_lease import ensure_jobs_schema


def test_reverse_sync_skips_malformed_compile_payload_and_copies_valid_row(tmp_path, monkeypatch):
    db_path = str(tmp_path / "malformed-compile-rollback.db")
    run_migrations(db_path)
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        with pool.connection() as conn:
            conn.row_factory = sqlite3.Row
            ensure_jobs_schema(conn)
            corrupt = conn.execute(
                "INSERT INTO jobs (queue, payload_json, status, error) "
                "VALUES ('wiki', ?, 'pending', 'corrupt-source-marker')",
                ('{"vault_id": 1,',),
            )
            corrupt_id = int(corrupt.lastrowid)
            valid_payload = {
                "vault_id": 1,
                "trigger_type": "manual",
                "trigger_id": "issue-950-valid-source",
            }
            valid = conn.execute(
                "INSERT INTO jobs (queue, payload_json, status, error, result_json) "
                "VALUES ('wiki', ?, 'pending', 'valid-source-marker', '{}')",
                (json.dumps(valid_payload),),
            )
            valid_id = int(valid.lastrowid)
            conn.commit()

        monkeypatch.setattr(settings, "wiki_kms_job_lease_enabled", False)
        processor = BackgroundProcessor(pool=pool, retry_delay=0.05)
        reversed_rows = processor._reverse_sync_disabled_queues()

        with pool.connection() as conn:
            conn.row_factory = sqlite3.Row
            corrupt_source = conn.execute(
                "SELECT id, payload_json, status, error FROM jobs WHERE id = ?",
                (corrupt_id,),
            ).fetchone()
            valid_source = conn.execute(
                "SELECT id, payload_json, status, error FROM jobs WHERE id = ?",
                (valid_id,),
            ).fetchone()
            legacy_rows = conn.execute(
                "SELECT vault_id, trigger_type, trigger_id, status, error, result_json "
                "FROM wiki_compile_jobs WHERE trigger_id = ?",
                (valid_payload["trigger_id"],),
            ).fetchall()

        assert reversed_rows == 1, "only the valid compile source is transferable"
        assert corrupt_source["payload_json"] == '{"vault_id": 1,'
        assert corrupt_source["status"] == "pending"
        assert corrupt_source["error"] == "corrupt-source-marker"
        assert len(legacy_rows) == 1, "the corrupt source must not create a legacy row"
        legacy = legacy_rows[0]
        assert legacy["vault_id"] == 1
        assert legacy["trigger_type"] == "manual"
        assert legacy["trigger_id"] == "issue-950-valid-source"
        assert legacy["status"] == "pending"
        assert legacy["error"] == "valid-source-marker"
        assert legacy["result_json"] == "{}"
        assert valid_source["id"] == valid_id
        assert valid_source["status"] == "failed"
        assert valid_source["error"] == "lease_disabled_rollback"
        source_payload_after = json.loads(valid_source["payload_json"])
        assert source_payload_after["trigger_id"] == valid_payload["trigger_id"]
        assert source_payload_after["reversed_at"] == "1"
    finally:
        pool.close_all()
