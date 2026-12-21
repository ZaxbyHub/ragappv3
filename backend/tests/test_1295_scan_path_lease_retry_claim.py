"""Regression checks for recovery-claimed durable ingestion retries."""

import asyncio
import sqlite3

import pytest
from test_m03_ingest_cancel import VAULT_ID

from app.config import settings
from app.services.background_tasks import BackgroundProcessor
from app.services.document_processor import DocumentProcessingError
from app.services.job_lease import ensure_jobs_schema

pytest_plugins = ("test_m03_ingest_cancel",)


async def test_recovery_claim_reparses_after_first_attempt_fails(route_env, monkeypatch):
    """A retry must parse again after attempt one changes pending to error."""
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", True)
    file_path = route_env.tmp_path / "recovery-retry.sql"
    file_path.write_text("CREATE TABLE retry_test (id INTEGER);\n", encoding="utf-8")
    file_id = route_env.seed_file("pending", name=file_path.name)
    with route_env.pool.connection() as conn:
        conn.execute(
            "UPDATE files SET phase = 'queued' WHERE id = ?", (file_id,)
        )
        ensure_jobs_schema(conn)
        conn.commit()

    processor = BackgroundProcessor(pool=route_env.pool, retry_delay=0.01)
    processor._jobs_barrier.set()
    assert processor.processor is not None
    monkeypatch.setattr(processor.processor, "_check_duplicate", lambda *a, **k: None)
    real_parse = processor.processor._process_schema_file
    parse_calls = 0

    async def fail_once_then_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        if parse_calls == 1:
            raise DocumentProcessingError("first recovery parse fails")
        return await real_parse(*args, **kwargs)

    monkeypatch.setattr(
        processor.processor, "_process_schema_file", fail_once_then_parse
    )

    try:
        await processor.enqueue(
            str(file_path),
            VAULT_ID,
            file_id=file_id,
            _recovery_claim=True,
            _maintenance_checked=True,
        )
        first_job = await processor._claim_next_ingest_job("retry-worker")
        assert first_job is not None
        await asyncio.wait_for(
            processor._process_ingest_job_row(first_job, "retry-worker"), timeout=10
        )

        second_job = None
        deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < deadline:
            second_job = await processor._claim_next_ingest_job("retry-worker")
            if second_job is not None:
                break
            await asyncio.sleep(0.02)
        assert second_job is not None, "first attempt did not requeue the durable job"
        await asyncio.wait_for(
            processor._process_ingest_job_row(second_job, "retry-worker"), timeout=10
        )

        assert parse_calls == 2, "retry must re-parse the recovery-claimed file"
        with sqlite3.connect(route_env.db_path) as conn:
            file_status = conn.execute(
                "SELECT status FROM files WHERE id = ?", (file_id,)
            ).fetchone()[0]
            job_status = conn.execute(
                "SELECT status FROM jobs WHERE id = ?", (int(first_job["id"]),)
            ).fetchone()[0]
        assert file_status == "indexed"
        assert job_status == "completed"
    finally:
        processor.shutdown_event.set()
