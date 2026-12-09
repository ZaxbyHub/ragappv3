"""Issue #1166 maintainer extra X3: the document detail response names the
document's vault and its uploader.

GET /api/documents/{id} adds ``vault_name`` and ``uploaded_by`` ({username,
full_name}) for a caller who may READ the document's vault. The uploader comes
from the upload audit row (``document_actions`` action='upload',
status='success'); a document with no such row (scan/sync ingest, audit
disabled) or one uploaded by a service account reports ``uploaded_by: null``.
A caller without read access gets the existing 403 and no vault/uploader data.

Route harness: real ``init_db`` schema in a temp dir, the documents router on a
bare FastAPI app, ``get_db`` / auth / policy dependency overrides (the
``test_tags_routes.py`` pattern).
"""

import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import (
    get_current_active_user,
    get_current_user_or_service_account,
    get_db,
    get_evaluate_policy,
)
from app.api.routes.documents import router as documents_router
from app.models.database import SQLiteConnectionPool, init_db

READER = {
    "id": 7,
    "username": "reader",
    "full_name": "Rita Reader",
    "role": "member",
    "is_active": True,
    "must_change_password": False,
}


@pytest.fixture()
def env(tmp_path):
    # pytest's tmp_path is cleaned up by pytest (a bare mkdtemp leaked a dir
    # per test).
    db_path = str(tmp_path / "app.db")
    init_db(db_path)
    pool = SQLiteConnectionPool(db_path, max_size=4)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "INSERT INTO users (id, username, hashed_password, full_name, role) "
        "VALUES (3, 'uma', 'x', 'Uma Uploader', 'member')"
    )
    conn.execute(
        "INSERT INTO users (id, username, hashed_password, full_name, role) "
        "VALUES (4, 'later', 'x', 'Later Person', 'member')"
    )
    conn.execute("INSERT INTO vaults (id, name, description) VALUES (11, 'Contracts', '')")
    conn.execute("INSERT INTO vaults (id, name, description) VALUES (12, 'Secret', '')")

    def add_file(file_id: int, vault_id: int) -> None:
        conn.execute(
            "INSERT INTO files (id, vault_id, file_path, file_name, file_size, status) "
            "VALUES (?, ?, ?, ?, 10, 'indexed')",
            (file_id, vault_id, f"/tmp/{file_id}.txt", f"{file_id}.txt"),
        )

    def audit(file_id: int, user_id: str, action: str = "upload", status: str = "success"):
        conn.execute(
            "INSERT INTO document_actions (file_id, action, status, user_id, hmac_sha256) "
            "VALUES (?, ?, ?, ?, 'h')",
            (file_id, action, status, user_id),
        )

    add_file(101, 11)
    audit(101, "3")  # Uma uploaded it ...
    audit(101, "4")  # ... a later re-upload row does not change the uploader
    audit(101, "4", action="delete", status="failure")
    add_file(102, 11)  # no upload audit row (scan/sync ingest)
    add_file(103, 11)
    audit(103, "sa:3")  # service account: never matched to users.id 3
    audit(103, "unknown")
    add_file(104, 11)
    audit(104, "3sa")  # SQLite CASTs "3sa" to 3: only the digits filter refuses it
    add_file(105, 11)
    audit(105, "3", status="failure")  # a failed upload is not the uploader
    audit(105, "4")
    add_file(201, 12)  # in a vault the reader cannot read
    audit(201, "3")
    conn.commit()
    conn.close()

    app = FastAPI()
    app.include_router(documents_router, prefix="/api")

    def override_get_db():
        c = pool.get_connection()
        try:
            yield c
        finally:
            pool.release_connection(c)

    async def evaluate(user, resource_type, resource_id, action):
        # The reader may read vault 11 only.
        return resource_type == "vault" and resource_id == 11 and action == "read"

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_active_user] = lambda: READER
    app.dependency_overrides[get_current_user_or_service_account] = lambda: READER
    app.dependency_overrides[get_evaluate_policy] = lambda: evaluate

    client = TestClient(app)
    try:
        yield client
    finally:
        app.dependency_overrides.clear()
        pool.close_all()


def test_detail_names_vault_and_first_uploader(env):
    resp = env.get("/api/documents/101")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["vault_id"] == 11
    assert body["vault_name"] == "Contracts"
    assert body["uploaded_by"] == {"username": "uma", "full_name": "Uma Uploader"}


def test_detail_without_upload_audit_reports_no_uploader(env):
    resp = env.get("/api/documents/102")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["vault_name"] == "Contracts"
    assert body["uploaded_by"] is None


def test_service_account_upload_is_not_attributed_to_a_user(env):
    resp = env.get("/api/documents/103")
    assert resp.status_code == 200, resp.text
    # "sa:3" must never resolve to users.id 3 ("uma").
    assert resp.json()["uploaded_by"] is None


def test_non_numeric_user_id_with_numeric_prefix_is_not_attributed(env):
    resp = env.get("/api/documents/104")
    assert resp.status_code == 200, resp.text
    assert resp.json()["uploaded_by"] is None


def test_failed_upload_row_does_not_name_the_uploader(env):
    resp = env.get("/api/documents/105")
    assert resp.status_code == 200, resp.text
    assert resp.json()["uploaded_by"] == {"username": "later", "full_name": "Later Person"}


def test_unreadable_vault_leaks_neither_vault_nor_uploader(env):
    resp = env.get("/api/documents/201")
    assert resp.status_code == 403
    text = resp.text
    assert "Secret" not in text
    assert "uma" not in text and "Uma Uploader" not in text
