"""Startup recovery must not take ownership of rows changed after boot."""

import asyncio
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from test_m03_ingest_cancel import (
    VAULT_ID,
    _BlockingStubEmbeddingService,
)

from app.config import settings
from app.models.database import SQLiteConnectionPool, run_migrations
from app.services.background_tasks import BackgroundProcessor
from app.services.job_lease import ensure_jobs_schema

pytest_plugins = ("test_m03_ingest_cancel",)


@pytest.fixture()
def env(route_env):
    return route_env


CUTOFF = "2025-01-01T12:00:00+00:00"


class _FakeVectorStore:
    def __init__(self):
        self.records = []

    async def init_table(self, embedding_dim):
        self.embedding_dim = embedding_dim

    async def add_chunks(self, records, generation_prefix=None):
        self.records.extend(records)

    async def delete_old_generation_by_file(self, file_id, hash_short):
        return 0

    async def delete_by_file(self, file_id):
        self.records = [r for r in self.records if str(r.get("file_id")) != str(file_id)]
        return 0

    async def count_by_file(self, file_id, target=None):
        return sum(str(r.get("file_id")) == str(file_id) for r in self.records)


def _make_processor(pool):
    processor = BackgroundProcessor(pool=pool, retry_delay=0.01)
    processor._startup_recovery_cutoff = CUTOFF
    return processor


def _insert_file(conn, *, name, status="processing", phase="embedding"):
    cursor = conn.execute(
        "INSERT INTO files (vault_id, file_path, file_name, file_size, status, "
        "phase) VALUES (1, ?, ?, 10, ?, ?)",
        (name, name, status, phase),
    )
    return int(cursor.lastrowid)


def _insert_job(conn, *, file_id=None, status="running", attempts=0):
    payload = {"file_path": "scan.sql", "vault_id": 1, "source": "scan"}
    if file_id is not None:
        payload["file_id"] = file_id
    conn.execute(
        "INSERT INTO jobs (queue, payload_json, status, attempts) "
        "VALUES ('ingestion', ?, ?, ?)",
        (json.dumps(payload), status, attempts),
    )


async def test_legacy_startup_recovery_does_not_duplicate_live_scan_ingest(
    env, monkeypatch, caplog
):
    """A live scan-path ingest survives a real startup recovery pass."""
    import sqlite3 as _sqlite3

    from app.config import settings as _settings

    route_env = env
    monkeypatch.setattr(_settings, "ingestion_job_lease_enabled", False)
    monkeypatch.setattr(_settings, "ingestion_worker_count", 2)
    sql_path = route_env.tmp_path / "startup-ownership.sql"
    sql_path.write_text(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);\n",
        encoding="utf-8",
    )

    blocked = threading.Event()
    release = threading.Event()
    embedder = _BlockingStubEmbeddingService(blocked, release)
    processor = BackgroundProcessor(
        pool=route_env.pool,
        retry_delay=0.05,
        vector_store=_FakeVectorStore(),
        embedding_service=embedder,
    )
    ingest_calls = []
    finalize_calls = []
    original_scan_ingest = processor.processor.process_file
    original_existing_ingest = processor.processor.process_existing_file
    original_finalize = processor.processor._finalize_indexed_success

    async def counted_scan_ingest(*args, **kwargs):
        ingest_calls.append("scan")
        return await original_scan_ingest(*args, **kwargs)

    async def counted_existing_ingest(*args, **kwargs):
        ingest_calls.append("existing")
        return await original_existing_ingest(*args, **kwargs)

    async def counted_finalize(**kwargs):
        finalize_calls.append(kwargs["file_id"])
        return await original_finalize(**kwargs)

    processor.processor.process_file = counted_scan_ingest
    processor.processor.process_existing_file = counted_existing_ingest
    processor.processor._finalize_indexed_success = counted_finalize

    try:
        await processor.enqueue(str(sql_path), VAULT_ID, source="scan")
        await asyncio.wait_for(processor.start(), timeout=10)
        assert await asyncio.to_thread(blocked.wait, 30), (
            "scan-path ingest did not reach the blocked embedder"
        )

        conn = _sqlite3.connect(route_env.db_path)
        conn.row_factory = _sqlite3.Row
        try:
            live_row = conn.execute(
                "SELECT id, status FROM files WHERE file_path = ?",
                (str(sql_path),),
            ).fetchone()
        finally:
            conn.close()
        assert live_row is not None

        # Exercise the real driver using the cutoff recorded by start().
        await asyncio.wait_for(processor._run_startup_recovery(), timeout=30)
        status_while_blocked = route_env.file_status(int(live_row["id"]))

        release.set()
        await asyncio.wait_for(processor.queue.join(), timeout=30)
        await asyncio.sleep(0.05)

        assert status_while_blocked == "processing"
        assert ingest_calls == ["scan"]
        assert finalize_calls == [int(live_row["id"])]
        assert "Finalize skipped" not in caplog.text
    finally:
        release.set()
        await asyncio.wait_for(processor.stop(timeout=10), timeout=20)


async def test_legacy_startup_cutoff_timestamp_boundaries(env, monkeypatch):
    """Post-cutoff and equal rows survive; old and unknown-age rows recover."""
    route_env = env
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", False)
    processor = BackgroundProcessor(pool=route_env.pool, retry_delay=0.01)
    processor._startup_recovery_cutoff = CUTOFF

    def add_row(name, *, created_at, modified_at):
        path = route_env.tmp_path / name
        path.write_text("content", encoding="utf-8")
        file_id = route_env.seed_file("processing", name=name)
        conn = route_env.pool.get_connection()
        try:
            conn.execute(
                "UPDATE files SET phase='embedding', created_at=?, modified_at=? "
                "WHERE id=?",
                (created_at, modified_at, file_id),
            )
            conn.commit()
        finally:
            route_env.pool.release_connection(conn)
        return file_id

    post_cutoff = add_row(
        "post-cutoff.sql",
        created_at="2025-01-01T11:00:00+00:00",
        modified_at="2025-01-01T12:01:00+00:00",
    )
    pre_cutoff = add_row(
        "pre-cutoff.sql",
        created_at="2025-01-01T11:00:00+00:00",
        modified_at="2025-01-01T11:59:00+00:00",
    )
    unknown_age = add_row("unknown-age.sql", created_at=None, modified_at=None)
    exactly_at_cutoff = add_row(
        "equal-cutoff.sql", created_at=CUTOFF, modified_at=CUTOFF
    )

    await asyncio.wait_for(processor._run_startup_recovery(), timeout=30)

    def row_state(file_id):
        conn = route_env.pool.get_connection()
        try:
            row = conn.execute(
                "SELECT status, phase FROM files WHERE id=?", (file_id,)
            ).fetchone()
            return row["status"], row["phase"]
        finally:
            route_env.pool.release_connection(conn)

    assert row_state(post_cutoff) == ("processing", "embedding")
    assert row_state(exactly_at_cutoff) == ("processing", "embedding")
    assert row_state(pre_cutoff) == ("pending", "queued")
    assert row_state(unknown_age) == ("pending", "queued")


def test_lease_sync_preserves_live_null_file_id_job_row(tmp_path):
    """A live row with a NULL-file_id job is not duplicated or reset."""
    db_path = str(tmp_path / "lease-live.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        ensure_jobs_schema(conn)
        file_id = _insert_file(conn, name="live.sql")
        conn.execute(
            "UPDATE files SET created_at=?, modified_at=? WHERE id=?",
            ("2025-01-01T11:00:00+00:00", "2025-01-01T12:01:00+00:00", file_id),
        )
        _insert_job(conn, file_id=None, status="running")
        conn.commit()

        processor = _make_processor(pool)
        created = processor._sync_missing_ingest_job_rows()

        jobs = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE queue='ingestion'"
        ).fetchone()["n"]
        row = conn.execute(
            "SELECT status FROM files WHERE id=?", (file_id,)
        ).fetchone()
        assert created == 0
        assert jobs == 1
        assert row["status"] == "processing"
    finally:
        pool.close_all()
        conn.close()


def test_lease_sync_recovers_preboot_live_null_file_id_job(tmp_path):
    """A pre-boot processing row still gets claimable lease work."""
    db_path = str(tmp_path / "lease-preboot.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        ensure_jobs_schema(conn)
        file_id = _insert_file(conn, name="preboot.sql")
        conn.execute(
            "UPDATE files SET created_at=?, modified_at=? WHERE id=?",
            ("2025-01-01T11:00:00+00:00", "2025-01-01T11:59:00+00:00", file_id),
        )
        _insert_job(conn, file_id=None, status="running")
        conn.commit()

        processor = _make_processor(pool)
        created = processor._sync_missing_ingest_job_rows()

        row = conn.execute(
            "SELECT status, phase FROM files WHERE id=?", (file_id,)
        ).fetchone()
        jobs = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE queue='ingestion'"
        ).fetchone()["n"]
        assert created == 1
        assert jobs == 2
        assert (row["status"], row["phase"]) == ("pending", "queued")
    finally:
        pool.close_all()
        conn.close()


def test_lease_cap_settlement_respects_startup_cutoff(tmp_path):
    """A live NULL-file_id job blocks neither age ownership nor old settlement."""
    db_path = str(tmp_path / "lease-cap-cutoff.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        ensure_jobs_schema(conn)
        live_file_id = _insert_file(conn, name="live-cap.sql")
        old_file_id = _insert_file(conn, name="old-cap.sql")
        conn.execute(
            "UPDATE files SET created_at=?, modified_at=? WHERE id=?",
            ("2025-01-01T11:00:00+00:00", "2025-01-01T12:01:00+00:00", live_file_id),
        )
        conn.execute(
            "UPDATE files SET created_at=?, modified_at=? WHERE id=?",
            ("2025-01-01T11:00:00+00:00", "2025-01-01T11:59:00+00:00", old_file_id),
        )
        cap = int(settings.jobs_max_attempts)
        _insert_job(conn, file_id=live_file_id, status="failed", attempts=cap)
        _insert_job(conn, file_id=None, status="running")
        _insert_job(conn, file_id=old_file_id, status="failed", attempts=cap)
        _insert_job(conn, file_id=None, status="running")
        conn.commit()

        processor = _make_processor(pool)
        processor._sync_missing_ingest_job_rows()

        live = conn.execute(
            "SELECT status FROM files WHERE id=?", (live_file_id,)
        ).fetchone()
        old = conn.execute(
            "SELECT status, error_message FROM files WHERE id=?", (old_file_id,)
        ).fetchone()
        assert live["status"] == "processing"
        assert old["status"] == "error"
        assert old["error_message"] == "lease_attempt_cap_exceeded"
    finally:
        pool.close_all()
        conn.close()


async def test_legacy_reset_rechecks_ownership_at_mutation_time(tmp_path, monkeypatch):
    """R1/R2: a row that goes live between SELECT and UPDATE is not reclaimed.

    The sweep selects on the cutoff, but a scan worker holds no live-job lease,
    so it can flip the row to ``processing`` after the SELECT. Ownership must
    therefore be re-checked in the SAME statement as the demotion, and a failed
    re-check must not re-enqueue either. The flip is landed through the real
    ``_claim_recovery_file`` seam, which runs between SELECT and UPDATE.
    """
    db_path = str(tmp_path / "legacy-toctou.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    pool = SQLiteConnectionPool(db_path, max_size=2)
    real_file = tmp_path / "toctou.sql"
    real_file.write_text("CREATE TABLE t (id INTEGER);\n", encoding="utf-8")
    enqueued: list[int] = []
    try:
        ensure_jobs_schema(conn)
        file_id = _insert_file(
            conn, name=str(real_file), status="processing", phase="embedding"
        )
        conn.execute(
            "UPDATE files SET created_at=?, modified_at=? WHERE id=?",
            ("2025-01-01T11:00:00+00:00", "2025-01-01T11:00:00+00:00", file_id),
        )
        # A pending job already references the row, so the reset subquery would
        # otherwise match it and demote a live row.
        _insert_job(conn, file_id=file_id, status="pending")
        conn.commit()

        processor = _make_processor(pool)
        claimed: list[int] = []

        async def _claim_and_land_the_flip(row_id):
            claimed.append(int(row_id))
            conn.execute(
                "UPDATE files SET modified_at=? WHERE id=?",
                ("2025-01-01T12:30:00+00:00", int(row_id)),
            )
            conn.commit()
            return True

        async def _record_enqueue(**kwargs):
            enqueued.append(int(kwargs["file_id"]))

        monkeypatch.setattr(
            processor, "_claim_recovery_file", _claim_and_land_the_flip
        )
        monkeypatch.setattr(processor, "_enqueue_recovery", _record_enqueue)

        await processor._recover_stranded_pending_rows(
            require_older_than_minutes=None, startup_cutoff=CUTOFF
        )

        row = conn.execute(
            "SELECT status, phase FROM files WHERE id=?", (file_id,)
        ).fetchone()
        assert claimed == [file_id], "the sweep never reached the mutation"
        assert (row["status"], row["phase"]) == ("processing", "embedding")
        assert enqueued == [], "a row that changed hands must not be re-enqueued"
    finally:
        pool.close_all()
        conn.close()


def test_lease_reset_respects_startup_cutoff(tmp_path):
    """R2: the lease reset must not demote a post-cutoff processing row.

    A pending job that already references the row matches the reset subquery, so
    removing ONLY the reset predicate demotes a live row here.
    """
    db_path = str(tmp_path / "lease-reset-cutoff.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        ensure_jobs_schema(conn)
        file_id = _insert_file(conn, name="live-reset.sql")
        conn.execute(
            "UPDATE files SET created_at=?, modified_at=? WHERE id=?",
            ("2025-01-01T12:20:00+00:00", "2025-01-01T12:30:00+00:00", file_id),
        )
        _insert_job(conn, file_id=file_id, status="pending")
        conn.commit()

        processor = _make_processor(pool)
        created = processor._sync_missing_ingest_job_rows()

        row = conn.execute(
            "SELECT status, phase FROM files WHERE id=?", (file_id,)
        ).fetchone()
        assert created == 0
        assert (row["status"], row["phase"]) == ("processing", "embedding")
    finally:
        pool.close_all()
        conn.close()


async def test_pending_snapshot_does_not_enqueue_a_row_that_went_live(
    tmp_path, monkeypatch
):
    """R3: a pending row that a worker starts after the SELECT is not enqueued."""
    db_path = str(tmp_path / "pending-toctou.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    pool = SQLiteConnectionPool(db_path, max_size=2)
    enqueued: list[int] = []
    real_file = tmp_path / "pending-live.sql"
    real_file.write_text("CREATE TABLE t (id INTEGER);\n", encoding="utf-8")
    try:
        ensure_jobs_schema(conn)
        file_id = _insert_file(
            conn, name=str(real_file), status="pending", phase="queued"
        )
        conn.commit()

        processor = _make_processor(pool)

        async def _claim_and_start_the_row(row_id):
            conn.execute(
                "UPDATE files SET status='processing', phase='parsing' WHERE id=?",
                (int(row_id),),
            )
            conn.commit()
            return True

        async def _record_enqueue(**kwargs):
            enqueued.append(int(kwargs["file_id"]))

        monkeypatch.setattr(processor, "_claim_recovery_file", _claim_and_start_the_row)
        monkeypatch.setattr(processor, "_enqueue_recovery", _record_enqueue)

        await processor._recover_stranded_pending_rows(
            require_older_than_minutes=None, startup_cutoff=CUTOFF
        )

        row = conn.execute("SELECT status FROM files WHERE id=?", (file_id,)).fetchone()
        assert row["status"] == "processing"
        assert enqueued == [], "a pending row that went live must not be re-enqueued"
    finally:
        pool.close_all()
        conn.close()


async def test_missing_file_settlement_respects_ownership(tmp_path, monkeypatch):
    """R4: the missing-file error settle must not overwrite a row that went live."""
    db_path = str(tmp_path / "missing-file-toctou.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        ensure_jobs_schema(conn)
        # file_path intentionally does not exist on disk.
        file_id = _insert_file(
            conn, name="vanished-after-selection.sql", status="processing", phase="embedding"
        )
        conn.execute(
            "UPDATE files SET created_at=?, modified_at=? WHERE id=?",
            ("2025-01-01T11:00:00+00:00", "2025-01-01T11:00:00+00:00", file_id),
        )
        conn.commit()

        processor = _make_processor(pool)

        async def _claim_and_land_the_flip(row_id):
            conn.execute(
                "UPDATE files SET modified_at=? WHERE id=?",
                ("2025-01-01T12:30:00+00:00", int(row_id)),
            )
            conn.commit()
            return True

        monkeypatch.setattr(processor, "_claim_recovery_file", _claim_and_land_the_flip)

        await processor._recover_stranded_pending_rows(
            require_older_than_minutes=None, startup_cutoff=CUTOFF
        )

        row = conn.execute(
            "SELECT status, phase FROM files WHERE id=?", (file_id,)
        ).fetchone()
        assert (row["status"], row["phase"]) == ("processing", "embedding"), (
            "a row that changed hands must not be settled to error"
        )
    finally:
        pool.close_all()
        conn.close()


async def test_legacy_cutoff_submillisecond_and_unparsable_age(env, monkeypatch):
    """F-008/F-002: the sub-millisecond boundary, and a non-NULL unparsable age.

    A row one millisecond before the cutoff must still be recovered; one
    millisecond after must not. A stored value that is present but unparsable
    yields a NULL ``julianday`` and is therefore of UNKNOWN age — it must be
    treated like the both-NULL case (recoverable), not like a post-cutoff row.
    """
    route_env = env
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", False)
    processor = BackgroundProcessor(pool=route_env.pool, retry_delay=0.01)
    processor._startup_recovery_cutoff = CUTOFF

    def add_row(name, *, modified_at):
        (route_env.tmp_path / name).write_text("content", encoding="utf-8")
        file_id = route_env.seed_file("processing", name=name)
        conn = route_env.pool.get_connection()
        try:
            conn.execute(
                "UPDATE files SET phase='embedding', created_at=?, modified_at=? "
                "WHERE id=?",
                (CUTOFF, modified_at, file_id),
            )
            conn.commit()
        finally:
            route_env.pool.release_connection(conn)
        return file_id

    just_before = add_row(
        "just-before.sql", modified_at="2025-01-01T11:59:59.999000+00:00"
    )
    just_after = add_row(
        "just-after.sql", modified_at="2025-01-01T12:00:00.001000+00:00"
    )
    unparsable = add_row("unparsable-age.sql", modified_at="not-a-timestamp")

    await asyncio.wait_for(processor._run_startup_recovery(), timeout=30)

    def row_state(file_id):
        conn = route_env.pool.get_connection()
        try:
            row = conn.execute(
                "SELECT status, phase FROM files WHERE id=?", (file_id,)
            ).fetchone()
            return row["status"], row["phase"]
        finally:
            route_env.pool.release_connection(conn)

    assert row_state(just_before) == ("pending", "queued")
    assert row_state(just_after) == ("processing", "embedding")
    assert row_state(unparsable) == ("pending", "queued"), (
        "a present-but-unparsable timestamp is unknown age, not post-cutoff"
    )


async def test_lease_startup_gated_entry_respects_cutoff(env):
    """F-003: the lease startup entry (barrier + to_thread) applies the cutoff.

    Production reaches the lease sync through
    ``_sync_missing_ingest_job_rows_gated``, which waits on the boot barrier and
    then runs the sync on a worker thread while reading
    ``self._startup_recovery_cutoff``. Driving the gated wrapper (rather than the
    synchronous core) is what pins that wiring.
    """
    route_env = env
    processor = BackgroundProcessor(pool=route_env.pool, retry_delay=0.01)
    now = datetime.now(UTC)
    processor._startup_recovery_cutoff = (now - timedelta(minutes=1)).isoformat()
    processor._jobs_barrier.set()

    def add_row(name, *, modified_at):
        (route_env.tmp_path / name).write_text("content", encoding="utf-8")
        file_id = route_env.seed_file("processing", name=name)
        conn = route_env.pool.get_connection()
        try:
            conn.execute(
                "UPDATE files SET phase='embedding', created_at=?, modified_at=? "
                "WHERE id=?",
                ((now - timedelta(minutes=5)).isoformat(), modified_at, file_id),
            )
            conn.commit()
        finally:
            route_env.pool.release_connection(conn)
        return file_id

    # Written "in the future" relative to the cutoff, i.e. owned by a live worker.
    live = add_row("lease-future.sql", modified_at=(now + timedelta(hours=1)).isoformat())
    stranded = add_row(
        "lease-stranded.sql", modified_at=(now - timedelta(minutes=5)).isoformat()
    )

    await asyncio.wait_for(
        processor._sync_missing_ingest_job_rows_gated(), timeout=30
    )

    def row_state(file_id):
        conn = route_env.pool.get_connection()
        try:
            row = conn.execute(
                "SELECT status, phase FROM files WHERE id=?", (file_id,)
            ).fetchone()
            return row["status"], row["phase"]
        finally:
            route_env.pool.release_connection(conn)

    assert row_state(live) == ("processing", "embedding")
    assert row_state(stranded) == ("pending", "queued")
