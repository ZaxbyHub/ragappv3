"""Corrupt reindex payloads preserve the read and lease boundaries."""

from __future__ import annotations

import sqlite3
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request

from app.api.routes import documents
from app.services.background_tasks import INGESTION_QUEUE, BackgroundProcessor
from app.services.job_lease import ensure_jobs_schema


@pytest.fixture
def reindex_database(tmp_path):
    with closing(
        sqlite3.connect(tmp_path / "jobs.sqlite", check_same_thread=False)
    ) as conn:
        conn.row_factory = sqlite3.Row
        ensure_jobs_schema(conn)
        conn.executemany(
            "INSERT INTO jobs (id, queue, payload_json, status, worker_id, attempts) "
            "VALUES (?, ?, ?, 'running', 'owner', 1)",
            (
                (1, "reindex", "{"),
                (2, "reindex", '{"vault_id": 7, "trigger_type": "api"}'),
                (3, INGESTION_QUEUE, "{"),
            ),
        )
        conn.commit()
        yield conn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_id, method", [(1, "_run_reindex_job_row"), (3, "_process_ingest_job_row")]
)
async def test_corrupt_claim_is_failed_only_by_its_owner(
    reindex_database, job_id, method, caplog
):
    conn = reindex_database
    processor = BackgroundProcessor.__new__(BackgroundProcessor)
    processor.processor = SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: nullcontext(conn))
    )
    processor._reindex_embed_all = AsyncMock()
    processor._run_task_processing = AsyncMock()
    work = getattr(processor, method)
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    await work(row, "different-worker")
    assert tuple(
        conn.execute(
            "SELECT status, error FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    ) == ("running", None)

    await work(row, "owner")
    state = conn.execute(
        "SELECT status, error, payload_json FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert tuple(state) == ("failed", "malformed_job_payload", "{")
    neighbor = conn.execute("SELECT status, error FROM jobs WHERE id = 2").fetchone()
    assert tuple(neighbor) == ("running", None)
    processor._reindex_embed_all.assert_not_awaited()
    processor._run_task_processing.assert_not_awaited()
    assert "Expecting property name" not in caplog.text


@pytest.mark.asyncio
async def test_single_reindex_status_hides_only_corrupt_row(
    reindex_database, monkeypatch
):
    monkeypatch.setattr(documents.settings, "reindex_job_lease_enabled", True)
    request = Request({"type": "http", "headers": []})
    status = documents.get_reindex_job_status.__wrapped__
    valid = await status(request, 2, reindex_database, {})
    assert (valid.id, valid.vault_id, valid.status) == (2, 7, "running")

    with pytest.raises(HTTPException) as exc_info:
        await status(request, 1, reindex_database, {})
    assert exc_info.value.status_code == 404
