"""Stored JSON readers isolate corrupt rows from valid neighbors."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.api.routes import documents
from app.services.background_tasks import INGESTION_QUEUE, BackgroundProcessor
from app.services.feedback_reranker import FeedbackReranker
from app.services.job_lease import JobLease, ensure_jobs_schema


@pytest.fixture
def jobs_db(tmp_path):
    with closing(sqlite3.connect(tmp_path / "jobs.sqlite", check_same_thread=False)) as conn:
        conn.row_factory = sqlite3.Row
        ensure_jobs_schema(conn)
        yield conn


def add_job(conn, queue, payload, status="pending", worker=None):
    cur = conn.execute(
        "INSERT INTO jobs (queue, payload_json, status, worker_id) VALUES (?, ?, ?, ?)",
        (queue, payload, status, worker),
    )
    conn.commit()
    return cur.lastrowid


def test_ingest_deduplication_preserves_valid_neighbors(jobs_db):
    bad = add_job(jobs_db, INGESTION_QUEUE, "{")
    lease = JobLease(jobs_db)
    good = lease.enqueue_deduped(INGESTION_QUEUE, {"path_key": "first"}, path_key="first")
    assert good is not None
    assert lease.enqueue_deduped(INGESTION_QUEUE, {"path_key": "first"}, path_key="first") is None
    other = lease.enqueue_deduped(INGESTION_QUEUE, {"path_key": "second"}, path_key="second")
    assert other is not None and other != good
    assert jobs_db.execute("SELECT payload_json FROM jobs WHERE id = ?", (bad,)).fetchone()[0] == "{"


def test_cancel_pass_skips_only_the_corrupt_payload(jobs_db):
    bad = add_job(jobs_db, INGESTION_QUEUE, "{")
    good = add_job(jobs_db, INGESTION_QUEUE, '{"file_id": 42}')
    other = add_job(jobs_db, INGESTION_QUEUE, '{"file_id": 43}')
    processor = BackgroundProcessor.__new__(BackgroundProcessor)
    processor.processor = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(jobs_db)))
    assert processor._cancel_pending_jobs_rows(file_id=42) == 1
    observed = dict(jobs_db.execute("SELECT id, status FROM jobs").fetchall())
    assert observed == {bad: "pending", good: "cancelled", other: "pending"}


@pytest.mark.asyncio
async def test_claimed_ingest_rejects_corrupt_payload_before_processing():
    processor = BackgroundProcessor.__new__(BackgroundProcessor)
    processor._run_task_processing = AsyncMock()
    processor._settle_ingest_job = AsyncMock(return_value=True)
    processor._heartbeat_loop = Mock()
    row = {"id": 7, "attempts": 1, "payload_json": "{"}
    await processor._process_ingest_job_row(row, "owner")
    processor._settle_ingest_job.assert_awaited_once()
    assert processor._settle_ingest_job.await_args.args[:3] == (7, "owner", "fail")
    processor._run_task_processing.assert_not_awaited()
    processor._heartbeat_loop.assert_not_called()


@pytest.mark.asyncio
async def test_corrupt_recovery_payload_releases_its_reservation():
    # issue #1309 closeout R2: a recovery job whose stored payload is corrupt
    # still holds its _recovery_file_ids reservation; settling it malformed
    # must release the reservation so the file is not stranded until restart.
    processor = BackgroundProcessor.__new__(BackgroundProcessor)
    processor._run_task_processing = AsyncMock()
    processor._settle_ingest_job = AsyncMock(return_value=True)
    processor._heartbeat_loop = Mock()
    processor._release_recovery_file_if_unowned = AsyncMock()
    row = {
        "id": 7,
        "attempts": 1,
        "payload_json": '{"file_id": 42, "recovery_claim": true',
    }
    await processor._process_ingest_job_row(row, "owner")
    processor._settle_ingest_job.assert_awaited_once()
    assert processor._settle_ingest_job.await_args.args[:3] == (7, "owner", "fail")
    processor._release_recovery_file_if_unowned.assert_awaited_once_with(42)
    processor._run_task_processing.assert_not_awaited()
    processor._heartbeat_loop.assert_not_called()


@pytest.mark.asyncio
async def test_reindex_list_skips_corrupt_rows_before_limit(jobs_db, monkeypatch):
    monkeypatch.setattr(documents.settings, "reindex_job_lease_enabled", True)
    good = add_job(jobs_db, "reindex", '{"trigger_type":"api","input_json":"{}"}')
    for _ in range(20):
        add_job(jobs_db, "reindex", "{")
    response = await documents.list_reindex_jobs(conn=jobs_db, user={})
    assert [(job.id, job.input_json, job.status) for job in response.jobs] == [
        (good, "{}", "pending")
    ]


@pytest.mark.parametrize("vault_scope", [True, False])
def test_feedback_recovers_valid_neighbors_and_votes(tmp_path, vault_scope):
    db = tmp_path / "feedback.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE chat_sessions (id INTEGER PRIMARY KEY, vault_id INTEGER);
            CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, session_id INTEGER,
              role TEXT, feedback TEXT, sources TEXT);
            INSERT INTO chat_sessions VALUES (1, 8), (2, 9);
        """)
        conn.executemany(
            "INSERT INTO chat_messages (session_id, role, feedback, sources) VALUES (?, 'assistant', ?, ?)",
            [
                (1, "down", "{"),
                (1, "down", json.dumps({"not_a_list": {"file_id": "doc"}})),
                (1, "up", json.dumps(["old text", {"file_id": "doc"}, {"file_id": "doc"}])),
                (2, "down", json.dumps([{"file_id": "doc"}])),
            ],
        )
        conn.commit()
    scores = FeedbackReranker(str(db), vault_scope=vault_scope)
    result = scores.get_feedback_score("doc", 8)
    assert result is not None
    assert (result.up_votes, result.down_votes) == (1, 0 if vault_scope else 1)
