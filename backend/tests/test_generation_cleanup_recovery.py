"""Startup recovery respects ready generation-cleanup ownership tokens."""

import sqlite3
from unittest.mock import AsyncMock

import pytest

from app.models.database import SQLiteConnectionPool, run_migrations
from app.services.background_tasks import BackgroundProcessor


@pytest.fixture
async def recovery_env(tmp_path):
    db_path = str(tmp_path / "recovery.db")
    run_migrations(db_path)
    first_path = tmp_path / "same-token.txt"
    first_path.write_text("same token", encoding="utf-8")
    second_path = tmp_path / "superseded-token.txt"
    second_path.write_text("superseded token", encoding="utf-8")

    with sqlite3.connect(db_path) as conn:
        vault_id = conn.execute(
            "INSERT INTO vaults (name) VALUES ('recovery-vault')"
        ).lastrowid
        same_id = conn.execute(
            "INSERT INTO files (vault_id, file_path, file_name, file_size, status, "
            "phase, vector_ingest_token, created_at, modified_at) "
            "VALUES (?, ?, ?, 10, 'processing', 'embedding', 'same-token', "
            "'2025-01-01T00:00:00+00:00', '2025-01-01T00:00:00+00:00')",
            (vault_id, str(first_path), first_path.name),
        ).lastrowid
        superseded_id = conn.execute(
            "INSERT INTO files (vault_id, file_path, file_name, file_size, status, "
            "phase, vector_ingest_token, created_at, modified_at) "
            "VALUES (?, ?, ?, 10, 'processing', 'embedding', 'current-token', "
            "'2025-01-01T00:00:00+00:00', '2025-01-01T00:00:00+00:00')",
            (vault_id, str(second_path), second_path.name),
        ).lastrowid
        conn.executemany(
            "INSERT INTO vector_generation_cleanup_pending "
            "(file_id, vault_id, vector_ingest_token, keep_prefix, ready_to_finalize) "
            "VALUES (?, ?, ?, ?, 1)",
            [
                (same_id, vault_id, "same-token", f"{same_id}_aaaa1111_"),
                (superseded_id, vault_id, "older-token", f"{superseded_id}_bbbb2222_"),
            ],
        )

    pool = SQLiteConnectionPool(db_path, max_size=2)
    worker = BackgroundProcessor(pool=pool, retry_delay=0.01)
    worker._startup_recovery_cutoff = "2099-01-01T00:00:00+00:00"
    enqueued = []

    async def enqueue_recovery(**kwargs):
        enqueued.append(kwargs["file_id"])
        return True

    worker._enqueue_recovery = enqueue_recovery
    yield db_path, pool, worker, same_id, superseded_id, enqueued
    pool.close_all()


async def test_startup_preserves_matching_ready_intent_but_recovers_old_token(
    recovery_env,
):
    db_path, _pool, worker, same_id, superseded_id, enqueued = recovery_env

    await worker._recover_stranded_pending_rows(
        require_older_than_minutes=None,
        startup_cutoff=worker._startup_recovery_cutoff,
    )

    with sqlite3.connect(db_path) as conn:
        rows = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT id, status FROM files WHERE id IN (?, ?)",
                (same_id, superseded_id),
            )
        }
        intents = conn.execute(
            "SELECT file_id, vector_ingest_token FROM vector_generation_cleanup_pending "
            "WHERE file_id IN (?, ?) ORDER BY file_id",
            (same_id, superseded_id),
        ).fetchall()

    assert rows[same_id] == "processing"
    assert rows[superseded_id] == "pending"
    assert enqueued == [superseded_id]
    assert intents == [(same_id, "same-token"), (superseded_id, "older-token")]


async def test_startup_missing_file_settlement_respects_ready_cleanup_intent(recovery_env, tmp_path):
    db_path, _pool, worker, same_id, superseded_id, enqueued = recovery_env
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "UPDATE files SET file_path = ? WHERE id = ?",
            [
                (str(tmp_path / "absent-with-ready-cleanup.txt"), same_id),
                (str(tmp_path / "absent-after-restart.txt"), superseded_id),
            ],
        )

    await worker._recover_stranded_pending_rows(
        require_older_than_minutes=None,
        startup_cutoff=worker._startup_recovery_cutoff,
    )

    with sqlite3.connect(db_path) as conn:
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT id, status, phase, error_message FROM files WHERE id IN (?, ?)",
                (same_id, superseded_id),
            )
        }
        protected_intent = conn.execute(
            "SELECT vector_ingest_token, ready_to_finalize "
            "FROM vector_generation_cleanup_pending WHERE file_id = ?",
            (same_id,),
        ).fetchone()

    assert rows[same_id] == ("processing", "embedding", None)
    assert rows[superseded_id] == ("error", "error", "File missing after process restart")
    assert protected_intent == ("same-token", 1)
    assert enqueued == []
