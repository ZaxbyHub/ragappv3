"""Generation cleanup checks for safe re-upload."""

import sqlite3
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.models.database import get_pool, init_db, run_migrations
from app.services.background_tasks import BackgroundProcessor
from app.services.chunking import ProcessedChunk
from app.services.document_artifacts import ParsedDocument
from app.services.document_processor import DocumentProcessor
from app.services.vector_store import VectorStore
from tests.test_b04_extras import _DIM, _record
from tests.test_b04_idempotent_ingest import _FakeEmbeddingService

_NEW_HASH = "bbbb2222bbbb"
_OLD_HASH = "aaaa1111aaaa"


@pytest.fixture
async def index(tmp_path, monkeypatch):
    db_path = str(tmp_path / "app.db")
    init_db(db_path)
    run_migrations(db_path)
    source = tmp_path / "document.txt"
    source.write_text("new searchable text", encoding="utf-8")
    with sqlite3.connect(db_path) as conn:
        vault = conn.execute("INSERT INTO vaults (name) VALUES ('test-vault')")
        vault_id = vault.lastrowid
        row = conn.execute(
            "INSERT INTO files (vault_id, file_path, file_name, file_hash,"
            " file_size, status) VALUES (?, ?, ?, ?, ?, 'indexed')",
            (vault_id, str(source), source.name, _OLD_HASH, source.stat().st_size),
        )
        file_id = row.lastrowid

    pool = get_pool(db_path, max_size=3)
    store = VectorStore(db_path=tmp_path / "lance")
    await store.init_table(_DIM)
    embeddings = _FakeEmbeddingService(_DIM)
    processor = DocumentProcessor(
        pool=pool, embedding_service=embeddings, vector_store=store
    )
    worker = BackgroundProcessor(
        pool=pool, embedding_service=embeddings, vector_store=store
    )
    chunk = ProcessedChunk(
        text="new searchable text",
        metadata={"chunk_scale": "default", "raw_text": "new searchable text"},
        chunk_index=0,
    )
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "reupload_safe_order", True)
    monkeypatch.setattr(settings, "wiki_enabled", False)
    monkeypatch.setattr(settings, "wiki_compile_on_ingest", False)
    monkeypatch.setattr(
        processor,
        "_process_document_file",
        AsyncMock(return_value=([chunk], chunk.text, ParsedDocument(atoms=()))),
    )
    monkeypatch.setattr(
        "app.services.document_processor.compute_file_hash", lambda *_: _NEW_HASH
    )
    monkeypatch.setattr(
        "app.services.document_processor.compute_parent_windows", lambda *args, **kwargs: None
    )

    async def ingest():
        await processor.process_existing_file(
            file_id=file_id, file_path=str(source), vault_id=vault_id
        )

    def status():
        with sqlite3.connect(db_path) as conn:
            return conn.execute(
                "SELECT status FROM files WHERE id = ?", (file_id,)
            ).fetchone()[0]

    yield store, worker, ingest, file_id, status
    pool.close_all()


async def test_failed_cleanup_is_retried(index):
    store, worker, ingest, file_id, status = index
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "old searchable text")])
    delete_attempts = []

    async def fail_stale_delete(table, predicate):
        delete_attempts.append(predicate)
        raise RuntimeError("injected old-generation delete failure")

    with patch.object(type(store.table), "delete", new=fail_stale_delete):
        await ingest()

    assert len(delete_attempts) == 1
    assert len(await store.get_chunks_by_uid([old_id])) == 1
    assert status() != "indexed"
    await worker.retry_pending_vector_deletes()

    assert status() == "indexed"
    assert len(await store.get_chunks_by_uid([old_id])) == 0
    assert await store.count_by_file(str(file_id)) == 1


async def test_first_ingest_records_nothing(index):
    store, worker, ingest, file_id, status = index
    await ingest()
    assert status() == "indexed"

    original_delete = store.table.delete
    with patch.object(store.table, "delete", wraps=original_delete) as delete:
        await worker.retry_pending_vector_deletes()
        delete.assert_not_awaited()

    assert await store.count_by_file(str(file_id)) == 1
