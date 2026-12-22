"""Document refreshes must not discard KMS edits made through the API."""

import sqlite3
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_audit1115_h2_compile import _deterministic_chunking_seams

from app.api.deps import get_current_active_user, get_db, get_evaluate_policy
from app.api.routes.kms import router
from app.config import settings
from app.models.database import init_db, run_migrations
from app.security import csrf_protect
from app.services.kms_compile_processor import KMSCompileProcessor
from app.services.kms_store import KMSStore
from app.services.wiki_compiler import WikiCompiler

ORIGINAL = "Alice Smith is the AFOMIS Director."
REFRESHED = "Bob Jones is the AFOMIS Director."
EDITS = {
    "title": "My carefully edited title",
    "body": "My carefully edited body with original notes.",
    "summary": "My carefully edited summary.",
}


@pytest.fixture
def kms(tmp_path, monkeypatch):
    path = str(tmp_path / "kms.db")
    init_db(path)
    run_migrations(path)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    assert conn.execute("SELECT 1 FROM vaults WHERE id = 1").fetchone() is not None
    conn.execute(
        "INSERT INTO files (id, vault_id, file_path, file_name, file_size, status, parsed_text) "
        "VALUES (1, 1, 'one.txt', 'one.txt', 1, 'indexed', ?)",
        (ORIGINAL,),
    )
    conn.commit()
    monkeypatch.setattr(settings, "kms_enabled", True)
    monkeypatch.setattr(settings, "kms_compile_on_ingest", True)
    monkeypatch.setattr(settings, "wiki_llm_curator_enabled", False)

    async def allow(*_args):
        return True

    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: conn
    app.dependency_overrides[get_current_active_user] = lambda: {"id": 1}
    app.dependency_overrides[get_evaluate_policy] = lambda: allow
    app.dependency_overrides[csrf_protect] = lambda: "test"

    class Pool:
        @contextmanager
        def connection(self):
            yield conn

    processor = KMSCompileProcessor(Pool())
    result = processor._compile_file(conn, KMSStore(conn), 1, 1)
    assert not result["skipped"]
    with TestClient(app) as client, _deterministic_chunking_seams():
        yield conn, client, processor, result["entry_id"]
    conn.close()


def _get(client, entry_id):
    response = client.get(f"/api/kms/entries/{entry_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _save(client, entry_id, values):
    response = client.put(f"/api/kms/entries/{entry_id}", json=values)
    assert response.status_code == 200, response.text
    for key, value in values.items():
        assert response.json()[key] == value


def _change_source(conn):
    conn.execute(
        "UPDATE files SET parsed_text = ?, file_name = ? WHERE id = 1",
        (REFRESHED, "two.txt"),
    )
    conn.commit()


@pytest.mark.parametrize("field", ["title", "body", "summary"])
def test_recompile_keeps_user_text(kms, field):
    conn, client, processor, entry_id = kms
    _save(
        client, entry_id,
        {field: EDITS[field], "status": "published", "tags": ["reviewed"]},
    )
    _change_source(conn)
    response = client.post("/api/kms/recompile?vault_id=1")
    assert response.status_code == 202, response.text
    job = KMSStore(conn).get_job(response.json()["job_id"], 1)
    assert job.trigger_type == "settings_reindex"
    result = processor._dispatch(job)
    assert result == {"compiled": 1, "skipped": 0, "total": 1}
    entry = _get(client, entry_id)
    assert entry[field] == EDITS[field], "user text not found"
    assert entry["status"] == "published"
    assert entry["tags"] == ["reviewed"]


@pytest.mark.parametrize("field", ["title", "body", "summary"])
def test_reindex_keeps_user_text(kms, field):
    conn, client, _, entry_id = kms
    # First prove this compiler path really refreshes an untouched entry.
    _change_source(conn)
    compiler = WikiCompiler(conn)
    result = compiler.compile_ingest_job(vault_id=1, input_json={"file_id": 1})
    assert not result.get("skipped"), result
    assert _get(client, entry_id)["body"] == REFRESHED
    _save(client, entry_id, {field: EDITS[field]})
    conn.execute(
        "UPDATE files SET parsed_text = ?, file_name = ? WHERE id = 1",
        (ORIGINAL, "one.txt"),
    )
    conn.commit()
    result = compiler.compile_ingest_job(vault_id=1, input_json={"file_id": 1})
    assert not result.get("skipped"), result
    entry = _get(client, entry_id)
    assert entry[field] == EDITS[field], "user text not found"


def test_status_only_save_is_not_an_edit(kms):
    conn, client, processor, entry_id = kms
    before = _get(client, entry_id)
    # The UI sends the unchanged text fields along with status and tags.
    _save(
        client, entry_id,
        {**{k: before[k] for k in EDITS}, "status": "published", "tags": ["reviewed"]},
    )
    _change_source(conn)
    result = processor._compile_vault(conn, KMSStore(conn), 1)
    assert result == {"compiled": 1, "skipped": 0, "total": 1}
    entry = _get(client, entry_id)
    assert entry["title"] == "two.txt"
    assert entry["body"] == REFRESHED
    assert REFRESHED in entry["summary"]
    assert entry["status"] == "published"
    assert entry["tags"] == ["reviewed"]
