"""Vector-store swap failure and exact-debt regressions for issue #1260."""

import asyncio
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "backend"))
sys.path.insert(0, str(_REPO_ROOT / "backend" / "tests"))

import e03_swap_harness as H  # noqa: E402

from app.services import vector_store as vector_store_module  # noqa: E402


def _state(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        return H.migration_journal.read_index_swap_state(
            conn, store=H.STORE, table_name=H.TABLE
        )
    finally:
        conn.close()


def test_schema_swap_preflight_failure_ends_marker_and_releases_claim(
    tmp_path, monkeypatch
):
    """A pre-task preflight failure ends its marker and releases ownership."""
    from app.models import migration_journal
    from app.services.vector_store import VectorStore

    store_dir = _new_crash_store(tmp_path, monkeypatch)
    lance_dir = store_dir / "lancedb"
    original_failure = RuntimeError("injected preflight failure")

    def fail_preflight(*_args, **_kwargs):
        raise original_failure

    monkeypatch.setattr(
        migration_journal, "index_swap_preflight_token", fail_preflight
    )

    async def attempt_swap():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        try:
            await store.init_table(H.OLD_DIM)
            with pytest.raises(RuntimeError) as raised:
                await store._swap_chunks_table(
                    H.replacement_frame(), migration_name="preflight failure test"
                )
            assert raised.value is original_failure
        finally:
            H.close_connection(store)

    asyncio.run(attempt_swap())

    with migration_journal.index_swap_owner_claim(lance_dir, timeout=0):
        state = _state(store_dir / "app.db")
        assert len(state["markers"]) == 1
        marker = state["markers"][0]
        assert marker["active"] is False
        assert marker["outcome"] == "failed"
        assert not state["debts"]


def test_post_drop_failure_retains_descriptor_artifact_and_exact_debt(
    tmp_path, monkeypatch
):
    """A real post-drop create failure stays recoverable and keeps debt."""
    leg = H.new_leg(tmp_path, "failure", with_files=False, seed_plain_table=False)
    H.patch_settings(monkeypatch, leg, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM)
    observer = H.Observer(leg / "app.db")

    with pytest.raises(RuntimeError):
        asyncio.run(H.run_failing_swap(leg / "lancedb", observer))

    state = _state(leg / "app.db")
    assert len(state["markers"]) == 1, "failed replacement must have its own durable marker"
    marker = state["markers"][0]
    assert marker["active"] is False and marker["outcome"] == "failed"
    assert marker["stage"] == "replacement_started"
    assert isinstance(marker["intent"], dict) and marker["intent"], (
        "post-drop recovery must retain a validated managed descriptor"
    )
    descriptor = marker["intent"]
    assert descriptor["stage_table"] == "chunks_rebuild"
    assert isinstance(descriptor["stage_version"], int)
    assert descriptor["row_count"] == 2
    assert len(descriptor["content_sha256"]) == 64
    assert {item["swap_id"]: item["facts"] for item in state["debts"]} == {
        marker["swap_id"]: ["generation", "table"]
    }
    snapshot = H.store_snapshot(leg / "lancedb")
    assert "chunks_rebuild" in snapshot["tables"]
    assert "chunks" not in snapshot["tables"]


def test_successful_schema_successor_settles_only_predecessor_table_generation(
    tmp_path, monkeypatch
):
    """A validating schema successor supplies exact table/generation debt."""
    leg = H.new_leg(tmp_path, "successor", with_files=False, seed_plain_table=False)
    H.patch_settings(monkeypatch, leg, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM)
    failed_observer = H.Observer(leg / "app.db")
    with pytest.raises(RuntimeError):
        asyncio.run(H.run_failing_swap(leg / "lancedb", failed_observer))

    before = _state(leg / "app.db")
    assert len(before["debts"]) == 1
    predecessor = before["debts"][0]["swap_id"]

    asyncio.run(H.run_recovery_swap(leg / "lancedb"))

    after = _state(leg / "app.db")
    prior_marker = next(item for item in after["markers"] if item["swap_id"] == predecessor)
    assert prior_marker["outcome"] == "failed"
    assert not [debt for debt in after["debts"] if debt["swap_id"] == predecessor], (
        "a fully validated real schema swap must settle the predecessor's exact table/generation debt"
    )
    assert "identity" not in prior_marker["required_facts"]
    snapshot = H.store_snapshot(leg / "lancedb")
    assert snapshot["chunks"]["ids"] == ["recovered-1", "recovered-2", "recovered-3"]


def test_dimension_old_intact_closes_exact_own_marker_without_generation(tmp_path, monkeypatch):
    """A pre-drop managed dimension death closes only its own obligation."""
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import DimensionRebuildHandle, VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def prepare():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        return store

    store = asyncio.run(prepare())
    claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
    conn = sqlite3.connect(str(tmp_path / "app.db"))
    try:
        original_generation = migration_journal.publish_index_generation(
            conn, store=H.STORE, table_name=H.TABLE, detail="old-intact baseline"
        )
        conn.commit()
    finally:
        conn.close()
    swap_id = store._begin_index_swap(
        claim, required_facts=("table", "generation", "identity"),
        detail="managed dimension old-intact test",
    )
    # The descriptor must bind old generation, identity and canonical bytes.
    stage_table = asyncio.run(store.db.create_table(
        "chunks_dim_rebuild", schema=vector_store_module._chunks_table_schema(H.NEW_DIM)
    ))
    descriptor = asyncio.run(store._stage_descriptor(
        stage_table, stage_name="chunks_dim_rebuild", mutation_kind="dimension",
        identity={"model_id": H.NEW_MODEL, "prefix_hash": H.NEW_PREFIX_HASH, "dim": H.NEW_DIM},
    ))
    store._record_swap_intent(swap_id, descriptor)
    store._end_index_swap(swap_id, "failed")
    claim.release()
    generation_before = H.latest_generation_id(tmp_path / "app.db")

    asyncio.run(store._reconcile_dimension_rebuild_state(migration_name="old-intact test"))

    state = _state(tmp_path / "app.db")
    marker = next(item for item in state["markers"] if item["swap_id"] == swap_id)
    assert marker["old_intact"] is not None
    assert marker["active"] is False
    assert not [item for item in state["debts"] if item["swap_id"] == swap_id]
    assert H.latest_generation_id(tmp_path / "app.db") == generation_before
    assert "chunks" in H.store_snapshot(lance_dir)["tables"]


def test_managed_repair_arrow_conversion_failure_preserves_canonical_chunks(
    tmp_path, monkeypatch
):
    """Managed repair must convert retained Arrow data before dropping canonical."""
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def scenario():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        claim = None
        try:
            await store.init_table(H.OLD_DIM)
            await store.add_chunks(
                [H.chunk_record("canonical-keep", dim=H.OLD_DIM)]
            )
            claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
            conn = sqlite3.connect(str(tmp_path / "app.db"))
            try:
                migration_journal.publish_index_generation(
                    conn, store=H.STORE, table_name=H.TABLE, detail="managed repair failure"
                )
                conn.commit()
            finally:
                conn.close()
            swap_id = store._begin_index_swap(
                claim,
                required_facts=("table", "generation", "identity"),
                detail="managed Arrow conversion failure",
            )
            stage_table = await store.db.create_table(
                "chunks_dim_rebuild",
                data=H.staged_frame(
                    H.NEW_DIM,
                    ["staged-replacement"],
                    ["replacement"],
                    ["1"],
                ),
            )
            descriptor = await store._stage_descriptor(
                stage_table,
                stage_name="chunks_dim_rebuild",
                mutation_kind="dimension",
                identity={
                    "model_id": H.NEW_MODEL,
                    "prefix_hash": H.NEW_PREFIX_HASH,
                    "dim": H.NEW_DIM,
                },
            )
            store._record_swap_intent(swap_id, descriptor)
            conn = store._swap_db_connection()
            try:
                migration_journal.mark_index_swap_replacement_started(
                    conn, swap_id=swap_id
                )
            finally:
                conn.close()
            store._end_index_swap(swap_id, "failed")

            # Make the retained old-intact proof stale while leaving a readable
            # canonical table in place, forcing repair down its replacement path.
            await store.add_chunks(
                [H.chunk_record("canonical-second", dim=H.OLD_DIM)]
            )
            marker = next(
                item for item in store._read_swap_state()["markers"]
                if item["swap_id"] == swap_id
            )
            assert not marker["active"]
            assert marker["intent"]["prior_canonical"]["row_count"] == 1
            assert store._has_index_swap_debt(swap_id)

            original_to_thread = asyncio.to_thread
            conversion_calls = 0

            async def fail_arrow_conversion(func, *args, **kwargs):
                nonlocal conversion_calls
                if getattr(func, "__name__", None) == "to_pandas":
                    conversion_calls += 1
                    raise RuntimeError("controlled Arrow conversion failure")
                return await original_to_thread(func, *args, **kwargs)

            with monkeypatch.context() as conversion_fault:
                conversion_fault.setattr(
                    vector_store_module.asyncio, "to_thread", fail_arrow_conversion
                )
                with pytest.raises(
                    RuntimeError, match="controlled Arrow conversion failure"
                ):
                    await store._repair_managed_swap(
                        claim,
                        marker,
                        migration_name="managed repair conversion failure",
                        preflight_token=None,
                    )
            assert conversion_calls == 1, "repair did not reach Arrow-to-pandas conversion"

            assert "chunks" in await vector_store_module._list_table_names(store.db), (
                "canonical chunks dropped before replacement conversion"
            )
            canonical = await store.db.open_table("chunks")
            rows = await canonical.query().select(["id"]).to_pandas()
            assert sorted(rows["id"].tolist()) == ["canonical-keep", "canonical-second"]
            state = store._read_swap_state()
            assert any(item["swap_id"] == swap_id for item in state["debts"])
        finally:
            if claim is not None:
                claim.release()
            H.close_connection(store)

    asyncio.run(scenario())


def test_old_intact_resolution_does_not_clear_inherited_debt(tmp_path, monkeypatch):
    """Resolving one exact old-intact marker leaves older unrelated debt."""
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def prepare():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        return store

    store = asyncio.run(prepare())
    conn = sqlite3.connect(str(tmp_path / "app.db"))
    try:
        prior_id = migration_journal.begin_index_swap(
            conn, store=H.STORE, table_name=H.TABLE,
            required_facts=("table", "generation"),
        )
        migration_journal.mark_index_swap_replacement_started(conn, swap_id=prior_id)
        migration_journal.end_index_swap(conn, swap_id=prior_id, outcome="failed")
    finally:
        conn.close()

    conn = sqlite3.connect(str(tmp_path / "app.db"))
    try:
        migration_journal.publish_index_generation(
            conn, store=H.STORE, table_name=H.TABLE, detail="inherited-debt baseline"
        )
        conn.commit()
    finally:
        conn.close()
    claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
    own_id = store._begin_index_swap(
        claim, required_facts=("table", "generation", "identity"),
        detail="managed dimension old-intact inherited test",
    )
    stage_table = asyncio.run(store.db.create_table(
        "chunks_dim_rebuild", schema=vector_store_module._chunks_table_schema(H.NEW_DIM)
    ))
    descriptor = asyncio.run(store._stage_descriptor(
        stage_table, stage_name="chunks_dim_rebuild", mutation_kind="dimension",
        identity={"model_id": H.NEW_MODEL, "prefix_hash": H.NEW_PREFIX_HASH, "dim": H.NEW_DIM},
    ))
    store._record_swap_intent(own_id, descriptor)
    store._end_index_swap(own_id, "failed")
    claim.release()

    asyncio.run(store._reconcile_dimension_rebuild_state(migration_name="old-intact inherited test"))

    state = _state(tmp_path / "app.db")
    assert {item["swap_id"] for item in state["debts"]} == {prior_id}


def test_dimension_commit_without_staged_identity_refuses_before_canonical_drop(
    tmp_path, monkeypatch
):
    """A dimension build without a provable identity never mutates canonical."""
    from app.models.database import init_db
    from app.services.vector_store import VectorStore, VectorStoreError

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"
    store = asyncio.run(H.seed_real_store(lance_dir, dim=H.OLD_DIM, records=H.old_records()))
    # seed_real_store closes its connection; connect a fresh store for the handle.
    store = VectorStore(db_path=lance_dir)

    async def begin_and_commit():
        await store.connect()
        await store.init_table(H.OLD_DIM)
        handle = await store.begin_dimension_rebuild(H.NEW_DIM)
        await store.add_chunks(
            [H.chunk_record("unbound-new", dim=H.NEW_DIM)], target=handle
        )
        await store.commit_dimension_rebuild(handle)

    with pytest.raises(VectorStoreError, match="staged embedding identity"):
        asyncio.run(begin_and_commit())

    snapshot = H.store_snapshot(lance_dir)
    assert "chunks" in snapshot["tables"]
    assert snapshot["chunks"]["vector_dim"] == H.OLD_DIM
    state = _state(tmp_path / "app.db")
    own = [marker for marker in state["markers"] if marker["owner_proof"]]
    assert own[-1]["stage"] == "swap_started"
    assert own[-1]["intent"] is None
    assert "chunks_dim_rebuild" in snapshot["tables"]


def test_generation_publish_failure_is_soft_and_preserves_swap_debt(
    tmp_path, monkeypatch
):
    """A failed legacy publication seam leaves validated data and debt intact."""
    leg = H.new_leg(tmp_path, "publish-failure", with_files=False, seed_plain_table=False)
    H.patch_settings(monkeypatch, leg, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM)

    def fail_publication(**kwargs):
        raise sqlite3.OperationalError("journal unavailable")

    monkeypatch.setattr(vector_store_module, "publish_index_generation", fail_publication)
    observer = H.Observer(leg / "app.db")
    asyncio.run(H.run_staging_swap(leg / "lancedb", observer))

    state = _state(leg / "app.db")
    assert len(state["markers"]) == 1
    assert state["markers"][0]["active"] is False
    assert state["markers"][0]["outcome"] == "failed"
    assert state["debts"][0]["swap_id"] == state["markers"][0]["swap_id"]
    assert state["debts"][0]["facts"] == ["generation", "table"]
    assert "chunks" in H.store_snapshot(leg / "lancedb")["tables"]
    assert "chunks_rebuild" in H.store_snapshot(leg / "lancedb")["tables"]


@pytest.mark.parametrize("canonical_present", [True, False], ids=["strict-subset", "absent"])
def test_data_bearing_legacy_recovery_is_announced_before_canonical_write(
    tmp_path, monkeypatch, canonical_present
):
    """Legacy data recovery must carry a durable marker across mutation."""
    from app.models.database import init_db
    from app.services.vector_store import CHUNKS_STAGING_TABLE, VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"
    records = H.old_records()[:2] if canonical_present else []

    async def prepare():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        if records:
            await store.init_table(H.OLD_DIM)
            await store.add_chunks(records)
        await store.db.create_table(
            CHUNKS_STAGING_TABLE,
            data=H.staged_frame(
                H.OLD_DIM,
                ["old-1", "old-2", "old-3"],
                ["chunk text", "chunk text", "chunk text"],
                ["1", "1", "1"],
            ),
        )
        observer = H.Observer(tmp_path / "app.db")
        store.db = H.ObservedAsyncDB(store.db, observer)
        await store._reconcile_chunks_rebuild_state(migration_name="legacy recovery test")
        return store, observer

    store, observer = asyncio.run(prepare())
    expected_event = "drop_table:chunks" if canonical_present else "create_table:chunks"
    marker = observer.state_at(expected_event)
    assert marker is not None, "data-bearing recovery mutated canonical without a durable marker"
    assert marker["stage"] == "replacement_started"
    snapshot = H.store_snapshot(lance_dir)
    assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert "chunks_rebuild" not in snapshot["tables"]
    H.close_connection(store)


def test_managed_repair_rejects_wrong_claim_before_mutating_canonical(tmp_path, monkeypatch):
    """A terminal managed repair validates ownership before native mutation."""
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import (
        CHUNKS_STAGING_TABLE,
        VectorStore,
        VectorStoreError,
    )

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def prepare():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        await store.add_chunks(H.old_records())
        claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
        swap_id = store._begin_index_swap(
            claim, required_facts=("table", "generation"), detail="repair owner preflight"
        )
        stage = await store.db.create_table(
            CHUNKS_STAGING_TABLE, data=H.recovered_frame()
        )
        descriptor = await store._stage_descriptor(
            stage, stage_name=CHUNKS_STAGING_TABLE, mutation_kind="schema"
        )
        store._record_swap_intent(swap_id, descriptor)
        conn = store._swap_db_connection()
        try:
            migration_journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
        finally:
            conn.close()
        store._end_index_swap(swap_id, "failed")
        claim.release()
        marker = next(
            item for item in store._read_swap_state()["markers"]
            if item["swap_id"] == swap_id
        )
        observer = H.Observer(tmp_path / "app.db")
        store.db = H.ObservedAsyncDB(store.db, observer)
        wrong_store = tmp_path / "different-store"
        wrong_store.mkdir()
        wrong_claim = migration_journal.index_swap_owner_claim(
            wrong_store, timeout=0
        )
        try:
            with pytest.raises(VectorStoreError, match="owner"):
                await store._repair_managed_swap(
                    wrong_claim,
                    marker,
                    migration_name="repair owner preflight",
                    preflight_token=None,
                )
        finally:
            wrong_claim.release()
        return store, observer

    store, observer = asyncio.run(prepare())
    assert "drop_table:chunks" not in observer.event_names()
    assert "create_table:chunks" not in observer.event_names()
    assert H.store_snapshot(lance_dir)["chunks"]["ids"] == [
        "old-1", "old-2", "old-3"
    ]
    H.close_connection(store)


def test_dimension_abort_keeps_referenced_artifact_without_recursive_claim(
    tmp_path, monkeypatch
):
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import DIMENSION_REBUILD_TABLE, VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def scenario():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        handle = await store.begin_dimension_rebuild(H.NEW_DIM)
        claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
        store._active_swap_claim = claim
        swap_id = store._begin_index_swap(
            claim,
            required_facts=("table", "generation"),
            detail="abort retained stage",
        )
        descriptor = await store._stage_descriptor(
            handle.table, stage_name=DIMENSION_REBUILD_TABLE, mutation_kind="schema"
        )
        store._record_swap_intent(swap_id, descriptor)
        await store.abort_dimension_rebuild(handle)
        still_present = DIMENSION_REBUILD_TABLE in await vector_store_module._list_table_names(
            store.db
        )
        claim.release()
        store._active_swap_claim = None
        H.close_connection(store)
        return still_present

    assert asyncio.run(scenario())


def test_dimension_abort_drops_unreferenced_artifact(tmp_path, monkeypatch):
    from app.models.database import init_db
    from app.services.vector_store import DIMENSION_REBUILD_TABLE, VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def scenario():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        handle = await store.begin_dimension_rebuild(H.NEW_DIM)
        await store.abort_dimension_rebuild(handle)
        table_names = await vector_store_module._list_table_names(store.db)
        H.close_connection(store)
        return table_names

    assert DIMENSION_REBUILD_TABLE not in asyncio.run(scenario())


def test_fresh_init_repairs_dropped_dimension_canonical_from_retained_stage(
    tmp_path, monkeypatch
):
    """A new store initialization re-enters retained dimension recovery."""
    from app.models.database import init_db
    from app.services.vector_store import VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def fail_dimension_commit():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        await store.add_chunks(H.old_records())
        handle = await store.begin_dimension_rebuild(
            H.NEW_DIM,
            staged_metadata={
                "model_id": H.NEW_MODEL,
                "prefix_hash": H.NEW_PREFIX_HASH,
            },
        )
        await store.add_chunks(
            [H.chunk_record("dimension-recovered", dim=H.NEW_DIM)], target=handle
        )
        store.db = H.ObservedAsyncDB(
            store.db, H.Observer(tmp_path / "app.db"), fail_create="chunks"
        )
        with pytest.raises(RuntimeError, match="could not be created"):
            await store.commit_dimension_rebuild(handle)
        H.close_connection(store)

    asyncio.run(fail_dimension_commit())
    dropped = H.store_snapshot(lance_dir)
    assert "chunks" not in dropped["tables"]
    assert "chunks_dim_rebuild" in dropped["tables"]

    async def fresh_process_init():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        try:
            await store.init_table(H.NEW_DIM)
        finally:
            H.close_connection(store)

    asyncio.run(fresh_process_init())

    repaired = H.store_snapshot(lance_dir)
    assert repaired["chunks"]["ids"] == ["dimension-recovered"]
    assert repaired["chunks"]["vector_dim"] == H.NEW_DIM
    state = _state(tmp_path / "app.db")
    assert not state["debts"]
    assert not [marker for marker in state["markers"] if marker["active"]]


def _prepare_pinned_repair(tmp_path, monkeypatch, *, corrupt_proof=False):
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import CHUNKS_STAGING_TABLE, VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def prepare():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        await store.add_chunks(H.old_records())
        claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
        swap_id = store._begin_index_swap(
            claim,
            required_facts=("table", "generation"),
            detail="pinned recovery test",
        )
        stage = await store.db.create_table(
            CHUNKS_STAGING_TABLE, data=H.recovered_frame()
        )
        descriptor = await store._stage_descriptor(
            stage,
            stage_name=CHUNKS_STAGING_TABLE,
            mutation_kind="schema",
        )
        if corrupt_proof:
            descriptor["content_sha256"] = "0" * 64
        store._record_swap_intent(swap_id, descriptor)
        await stage.add(
            H.staged_frame(
                H.OLD_DIM,
                ["latest-only"],
                ["not in pinned recovery data"],
                ["4"],
            )
        )
        conn = store._swap_db_connection()
        try:
            migration_journal.mark_index_swap_replacement_started(
                conn, swap_id=swap_id
            )
        finally:
            conn.close()
        store._end_index_swap(swap_id, "failed")
        if not corrupt_proof:
            await store.db.drop_table("chunks")
        claim.release()
        H.close_connection(store)
        return descriptor

    descriptor = asyncio.run(prepare())
    snapshot = H.store_snapshot(lance_dir)
    if corrupt_proof:
        assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    else:
        assert "chunks" not in snapshot["tables"]
    assert snapshot[CHUNKS_STAGING_TABLE]["ids"] == [
        "recovered-1", "recovered-2", "recovered-3", "latest-only"
    ]
    assert descriptor["row_count"] == 3
    return lance_dir


def test_managed_repair_uses_exact_pinned_stage_version(tmp_path, monkeypatch):
    """Recovery installs pinned content, not newer staging-table contents."""
    from app.services.vector_store import VectorStore

    lance_dir = _prepare_pinned_repair(tmp_path, monkeypatch)

    async def recover():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        try:
            await store._reconcile_chunks_rebuild_state(
                migration_name="pinned-version recovery test"
            )
        finally:
            H.close_connection(store)

    asyncio.run(recover())

    snapshot = H.store_snapshot(lance_dir)
    assert snapshot["chunks"]["ids"] == [
        "recovered-1", "recovered-2", "recovered-3"
    ]
    assert "latest-only" not in snapshot["chunks"]["ids"]


def test_managed_repair_failed_pinned_proof_preserves_canonical(tmp_path, monkeypatch):
    """An unprovable pin refuses before dropping the existing canonical table."""
    from app.services.vector_store import VectorStore, VectorStoreError

    lance_dir = _prepare_pinned_repair(
        tmp_path, monkeypatch, corrupt_proof=True
    )

    async def recover():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        try:
            with pytest.raises(VectorStoreError, match="failed validation"):
                await store._reconcile_chunks_rebuild_state(
                    migration_name="failed pinned proof test"
                )
        finally:
            H.close_connection(store)

    asyncio.run(recover())

    snapshot = H.store_snapshot(lance_dir)
    assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert snapshot["chunks_rebuild"]["ids"] == [
        "recovered-1", "recovered-2", "recovered-3", "latest-only"
    ]


def test_factory_does_not_create_chunks_over_unresolved_swap_debt(tmp_path, monkeypatch):
    """An absent canonical table stays absent while exact swap debt remains."""
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import VectorStore, VectorStoreError

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    conn = sqlite3.connect(str(tmp_path / "app.db"))
    try:
        swap_id = migration_journal.begin_index_swap(
            conn, store=H.STORE, table_name=H.TABLE,
            required_facts=("table", "generation"),
        )
        migration_journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
        migration_journal.end_index_swap(conn, swap_id=swap_id, outcome="failed")
    finally:
        conn.close()

    async def initialize():
        store = VectorStore(db_path=tmp_path / "lancedb")
        await store.connect()
        try:
            with pytest.raises(VectorStoreError, match="swap debt"):
                await store.init_table(H.OLD_DIM)
            return H.store_snapshot(tmp_path / "lancedb")
        finally:
            H.close_connection(store)

    assert "chunks" not in asyncio.run(initialize())["tables"]


def test_dimension_commit_begin_failure_releases_writer_claim(tmp_path, monkeypatch):
    """A failed durable BEGIN must not strand the pre-acquired writer claim."""
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def prepare():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        await store.add_chunks(H.old_records())
        handle = await store.begin_dimension_rebuild(
            H.NEW_DIM,
            staged_metadata={
                "model_id": H.NEW_MODEL,
                "prefix_hash": H.NEW_PREFIX_HASH,
            },
        )
        await store.add_chunks(
            [H.chunk_record("new-dimension", dim=H.NEW_DIM)], target=handle
        )
        return store, handle

    store, handle = asyncio.run(prepare())

    def fail_begin(*args, **kwargs):
        raise RuntimeError("injected marker begin failure")

    monkeypatch.setattr(store, "_begin_index_swap", fail_begin)
    with pytest.raises(RuntimeError, match="injected marker begin failure"):
        asyncio.run(store.commit_dimension_rebuild(handle))

    claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
    claim.release()
    snapshot = H.store_snapshot(lance_dir)
    assert snapshot["chunks"]["vector_dim"] == H.OLD_DIM
    assert "chunks_dim_rebuild" in snapshot["tables"]
    H.close_connection(store)


def test_dimension_commit_soft_publication_failure_releases_writer_claim(
    tmp_path, monkeypatch
):
    """Soft publication failure retains recovery state but releases ownership."""
    from app.models import migration_journal
    from app.models.database import init_db
    from app.services.vector_store import VectorStore

    monkeypatch.setattr(vector_store_module.settings, "data_dir", tmp_path)
    init_db(str(tmp_path / "app.db"))
    lance_dir = tmp_path / "lancedb"

    async def prepare():
        store = VectorStore(db_path=lance_dir)
        await store.connect()
        await store.init_table(H.OLD_DIM)
        await store.add_chunks(H.old_records())
        conn = sqlite3.connect(str(tmp_path / "app.db"))
        try:
            migration_journal.publish_index_generation(
                conn,
                store=H.STORE,
                table_name=H.TABLE,
                detail="dimension publication-failure baseline",
            )
            conn.commit()
        finally:
            conn.close()
        handle = await store.begin_dimension_rebuild(
            H.NEW_DIM,
            staged_metadata={
                "model_id": H.NEW_MODEL,
                "prefix_hash": H.NEW_PREFIX_HASH,
            },
        )
        await store.add_chunks(
            [H.chunk_record("new-dimension", dim=H.NEW_DIM)], target=handle
        )
        return store, handle

    store, handle = asyncio.run(prepare())

    def fail_publication(**kwargs):
        raise sqlite3.OperationalError("journal unavailable")

    monkeypatch.setattr(vector_store_module, "publish_index_generation", fail_publication)
    asyncio.run(store.commit_dimension_rebuild(handle))

    claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
    claim.release()
    state = _state(tmp_path / "app.db")
    assert len(state["markers"]) == 1
    assert state["markers"][0]["outcome"] == "failed"
    assert state["debts"][0]["swap_id"] == state["markers"][0]["swap_id"]
    snapshot = H.store_snapshot(lance_dir)
    assert snapshot["chunks"]["vector_dim"] == H.NEW_DIM
    assert "chunks_dim_rebuild" in snapshot["tables"]
    H.close_connection(store)


_CRASH_WORKER = r"""
import asyncio
import os
import sqlite3
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(Path(sys.argv[2])))
sys.path.insert(0, str(Path(sys.argv[3])))

import e03_swap_harness as H
from app.models import migration_journal
from app.services import vector_store as vector_store_module
from app.services.vector_store import VectorStore

mode, boundary, control_path = sys.argv[4:7]
control_path = Path(control_path)


def stop_at(name):
    control_path.write_text(name, encoding="utf-8")
    while True:
        time.sleep(1)


class BoundaryDB:
    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def drop_table(self, name):
        if name == "chunks_rebuild" and boundary == "after_retirement_commit":
            connection = store._swap_db_connection()
            try:
                marker = max(
                    store._read_swap_state()["markers"],
                    key=lambda item: item["swap_id"],
                )
                connection.execute("BEGIN IMMEDIATE")
                migration_journal.retire_old_intact_artifact(
                    connection,
                    swap_id=marker["swap_id"],
                    store_path=store.db_path,
                    owner_claim=store._active_swap_claim,
                    expected_marker=marker,
                )
                connection.commit()
            finally:
                connection.close()
            stop_at("after_retirement_commit")
        result = await self._real.drop_table(name)
        if name == "chunks" and boundary == "after_drop":
            stop_at("after_drop")
        if name == "chunks_rebuild" and boundary == "after_preintent_drop":
            stop_at(boundary)
        return result

    async def create_table(self, name, data=None, schema=None, **kwargs):
        result = await self._real.create_table(
            name, data=data, schema=schema, **kwargs
        )
        if name == "chunks_rebuild" and boundary == "after_native_create":
            stop_at(boundary)
        if name == "chunks_rebuild" and boundary == "after_stage_create":
            stop_at(boundary)
        if name == "chunks_rebuild" and boundary == "after_reserved_stage":
            stop_at("after_reserved_stage")
        if name == "chunks" and boundary == "after_create":
            stop_at("after_create")
        return result


async def main():
    store = VectorStore(db_path=root / "lancedb")
    await store.connect()
    if mode == "stacked_old_intact_preintent":
        store_dir = root
        lance_dir = store_dir / "lancedb"
        claim = migration_journal.index_swap_owner_claim(lance_dir, timeout=0)
        try:
            first_id = store._begin_index_swap(
                claim,
                required_facts=("table", "generation", "identity"),
                detail="stacked old-intact first",
            )
            stage = await store.db.create_table(
                "chunks_dim_rebuild",
                schema=vector_store_module._chunks_table_schema(H.NEW_DIM),
            )
            first_descriptor = await store._stage_descriptor(
                stage,
                stage_name="chunks_dim_rebuild",
                mutation_kind="dimension",
                identity={"model_id": H.NEW_MODEL, "prefix_hash": H.NEW_PREFIX_HASH, "dim": H.NEW_DIM},
            )
            store._record_swap_intent(first_id, first_descriptor)
            store._end_index_swap(first_id, "failed")
            conn = sqlite3.connect(str(store_dir / "app.db"))
            try:
                marker = next(m for m in store._read_swap_state()["markers"] if m["swap_id"] == first_id)
                conn.execute("BEGIN IMMEDIATE")
                migration_journal.resolve_index_swap_old_intact(
                    conn, swap_id=first_id, store_path=store.db_path,
                    owner_claim=claim, expected_marker=marker,
                    descriptor=first_descriptor,
                    evidence={
                        "canonical_proof": first_descriptor["prior_canonical"],
                        "identity": first_descriptor["prior_identity"],
                        "generation": first_descriptor["prior_generation"],
                    },
                )
                conn.commit()
                marker = next(m for m in store._read_swap_state()["markers"] if m["swap_id"] == first_id)
                conn.execute("BEGIN IMMEDIATE")
                migration_journal.retire_old_intact_artifact(
                    conn, swap_id=first_id, store_path=store.db_path,
                    owner_claim=claim, expected_marker=marker,
                )
                conn.commit()
            finally:
                conn.close()
            second_id = store._begin_index_swap(
                claim,
                required_facts=("table", "generation", "identity"),
                detail="stacked old-intact second",
            )
            second_descriptor = await store._stage_descriptor(
                stage,
                stage_name="chunks_dim_rebuild",
                mutation_kind="dimension",
                identity={"model_id": H.NEW_MODEL, "prefix_hash": H.NEW_PREFIX_HASH, "dim": H.NEW_DIM},
            )
            store._record_swap_intent(second_id, second_descriptor)
            store._end_index_swap(second_id, "failed")
            conn = sqlite3.connect(str(store_dir / "app.db"))
            try:
                marker = next(m for m in store._read_swap_state()["markers"] if m["swap_id"] == second_id)
                conn.execute("BEGIN IMMEDIATE")
                migration_journal.resolve_index_swap_old_intact(
                    conn, swap_id=second_id, store_path=store.db_path,
                    owner_claim=claim, expected_marker=marker,
                    descriptor=second_descriptor,
                    evidence={
                        "canonical_proof": second_descriptor["prior_canonical"],
                        "identity": second_descriptor["prior_identity"],
                        "generation": second_descriptor["prior_generation"],
                    },
                )
                conn.commit()
            finally:
                conn.close()
            stop_at("after_stacked_reservation")
        finally:
            claim.release()
    if mode == "bare_preintent":
        claim = migration_journal.index_swap_owner_claim(
            root / "lancedb", timeout=0
        )
        swap_id = store._begin_index_swap(
            claim,
            required_facts=("table", "generation"),
            detail="foreign pre-intent stage control",
        )
        stop_at("after_bare_begin")
    if mode in ("schema_swap", "dimension_swap"):
        await store.init_table(H.OLD_DIM)
        if boundary == "after_begin":
            original_begin = store._begin_index_swap

            def begin_then_stop(*args, **kwargs):
                result = original_begin(*args, **kwargs)
                stop_at(boundary)
                return result

            store._begin_index_swap = begin_then_stop
        if boundary == "after_preintent_reservation":
            original_reserve = store._reserve_preintent_stage

            async def reserve_then_stop(*args, **kwargs):
                result = await original_reserve(*args, **kwargs)
                stop_at(boundary)
                return result

            store._reserve_preintent_stage = reserve_then_stop
        if boundary == "after_intent":
            original = store._record_swap_intent

            def record_then_stop(*args, **kwargs):
                result = original(*args, **kwargs)
                stop_at("after_intent")
                return result

            store._record_swap_intent = record_then_stop
        if boundary == "after_stage_reservation":
            reserve_stage = store._reserve_preintent_stage

            async def reserve_then_stop(*args, **kwargs):
                result = await reserve_stage(*args, **kwargs)
                if result is not None:
                    stop_at("after_stage_reservation")
                return result

            store._reserve_preintent_stage = reserve_then_stop
        store.db = BoundaryDB(store.db)
        if mode == "schema_swap":
            await store._swap_chunks_table(
                H.replacement_frame(), migration_name="hard-kill schema control"
            )
            return
        handle = await store.begin_dimension_rebuild(
            H.NEW_DIM,
            staged_metadata={
                "model_id": H.NEW_MODEL,
                "prefix_hash": H.NEW_PREFIX_HASH,
            },
        )
        await store.add_chunks(
            [H.chunk_record("dimension-new", dim=H.NEW_DIM)], target=handle
        )
        await store.commit_dimension_rebuild(handle)
        return

    store.db = BoundaryDB(store.db)
    if boundary == "after_metadata":
        original_metadata = store.record_embedding_metadata

        async def record_metadata_then_stop(*args, **kwargs):
            result = await original_metadata(*args, **kwargs)
            stop_at("after_metadata")
            return result

        store.record_embedding_metadata = record_metadata_then_stop
    if boundary == "after_fact":
        original_settlement = migration_journal.settle_index_swap_fact

        def settle_then_exit(*args, **kwargs):
            result = original_settlement(*args, **kwargs)
            os._exit(86)

        migration_journal.settle_index_swap_fact = settle_then_exit
    if mode == "dimension_commit":
        handle = await store.begin_dimension_rebuild(
            H.NEW_DIM,
            staged_metadata={
                "model_id": H.NEW_MODEL,
                "prefix_hash": H.NEW_PREFIX_HASH,
            },
        )
        await store.add_chunks(
            [H.chunk_record("dimension-successor", dim=H.NEW_DIM)],
            target=handle,
        )
        await store.commit_dimension_rebuild(handle)
    elif mode == "reserved_preintent_recovery":
        original_connection = store._swap_db_connection

        class CommitBoundary:
            def __init__(self, connection):
                self._connection = connection

            def __getattr__(self, name):
                return getattr(self._connection, name)

            def commit(self):
                self._connection.commit()
                if boundary == "after_preintent_close":
                    stop_at(boundary)

        store._swap_db_connection = lambda: CommitBoundary(original_connection())
        await store._reconcile_chunks_rebuild_state(
            migration_name="reserved pre-intent recovery"
        )
    elif mode == "retirement_recovery":
        original_retire = migration_journal.retire_old_intact_artifact

        def retire_then_stop(conn, *args, **kwargs):
            result = original_retire(conn, *args, **kwargs)
            conn.commit()
            if boundary == "after_retirement_commit":
                stop_at(boundary)
            return result

        migration_journal.retire_old_intact_artifact = retire_then_stop
        await store._reconcile_chunks_rebuild_state(
            migration_name="hard-kill retirement recovery"
        )
    elif mode == "old_intact_recovery":
        original_connection = store._swap_db_connection

        class CommitBoundary:
            def __init__(self, connection):
                self._connection = connection

            def __getattr__(self, name):
                return getattr(self._connection, name)

            def commit(self):
                self._connection.commit()
                if boundary == "after_old_intact_commit":
                    stop_at(boundary)

        store._swap_db_connection = lambda: CommitBoundary(original_connection())
        await store._reconcile_chunks_rebuild_state(
            migration_name="hard-kill old-intact recovery"
        )
    elif mode == "dimension_intact_recovery":
        original_connection = store._swap_db_connection

        class CommitBoundary:
            def __init__(self, connection):
                self._connection = connection

            def __getattr__(self, name):
                return getattr(self._connection, name)

            def commit(self):
                self._connection.commit()
                if boundary == "after_old_intact_commit":
                    stop_at(boundary)

        store._swap_db_connection = lambda: CommitBoundary(original_connection())
        await store._reconcile_dimension_rebuild_state(
            migration_name="hard-kill dimension old-intact recovery"
        )
    elif mode == "schema_recovery":
        await store._reconcile_chunks_rebuild_state(
            migration_name="hard-kill schema recovery"
        )
    elif mode == "dimension_recovery":
        await store._reconcile_dimension_rebuild_state(
            migration_name="hard-kill dimension recovery"
        )
    else:
        raise AssertionError(f"unknown crash mode: {mode}")


asyncio.run(main())
"""


def _new_crash_store(tmp_path, monkeypatch):
    from app.models import migration_journal

    store_dir = tmp_path / "crash-store"
    store_dir.mkdir()
    db_path = store_dir / "app.db"
    lance_dir = store_dir / "lancedb"
    H.patch_settings(monkeypatch, store_dir)
    H.seed_app_db(db_path, with_files=False)
    asyncio.run(H.seed_real_store(lance_dir, dim=H.OLD_DIM, records=H.old_records()))
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO settings_kv (key, value, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP)",
            [
                ("embedding_model_id", H.OLD_MODEL),
                ("embedding_dim", str(H.OLD_DIM)),
                ("embedding_prefix_hash", "old-prefix-hash"),
            ],
        )
        migration_journal.publish_index_generation(
            conn,
            store=H.STORE,
            table_name=H.TABLE,
            detail="hard-kill evidence baseline",
        )
        conn.commit()
    finally:
        conn.close()
    return store_dir


def _hard_kill_child(store_dir, *, mode, boundary):
    control_path = store_dir / f"boundary-{mode}-{boundary}-{time.time_ns()}.txt"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _CRASH_WORKER,
            str(store_dir),
            str(_REPO_ROOT / "backend"),
            str(_REPO_ROOT / "backend" / "tests"),
            mode,
            boundary,
            str(control_path),
        ],
        cwd=str(_REPO_ROOT / "backend"),
        env={**os.environ, "DATA_DIR": str(store_dir)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 120
    while proc.poll() is None and (
        not control_path.exists()
        or control_path.read_text(encoding="utf-8") != boundary
    ):
        if time.monotonic() >= deadline:
            proc.kill()
            stdout, stderr = proc.communicate(timeout=30)
            pytest.fail(
                f"child did not reach {mode}:{boundary}; rc={proc.returncode}; "
                f"stdout={stdout!r}; stderr={stderr!r}"
            )
        time.sleep(0.02)
    if not control_path.exists():
        stdout, stderr = proc.communicate(timeout=30)
        pytest.fail(
            f"child exited before {mode}:{boundary}; rc={proc.returncode}; "
            f"stdout={stdout!r}; stderr={stderr!r}"
        )
    assert control_path.read_text(encoding="utf-8") == boundary
    proc.kill()
    stdout, stderr = proc.communicate(timeout=30)
    assert proc.returncode != 0, (
        f"the crash-control child exited normally at {mode}:{boundary}; "
        f"stdout={stdout!r}; stderr={stderr!r}"
    )


def _complete_child(store_dir, *, mode, boundary="none", expected_returncode=0):
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _CRASH_WORKER,
            str(store_dir),
            str(_REPO_ROOT / "backend"),
            str(_REPO_ROOT / "backend" / "tests"),
            mode,
            boundary,
            str(store_dir / "unused-control.txt"),
        ],
        cwd=str(_REPO_ROOT / "backend"),
        env={**os.environ, "DATA_DIR": str(store_dir)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == expected_returncode, (
        f"recovery child exited with {proc.returncode}, expected "
        f"{expected_returncode}: {proc.stderr}"
    )


def _crash_snapshot(store_dir):
    return H.store_snapshot(store_dir / "lancedb")


def _assert_old_binding_matches_descriptor(store_dir, marker):
    from app.services.vector_store import VectorStore

    descriptor = marker["intent"]

    async def inspect():
        store = VectorStore(db_path=store_dir / "lancedb")
        await store.connect()
        try:
            canonical = await store.db.open_table("chunks")
            proof, _ = await store._table_proof(canonical)
            prior_proof = descriptor["prior_canonical"]
            for key in ("content_sha256", "row_count", "schema_sha256", "table_version"):
                assert prior_proof[key] == proof[key]
            assert descriptor["prior_identity"] == store._read_embedding_identity_binding()
            assert descriptor["prior_generation"] == store._read_published_generation()
        finally:
            H.close_connection(store)

    asyncio.run(inspect())


def test_hard_kill_managed_dimension_before_drop_closes_old_intact(
    tmp_path, monkeypatch
):
    """A dead managed owner before drop closes without rebinding canonical."""
    from app.models import migration_journal

    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    original_generation = H.latest_generation_id(db_path)
    original_identity = H.identity_rows(db_path)

    _hard_kill_child(
        store_dir, mode="dimension_swap", boundary="after_intent"
    )
    before = _state(db_path)
    assert len(before["markers"]) == 1
    marker = before["markers"][0]
    assert marker["active"] is True
    assert marker["stage"] == "swap_started"
    assert marker["intent"]["stage_table"] == "chunks_dim_rebuild"
    _assert_old_binding_matches_descriptor(store_dir, marker)
    assert {item["swap_id"] for item in before["debts"]} == {marker["swap_id"]}
    assert _crash_snapshot(store_dir)["chunks"]["ids"] == [
        "old-1", "old-2", "old-3"
    ]

    _complete_child(store_dir, mode="dimension_recovery")

    after = _state(db_path)
    recovered = next(
        item for item in after["markers"] if item["swap_id"] == marker["swap_id"]
    )
    assert recovered["old_intact"] is not None
    assert H.latest_generation_id(db_path) == original_generation
    assert H.identity_rows(db_path) == original_identity
    assert recovered["active"] is False
    assert not [item for item in after["debts"] if item["swap_id"] == marker["swap_id"]]
    assert _crash_snapshot(store_dir)["chunks"]["ids"] == [
        "old-1", "old-2", "old-3"
    ]
    claim = migration_journal.index_swap_owner_claim(
        store_dir / "lancedb", timeout=0
    )
    claim.release()


def test_hard_kill_schema_swap_and_recovery_reenter_from_retained_stage(
    tmp_path, monkeypatch
):
    """Schema swap and recovery deaths keep their pinned staging artifact."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    _hard_kill_child(store_dir, mode="schema_swap", boundary="after_drop")
    state = _state(db_path)
    assert state["markers"][0]["active"] is True
    assert state["markers"][0]["stage"] == "replacement_started"
    assert state["markers"][0]["intent"]["stage_table"] == "chunks_rebuild"
    assert state["debts"][0]["facts"] == ["generation", "table"]
    assert "chunks" not in _crash_snapshot(store_dir)["tables"]
    assert "chunks_rebuild" in _crash_snapshot(store_dir)["tables"]

    _hard_kill_child(
        store_dir, mode="schema_recovery", boundary="after_create"
    )
    interrupted = _crash_snapshot(store_dir)
    assert interrupted["chunks"]["ids"] == ["new-1", "new-2", "new-3"]
    assert "chunks_rebuild" in interrupted["tables"]
    assert _state(db_path)["debts"][0]["facts"] == ["generation", "table"]

    _complete_child(store_dir, mode="schema_recovery")

    final = _crash_snapshot(store_dir)
    state = _state(db_path)
    assert final["chunks"]["ids"] == ["new-1", "new-2", "new-3"]
    assert "chunks_rebuild" not in final["tables"]
    assert not state["debts"]
    assert not [marker for marker in state["markers"] if marker["active"]]
    assert H.latest_generation_id(db_path) is not None


def test_hard_kill_dimension_recovery_retries_lost_fact_transaction(
    tmp_path, monkeypatch
):
    """Recovery repeats until identity, generation, facts and END are durable."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    original_generation = H.latest_generation_id(db_path)
    original_identity = H.identity_rows(db_path)

    _hard_kill_child(store_dir, mode="dimension_swap", boundary="after_drop")
    after_drop = _state(db_path)
    swap_id = after_drop["markers"][0]["swap_id"]
    assert after_drop["markers"][0]["stage"] == "replacement_started"
    assert {item["swap_id"] for item in after_drop["debts"]} == {swap_id}
    assert "chunks" not in _crash_snapshot(store_dir)["tables"]
    assert "chunks_dim_rebuild" in _crash_snapshot(store_dir)["tables"]
    assert H.identity_rows(db_path) == original_identity

    _hard_kill_child(
        store_dir, mode="dimension_recovery", boundary="after_metadata"
    )
    after_binding = _crash_snapshot(store_dir)
    assert after_binding["chunks"]["ids"] == ["dimension-new"]
    assert after_binding["chunks"]["vector_dim"] == H.NEW_DIM
    assert H.identity_rows(db_path)["embedding_model_id"] == H.NEW_MODEL
    assert _state(db_path)["debts"][0]["facts"] == [
        "generation", "identity", "table"
    ]
    assert H.latest_generation_id(db_path) == original_generation

    _complete_child(
        store_dir,
        mode="dimension_recovery",
        boundary="after_fact",
        expected_returncode=86,
    )
    after_lost_facts = _state(db_path)
    assert after_lost_facts["debts"][0]["facts"] == [
        "generation", "identity", "table"
    ]
    assert H.latest_generation_id(db_path) == original_generation
    assert H.identity_rows(db_path)["embedding_model_id"] == H.NEW_MODEL
    assert "chunks_dim_rebuild" in _crash_snapshot(store_dir)["tables"]

    _complete_child(store_dir, mode="dimension_recovery")

    final = _crash_snapshot(store_dir)
    state = _state(db_path)
    assert final["chunks"]["ids"] == ["dimension-new"]
    assert final["chunks"]["vector_dim"] == H.NEW_DIM
    assert "chunks_dim_rebuild" not in final["tables"]
    assert not state["debts"]
    assert not [marker for marker in state["markers"] if marker["active"]]
    assert H.latest_generation_id(db_path) > original_generation
    identity = H.identity_rows(db_path)
    assert identity["embedding_model_id"] == H.NEW_MODEL
    assert identity["embedding_dim"] == str(H.NEW_DIM)
    assert identity["embedding_prefix_hash"] == H.NEW_PREFIX_HASH


def test_hard_kill_before_preintent_reservation_restarts_swap_completion(
    tmp_path, monkeypatch
):
    """A dead writer before reservation is closed before a retry commits."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"

    _hard_kill_child(store_dir, mode="schema_swap", boundary="after_begin")
    before = _state(db_path)
    assert len(before["markers"]) == 1
    interrupted = before["markers"][0]
    assert interrupted["active"] is True
    assert interrupted["stage"] == "swap_started"
    assert interrupted["intent"] is None
    assert interrupted["preintent_artifact"] is None
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]

    _complete_child(store_dir, mode="schema_swap")

    after = _state(db_path)
    recovered = next(
        item for item in after["markers"] if item["swap_id"] == interrupted["swap_id"]
    )
    successor = max(after["markers"], key=lambda item: item["swap_id"])
    assert recovered["active"] is False
    assert recovered["outcome"] == "recovered"
    assert successor["outcome"] == "succeeded"
    assert not after["debts"]
    snapshot = _crash_snapshot(store_dir)
    assert snapshot["chunks"]["ids"] == ["new-1", "new-2", "new-3"]
    assert "chunks_rebuild" not in snapshot["tables"]


def test_hard_kill_after_old_intact_commit_reenters_safe_stage_cleanup(
    tmp_path, monkeypatch
):
    """Committed old-intact cleanup can resume without legacy stage repair."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    original_generation = H.latest_generation_id(db_path)
    original_identity = H.identity_rows(db_path)

    _hard_kill_child(store_dir, mode="schema_swap", boundary="after_intent")
    before_recovery = _state(db_path)
    marker = before_recovery["markers"][0]
    assert marker["active"] is True
    assert marker["intent"]["stage_table"] == "chunks_rebuild"
    assert "chunks_rebuild" in _crash_snapshot(store_dir)["tables"]

    _hard_kill_child(
        store_dir, mode="old_intact_recovery", boundary="after_old_intact_commit"
    )
    committed = _state(db_path)
    resolved = next(
        item for item in committed["markers"] if item["swap_id"] == marker["swap_id"]
    )
    assert resolved["active"] is False
    assert resolved["old_intact"] is not None
    assert not [item for item in committed["debts"] if item["swap_id"] == marker["swap_id"]]
    assert resolved["artifact_pending"] is False
    assert resolved["artifact_retired"] is False
    assert "chunks_rebuild" in _crash_snapshot(store_dir)["tables"]
    _assert_old_binding_matches_descriptor(store_dir, resolved)

    _complete_child(store_dir, mode="schema_recovery")
    after_restart = _state(db_path)
    resolved = next(
        item for item in after_restart["markers"] if item["swap_id"] == marker["swap_id"]
    )
    assert resolved["artifact_pending"] is False
    assert resolved["artifact_retired"] is True
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]

    final_state = _state(db_path)
    final_snapshot = _crash_snapshot(store_dir)
    assert final_snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert "chunks_rebuild" not in final_snapshot["tables"]
    assert final_state["markers"][0]["old_intact"] is not None
    assert final_state["markers"][0]["artifact_pending"] is False
    assert final_state["markers"][0]["artifact_retired"] is True
    assert not final_state["debts"]
    assert H.latest_generation_id(db_path) == original_generation
    assert H.identity_rows(db_path) == original_identity


def test_old_intact_cleanup_retirement_commit_reenters_before_drop(
    tmp_path, monkeypatch
):
    """A committed retirement can safely retry its still-present artifact."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(
        store_dir, mode="schema_swap", boundary="after_intent"
    )
    _hard_kill_child(
        store_dir,
        mode="retirement_recovery",
        boundary="after_retirement_commit",
    )
    state = _state(store_dir / "app.db")
    marker = state["markers"][0]
    assert marker["old_intact"] is not None
    assert marker["artifact_pending"] is True
    assert "chunks_rebuild" in _crash_snapshot(store_dir)["tables"]

    _complete_child(store_dir, mode="schema_recovery")
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]
    assert not _state(store_dir / "app.db")["debts"]


def test_successful_dimension_commit_after_old_intact_cleanup(tmp_path, monkeypatch):
    """Retired same-name dimension history permits a later dimension commit."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(
        store_dir, mode="dimension_swap", boundary="after_intent"
    )
    _complete_child(store_dir, mode="dimension_intact_recovery")
    retired = _state(store_dir / "app.db")["markers"][0]
    assert retired["artifact_retired"] is True
    assert retired["intent"]["stage_table"] == "chunks_dim_rebuild"
    _complete_child(store_dir, mode="dimension_commit")

    snapshot = _crash_snapshot(store_dir)
    state = _state(store_dir / "app.db")
    assert len(state["markers"]) == 2
    assert state["markers"][0]["intent"]["stage_table"] == "chunks_dim_rebuild"
    assert state["markers"][0]["artifact_retired"] is True
    assert state["markers"][1]["intent"]["stage_table"] == "chunks_dim_rebuild"
    assert snapshot["chunks"]["ids"] == ["dimension-successor"]
    assert snapshot["chunks"]["vector_dim"] == H.NEW_DIM
    assert "chunks_dim_rebuild" not in snapshot["tables"]
    assert not state["debts"]
    assert H.identity_rows(store_dir / "app.db")["embedding_model_id"] == H.NEW_MODEL
    assert any(
        marker["swap_id"] > retired["swap_id"] and marker["outcome"] == "succeeded"
        for marker in state["markers"]
    )


def test_hard_kill_after_dimension_old_intact_commit_reenters_cleanup(
    tmp_path, monkeypatch
):
    """Dimension cleanup after old-intact commit is safe and reentrant."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    original_generation = H.latest_generation_id(db_path)
    original_identity = H.identity_rows(db_path)

    _hard_kill_child(store_dir, mode="dimension_swap", boundary="after_intent")
    _hard_kill_child(
        store_dir,
        mode="dimension_intact_recovery",
        boundary="after_old_intact_commit",
    )
    committed = _state(db_path)
    marker = committed["markers"][0]
    assert marker["old_intact"] is not None
    assert marker["active"] is False
    assert marker["artifact_pending"] is False
    assert marker["artifact_retired"] is False
    assert not committed["debts"]
    assert "chunks_dim_rebuild" in _crash_snapshot(store_dir)["tables"]
    _assert_old_binding_matches_descriptor(store_dir, marker)

    _complete_child(store_dir, mode="dimension_recovery")

    after = _state(db_path)
    marker = after["markers"][0]
    assert marker["artifact_pending"] is False
    assert marker["artifact_retired"] is True
    snapshot = _crash_snapshot(store_dir)
    assert not after["debts"]
    assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert "chunks_dim_rebuild" not in snapshot["tables"]
    assert H.latest_generation_id(db_path) == original_generation
    assert H.identity_rows(db_path) == original_identity


def test_old_intact_cleanup_refuses_reused_stage_artifact(tmp_path, monkeypatch):
    """Old-intact cleanup cannot delete a table replaced since its proof."""
    from app.models import migration_journal
    from app.services.vector_store import (
        CHUNKS_STAGING_TABLE,
        VectorStore,
        VectorStoreError,
    )

    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(store_dir, mode="schema_swap", boundary="after_intent")
    _hard_kill_child(
        store_dir, mode="old_intact_recovery", boundary="after_old_intact_commit"
    )
    state = _state(store_dir / "app.db")
    marker = state["markers"][0]
    assert marker["old_intact"] is not None
    assert marker["artifact_pending"] is False
    assert marker["artifact_retired"] is False
    assert CHUNKS_STAGING_TABLE in _crash_snapshot(store_dir)["tables"]

    async def replace_stage():
        store = VectorStore(db_path=store_dir / "lancedb")
        await store.connect()
        await store.db.drop_table(CHUNKS_STAGING_TABLE)
        await store.db.create_table(
            CHUNKS_STAGING_TABLE, data=H.replacement_frame()
        )
        claim = migration_journal.index_swap_owner_claim(
            store_dir / "lancedb", timeout=0
        )
        try:
            with pytest.raises(
                VectorStoreError, match="old-intact staging artifact identity differs"
            ):
                await store._cleanup_old_intact_artifact(
                    claim, marker, migration_name="reused stage test"
                )
        finally:
            claim.release()
            H.close_connection(store)

    asyncio.run(replace_stage())
    assert CHUNKS_STAGING_TABLE in _crash_snapshot(store_dir)["tables"]


def test_preintent_reservation_precedes_native_stage_creation(tmp_path, monkeypatch):
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(
        store_dir, mode="schema_swap", boundary="after_preintent_reservation"
    )
    marker = _state(store_dir / "app.db")["markers"][0]
    assert marker["preintent_artifact"] is not None
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]
    _complete_child(store_dir, mode="schema_recovery")
    after = _state(store_dir / "app.db")["markers"][0]
    assert after["active"] is False
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]


def test_hard_kill_after_atomic_stage_creation_reclaims_reserved_instance(tmp_path, monkeypatch):
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(
        store_dir, mode="schema_swap", boundary="after_native_create"
    )
    marker = _state(store_dir / "app.db")["markers"][0]
    assert marker["preintent_artifact"] is not None
    snapshot = _crash_snapshot(store_dir)
    assert snapshot["chunks_rebuild"]["ids"] == ["new-1", "new-2", "new-3"]
    _complete_child(store_dir, mode="schema_recovery")
    after = _state(store_dir / "app.db")["markers"][0]
    assert after["active"] is False
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]


def test_hard_kill_exact_preintent_stage_reservation_reclaims_own_stage(
    tmp_path, monkeypatch
):
    """A stale pre-intent schema writer may reclaim only its exact stage."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    original_generation = H.latest_generation_id(db_path)
    original_identity = H.identity_rows(db_path)

    _hard_kill_child(
        store_dir, mode="schema_swap", boundary="after_stage_reservation"
    )
    before = _state(db_path)
    marker = before["markers"][0]
    assert marker["active"] is True
    assert marker["intent"] is None
    assert marker["preintent_artifact"]["stage_table"] == "chunks_rebuild"
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]

    _complete_child(store_dir, mode="schema_recovery")

    after = _state(db_path)
    snapshot = _crash_snapshot(store_dir)
    closed = next(item for item in after["markers"] if item["swap_id"] == marker["swap_id"])
    assert closed["active"] is False
    assert closed["outcome"] == "recovered"
    assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert "chunks_rebuild" not in snapshot["tables"]
    assert not after["debts"]
    assert H.latest_generation_id(db_path) == original_generation
    assert H.identity_rows(db_path) == original_identity


def test_preintent_recovery_refuses_unbound_reused_stage(tmp_path, monkeypatch):
    """A bare stale marker cannot authorize deletion of an unknown table."""
    from app.services.vector_store import VectorStore, VectorStoreError

    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(store_dir, mode="bare_preintent", boundary="after_bare_begin")

    async def seed_foreign_stage():
        store = VectorStore(db_path=store_dir / "lancedb")
        await store.connect()
        await store.db.create_table(
            "chunks_rebuild", data=H.replacement_frame()
        )
        H.close_connection(store)

    asyncio.run(seed_foreign_stage())
    store = VectorStore(db_path=store_dir / "lancedb")
    asyncio.run(store.connect())
    try:
        with pytest.raises(VectorStoreError):
            asyncio.run(
                store._reconcile_chunks_rebuild_state(
                    migration_name="unreserved pre-intent test"
                )
            )
    finally:
        H.close_connection(store)
    snapshot = _crash_snapshot(store_dir)
    assert "chunks_rebuild" in snapshot["tables"]
    assert snapshot["chunks_rebuild"]["ids"] == ["new-1", "new-2", "new-3"]
    assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]


def test_stacked_old_intact_references_retire_before_same_name_reclaim(
    tmp_path, monkeypatch
):
    """All exact references are retired before reclaiming a shared stage name."""
    from app.models import migration_journal
    from app.services.vector_store import (
        CHUNKS_STAGING_TABLE,
        VectorStore,
        VectorStoreError,
    )

    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(store_dir, mode="schema_swap", boundary="after_intent")
    _hard_kill_child(
        store_dir, mode="old_intact_recovery", boundary="after_old_intact_commit"
    )

    async def add_second_reference_and_reclaim():
        store = VectorStore(db_path=store_dir / "lancedb")
        await store.connect()
        claim = migration_journal.index_swap_owner_claim(
            store_dir / "lancedb", timeout=0
        )
        try:
            stage = await store.db.open_table(CHUNKS_STAGING_TABLE)
            descriptor = next(
                marker["intent"] for marker in store._read_swap_state()["markers"]
                if marker.get("old_intact") is not None
            )
            second_id = store._begin_index_swap(
                claim,
                required_facts=("table", "generation"),
                detail="stacked old-intact reference",
            )
            store._record_swap_intent(second_id, descriptor)
            store._end_index_swap(second_id, "failed")
            marker = next(
                item for item in store._read_swap_state()["markers"]
                if item["swap_id"] == second_id
            )
            evidence = {
                "canonical_proof": descriptor["prior_canonical"],
                "identity": descriptor["prior_identity"],
                "generation": descriptor["prior_generation"],
            }
            conn = store._swap_db_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                migration_journal.resolve_index_swap_old_intact(
                    conn,
                    swap_id=second_id,
                    store_path=store.db_path,
                    owner_claim=claim,
                    expected_marker=marker,
                    descriptor=descriptor,
                    evidence=evidence,
                )
                conn.commit()
            finally:
                conn.close()
            await store._reserve_stage_artifact(
                claim,
                stage,
                stage_name=CHUNKS_STAGING_TABLE,
                migration_name="stacked old-intact reference",
            )
            assert CHUNKS_STAGING_TABLE not in await vector_store_module._list_table_names(
                store.db
            )
        finally:
            claim.release()
            H.close_connection(store)

    asyncio.run(add_second_reference_and_reclaim())
    markers = _state(store_dir / "app.db")["markers"]
    assert len(markers) == 2
    assert all(marker["artifact_retired"] for marker in markers)
    assert not _state(store_dir / "app.db")["debts"]


def test_foreign_stage_with_stale_preintent_marker_is_never_deleted(tmp_path, monkeypatch):
    """An unrelated stage cannot satisfy a bare active writer announcement."""
    from app.services.vector_store import VectorStore, VectorStoreError

    store_dir = _new_crash_store(tmp_path, monkeypatch)
    _hard_kill_child(store_dir, mode="bare_preintent", boundary="after_bare_begin")
    async def add_foreign_stage():
        store = VectorStore(db_path=store_dir / "lancedb")
        await store.connect()
        await store.db.create_table(
            "chunks_rebuild", data=H.replacement_frame()
        )
        H.close_connection(store)

    asyncio.run(add_foreign_stage())
    store = VectorStore(db_path=store_dir / "lancedb")
    asyncio.run(store.connect())
    try:
        with pytest.raises(VectorStoreError, match="identity is not durably proven"):
            asyncio.run(
                store._reconcile_chunks_rebuild_state(
                    migration_name="foreign pre-intent control"
                )
            )
    finally:
        H.close_connection(store)
    assert "chunks_rebuild" in _crash_snapshot(store_dir)["tables"]
    assert _crash_snapshot(store_dir)["chunks_rebuild"]["ids"] == [
        "new-1", "new-2", "new-3"
    ]


def test_hard_kill_old_intact_history_does_not_poison_newer_managed_recovery(
    tmp_path, monkeypatch
):
    """A newer journal-owned stage survives prior old-intact cleanup history."""
    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    old_generation = H.latest_generation_id(db_path)

    _hard_kill_child(store_dir, mode="schema_swap", boundary="after_intent")
    _complete_child(store_dir, mode="old_intact_recovery")
    first = _state(db_path)["markers"][0]
    assert first["old_intact"] is not None
    assert first["artifact_retired"] is True
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]

    _hard_kill_child(
        store_dir, mode="schema_swap", boundary="after_preintent_reservation"
    )
    state = _state(db_path)
    newer = max(state["markers"], key=lambda item: item["swap_id"])
    assert newer["swap_id"] > first["swap_id"]
    assert newer["active"] is True
    assert newer["intent"] is None
    assert newer["preintent_artifact"] is not None
    assert "chunks_rebuild" not in _crash_snapshot(store_dir)["tables"]

    _complete_child(store_dir, mode="schema_recovery")

    final_state = _state(db_path)
    snapshot = _crash_snapshot(store_dir)
    assert not final_state["debts"]
    assert not [item for item in final_state["markers"] if item["active"]]
    assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert "chunks_rebuild" not in snapshot["tables"]
    assert H.latest_generation_id(db_path) == old_generation


def test_hard_kill_managed_schema_before_drop_closes_old_intact(
    tmp_path, monkeypatch
):
    """A dead schema-swap owner closes without replacing intact canonical data."""
    from app.models import migration_journal

    store_dir = _new_crash_store(tmp_path, monkeypatch)
    db_path = store_dir / "app.db"
    original_generation = H.latest_generation_id(db_path)
    original_identity = H.identity_rows(db_path)

    _hard_kill_child(store_dir, mode="schema_swap", boundary="after_intent")

    before = _state(db_path)
    assert len(before["markers"]) == 1
    marker = before["markers"][0]
    assert marker["active"] is True
    assert marker["stage"] == "swap_started"
    assert marker["intent"]["stage_table"] == "chunks_rebuild"
    _assert_old_binding_matches_descriptor(store_dir, marker)
    assert {item["swap_id"] for item in before["debts"]} == {marker["swap_id"]}
    snapshot = _crash_snapshot(store_dir)
    assert snapshot["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert snapshot["chunks_rebuild"]["ids"] == ["new-1", "new-2", "new-3"]

    _complete_child(store_dir, mode="schema_recovery")

    after = _state(db_path)
    recovered = next(
        item for item in after["markers"] if item["swap_id"] == marker["swap_id"]
    )
    assert recovered["old_intact"] is not None, repr(recovered)
    assert recovered["active"] is False
    assert not [item for item in after["debts"] if item["swap_id"] == marker["swap_id"]]
    assert H.latest_generation_id(db_path) == original_generation
    assert H.identity_rows(db_path) == original_identity
    final = _crash_snapshot(store_dir)
    assert final["chunks"]["ids"] == ["old-1", "old-2", "old-3"]
    assert "chunks_rebuild" not in final["tables"]
    claim = migration_journal.index_swap_owner_claim(
        store_dir / "lancedb", timeout=0
    )
    claim.release()
