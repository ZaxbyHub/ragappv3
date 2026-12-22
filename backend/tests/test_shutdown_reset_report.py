"""Shutdown retry reset reporting regressions for issue #1466."""

import logging
import sqlite3
from contextlib import contextmanager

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
    db_path = str(tmp_path / "shutdown-reset-report.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    cur = conn.execute(
        "INSERT INTO files (vault_id, file_path, file_name, file_size, status, phase, source) "
        "VALUES (1, 'uploads/reset-report.txt', 'reset-report.txt', 1, 'processing', NULL, 'upload')"
    )
    conn.commit()
    return conn, int(cur.lastrowid)


async def test_zero_row_reset_reports_zero(tmp_path, caplog):
    conn, file_id = _seed_file(tmp_path)
    pool = SQLiteConnectionPool(str(tmp_path / "shutdown-reset-report.db"), max_size=2)
    try:
        with (
            _setting_overridden("ingestion_job_lease_enabled", False),
            _setting_overridden("reindex_job_lease_enabled", False),
            _setting_overridden("wiki_kms_job_lease_enabled", False),
        ):
            processor = BackgroundProcessor(pool=pool, retry_delay=60.0)
            processor._running = True  # noqa: SLF001
            processor._ensure_retry_scheduler = lambda: None  # noqa: SLF001
            await processor._handle_failure(  # noqa: SLF001
                TaskItem(file_path="uploads/reset-report.txt", vault_id=1, attempt=1, file_id=file_id),
                RuntimeError("transient"),
            )
            # Another path settled the row before shutdown's guarded UPDATE.
            conn.execute("UPDATE files SET status = 'indexed' WHERE id = ?", (file_id,))
            conn.commit()
            with caplog.at_level(logging.WARNING):
                await processor.stop(timeout=1.0)
        assert conn.execute("SELECT status FROM files WHERE id = ?", (file_id,)).fetchone()[0] == "indexed"
        assert "reset 0 parked file(s)" in caplog.text
    finally:
        pool.close_all()
        conn.close()


async def test_mixed_shutdown_reset_reports_only_the_committed_change(tmp_path, caplog):
    conn, processing = _seed_file(tmp_path)
    pool = SQLiteConnectionPool(str(tmp_path / "shutdown-reset-report.db"), max_size=2)
    try:
        already_indexed = conn.execute(
            "INSERT INTO files (vault_id, file_path, file_name, file_size, status, phase, source) "
            "VALUES (1, 'uploads/already-indexed.txt', 'already-indexed.txt', 1, 'indexed', NULL, 'upload')"
        ).lastrowid
        conn.commit()
        with (
            _setting_overridden("ingestion_job_lease_enabled", False),
            _setting_overridden("reindex_job_lease_enabled", False),
            _setting_overridden("wiki_kms_job_lease_enabled", False),
        ):
            processor = BackgroundProcessor(pool=pool, retry_delay=60.0)
            processor._running = True  # noqa: SLF001
            processor._ensure_retry_scheduler = lambda: None  # noqa: SLF001
            for file_id, file_path in (
                (processing, "uploads/reset-report.txt"),
                (already_indexed, "uploads/already-indexed.txt"),
            ):
                await processor._handle_failure(  # noqa: SLF001
                    TaskItem(file_path=file_path, vault_id=1, attempt=1, file_id=file_id),
                    RuntimeError("transient"),
                )
            with caplog.at_level(logging.WARNING):
                await processor.stop(timeout=1.0)
        statuses = dict(
            conn.execute(
                "SELECT id, status FROM files WHERE id IN (?, ?)", (processing, already_indexed)
            )
        )
        assert statuses == {processing: "pending", already_indexed: "indexed"}
        assert (
            "Discarding 2 pending deferred retry ticket(s) at shutdown; reset 1 parked file(s)"
            in caplog.text
        )
    finally:
        pool.close_all()
        conn.close()


async def test_no_pool_not_confirmed(tmp_path, caplog):
    conn, file_id = _seed_file(tmp_path)
    pool = SQLiteConnectionPool(str(tmp_path / "shutdown-reset-report.db"), max_size=2)
    try:
        with (
            _setting_overridden("ingestion_job_lease_enabled", False),
            _setting_overridden("reindex_job_lease_enabled", False),
            _setting_overridden("wiki_kms_job_lease_enabled", False),
        ):
            processor = BackgroundProcessor(pool=pool, retry_delay=60.0)
            processor._running = True  # noqa: SLF001
            processor._ensure_retry_scheduler = lambda: None  # noqa: SLF001
            await processor._handle_failure(  # noqa: SLF001
                TaskItem(file_path="uploads/reset-report.txt", vault_id=1, attempt=1, file_id=file_id),
                RuntimeError("transient"),
            )
            processor.processor.pool = None
            with caplog.at_level(logging.WARNING):
                await processor.stop(timeout=1.0)
        assert conn.execute("SELECT status FROM files WHERE id = ?", (file_id,)).fetchone()[0] == "processing"
        assert "attempted to reset 1 parked file(s)" in caplog.text
        assert "; reset " not in caplog.text
    finally:
        pool.close_all()
        conn.close()


async def test_scheduler_reports_zero_for_already_settled_file(tmp_path, caplog):
    conn, file_id = _seed_file(tmp_path)
    pool = SQLiteConnectionPool(str(tmp_path / "shutdown-reset-report.db"), max_size=2)
    try:
        with (
            _setting_overridden("ingestion_job_lease_enabled", False),
            _setting_overridden("reindex_job_lease_enabled", False),
            _setting_overridden("wiki_kms_job_lease_enabled", False),
        ):
            processor = BackgroundProcessor(pool=pool, retry_delay=0.0)
            conn.execute("UPDATE files SET status = 'indexed' WHERE id = ?", (file_id,))
            conn.commit()
            await processor._handle_failure(  # noqa: SLF001
                TaskItem(file_path="uploads/reset-report.txt", vault_id=1, attempt=1, file_id=file_id),
                RuntimeError("transient"),
            )
            processor.shutdown_event.set()
            with caplog.at_level(logging.WARNING):
                scheduler = processor._retry_scheduler_task  # noqa: SLF001
                assert scheduler is not None
                await scheduler
        assert conn.execute("SELECT status FROM files WHERE id = ?", (file_id,)).fetchone()[0] == "indexed"
        assert "0 file(s) reset to 'pending'" in caplog.text
    finally:
        pool.close_all()
        conn.close()
