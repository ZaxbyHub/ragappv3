"""Frozen AC05–AC10 coverage for the admin stuck-state report."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_current_active_user, get_db
from app.api.routes import admin
from app.services.background_tasks import (
    MAX_VECTOR_DELETE_ATTEMPTS,
    BackgroundProcessor,
)
from app.services.draft_job_processor import DraftJobProcessor
from app.services.draft_store import DraftStore
from app.services.job_lease import JobLease, ensure_jobs_schema


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE vector_delete_pending (
            id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL,
            vault_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE draft_jobs (
            id INTEGER PRIMARY KEY, draft_id INTEGER NOT NULL, vault_id INTEGER NOT NULL,
            job_type TEXT NOT NULL, status TEXT NOT NULL, worker_id TEXT,
            heartbeat_at TEXT, attempts INTEGER NOT NULL, error_code TEXT,
            error_message TEXT, input_id INTEGER,
            completed_at TEXT
        );
        CREATE TABLE draft_inputs (
            id INTEGER PRIMARY KEY, parse_status TEXT, parse_error TEXT, updated_at TEXT
        );
        """
    )
    ensure_jobs_schema(connection)
    yield connection
    connection.close()


def test_u4_ac05(conn):
    """Capped vector deletion work appears with stable file identifiers."""
    conn.executemany(
        "INSERT INTO vector_delete_pending(file_id, vault_id, attempts) VALUES (?, ?, ?)",
        [(81, 4, MAX_VECTOR_DELETE_ATTEMPTS), (82, 4, MAX_VECTOR_DELETE_ATTEMPTS - 1)],
    )
    @asynccontextmanager
    async def connection_async():
        yield conn

    vector = SimpleNamespace(delete_by_file=AsyncMock(return_value=1))
    processor = SimpleNamespace(
        processor=SimpleNamespace(pool=SimpleNamespace(connection_async=connection_async), vector_store=vector)
    )
    asyncio.run(BackgroundProcessor.retry_pending_vector_deletes(processor))
    assert [call.args for call in vector.delete_by_file.await_args_list] == [("82",)]

    with _admin_client(conn) as client:
        response = client.get("/api/admin/stuck-states")
    assert response.status_code == 200
    body = response.json()
    assert body["vector_delete_count"] == 1
    assert body["vector_deletes"] == [
        {"id": 1, "file_id": 81, "vault_id": 4, "attempts": MAX_VECTOR_DELETE_ATTEMPTS}
    ]


def test_u4_ac06(conn):
    """Capped reclaims count despite an older error; ordinary failures do not."""
    cap = admin.settings.jobs_max_attempts
    conn.executemany(
        "INSERT INTO jobs(id, queue, status, worker_id, heartbeat_at, attempts, error, completed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        [
            (1, "ingestion", "running", "worker-1", "2000-01-01 00:00:00", cap, "earlier_error"),
            (2, "ingestion", "failed", "worker-2", "2026-12-01 00:00:00", cap, "worker_error"),
            (3, "ingestion", "failed", None, None, cap, "lease_disabled_rollback"),
            (4, "wiki", "failed", None, None, cap - 1, "lease_attempt_cap_exceeded"),
            (5, "ingestion", "running", "worker-5", "2000-01-01 00:00:00", cap, None),
        ],
    )
    conn.commit()
    assert JobLease(conn, reclaim_timeout_seconds=60, max_attempts=cap).reclaim_expired("ingestion") == 2
    assert conn.execute("SELECT error FROM jobs WHERE id=5").fetchone()[0] == "lease_attempt_cap_exceeded"
    with _admin_client(conn) as client:
        response = client.get("/api/admin/stuck-states")
    assert response.status_code == 200
    body = response.json()
    assert body["lease_job_count"] == 2
    queue, = body["lease_jobs_by_queue"]
    assert queue["queue"] == "ingestion"
    assert queue["count"] == 2
    assert {item["id"] for item in queue["items"]} == {1, 5}


def test_u4_ac07(conn):
    """Capped draft reclaims remain visible when an earlier error code survives."""
    cap = admin.settings.jobs_max_attempts
    conn.executemany(
        "INSERT INTO draft_jobs(id, draft_id, vault_id, job_type, status, worker_id, "
        "heartbeat_at, attempts, error_code, completed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        [
            (10, 40, 4, "compile", "failed", None, None, cap, "earlier_code"),
            (11, 41, 4, "compile", "failed", "worker-11", "2026-12-01 00:00:00", cap, "other"),
            (12, 42, 4, "compile", "failed", None, None, cap - 1, "lease_attempt_cap_exceeded"),
        ],
    )
    with _admin_client(conn) as client:
        response = client.get("/api/admin/stuck-states")
    assert response.status_code == 200
    assert response.json()["draft_job_count"] == 1
    assert response.json()["draft_jobs"] == [
        {"id": 10, "draft_id": 40, "vault_id": 4, "job_type": "compile", "attempts": cap}
    ]


def test_u4_ac07_reports_a_job_reclaimed_by_the_draft_janitor(conn, monkeypatch):
    """The report sees a terminal failure produced by the real janitor path."""
    cap = admin.settings.jobs_max_attempts
    conn.execute("INSERT INTO draft_inputs(id, parse_status) VALUES (100, 'running')")
    conn.execute(
        "INSERT INTO draft_jobs(id, draft_id, vault_id, job_type, status, worker_id, "
        "heartbeat_at, attempts, input_id) VALUES (20, 50, 4, 'parse_input', 'running', "
        "'worker-20', '2000-01-01 00:00:00', ?, 100)",
        (cap,),
    )
    conn.commit()

    @contextmanager
    def connection():
        yield conn

    monkeypatch.setattr(DraftStore, "recover_orphaned_parse_jobs", lambda self, heartbeat_cutoff=None: 0)
    monkeypatch.setattr(DraftStore, "recover_orphaned_compile_jobs", lambda self, heartbeat_cutoff=None: 0)
    processor = DraftJobProcessor(
        pool=SimpleNamespace(connection=connection), storage=None, extraction=None
    )
    assert processor._reclaim_expired_leases() == 1
    stored = conn.execute("SELECT status, error_code FROM draft_jobs WHERE id=20").fetchone()
    assert tuple(stored) == ("failed", "lease_attempt_cap_exceeded")

    with _admin_client(conn) as client:
        response = client.get("/api/admin/stuck-states")
    assert response.status_code == 200
    assert response.json()["draft_jobs"] == [
        {"id": 20, "draft_id": 50, "vault_id": 4, "job_type": "parse_input", "attempts": cap}
    ]


def test_stuck_state_record_resolves_beyond_summary_limit(conn):
    conn.executemany(
        "INSERT INTO vector_delete_pending(id, file_id, vault_id, attempts) VALUES (?, ?, ?, ?)",
        [
            (record_id, 1000 + record_id, 4, MAX_VECTOR_DELETE_ATTEMPTS)
            for record_id in range(1, admin.STUCK_STATE_ITEM_LIMIT + 2)
        ],
    )
    with _admin_client(conn) as client:
        summary = client.get("/api/admin/stuck-states")
        uncapped_record = client.get("/api/admin/stuck-states/records/vector-delete/1")
        missing_record = client.get("/api/admin/stuck-states/records/vector-delete/999")

    assert summary.status_code == 200
    assert summary.json()["vector_delete_count"] == admin.STUCK_STATE_ITEM_LIMIT + 1
    assert len(summary.json()["vector_deletes"]) == admin.STUCK_STATE_ITEM_LIMIT
    assert 1 not in {item["id"] for item in summary.json()["vector_deletes"]}
    assert uncapped_record.status_code == 200
    assert uncapped_record.json() == {
        "kind": "vector-delete",
        "record_id": 1,
        "attempts": MAX_VECTOR_DELETE_ATTEMPTS,
        "attempt_cap": MAX_VECTOR_DELETE_ATTEMPTS,
        "file_id": 1001,
        "vault_id": 4,
        "draft_id": None,
        "job_type": None,
    }
    assert missing_record.status_code == 404


def test_stuck_state_record_id_is_bounded_for_sqlite(conn):
    with _admin_client(conn) as client:
        response = client.get("/api/admin/stuck-states/records/draft-job/9223372036854775808")
    assert response.status_code == 422


def _api(conn):
    app = FastAPI()
    app.include_router(admin.router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: conn
    return app


def _admin_client(conn):
    app = _api(conn)
    app.dependency_overrides[get_current_active_user] = lambda: {"id": 1, "role": "admin"}
    return TestClient(app)


def test_u4_ac08(conn):
    """A member does not receive administrative diagnostics."""
    app = _api(conn)

    app.dependency_overrides[get_current_active_user] = lambda: {"id": 2, "role": "member"}
    with TestClient(app) as client:
        assert client.get("/api/admin/stuck-states").status_code == 403
        assert client.get("/api/admin/stuck-states/records/vector-delete/1").status_code == 403


def test_u4_ac09(conn):
    """The real admin dependency rejects a request without credentials."""
    with TestClient(_api(conn)) as client:
        assert client.get("/api/admin/stuck-states").status_code == 401
        assert client.get("/api/admin/stuck-states/records/draft-job/1").status_code == 401


def test_u4_ac10(conn):
    """The empty state reports every total as zero and a UTC refresh instant."""
    app = _api(conn)
    app.dependency_overrides[get_current_active_user] = lambda: {"id": 1, "role": "admin"}
    with TestClient(app) as client:
        started = datetime.now(timezone.utc).replace(microsecond=0)
        response = client.get("/api/admin/stuck-states")
        finished = datetime.now(timezone.utc)
    assert response.status_code == 200
    body = response.json()
    refreshed_at = datetime.fromisoformat(body["last_refreshed_at"])
    assert refreshed_at.tzinfo == timezone.utc
    assert started <= refreshed_at <= finished
    assert body["jobs_max_attempts"] == admin.settings.jobs_max_attempts
    assert body["vector_delete_count"] == 0
    assert body["lease_job_count"] == 0
    assert body["lease_jobs_by_queue"] == []
    assert body["draft_job_count"] == 0
    assert body["draft_jobs"] == []


def test_stuck_state_diagnostic_is_readable_for_a_draft_owned_by_another_user(conn):
    cap = admin.settings.jobs_max_attempts
    conn.execute("CREATE TABLE drafts (id INTEGER PRIMARY KEY, created_by INTEGER NOT NULL)")
    conn.execute("INSERT INTO drafts(id, created_by) VALUES (41, 99)")
    conn.execute(
        "INSERT INTO draft_jobs(id, draft_id, vault_id, job_type, status, attempts) "
        "VALUES (31, 41, 4, 'compile', 'failed', ?)",
        (cap,),
    )
    with _admin_client(conn) as client:
        response = client.get("/api/admin/stuck-states/records/draft-job/31")
    assert response.status_code == 200
    assert response.json() == {
        "kind": "draft-job",
        "record_id": 31,
        "attempts": cap,
        "attempt_cap": cap,
        "file_id": None,
        "vault_id": 4,
        "draft_id": 41,
        "job_type": "compile",
    }
