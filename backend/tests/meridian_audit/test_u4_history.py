import asyncio
import sqlite3
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest

from app.api.routes.activity import _collect_snapshot, _ingest_compile_outcome
from app.config import settings
from app.models.database import SQLiteConnectionPool, init_db, run_migrations
from app.services.background_tasks import (
    BackgroundProcessor,
    TaskItem,
    _finish_accepted_attempt,
)
from app.services.job_lease import JobLease, ensure_jobs_schema


@pytest.fixture()
def compile_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE wiki_compile_jobs (
            id INTEGER PRIMARY KEY,
            vault_id INTEGER,
            trigger_type TEXT,
            trigger_id TEXT,
            status TEXT,
            result_json TEXT,
            created_at TEXT
        );
        CREATE TABLE kms_compile_jobs (
            id INTEGER PRIMARY KEY,
            vault_id INTEGER,
            trigger_type TEXT,
            trigger_id TEXT,
            status TEXT,
            result_json TEXT,
            created_at TEXT
        );
        CREATE TABLE wiki_pages (id INTEGER, vault_id INTEGER, status TEXT);
        CREATE TABLE wiki_page_files (page_id INTEGER, vault_id INTEGER, file_id INTEGER);
        CREATE TABLE kms_entries (id INTEGER, vault_id INTEGER, file_id INTEGER, status TEXT);
        """
    )
    try:
        yield db
    finally:
        db.close()


def _add_job(db, family, file_id, status, result, created_at):
    db.execute(
        f"INSERT INTO {family}_compile_jobs "
        "(vault_id, trigger_type, trigger_id, status, result_json, created_at) "
        "VALUES (11, 'ingest', ?, ?, ?, ?)",
        (f"file:{file_id}", status, result, created_at),
    )


@pytest.mark.parametrize(
    ("family", "status", "result", "expected"),
    [
        ("wiki", "pending", "{}", "waiting"),
        ("kms", "failed", "{}", "failed"),
        ("wiki", "completed", '{"skipped": true}', "skipped"),
        ("kms", "completed", '{"skipped": false}', "completed_without_article"),
    ],
)
def test_compile_state_distinguishes_non_article_outcomes(
    compile_db, family, status, result, expected
):
    _add_job(
        compile_db,
        family,
        7,
        status,
        result,
        "2026-12-13 16:00:01",
    )

    assert _ingest_compile_outcome(
        compile_db, family, 7, 11, "2026-12-13 16:00:00", False
    ) == {"state": expected, "url": None}


def test_activity_compile_poll_uses_index_after_upgrading_existing_jobs(compile_db):
    ensure_jobs_schema(compile_db)
    compile_db.execute("DROP INDEX idx_jobs_compile_activity")
    compile_db.executemany(
        "INSERT INTO jobs (queue, status, payload_json, created_at) VALUES ('kms', ?, ?, ?)",
        [
            ("pending", '{"trigger_id":"file:7","vault_id":11}', "2026-12-13 16:00:01"),
            ("failed", '{"trigger_id":"file:7","vault_id":12}', "2026-12-13 16:00:02"),
            ("failed", "{invalid", "2026-12-13 16:00:03"),
        ],
    )
    ensure_jobs_schema(compile_db)

    statements = []
    compile_db.set_trace_callback(statements.append)
    try:
        assert _ingest_compile_outcome(
            compile_db, "kms", 7, 11, "2026-12-13 16:00:00", True,
        ) == {"state": "waiting", "url": None}
    finally:
        compile_db.set_trace_callback(None)
    query, = statements
    plan = compile_db.execute("EXPLAIN QUERY PLAN " + query)
    assert any("idx_jobs_compile_activity" in row["detail"] for row in plan)


def test_compile_from_older_attempt_and_same_second_stay_unknown(compile_db):

    _add_job(
        compile_db,
        "kms",
        7,
        "completed",
        '{"entry_id": 20, "skipped": false}',
        "2026-12-13 15:59:59",
    )
    assert _ingest_compile_outcome(
        compile_db, "kms", 7, 11, "2026-12-13 16:00:00", False
    ) == {"state": "unknown", "url": None}

    _add_job(
        compile_db,
        "kms",
        7,
        "completed",
        '{"entry_id": 20, "skipped": false}',
        "2026-12-13 16:00:00",
    )
    assert _ingest_compile_outcome(
        compile_db, "kms", 7, 11, "2026-12-13 16:00:00", False
    ) == {"state": "unknown", "url": None}


def test_compile_url_requires_live_article_from_same_vault_and_file(compile_db):

    compile_db.execute(
        "INSERT INTO kms_entries VALUES (20, 12, 7, 'published')"
    )
    _add_job(
        compile_db,
        "kms",
        7,
        "completed",
        '{"entry_id": 20, "skipped": false}',
        "2026-12-13 16:00:01",
    )
    assert _ingest_compile_outcome(
        compile_db, "kms", 7, 11, "2026-12-13 16:00:00", False
    ) == {"state": "completed_without_article", "url": None}

    compile_db.execute(
        "UPDATE kms_entries SET vault_id=11 WHERE id=20"
    )
    assert _ingest_compile_outcome(
        compile_db, "kms", 7, 11, "2026-12-13 16:00:00", False
    ) == {"state": "available", "url": "/kms/20"}


@pytest.mark.parametrize("recovered_on_retry", [False, True])
def test_upload_history_groups_ten_files_and_keeps_known_results(ingest_history_db, recovered_on_retry):
    db = ingest_history_db
    batch = "00000000-0000-4000-8000-000000000001"
    for number in range(1, 11):
        status = "error" if number == 10 else "indexed"
        db.execute(
            "INSERT INTO files (id, file_path, file_name, file_size, vault_id, status) "
            "VALUES (?, ?, ?, 1, 1, ?)",
            (number, f"/fake/{number}.txt", f"Source {number}.txt", status),
        )
        db.execute(
            "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, batch_id, "
            "original_filename, origin, attempt_number, settled_status) "
            "VALUES (?, 1, '17', ?, ?, 'upload', 1, ?)",
            (number, batch, f"Source {number}.txt", status),
        )

    rows, _ = _collect_snapshot(db, "[1]", False, 17, 50)
    upload_rows = [row for row in rows if row.family == "ingest"]
    assert {row.id for row in upload_rows} == set(range(1, 11))
    assert len({row.upload_group_key for row in upload_rows}) == 1
    for row in upload_rows:
        assert row.upload_group == {
            "total_count": 10, "unresolved_failure_count": 1, "active_count": 0, "partial": False
        }
        assert row.attempts is not None
        assert row.attempts[0]["status"] == row.status
    original_group_key = upload_rows[0].upload_group_key
    if recovered_on_retry:
        db.execute(
            "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, original_filename, "
            "origin, attempt_number, settled_status) VALUES (10, 1, '18', 'Source 10.txt', 'retry', 2, 'indexed')"
        )
    db.execute("UPDATE files SET file_name='Renamed.txt', status='indexed' WHERE id=10")
    db.execute(
        "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, batch_id, "
        "original_filename, origin, attempt_number, settled_status) "
        "VALUES (10, 1, '17', '00000000-0000-4000-8000-000000000002', "
        "'Renamed.txt', 'upload', ?, 'indexed')",
        (3 if recovered_on_retry else 2,),
    )
    rows, _ = _collect_snapshot(db, "[1]", False, 17, 50)
    original = [row for row in rows if row.upload_group_key == original_group_key]
    assert {row.id for row in original} == set(range(1, 11))
    recovered = next(row for row in original if row.id == 10)
    assert recovered.historical_upload
    assert recovered.status == ("indexed" if recovered_on_retry else "error")
    assert recovered.title == "Source 10.txt"
    assert recovered.upload_group is not None
    assert recovered.upload_group["unresolved_failure_count"] == (0 if recovered_on_retry else 1)
    assert recovered.attempts is not None
    assert len(recovered.attempts) == (2 if recovered_on_retry else 1)

    rows, _ = _collect_snapshot(db, "[1]", False, 18, 50)
    assert not any(row.upload_group_key for row in rows)
    rows, _ = _collect_snapshot(db, "[]", False, 17, 50)
    assert not rows


@pytest.mark.parametrize("visible_vault", [1, 2])
def test_activity_limits_current_and_historical_uploads_to_visible_vault(
    ingest_history_db, visible_vault,
):
    db = ingest_history_db
    db.execute("INSERT OR IGNORE INTO vaults (id, name) VALUES (2, 'Second vault')")
    for vault_id in (1, 2):
        db.execute(
            "INSERT INTO files (id, file_path, file_name, file_size, vault_id, status) "
            "VALUES (?, ?, 'Source.txt', 1, ?, 'indexed')",
            (vault_id, f"/fixture/vault-{vault_id}", vault_id),
        )
        db.executemany(
            "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, batch_id, "
            "original_filename, origin, attempt_number, settled_status) "
            "VALUES (?, ?, '17', ?, 'Source.txt', 'upload', ?, 'indexed')",
            [(vault_id, vault_id, batch_id, seq) for seq, batch_id in enumerate(("past", "current"), 1)],
        )

    rows, _ = _collect_snapshot(db, f"[{visible_vault}]", False, 17, 50)
    uploads = [row for row in rows if row.family == "ingest"]
    assert len(uploads) == 2
    assert {row.vault_id for row in uploads} == {visible_vault}
    assert {row.file_id for row in uploads} == {str(visible_vault)}
    assert {bool(row.historical_upload) for row in uploads} == {True, False}
    assert all(row.upload_group and row.upload_group["total_count"] == 1 for row in uploads)


def test_activity_uses_latest_durable_lease_without_erasing_prior_outcome(ingest_history_db):
    db = ingest_history_db
    jid = db.execute(
        "INSERT INTO jobs (queue, status, run_after) VALUES "
        "('ingestion', 'pending', '2026-12-13 16:00:03')"
    ).lastrowid
    db.execute(
        "INSERT INTO files (id, file_path, file_name, file_size, vault_id, status) "
        "VALUES (5, '/fake/renamed.txt', 'Renamed.txt', 1, 1, 'pending')"
    )
    db.execute(
        "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, original_filename, "
        "origin, attempt_number, settled_status) VALUES (5, 1, '17', 'Source.txt', 'upload', 1, 'error')"
    )
    db.execute(
        "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, original_filename, "
        "origin, attempt_number, job_id) VALUES (5, 1, '18', 'Renamed.txt', 'retry', 2, ?)",
        (jid,),
    )

    rows, _ = _collect_snapshot(db, "[1]", False, 17, 50)
    file_row, = [row for row in rows if row.family == "ingest"]
    assert file_row.file_id == "5"
    assert file_row.original_filename == "Source.txt"
    assert file_row.attempt_number == 2
    assert file_row.next_retry_at == "2026-12-13 16:00:03"
    assert file_row.attempts is not None
    assert [(row["attempt_number"], row["status"]) for row in file_row.attempts] == [(2, "pending"), (1, "error")]


@pytest.fixture()
def ingest_history_db(tmp_path, monkeypatch):
    path = tmp_path / "history.sqlite"
    init_db(str(path))
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    ensure_jobs_schema(db)
    for flag in ("wiki_enabled", "kms_enabled", "wiki_kms_job_lease_enabled", "reindex_job_lease_enabled"):
        monkeypatch.setattr(settings, flag, False)
    try:
        yield db
    finally:
        db.close()

def test_restart_reclaims_two_distinct_upload_leases_without_reclaiming_completed_work(ingest_history_db):
    db = ingest_history_db
    path = db.execute("PRAGMA database_list").fetchone()["file"]
    for file_id, title in [(4, "First.txt"), (5, "Second.txt"), (6, "Already indexed.txt")]:
        terminal = file_id == 6
        status = "indexed" if terminal else "processing"
        db.execute(
            "INSERT INTO files (id, file_path, file_name, file_size, vault_id, status) VALUES (?, ?, ?, 1, 1, ?)",
            (file_id, f"/fake/{file_id}.txt", title, status),
        )
        db.execute(
            "INSERT INTO jobs (id, queue, status, worker_id, heartbeat_at, attempts, payload_json) "
            "VALUES (?, 'ingestion', ?, 'previous-worker', '2000-01-01 00:00:00', 1, ?)",
            (file_id, "completed" if terminal else "running", f'{{"file_id": {file_id}}}'),
        )
        db.execute(
            "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, original_filename, "
            "origin, attempt_number, job_id, settled_status) VALUES (?, 1, '17', ?, 'upload', 1, ?, ?)",
            (file_id, title, file_id, "indexed" if terminal else None),
        )
    db.commit()
    db.close()

    with closing(sqlite3.connect(path, check_same_thread=False)) as resumed:
        resumed.row_factory = sqlite3.Row
        lease = JobLease(resumed, reclaim_timeout_seconds=1, max_attempts=4)
        assert lease.reclaim_expired("ingestion") == 2
        pending, _ = _collect_snapshot(resumed, "[1]", False, 17, 50)
        for file_id in (4, 5):
            entry = next(row for row in pending if row.id == file_id)
            assert entry.next_retry_at is None
            assert entry.retry_ready_now is True
        settled = SimpleNamespace(
            processor=SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(resumed))),
            _make_ingest_lease=lambda conn: JobLease(conn, reclaim_timeout_seconds=1, max_attempts=4),
        )

        for file_id, file_status, action in [(4, "indexed", "complete"), (5, "error", "fail")]:
            claim = lease.claim("ingestion", "new-worker")
            assert claim is not None and claim["id"] == file_id
            active, _ = _collect_snapshot(resumed, "[1]", False, 17, 50)
            entry = next(row for row in active if row.id == file_id)
            assert entry.lease_started_at is not None
            assert entry.retry_ready_now is False
            assert entry.attempt_number == 1
            resumed.execute("UPDATE files SET status=? WHERE id=?", (file_status, file_id))
            resumed.commit()
            assert asyncio.run(BackgroundProcessor._settle_ingest_job(settled, file_id, "new-worker", action))

        assert lease.claim("ingestion", "new-worker") is None
        rows, _ = _collect_snapshot(resumed, "[1]", False, 17, 50)
        assert {(row.id, row.status, row.attempt_number) for row in rows} == {
            (4, "indexed", 1), (5, "error", 1), (6, "indexed", 1),
        }
        assert resumed.execute("SELECT COUNT(*) FROM file_ingest_attempts").fetchone()[0] == 3

def test_completed_batch_stays_available_when_all_live_slots_are_occupied(ingest_history_db):
    db = ingest_history_db
    for file_id in range(1, 61):
        completed = file_id <= 10
        db.execute(
            "INSERT INTO files (id, file_path, file_name, file_size, vault_id, status) "
            "VALUES (?, ?, ?, 1, 1, ?)",
            (file_id, f"/fake/doc{file_id}", f"Doc {file_id}", "indexed" if completed else "pending"),
        )
        if completed:
            db.execute(
                "INSERT INTO file_ingest_attempts (file_id, vault_id, actor_id, batch_id, original_filename, "
                "origin, attempt_number, settled_status) VALUES (?, 1, '17', 'batch-a', ?, 'upload', 1, 'indexed')",
                (file_id, f"Doc {file_id}"),
            )
    rows, windows = _collect_snapshot(db, "[1]", False, 17, 50)
    assert len(rows) == 50
    assert all(row.status == "pending" for row in rows)
    historical = windows["upload_history"]
    assert {item["id"] for item in historical} == set(range(1, 11))
    assert all(item["upload_group"]["total_count"] == 10 for item in historical)
    assert all(not item["upload_group"]["partial"] for item in historical)

@pytest.mark.asyncio
async def test_cancelling_upload_does_not_release_worker_before_attempt_identity():
    write_observed = asyncio.Event()
    finish_write = asyncio.Event()
    accepted = TaskItem(file_path="/fake/first.txt", vault_id=1, attempt_recorded=asyncio.Event())

    async def write():
        write_observed.set()
        await finish_write.wait()
        return 47

    request = asyncio.create_task(_finish_accepted_attempt(accepted, write))
    try:
        await asyncio.wait_for(write_observed.wait(), timeout=2)
        request.cancel()
        await asyncio.sleep(0)
        assert accepted.attempt_recorded is not None
        assert not accepted.attempt_recorded.is_set()
        assert accepted.user_attempt_id is None
    finally:
        finish_write.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
    assert accepted.attempt_recorded.is_set()
    assert accepted.user_attempt_id == 47

def test_boolean_compile_result_is_not_a_matching_article_id(compile_db):
    compile_db.execute("INSERT INTO kms_entries VALUES (1, 11, 7, 'published')")
    _add_job(compile_db, "kms", 7, "completed", '{"entry_id": true}', "2026-12-13 16:00:01")
    assert _ingest_compile_outcome(
        compile_db, "kms", 7, 11, "2026-12-13 16:00:00", False
    ) == {"state": "completed_without_article", "url": None}

@pytest.mark.asyncio
async def test_durable_attempt_failure_preserves_ambient_transaction_and_queues_once(tmp_path):
    db_path = str(tmp_path / "rollback_attempt.sqlite")
    run_migrations(db_path)
    pool = SQLiteConnectionPool(db_path, max_size=2)
    try:
        processor = BackgroundProcessor(pool=pool, retry_delay=0.05)
        assert processor._ingest_lease_enabled  # noqa: SLF001
        with pool.connection() as db:
            db.executescript(
                """
                CREATE TABLE caller_marker (id INTEGER PRIMARY KEY);
                CREATE TRIGGER refuse_durable_attempt
                BEFORE INSERT ON file_ingest_attempts
                WHEN NEW.job_id IS NOT NULL
                BEGIN
                    SELECT RAISE(ABORT, 'intentional attempt insert failure');
                END;
                """
            )
            db.execute(
                "INSERT INTO files (id, file_path, file_name, file_size, vault_id, status) "
                "VALUES (30, '/fake/first.txt', 'first.txt', 1, 1, 'pending')"
            )
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO caller_marker VALUES (7)")
            accepted = await processor.enqueue(
                "/fake/first.txt", 1, file_id=30, conn=db,
                attempt_metadata={"actor_id": "17", "batch_id": None, "origin": "upload", "original_filename": "first.txt"},
            )
            assert accepted is True
            assert db.in_transaction
            db.commit()
            assert db.execute("SELECT id FROM caller_marker").fetchone()[0] == 7
            assert db.execute("SELECT COUNT(*) FROM jobs WHERE queue='ingestion'").fetchone()[0] == 0
            attempt, = db.execute("SELECT id, job_id FROM file_ingest_attempts WHERE file_id=30").fetchall()
            assert attempt["job_id"] is None
            assert processor.queue.qsize() == 1
            queued = processor.queue.get_nowait()
            processor.queue.task_done()
            assert queued.user_attempt_id == attempt["id"]
            assert queued.attempt_recorded is not None and queued.attempt_recorded.is_set()
    finally:
        pool.close_all()


@pytest.mark.asyncio
async def test_capped_upload_outcome_survives_later_upload_and_real_retry(tmp_path, monkeypatch):
    path = str(tmp_path / "cap-history.sqlite")
    run_migrations(path)
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", True)
    for flag in ("wiki_enabled", "kms_enabled", "wiki_kms_job_lease_enabled", "reindex_job_lease_enabled"):
        monkeypatch.setattr(settings, flag, False)
    pool = SQLiteConnectionPool(path, max_size=2)
    try:
        processor = BackgroundProcessor(pool=pool)
        with pool.connection() as db:
            db.execute(
                "INSERT INTO files (id, file_path, file_name, file_size, vault_id, status) "
                "VALUES (30, '/fake/source_1.txt', 'source.txt', 1, 1, 'processing')"
            )
            db.commit()

        first = {"actor_id": "17", "batch_id": "first", "origin": "upload", "original_filename": "source.txt"}
        assert await processor.enqueue("/fake/source_1.txt", 1, file_id=30, attempt_metadata=first)
        with pool.connection() as db:
            first_job = db.execute("SELECT job_id FROM file_ingest_attempts WHERE file_id=30").fetchone()[0]
            db.execute(
                "UPDATE jobs SET status='running', worker_id='old-worker', "
                "heartbeat_at='2000-01-01 00:00:00', attempts=? WHERE id=?",
                (settings.jobs_max_attempts, first_job),
            )
            db.commit()

        await processor._janitor_sweep_ingestion()
        with pool.connection() as db:
            assert db.execute(
                "SELECT settled_status FROM file_ingest_attempts WHERE job_id=?", (first_job,)
            ).fetchone()[0] == "error"
            assert db.execute("SELECT status FROM files WHERE id=30").fetchone()[0] == "error"

        second = {"actor_id": "17", "batch_id": "second", "origin": "upload", "original_filename": "source.txt"}
        assert await processor.enqueue("/fake/source_1.txt", 1, file_id=30, attempt_metadata=second)
        with pool.connection() as db:
            rows, _ = _collect_snapshot(db, "[1]", False, 17, 50)
            historical = [row for row in rows if row.historical_upload]
            assert len(historical) == 1
            old = historical[0]
            assert old.status == "error"
            assert old.attempts[0]["status"] == "error"
            assert old.upload_group["unresolved_failure_count"] == 1
            lease = JobLease(db)
            claim = lease.claim("ingestion", "new-worker")
            assert claim is not None
            db.execute("UPDATE files SET status='indexed' WHERE id=30")
            db.commit()

        assert await processor._settle_ingest_job(claim["id"], "new-worker", "complete")
        retry = {"actor_id": "17", "batch_id": None, "origin": "retry", "original_filename": "source_1.txt"}
        assert await processor.enqueue(
            "/fake/source_1.txt", 1, file_id=30, _dedupe_existing_job=True, attempt_metadata=retry
        )
        with pool.connection() as db:
            attempts = db.execute(
                "SELECT attempt_number, origin, original_filename FROM file_ingest_attempts "
                "WHERE file_id=30 ORDER BY attempt_number"
            ).fetchall()
            assert [tuple(row) for row in attempts] == [
                (1, "upload", "source.txt"),
                (2, "upload", "source.txt"),
                (3, "retry", "source_1.txt"),
            ]
    finally:
        pool.close_all()
