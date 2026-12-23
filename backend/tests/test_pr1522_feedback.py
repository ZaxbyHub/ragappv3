"""Behavioral regressions for PR #1522 stale-generation cleanup feedback."""

from __future__ import annotations

import sqlite3
from unittest.mock import AsyncMock, patch

from app.services.document_processor import ProcessedDocument
from tests.test_b04_extras import _DIM, _record
from tests.test_generation_cleanup_boundaries import _OLD_HASH
from tests.test_generation_cleanup_boundaries import index as index


async def _defer_cleanup(store, ingest, file_id: int) -> None:
    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "previous generation")])
    with patch.object(
        type(store.table),
        "delete",
        new=AsyncMock(side_effect=RuntimeError("injected delete failure")),
    ):
        await ingest()


def _attempt_rows(db_path: str, file_id: int) -> list[tuple[int, str | None]]:
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT attempt_number, settled_status FROM file_ingest_attempts "
            "WHERE file_id = ? ORDER BY attempt_number",
            (file_id,),
        ).fetchall()


async def test_durable_retry_settles_superseded_attempt_before_replacement(index):
    """A second durable admin retry settles the deferred first attempt first."""
    store, worker, _ingest, file_id, file_state, cleanup_rows, db_path = index
    worker._ingest_lease_enabled = True
    with sqlite3.connect(db_path) as conn:
        file_path, vault_id = conn.execute(
            "SELECT file_path, vault_id FROM files WHERE id = ?", (file_id,)
        ).fetchone()

    async def enqueue_admin_retry():
        return await worker.enqueue(
            file_path,
            vault_id=vault_id,
            file_id=file_id,
            _dedupe_existing_job=True,
            attempt_metadata={
                "actor_id": "feedback-test",
                "batch_id": None,
                "original_filename": "document.txt",
                "origin": "retry",
            },
        )

    old_id = f"{file_id}_{_OLD_HASH[:8]}_default_0"
    await store.add_chunks([_record(old_id, file_id, "previous generation")])
    assert await enqueue_admin_retry()
    first = await worker._claim_next_ingest_job("feedback-first")
    assert first is not None
    with patch.object(
        type(store.table),
        "delete",
        new=AsyncMock(side_effect=RuntimeError("defer first cleanup")),
    ):
        await worker._process_ingest_job_row(first, "feedback-first")

    assert file_state()[0] == "processing"
    assert cleanup_rows() and cleanup_rows()[0][3] == 1
    assert _attempt_rows(db_path, file_id) == [(1, None)]

    assert await enqueue_admin_retry()
    second = await worker._claim_next_ingest_job("feedback-second")
    assert second is not None and second["id"] != first["id"]

    before_vector_write = []
    original_claim = worker.processor._claim_ingest_attempt

    def observe_claim(conn, claimed_file_id, claimed_vault_id, token):
        before_vector_write.append(_attempt_rows(db_path, file_id))
        return original_claim(conn, claimed_file_id, claimed_vault_id, token)

    with patch.object(
        worker.processor, "_claim_ingest_attempt", new=observe_claim
    ):
        await worker._process_ingest_job_row(second, "feedback-second")

    assert before_vector_write
    assert all(rows == [(1, "error"), (2, None)] for rows in before_vector_write)
    assert file_state()[0] == "indexed"
    assert cleanup_rows() == []
    assert _attempt_rows(db_path, file_id) == [(1, "error"), (2, "indexed")]


async def test_deferred_duplicate_sibling_settles_error_and_clears_debt(index):
    """A sibling that takes the hash turns deferred publication into an error."""
    store, worker, ingest, file_id, file_state, cleanup_rows, db_path = index
    await _defer_cleanup(store, ingest, file_id)
    assert file_state()[0] == "processing"
    assert cleanup_rows() and cleanup_rows()[0][3] == 1

    with sqlite3.connect(db_path) as conn:
        vault_id, file_hash = conn.execute(
            "SELECT vault_id, file_hash FROM files WHERE id = ?", (file_id,)
        ).fetchone()
        sibling_id = conn.execute(
            "INSERT INTO files "
            "(vault_id, file_path, file_name, file_hash, file_size, status) "
            "VALUES (?, ?, 'sibling.txt', ?, 1, 'indexed')",
            (vault_id, f"{db_path}.sibling.txt", file_hash),
        ).lastrowid

    await worker.processor.retry_generation_cleanups(max_attempts=3)

    status, phase, _phase_message, error_message = file_state()
    assert status == "error"
    assert phase == "error"
    assert "DUPLICATE_FILE" in (error_message or "")
    assert cleanup_rows() == []
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT status FROM files WHERE id = ?", (sibling_id,)
        ).fetchone() == ("indexed",)


async def test_probe_runtime_errors_are_counted_and_capped(index):
    """Ordinary probe exceptions count toward the retry cap and clear the row."""
    store, worker, ingest, file_id, file_state, cleanup_rows, db_path = index
    await _defer_cleanup(store, ingest, file_id)

    fault = RuntimeError("injected non-cleanup probe failure")
    with patch.object(
        store, "probe_generation_cleanup", new=AsyncMock(side_effect=fault)
    ):
        await worker.processor.retry_generation_cleanups(max_attempts=2)
        assert file_state()[0] == "processing"
        assert cleanup_rows() and cleanup_rows()[0][4] == 1

        await worker.processor.retry_generation_cleanups(max_attempts=2)

    assert file_state()[0] == "error"
    assert cleanup_rows() == []
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM vector_generation_cleanup_pending WHERE file_id = ?",
            (file_id,),
        ).fetchone() == (0,)


async def test_cleanup_cap_clears_intent_before_target_reindex(index):
    """After capped cleanup, the reindex path can claim and index the file."""
    store, worker, ingest, file_id, file_state, cleanup_rows, db_path = index
    await _defer_cleanup(store, ingest, file_id)

    with patch.object(
        type(store.table),
        "delete",
        new=AsyncMock(side_effect=RuntimeError("cleanup still unavailable")),
    ):
        await worker.processor.retry_generation_cleanups(max_attempts=1)
    assert file_state()[0] == "error"
    assert cleanup_rows() == []

    with sqlite3.connect(db_path) as conn:
        file_path, vault_id = conn.execute(
            "SELECT file_path, vault_id FROM files WHERE id = ?", (file_id,)
        ).fetchone()
    handle = await store.begin_dimension_rebuild(_DIM)
    try:
        result = await worker.processor.process_existing_file(
            file_id,
            file_path,
            vault_id,
            vector_target=handle,
            retry_context="reindex",
        )
        assert isinstance(result, ProcessedDocument)
        assert await handle.table.count_rows() == 1
    finally:
        await store.abort_dimension_rebuild(handle)

    assert file_state()[0] == "indexed"
    assert cleanup_rows() == []


async def test_index_maintenance_releases_sqlite_claim_but_keeps_vector_lock(
    index, monkeypatch
):
    """Optional index maintenance runs under Lance lock after SQLite is released."""
    from app.config import settings

    store, _worker, ingest, _file_id, file_state, cleanup_rows, db_path = index
    monkeypatch.setattr(settings, "optimize_mode", "manual")
    observations = []

    async def observe_index_maintenance(*args, **kwargs):
        vector_lock_held = store._write_lock.locked()
        conn = sqlite3.connect(db_path, timeout=0.1)
        try:
            conn.execute("PRAGMA busy_timeout = 100")
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
            writer_claim_available = True
        except sqlite3.OperationalError:
            writer_claim_available = False
        finally:
            conn.close()
        observations.append((vector_lock_held, writer_claim_available))

    with patch.object(
        store, "_maybe_create_vector_index", new=observe_index_maintenance
    ):
        await ingest()

    assert observations
    assert all(vector_lock_held for vector_lock_held, _ in observations)
    assert all(writer_available for _, writer_available in observations)
    assert file_state()[0] == "indexed"
    assert cleanup_rows() == []


async def test_unknown_journal_with_zero_stale_rows_needs_no_cleanup_debt(index):
    """A complete zero-stale count can publish even without journal identity."""
    store, _worker, ingest, file_id, file_state, cleanup_rows, _db_path = index
    original_probe = store.probe_generation_cleanup
    probe_results = []

    async def probe_with_unknown_journal(file_id_text, keep_prefix, conn):
        with patch(
            "app.services.vector_store.migration_journal.read_index_swap_state",
            return_value={"markers": [{"active": True}], "debts": []},
        ):
            result = await original_probe(file_id_text, keep_prefix, conn)
        probe_results.append(result)
        return result

    with patch.object(
        store, "probe_generation_cleanup", new=probe_with_unknown_journal
    ):
        await ingest()

    assert probe_results == [(None, 0)]
    assert file_state()[0] == "indexed"
    assert cleanup_rows() == []
    assert await store.count_by_file(str(file_id)) == 1


async def test_unavailable_chunk_table_still_defers_publication(index):
    """An unavailable live table leaves a ready cleanup intent for a later sweep."""
    store, _worker, ingest, _file_id, file_state, cleanup_rows, _db_path = index

    async def unavailable_table():
        return None

    with patch.object(
        store, "_open_live_cleanup_table", new=unavailable_table
    ):
        await ingest()

    assert file_state()[0] == "processing"
    assert cleanup_rows() and cleanup_rows()[0][3] == 1


async def test_reindex_none_result_fails_and_aborts_staged_rebuild(index):
    """A missing publication result cannot count as staged reindex success."""
    store, worker, _ingest, file_id, _file_state, _cleanup_rows, _db_path = index

    process_file = AsyncMock(return_value=None)
    commit_impl = store.commit_dimension_rebuild
    abort_impl = store.abort_dimension_rebuild
    commit = AsyncMock(wraps=commit_impl)
    abort = AsyncMock(wraps=abort_impl)

    with (
        patch.object(
            worker.processor.embedding_service,
            "embed_batch",
            new=AsyncMock(return_value=[[0.1] * (_DIM + 1)]),
        ),
        patch.object(worker.processor, "process_existing_file", new=process_file),
        patch.object(store, "commit_dimension_rebuild", new=commit),
        patch.object(store, "abort_dimension_rebuild", new=abort),
    ):
        status, result, error = await worker._reindex_embed_all(1522, None)

    process_file.assert_awaited_once()
    assert process_file.await_args.args[0] == file_id
    assert process_file.await_args.kwargs["vector_target"] is not None
    assert status == "failed"
    assert result == {}
    assert "dimension rebuild aborted: 1/1 file(s) failed" in str(error)
    commit.assert_not_awaited()
    abort.assert_awaited_once()
    assert await store.get_live_embedding_dim() == _DIM
