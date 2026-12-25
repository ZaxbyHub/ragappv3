"""Acceptance checks for recovery startup and responsive index-swap proof."""

import asyncio
import contextvars
import hashlib
import json
import logging
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pyarrow as pa
import pytest
from fastapi import FastAPI

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "backend"))
sys.path.insert(0, str(_ROOT / "backend" / "tests"))

import e03_swap_harness as H  # noqa: E402

from app import lifespan as lifespan_module  # noqa: E402
from app.models.database import init_db  # noqa: E402
from app.services import vector_store as vs  # noqa: E402
from tests.test_health_readiness_lifespan import _pin_lifespan_settings  # noqa: E402


def test_startup_init_finishes_slow_retained_dimension_recovery(tmp_path, monkeypatch):
    """The real startup await must let post-drop recovery finish past its old budget."""
    H.patch_settings(monkeypatch, tmp_path, embedding_dim=H.NEW_DIM)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def scenario():
        store = vs.VectorStore(db_path=lance_dir)
        await store.connect()
        try:
            await store.init_table(H.OLD_DIM)
            await store.add_chunks(H.old_records())
            handle = await store.begin_dimension_rebuild(
                H.NEW_DIM,
                staged_metadata={"model_id": H.NEW_MODEL, "prefix_hash": H.NEW_PREFIX_HASH},
            )
            await store.add_chunks([H.chunk_record("recovered", dim=H.NEW_DIM)], target=handle)
            store.db = H.ObservedAsyncDB(
                store.db, H.Observer(tmp_path / "app.db"), fail_create="chunks"
            )
            with pytest.raises(RuntimeError, match="could not be created"):
                await store.commit_dimension_rebuild(handle)
        finally:
            H.close_connection(store)

        snapshot = H.store_snapshot(lance_dir)
        assert "chunks" not in snapshot["tables"]
        assert "chunks_dim_rebuild" in snapshot["tables"]

        fresh = vs.VectorStore(db_path=lance_dir)
        original = fresh._reconcile_dimension_rebuild_state

        deadline_active = contextvars.ContextVar("startup_deadline_active", default=False)

        async def slow_recovery(*args, **kwargs):
            # A context variable follows wrapper coroutines and tasks. It catches
            # any positive wait_for timeout on the path, including 600 seconds.
            if deadline_active.get():
                raise TimeoutError("startup recovery ran under an application deadline")
            await asyncio.sleep(0.2)
            return await original(*args, **kwargs)

        monkeypatch.setattr(fresh, "_reconcile_dimension_rebuild_state", slow_recovery)

        class ObservedAsyncio:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            def shield(self, awaitable):
                # Delay shield task creation until the enclosing wait_for has
                # installed its context; shield still uses the real asyncio API.
                async def shielded():
                    return await asyncio.shield(awaitable)

                return shielded()

            async def wait_for(self, awaitable, timeout):
                if timeout is None or timeout <= 0:
                    return await asyncio.wait_for(awaitable, timeout)
                token = deadline_active.set(True)
                try:
                    return await asyncio.wait_for(awaitable, timeout)
                finally:
                    deadline_active.reset(token)

        monkeypatch.setattr(lifespan_module, "asyncio", ObservedAsyncio())
        monkeypatch.setattr(lifespan_module, "VectorStore", lambda: fresh)
        monkeypatch.setattr(lifespan_module, "_load_persisted_settings", lambda _: None)
        app = FastAPI()
        try:
            async with lifespan_module.lifespan(app):
                assert app.state.vector_store is fresh
                assert await fresh.table.count_rows() == 1
        finally:
            H.close_connection(fresh)

    root_logger = logging.getLogger()
    saved_handlers = [(handler, list(handler.filters)) for handler in root_logger.handlers]
    restore = _pin_lifespan_settings(tmp_path)
    try:
        asyncio.run(scenario())
    finally:
        from app.models.database import _pool_cache, _pool_cache_lock

        with _pool_cache_lock:
            pool = _pool_cache.pop(str(tmp_path / "app.db"), None)
        if pool is not None:
            pool.close_all()
        restore()
        root_logger.handlers = [handler for handler, _ in saved_handlers]
        for handler, filters in saved_handlers:
            handler.filters = filters
    repaired = H.store_snapshot(lance_dir)
    assert repaired["chunks"]["ids"] == ["recovered"]
    assert repaired["chunks"]["vector_dim"] == H.NEW_DIM
    conn = sqlite3.connect(str(tmp_path / "app.db"))
    try:
        state = H.migration_journal.read_index_swap_state(conn, store=H.STORE, table_name=H.TABLE)
    finally:
        conn.close()
    assert not state["debts"]
    assert not [marker for marker in state["markers"] if marker["active"]]


def test_startup_init_failure_propagates(tmp_path, monkeypatch):
    """A real lifespan entry must fail with the original init-table error."""
    H.patch_settings(monkeypatch, tmp_path, embedding_dim=H.NEW_DIM)
    init_db(str(tmp_path / "app.db"))
    fresh = vs.VectorStore(db_path=tmp_path / "lancedb")
    failure = vs.VectorStoreConnectionError("injected init-table failure")

    async def fail_init(_embedding_dim):
        raise failure

    monkeypatch.setattr(fresh, "init_table", fail_init)
    monkeypatch.setattr(lifespan_module, "VectorStore", lambda: fresh)
    monkeypatch.setattr(lifespan_module, "_load_persisted_settings", lambda _: None)
    root_logger = logging.getLogger()
    saved_handlers = [(handler, list(handler.filters)) for handler in root_logger.handlers]
    restore = _pin_lifespan_settings(tmp_path)

    async def scenario():
        try:
            async with lifespan_module.lifespan(FastAPI()):
                pytest.fail("lifespan accepted a failed vector-store initialization")
        finally:
            H.close_connection(fresh)

    try:
        with pytest.raises(vs.VectorStoreConnectionError) as raised:
            asyncio.run(scenario())
        assert raised.value is failure
    finally:
        from app.models.database import _pool_cache, _pool_cache_lock

        with _pool_cache_lock:
            pool = _pool_cache.pop(str(tmp_path / "app.db"), None)
        if pool is not None:
            pool.close_all()
        restore()
        root_logger.handlers = [handler for handler, _ in saved_handlers]
        for handler, filters in saved_handlers:
            handler.filters = filters


def _legacy_content_proof(store, arrow):
    digest = hashlib.sha256()
    digest.update(store._canonical_schema_digest(arrow.schema).encode("ascii"))
    for row in arrow.to_pylist():
        encoded = json.dumps(
            row, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def test_proof_preserves_digest_and_detects_row_change():
    store = vs.VectorStore()
    # Multiple physical Arrow chunks and a width typical of embeddings exercise
    # ordering across proof batches, including a mutation past row 32.
    ids = [f"row-{i:03d}" for i in range(97)]
    frame = H.staged_frame(1024, ids, [f"text {i}" for i in range(97)], ["1"] * 97)

    def chunked(data):
        return pa.concat_tables([
            pa.Table.from_pandas(data.iloc[:35], preserve_index=False),
            pa.Table.from_pandas(data.iloc[35:68], preserve_index=False),
            pa.Table.from_pandas(data.iloc[68:], preserve_index=False),
        ])

    empty = pa.Table.from_pandas(frame.iloc[:0], preserve_index=False)
    assert store._arrow_proof(empty, 1)["content_sha256"] == _legacy_content_proof(store, empty)

    arrow = chunked(frame)
    assert arrow.column("text").num_chunks == 3
    original = store._arrow_proof(arrow, 1)["content_sha256"]
    assert original == _legacy_content_proof(store, arrow)
    frame.loc[68, "text"] = "changed at a chunk boundary"
    changed = chunked(frame)
    changed_proof = store._arrow_proof(changed, 1)["content_sha256"]
    assert changed_proof == _legacy_content_proof(store, changed)
    assert changed_proof != original


def test_large_swap_proof_does_not_block_event_loop(tmp_path, monkeypatch):
    """A real 2,000-row dimension switchover stays responsive during proof."""
    H.patch_settings(monkeypatch, tmp_path)
    H.seed_app_db(tmp_path / "app.db", with_files=False)
    monkeypatch.setattr(vs, "VECTOR_INDEX_MIN_ROWS", 100_000)
    original = vs.VectorStore._arrow_proof
    proof_threads = []
    materialized_rows = []
    loop_thread = threading.get_ident()

    class ObservedArrow:
        """Delegate Arrow reads while observing every Python-row conversion."""

        def __init__(self, value):
            self._value = value

        def __getattr__(self, name):
            return getattr(self._value, name)

        def to_pylist(self, *args, **kwargs):
            count = self._value.num_rows
            materialized_rows.append(count)
            return self._value.to_pylist(*args, **kwargs)

        def slice(self, *args, **kwargs):
            return ObservedArrow(self._value.slice(*args, **kwargs))

        def to_batches(self, *args, **kwargs):
            return [ObservedArrow(batch) for batch in self._value.to_batches(*args, **kwargs)]

        def to_reader(self, *args, **kwargs):
            return ObservedReader(self._value.to_reader(*args, **kwargs))

    class ObservedReader:
        def __init__(self, value):
            self._value = value

        def __iter__(self):
            return (ObservedArrow(batch) for batch in self._value)

        def read_next_batch(self):
            return ObservedArrow(self._value.read_next_batch())

        def read_all(self):
            return ObservedArrow(self._value.read_all())

        def __getattr__(self, name):
            return getattr(self._value, name)

    def slow_proof(self, arrow, version):
        proof_threads.append(threading.get_ident())
        time.sleep(0.6)
        return original(self, ObservedArrow(arrow), version)

    monkeypatch.setattr(vs.VectorStore, "_arrow_proof", slow_proof)
    ids = [f"row-{i:04d}" for i in range(2000)]

    async def scenario():
        store = vs.VectorStore(db_path=tmp_path / "lancedb")
        await store.connect()
        try:
            await store.init_table(H.OLD_DIM)
            await store.add_chunks(H.old_records())
            handle = await store.begin_dimension_rebuild(
                H.NEW_DIM,
                staged_metadata={"model_id": H.NEW_MODEL, "prefix_hash": H.NEW_PREFIX_HASH},
            )
            await store.add_chunks(
                [
                    H.chunk_record(chunk_id, dim=H.NEW_DIM, text=f"document text {i}")
                    for i, chunk_id in enumerate(ids)
                ],
                target=handle,
            )
            assert await handle.table.count_rows() == 2000
            proof_threads.clear()
            materialized_rows.clear()
            ticks = []
            done = asyncio.Event()

            async def heartbeat():
                while not done.is_set():
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0.01)
                ticks.append(time.monotonic())

            monitor = asyncio.create_task(heartbeat())
            await asyncio.sleep(0)
            try:
                await store.commit_dimension_rebuild(handle)
                assert await store.table.count_rows() == 2000
            finally:
                done.set()
                await monitor
            assert proof_threads, "the real switchover did not invoke the observed proof seam"
            assert sum(materialized_rows) >= 2000, "proof did not materialize the staged rows"
            assert all(thread != loop_thread for thread in proof_threads), (
                "dimension switchover proof ran on the event loop thread"
            )
            assert max(materialized_rows) <= 32, (
                f"proof materialized {max(materialized_rows)} rows in one conversion (limit 32)"
            )
            assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.5
        finally:
            H.close_connection(store)

    asyncio.run(scenario())
