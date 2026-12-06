"""Regression tests for vault-scoped document permission behavior."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _db_pool import SimpleConnectionPool
from fastapi.testclient import TestClient

from app.api.deps import get_current_active_user, get_db, get_vector_store
from app.main import app
from app.models.database import init_db, run_migrations


@pytest.fixture()
def permission_client():
    temp_dir = tempfile.mkdtemp()
    db_path = str(Path(temp_dir) / "app.db")
    init_db(db_path)
    run_migrations(db_path)
    pool = SimpleConnectionPool(db_path)

    vector_store = MagicMock()
    vector_store.db = MagicMock()
    vector_store.db.list_tables = AsyncMock(
        return_value=SimpleNamespace(
            tables=["chunks"], page_token=None
        )
    )
    vector_store.db.open_table = AsyncMock(return_value=MagicMock())
    vector_store.delete_by_file = AsyncMock(return_value=1)

    def override_get_db():
        conn = pool.get_connection()
        try:
            yield conn
        finally:
            pool.release_connection(conn)

    current_user = {"id": 2, "username": "admin", "role": "admin", "is_active": True}

    async def override_user():
        return current_user

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_vector_store] = lambda: vector_store

    conn = pool.get_connection()
    try:
        conn.execute(
            "INSERT INTO users (id, username, hashed_password, role) VALUES (?, ?, ?, ?)",
            (2, "admin", "fake", "admin"),
        )
        conn.execute(
            "INSERT INTO users (id, username, hashed_password, role) VALUES (?, ?, ?, ?)",
            (3, "member", "fake", "member"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO vaults (id, name, description, visibility) VALUES (?, ?, ?, ?)",
            (1, "Default Vault", "", "private"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO vaults (id, name, description, visibility) VALUES (?, ?, ?, ?)",
            (2, "Admin Vault", "", "private"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO vaults (id, name, description, visibility) VALUES (?, ?, ?, ?)",
            (3, "Other Vault", "", "private"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO vaults (id, name, description, visibility) VALUES (?, ?, ?, ?)",
            (4, "Public Vault", "", "public"),
        )
        conn.execute(
            "INSERT INTO vault_members (vault_id, user_id, permission) VALUES (?, ?, ?)",
            (2, 2, "admin"),
        )
        conn.execute(
            "INSERT INTO vault_members (vault_id, user_id, permission) VALUES (?, ?, ?)",
            (1, 3, "write"),
        )
        conn.execute(
            "INSERT INTO files (id, file_name, file_path, file_size, status, vault_id) VALUES (?, ?, ?, ?, ?, ?)",
            (1, "allowed.txt", "/tmp/allowed.txt", 1, "indexed", 2),
        )
        conn.execute(
            "INSERT INTO files (id, file_name, file_path, file_size, status, vault_id) VALUES (?, ?, ?, ?, ?, ?)",
            (2, "blocked.txt", "/tmp/blocked.txt", 1, "indexed", 3),
        )
        conn.execute(
            "INSERT INTO files (id, file_name, file_path, file_size, status, vault_id) VALUES (?, ?, ?, ?, ?, ?)",
            (3, "default.txt", "/tmp/default.txt", 1, "indexed", 1),
        )
        conn.commit()
    finally:
        pool.release_connection(conn)

    from app.limiter import limiter as _limiter
    _limiter.reset()

    client = TestClient(app)
    yield client, pool, vector_store, current_user

    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_active_user, None)
    app.dependency_overrides.pop(get_vector_store, None)
    pool.close_all()
    shutil.rmtree(temp_dir, ignore_errors=True)


def _file_exists(pool: SimpleConnectionPool, file_id: int) -> bool:
    conn = pool.get_connection()
    try:
        row = conn.execute("SELECT id FROM files WHERE id = ?", (file_id,)).fetchone()
        return row is not None
    finally:
        pool.release_connection(conn)


def test_app_admin_with_vault_admin_can_delete_single_document(permission_client):
    client, pool, vector_store, _ = permission_client

    with patch("app.services.wiki_store.WikiStore.mark_claims_stale_by_file") as stale:
        response = client.delete("/api/documents/1")

    assert response.status_code == 200
    assert not _file_exists(pool, 1)
    vector_store.delete_by_file.assert_awaited_once_with("1")
    stale.assert_called_once_with(1, 2)


def test_app_admin_without_vault_admin_cannot_delete_single_document(permission_client):
    client, pool, vector_store, _ = permission_client

    response = client.delete("/api/documents/2")

    assert response.status_code == 403
    assert _file_exists(pool, 2)
    vector_store.delete_by_file.assert_not_awaited()


def test_batch_delete_is_per_file_vault_admin_scoped(permission_client):
    client, pool, vector_store, _ = permission_client

    with patch("app.services.wiki_store.WikiStore.mark_claims_stale_by_file") as stale:
        response = client.post(
            "/api/documents/batch",
            json={"file_ids": ["1", "2", "not-an-id"]},
        )

    assert response.status_code == 200
    assert response.json() == {"deleted_count": 1, "failed_ids": ["2", "not-an-id"]}
    assert not _file_exists(pool, 1)
    assert _file_exists(pool, 2)
    vector_store.delete_by_file.assert_awaited_once_with("1")
    stale.assert_called_once_with(1, 2)


def test_write_only_default_vault_user_cannot_delete(permission_client):
    client, pool, vector_store, current_user = permission_client
    current_user.update({"id": 3, "username": "member", "role": "member"})

    response = client.delete("/api/documents/3")

    assert response.status_code == 403
    assert _file_exists(pool, 3)
    vector_store.delete_by_file.assert_not_awaited()


def test_vault_list_includes_effective_permission_and_public_read(permission_client):
    client, _, _, current_user = permission_client
    current_user.update({"id": 3, "username": "member", "role": "member"})

    # Regular users list via /vaults/accessible; /vaults is admin-only.
    response = client.get("/api/vaults/accessible")

    assert response.status_code == 200
    vaults = {vault["id"]: vault for vault in response.json()["vaults"]}
    assert vaults[1]["current_user_permission"] == "write"
    assert vaults[4]["current_user_permission"] == "read"
    assert 2 not in vaults
    assert 3 not in vaults


def test_vault_create_response_returns_creator_admin_permission(permission_client):
    client, _, _, current_user = permission_client
    current_user.update({"id": 3, "username": "member", "role": "member"})

    response = client.post("/api/vaults", json={"name": "Created By Member"})

    assert response.status_code == 201
    assert response.json()["current_user_permission"] == "admin"


@pytest.mark.parametrize("delete_kind", ["single", "batch"])
def test_delete_with_legacy_lint_schema_preserves_sole_source_claim(
    permission_client, tmp_path, delete_kind
):
    """A failed lint-origin migration must block destructive document cleanup."""
    from app.services.wiki_store import WikiStore

    client, pool, vector_store, _ = permission_client
    physical_file = tmp_path / "legacy-origin.txt"
    physical_file.write_text("The source record proves this sole-source claim.", encoding="utf-8")

    conn = pool.get_connection()
    try:
        conn.execute(
            "UPDATE files SET file_path = ? WHERE id = ?",
            (str(physical_file), 1),
        )
        store = WikiStore(conn)
        claim = store.create_claim(
            vault_id=2,
            claim_text="The source record proves this sole-source claim.",
            source_type="document",
            status="active",
        )
        store.attach_source(
            claim_id=claim.id,
            source_kind="document",
            file_id=1,
            source_label="file:1",
            quote="The source record proves this sole-source claim.",
            confidence=1.0,
        )
        conn.commit()
        # Reproduce an older database whose startup migration did not add origin.
        conn.execute("ALTER TABLE wiki_lint_findings DROP COLUMN origin")
        conn.commit()
    finally:
        pool.release_connection(conn)

    with patch("app.api.routes.documents._unlink_document_file") as unlink:
        if delete_kind == "single":
            response = client.delete("/api/documents/1")
            assert response.status_code == 500
        else:
            response = client.post("/api/documents/batch", json={"file_ids": ["1"]})
            assert response.status_code == 200
            assert response.json() == {"deleted_count": 0, "failed_ids": ["1"]}
        unlink.assert_not_called()

    assert _file_exists(pool, 1)
    assert physical_file.is_file()
    vector_store.delete_by_file.assert_not_awaited()

    conn = pool.get_connection()
    try:
        claim_row = conn.execute(
            "SELECT status FROM wiki_claims WHERE id = ?", (claim.id,)
        ).fetchone()
        assert claim_row is not None
        assert claim_row["status"] == "active"
        source_row = conn.execute(
            "SELECT file_id FROM wiki_claim_sources WHERE claim_id = ?",
            (claim.id,),
        ).fetchone()
        assert source_row is not None
        assert source_row["file_id"] == 1
    finally:
        pool.release_connection(conn)


@pytest.mark.parametrize("vector_outcome", ["success", "failure", "offline"])
def test_single_delete_commits_pending_vector_tombstone_before_cleanup(
    permission_client, vector_outcome, caplog
):
    """Vector cleanup observes committed DB state and a durable retry intent."""
    from app.services.wiki_store import WikiStore

    client, pool, vector_store, _ = permission_client
    conn = pool.get_connection()
    try:
        db_path = conn.execute("PRAGMA database_list").fetchone()[2]
        store = WikiStore(conn)
        claim = store.create_claim(
            vault_id=2,
            claim_text="This document is the only source for this claim.",
            source_type="document",
            status="active",
        )
        store.attach_source(
            claim_id=claim.id,
            source_kind="document",
            file_id=1,
            source_label="file:1",
            quote="This document is the only source for this claim.",
            confidence=1.0,
        )
        conn.commit()
    finally:
        pool.release_connection(conn)

    observed = []
    private_error_hint = "simulated vector store outage at /tenant/private/index"

    async def inspect_committed_state_then_delete(_file_id):
        external_conn = sqlite3.connect(db_path)
        external_conn.row_factory = sqlite3.Row
        try:
            file_row = external_conn.execute(
                "SELECT id FROM files WHERE id = ?", (1,)
            ).fetchone()
            claim_row = external_conn.execute(
                "SELECT status FROM wiki_claims WHERE id = ?", (claim.id,)
            ).fetchone()
            pending_rows = external_conn.execute(
                "SELECT id FROM vector_delete_pending WHERE file_id = ?", (1,)
            ).fetchall()
        finally:
            external_conn.close()

        # A second connection proves both the delete transaction and the retry
        # intent were committed before the external vector-store call began.
        observed.append((file_row is None, claim_row["status"] if claim_row else None, len(pending_rows)))
        if vector_outcome == "failure":
            raise RuntimeError(private_error_hint)
        return 1

    vector_store.delete_by_file.side_effect = inspect_committed_state_then_delete
    if vector_outcome == "offline":
        vector_store.db = None
    caplog.set_level("DEBUG", logger="app.api.routes.documents")
    response = client.delete("/api/documents/1")

    assert response.status_code == 200
    assert observed == ([] if vector_outcome == "offline" else [(True, "superseded", 1)])
    if vector_outcome == "failure":
        route_logs = [record for record in caplog.records if record.name == "app.api.routes.documents"]
        warnings = [record for record in route_logs if record.levelname == "WARNING"]
        assert any(
            "file_id=1" in record.getMessage() and "RuntimeError" in record.getMessage()
            for record in warnings
        )
        assert all(
            private_error_hint not in record.getMessage() and record.exc_info is None
            for record in warnings
        )
        assert any(
            record.levelname == "DEBUG"
            and record.exc_info
            and str(record.exc_info[1]) == private_error_hint
            for record in route_logs
        )
    conn = pool.get_connection()
    try:
        remaining_pending = conn.execute(
            "SELECT id FROM vector_delete_pending WHERE file_id = ?", (1,)
        ).fetchall()
        claim_row = conn.execute(
            "SELECT status FROM wiki_claims WHERE id = ?", (claim.id,)
        ).fetchone()
        assert conn.execute("SELECT id FROM files WHERE id = ?", (1,)).fetchone() is None
        assert claim_row is not None and claim_row["status"] == "superseded"
        assert len(remaining_pending) == (0 if vector_outcome == "success" else 1)
    finally:
        pool.release_connection(conn)
