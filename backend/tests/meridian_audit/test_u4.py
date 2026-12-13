"""Frozen AC05–AC10 coverage for the admin stuck-state report."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager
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
            completed_at TEXT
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
        {"file_id": 81, "vault_id": 4, "attempts": MAX_VECTOR_DELETE_ATTEMPTS}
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


def _api(conn):
    app = FastAPI()
    app.include_router(admin.router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: conn
    return app


def _admin_client(conn):
    app = _api(conn)
    app.dependency_overrides[get_current_active_user] = lambda: {"id": 1, "role": "admin"}
    return TestClient(app)


def test_u4_ac08_member_is_forbidden(conn):
    """A member does not receive administrative diagnostics."""
    app = _api(conn)

    app.dependency_overrides[get_current_active_user] = lambda: {"id": 2, "role": "member"}
    with TestClient(app) as client:
        assert client.get("/api/admin/stuck-states").status_code == 403


def test_u4_ac09_unauthenticated_request_is_rejected(conn):
    """The real admin dependency rejects a request without credentials."""
    with TestClient(_api(conn)) as client:
        assert client.get("/api/admin/stuck-states").status_code == 401


def test_u4_ac10(conn, monkeypatch):
    """The empty state reports every total as zero and a UTC refresh instant."""
    app = _api(conn)
    app.dependency_overrides[get_current_active_user] = lambda: {"id": 1, "role": "admin"}
    with TestClient(app) as client:
        response = client.get("/api/admin/stuck-states")
    assert response.status_code == 200
    body = response.json()
    assert body["last_refreshed_at"].endswith("Z")
    assert body["jobs_max_attempts"] == admin.settings.jobs_max_attempts
    assert body["vector_delete_count"] == 0
    assert body["lease_job_count"] == 0
    assert body["lease_jobs_by_queue"] == []
    assert body["draft_job_count"] == 0
    assert body["draft_jobs"] == []
