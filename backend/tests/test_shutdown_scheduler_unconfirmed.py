"""Shutdown scheduler must not claim a reset when it cannot confirm one."""

import logging
import sqlite3
from contextlib import contextmanager

import pytest

from app.config import settings
from app.models.database import SQLiteConnectionPool, run_migrations
from app.services.background_tasks import BackgroundProcessor, TaskItem


@contextmanager
def _setting_overridden(name, value):
    previous = getattr(settings, name)
    setattr(settings, name, value)
    try:
        yield
    finally:
        setattr(settings, name, previous)


def _seed_file(tmp_path):
    db_path = str(tmp_path / "scheduler-unconfirmed.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    cursor = conn.execute(
        "INSERT INTO files (vault_id, file_path, file_name, file_size, status, phase, source) "
        "VALUES (1, 'uploads/scheduler-unconfirmed.txt', 'scheduler-unconfirmed.txt', "
        "1, 'processing', NULL, 'upload')"
    )
    conn.commit()
    return conn, int(cursor.lastrowid), db_path


@pytest.mark.parametrize("failure_mode", ["pool_missing", "sqlite_error"])
async def test_scheduler_reset_failure_is_not_reported_as_confirmed(
    tmp_path, caplog, monkeypatch, failure_mode
):
    conn, file_id, db_path = _seed_file(tmp_path)
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        with (
            _setting_overridden("ingestion_job_lease_enabled", False),
            _setting_overridden("reindex_job_lease_enabled", False),
            _setting_overridden("wiki_kms_job_lease_enabled", False),
        ):
            processor = BackgroundProcessor(pool=pool, retry_delay=0.0)
            processor._running = True  # noqa: SLF001
            await processor._handle_failure(  # noqa: SLF001
                TaskItem(
                    file_path="uploads/scheduler-unconfirmed.txt",
                    vault_id=1,
                    attempt=1,
                    file_id=file_id,
                ),
                RuntimeError("transient"),
            )
            if failure_mode == "pool_missing":
                processor.processor.pool = None
            else:
                def fail_connection():
                    raise sqlite3.OperationalError("injected connection failure")

                monkeypatch.setattr(pool, "connection", fail_connection)
            processor.shutdown_event.set()
            with caplog.at_level(logging.WARNING):
                task = processor._retry_scheduler_task  # noqa: SLF001
                assert task is not None
                await task

        row = conn.execute(
            "SELECT status FROM files WHERE id = ?", (file_id,)
        ).fetchone()
        assert row["status"] == "processing"
        assert "1 file(s) reset to 'pending'" not in caplog.text
        assert "parked file reset unconfirmed" in caplog.text
    finally:
        pool.close_all()
        conn.close()
