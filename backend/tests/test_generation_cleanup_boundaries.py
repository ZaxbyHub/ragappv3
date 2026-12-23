"""Boundary checks for generation cleanup handoff and failed vector writes."""

import json
import sqlite3
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.models import migration_journal
from app.models.database import get_pool, init_db, run_migrations
from app.services.background_tasks import INGESTION_QUEUE, BackgroundProcessor
from app.services.chunking import ProcessedChunk
from app.services.document_artifacts import ParsedDocument
from app.services.document_processor import DocumentProcessor, GenerationCleanupPending
from app.services.vector_store import (
    VectorStore,
    VectorStoreError,
    publish_index_generation,
)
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
        vault_id = conn.execute(
            "INSERT INTO vaults (name) VALUES ('test-vault')"
        ).lastrowid
        file_id = conn.execute(
            "INSERT INTO files (vault_id, file_path, file_name, file_hash, "
            "file_size, status) VALUES (?, ?, ?, ?, ?, 'indexed')",
            (vault_id, str(source), source.name, _OLD_HASH, source.stat().st_size),
        ).lastrowid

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
    worker.processor = processor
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
        "app.services.document_processor.compute_parent_windows",
        lambda *args, **kwargs: None,
    )

    async def ingest(**kwargs):
        await processor.process_existing_file(
            file_id=file_id, file_path=str(source), vault_id=vault_id, **kwargs
        )

    def file_state():
        with sqlite3.connect(db_path) as conn:
            return conn.execute(
                "SELECT status, phase, phase_message, error_message FROM files WHERE id = ?",
                (file_id,),
            ).fetchone()

    def cleanup_rows():
        with sqlite3.connect(db_path) as conn:
            return conn.execute(
                "SELECT file_id, vault_id, vector_ingest_token, ready_to_finalize, attempts "
                "FROM vector_generation_cleanup_pending WHERE file_id = ?",
                (file_id,),
            ).fetchall()

    yield store, worker, ingest, file_id, file_state, cleanup_rows, db_path
    pool.close_all()


async def test_first_ingest_has_no_cleanup_intent(index):
    store, worker, ingest, file_id, file_state, cleanup_rows, _db_path = index

    await ingest()

    assert file_state()[0] == "indexed"
    assert cleanup_rows() == []
    with patch.object(store.table, "delete", new=AsyncMock()) as delete:
        await worker.retry_pending_vector_deletes()
        delete.assert_not_awaited()
    assert await store.count_by_file(str(file_id)) == 1


async def test_reset_delete_failure_never_falls_back_to_append(tmp_path):
    store = VectorStore(db_path=tmp_path / "lance")
    await store.init_table(_DIM)
    file_id = 8
    prefix = "8_eeee5555_"
    old = _record(f"{prefix}default_0", file_id, "old layout")
    replacement = _record(f"{prefix}default_1", file_id, "new layout")
    await store.add_chunks([old], generation_prefix=prefix)
    fault = RuntimeError("injected layout reset delete failure")

    with patch.object(store.table, "delete", new=AsyncMock(side_effect=fault)) as delete:
        with patch.object(store.table, "add", new=AsyncMock()) as add:
            with pytest.raises(VectorStoreError) as raised:
                await store.add_chunks([replacement], generation_prefix=prefix)

    delete.assert_awaited_once()
    add.assert_not_awaited()
    assert raised.value.__cause__ is fault
    assert await store.count_by_file(str(file_id)) == 1
    rows = await store.get_chunks_by_uid([old["id"], replacement["id"]])
    assert [row["id"] for row in rows] == [old["id"]]


async def test_cleanup_retry_cap_marks_file_selectable_error(index):
    store, worker, ingest, file_id, file_state, cleanup_rows, _db_path = index
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "old searchable text")])
    fault = RuntimeError("injected old-generation delete failure")

    with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=fault)):
        await ingest()
        assert file_state()[:3] == (
            "processing", "writing_index", "Waiting for stale-chunk cleanup"
        )
        assert cleanup_rows() and cleanup_rows()[0][3] == 1

        await worker.processor.retry_generation_cleanups(max_attempts=2)
        assert file_state()[0] == "processing"
        await worker.processor.retry_generation_cleanups(max_attempts=2)

    status, phase, _phase_message, error_message = file_state()
    assert status == "error"
    assert phase == "error"
    assert error_message == (
        "VECTOR_STORE_FAILED: Stale chunk cleanup did not complete. Retry indexing."
    )
    assert cleanup_rows()[0][4] == 2
    assert len(await store.get_chunks_by_uid([old_id])) == 1
    assert await store.count_by_file(str(file_id)) == 2


@pytest.mark.parametrize("later_hash", [_OLD_HASH, "cccc3333cccc"])
async def test_superseded_cleanup_cannot_delete_a_later_generation(index, later_hash):
    store, worker, ingest, file_id, _file_state, cleanup_rows, db_path = index
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "original text")])
    with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
        await ingest()
    assert cleanup_rows()[0][3] == 1

    later_prefix = f"{file_id}_{later_hash[:8]}_"
    later_id = later_prefix + "default_0"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE files SET vector_ingest_token = ? WHERE id = ?", ("newer", file_id)
        )
    await store.add_chunks(
        [_record(later_id, file_id, "latest text")], generation_prefix=later_prefix
    )

    await worker.retry_pending_vector_deletes()

    assert cleanup_rows() == []
    assert (await store.get_chunks_by_uid([later_id]))[0]["text"] == "latest text"


async def test_cleanup_pending_cancel_unwinds_both_generations(index):
    store, worker, ingest, file_id, file_state, cleanup_rows, db_path = index
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "original text")])
    with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
        await ingest()
    assert cleanup_rows()[0][3] == 1
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE files SET status = 'cancelled' WHERE id = ?", (file_id,))

    await worker.retry_pending_vector_deletes()

    assert file_state()[0] == "cancelled"
    assert cleanup_rows() == []
    assert await store.count_by_file(str(file_id)) == 0


async def test_restarted_sweep_settles_obsolete_intent_after_published_rebuild(index):
    store, worker, ingest, file_id, file_state, cleanup_rows, db_path = index
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "previous generation")])
    with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
        await ingest()
    assert cleanup_rows()[0][3] == 1
    with sqlite3.connect(db_path) as conn:
        publish_index_generation(detail="dimension rebuild: test publication", conn=conn)

    restarted_store = VectorStore(db_path=store.db_path)
    restarted = BackgroundProcessor(
        pool=worker.processor.pool,
        embedding_service=_FakeEmbeddingService(_DIM),
        vector_store=restarted_store,
    )
    with patch.object(type(store.table), "delete", new=AsyncMock()) as delete:
        await restarted.retry_pending_vector_deletes()
        delete.assert_not_awaited()

    assert file_state()[0] == "error"
    assert "The index was rebuilt before cleanup completed." in file_state()[3]
    assert cleanup_rows() == []
    assert await restarted_store.count_by_file(str(file_id)) == 2


async def test_uncertain_live_index_never_deletes_or_publishes(index):
    store, worker, ingest, file_id, file_state, cleanup_rows, _db_path = index
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "previous generation")])
    with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
        await ingest()
    assert cleanup_rows()[0][3] == 1

    with (
        patch.object(store, "probe_generation_cleanup", new=AsyncMock(return_value=(None, 1))),
        patch.object(type(store.table), "delete", new=AsyncMock()) as delete,
    ):
        await worker.retry_pending_vector_deletes()
        delete.assert_not_awaited()

    assert file_state()[0] == "processing"
    assert cleanup_rows()[0][4] == 1
    assert await store.count_by_file(str(file_id)) == 2


async def test_deferred_success_enqueues_enrichment_once_after_cleanup(index):
    store, worker, ingest, file_id, file_state, cleanup_rows, _db_path = index
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "previous generation")])
    worker.multimodal_service = object()

    with (
        patch.object(worker.processor, "should_enqueue_enrichment", return_value=True),
        patch.object(worker, "enqueue_atom_enrichment") as enqueue_atom,
    ):
        with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
            await ingest()
        assert file_state()[0] == "processing"
        assert worker.enrichment_queue.empty()
        enqueue_atom.assert_not_called()

        await worker.retry_pending_vector_deletes()
        await worker.retry_pending_vector_deletes()

    assert file_state()[0] == "indexed"
    assert cleanup_rows() == []
    assert await store.get_chunks_by_uid([old_id]) == []
    queued = worker.enrichment_queue.get_nowait()
    assert queued.file_id == file_id
    assert queued.file_hash == _NEW_HASH
    assert queued.document_text == "new searchable text"
    assert [chunk.text for chunk in queued.chunks] == ["new searchable text"]
    assert worker.enrichment_queue.empty()
    enqueue_atom.assert_called_once()


@pytest.mark.parametrize("publication_failed", [False, True])
async def test_changed_canonical_keep_rows_override_unchanged_journal(index, publication_failed):
    store, worker, ingest, file_id, file_state, cleanup_rows, db_path = index
    prefix = f"{file_id}_{_NEW_HASH[:8]}_"
    keep_id = prefix + "default_0"
    stale_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(stale_id, file_id, "previous generation")])
    with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
        await ingest()
    assert cleanup_rows()[0][3] == 1

    if publication_failed:
        with sqlite3.connect(db_path) as conn:
            swap_id = migration_journal.begin_index_swap(
                conn, store="vector_store", table_name="chunks"
            )
            migration_journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)

    await store.add_chunks(
        [_record(keep_id, file_id, "replacement table content")],
        generation_prefix=prefix,
    )
    if publication_failed:
        with sqlite3.connect(db_path) as conn:
            migration_journal.end_index_swap(conn, swap_id=swap_id, outcome="failed")
            swap = migration_journal.read_index_swap_state(
                conn, store="vector_store", table_name="chunks"
            )
            assert not swap["markers"][-1]["active"]
            assert swap["debts"]
    with patch.object(type(store.table), "delete", new=AsyncMock()) as delete:
        await worker.retry_pending_vector_deletes()

    delete.assert_not_awaited()
    if publication_failed:
        assert file_state()[0] == "processing"
        assert cleanup_rows()[0][4] == 1
    else:
        assert file_state()[0] == "error"
        assert "The search index changed before cleanup completed." in file_state()[3]
        assert cleanup_rows() == []
    assert await store.count_by_file(str(file_id)) == 2
    assert (await store.get_chunks_by_uid([keep_id]))[0]["text"] == "replacement table content"


@pytest.mark.parametrize(
    ("identity", "target_status"),
    [("ingest_attempt_id", "indexed"), ("ingest_job_id", "indexed"),
     ("ingest_attempt_id", "cancelled"), ("ingest_job_id", "error")],
)
async def test_cleanup_settles_only_the_bound_ingest_attempt(index, identity, target_status):
    store, worker, ingest, file_id, file_state, cleanup_rows, db_path = index
    with sqlite3.connect(db_path) as conn:
        attempt_id = conn.execute(
            "INSERT INTO file_ingest_attempts "
            "(file_id, vault_id, actor_id, original_filename, origin, attempt_number, job_id) "
            "SELECT id, vault_id, 'actor', 'document.txt', 'retry', 1, 42 FROM files WHERE id = ?",
            (file_id,),
        ).lastrowid

    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "previous generation")])
    incoming = {identity: attempt_id if identity == "ingest_attempt_id" else 42}
    with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
        await ingest(**incoming)

    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT ingest_attempt_id FROM vector_generation_cleanup_pending WHERE file_id = ?",
            (file_id,),
        ).fetchone() == (attempt_id,)
        conn.execute(
            "INSERT INTO file_ingest_attempts "
            "(file_id, vault_id, actor_id, original_filename, origin, attempt_number) "
            "SELECT id, vault_id, 'actor', 'document.txt', 'retry', 2 FROM files WHERE id = ?",
            (file_id,),
        )
        assert conn.execute(
            "SELECT settled_status FROM file_ingest_attempts WHERE file_id = ? ORDER BY attempt_number",
            (file_id,),
        ).fetchall() == [(None,), (None,)]
        if target_status == "cancelled":
            conn.execute("UPDATE files SET status = 'cancelled' WHERE id = ?", (file_id,))

    if target_status == "error":
        with patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)):
            await worker.processor.retry_generation_cleanups(max_attempts=1)
    else:
        await worker.retry_pending_vector_deletes()

    assert file_state()[0] == target_status
    assert (cleanup_rows() == []) == (target_status != "error")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT settled_status FROM file_ingest_attempts WHERE file_id = ? ORDER BY attempt_number",
            (file_id,),
        ).fetchall() == [(target_status,), (None,)]


@pytest.mark.parametrize("lose_lease", [False, True])
async def test_cleanup_handoff_is_atomic_with_durable_lease_completion(index, monkeypatch, lose_lease):
    store, worker, _ingest, file_id, file_state, cleanup_rows, db_path = index
    monkeypatch.setattr(settings, "jobs_max_attempts", 1)
    with worker.processor.pool.connection() as conn:
        file_path, vault_id = conn.execute(
            "SELECT file_path, vault_id FROM files WHERE id = ?", (file_id,)
        ).fetchone()
        lease = worker._make_ingest_lease(conn)
        job_id = lease.enqueue(
            INGESTION_QUEUE,
            {"file_id": file_id, "file_path": file_path, "vault_id": vault_id, "source": "upload"},
        )

    job = await worker._claim_next_ingest_job("old-worker")
    assert job["id"] == job_id
    if lose_lease:
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE jobs SET lease_generation = lease_generation + 1 WHERE id = ?", (job_id,))
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "previous generation")])
    original = worker._run_task_processing
    observed = []

    async def observe_handoff(task):
        result = await original(task)
        with sqlite3.connect(db_path) as conn:
            status, result_json = conn.execute(
                "SELECT status, result_json FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        observed.append((result, status, result_json, cleanup_rows(), file_state()[0]))
        return result

    with (
        patch.object(type(store.table), "delete", new=AsyncMock(side_effect=RuntimeError)),
        patch.object(worker, "_run_task_processing", side_effect=observe_handoff),
    ):
        await worker._process_ingest_job_row(job, "old-worker")

    [(result, status, result_json, intents, file_status)] = observed
    assert file_status == "processing"
    if lose_lease:
        assert result is None
        assert status == "running"
        assert all(row[3] == 0 for row in intents)
        return

    assert isinstance(result, GenerationCleanupPending)
    assert result.job_completed
    assert status == "completed"
    assert json.loads(result_json) == {"disposition": "cleanup_pending", "file_id": file_id}
    assert intents[0][3] == 1

    # A runner dying at the handoff cannot send this capped job back to ingest.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE jobs SET heartbeat_at = '2000-01-01' WHERE id = ?", (job_id,))
    await worker._janitor_sweep_ingestion()
    assert await worker._claim_next_ingest_job("next-worker") is None
    assert file_state()[0] == "processing"

    await worker.retry_pending_vector_deletes()
    assert file_state()[0] == "indexed"
    assert cleanup_rows() == []
