"""Transaction and upgrade coverage for wiki memory promotion."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
import test_wiki_routes as fixtures

from app.api.routes.memories import get_memory_store
from app.api.routes.wiki import batch_memory_wiki_status, get_memory_wiki_status
from app.models.database import run_migrations
from app.services.wiki_compiler import MemoryAlreadyPromotedError, WikiCompiler
from app.services.wiki_store import WikiStore


@pytest.fixture
def wiki():
    harness = fixtures.WikiNewRouteTestBase(methodName="runTest")
    harness.setUp()
    try:
        run_migrations(harness._db_path)
        yield harness
    finally:
        harness.tearDown()


def test_two_connections_reserve_exactly_one_current_page(wiki):
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    barrier = Barrier(2, timeout=10)

    def compete():
        conn = sqlite3.connect(wiki._db_path, timeout=10)
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            store = WikiStore(conn)
            barrier.wait()
            try:
                promoted = WikiCompiler(conn, store).promote_memory(memory_id, 1)
                return "created", promoted["page"].id
            except MemoryAlreadyPromotedError as exc:
                return "duplicate", exc.page_id
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [pool.submit(compete) for _ in range(2)]
        results = [f.result(timeout=25) for f in winners]
    assert {result for result, _ in results} == {"created", "duplicate"}
    page_ids = {page_id for _, page_id in results}
    assert None not in page_ids and len(page_ids) == 1
    conn = wiki._raw()
    try:
        assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 1
        assert WikiStore(conn).get_memory_promotion(memory_id)["page_id"] in page_ids
    finally:
        wiki._pool.release(conn)


def test_failed_association_rolls_back_new_page_and_can_retry(wiki):
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    conn = wiki._raw()
    try:
        store = WikiStore(conn)
        compiler = WikiCompiler(conn, store)
        conn.execute("""
            CREATE TEMP TRIGGER reject_promotion
            BEFORE INSERT ON wiki_memory_promotions
            BEGIN SELECT RAISE(ABORT, 'injected association failure'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="injected association failure"):
            compiler.promote_memory(memory_id, 1)
        assert not conn.in_transaction
        assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM wiki_activity_log WHERE action = 'page_created'"
        ).fetchone()[0] == 0
        assert store.get_memory_promotion(memory_id) is None
        conn.execute("DROP TRIGGER reject_promotion")
        new_page = compiler.promote_memory(memory_id, 1)["page"]
        assert store.get_memory_promotion(memory_id)["page_id"] == new_page.id
    finally:
        wiki._pool.release(conn)


def test_upgrade_preserves_old_rows_and_can_materialize_legacy_page(wiki):
    memory_id = wiki._insert_memory("legacy source before the additive migration")
    conn = wiki._raw()
    try:
        conn.execute("DROP TABLE wiki_memory_promotions")
        legacy_page = WikiStore(conn).create_page(
            vault_id=1, title="Legacy wiki page", page_type="manual",
            activity_details={"source_memory_id": memory_id},
        )
    finally:
        wiki._pool.release(conn)

    run_migrations(wiki._db_path)
    run_migrations(wiki._db_path)
    conn = wiki._raw()
    try:
        store = WikiStore(conn)
        assert store.get_memory_promotion(memory_id) is None
        assert store.get_page(legacy_page.id).title == "Legacy wiki page"
        conn.execute("BEGIN IMMEDIATE")
        association, ambiguous = store.resolve_memory_promotion(memory_id, 1)
        conn.commit()
        assert ambiguous is False
        assert association["page_id"] == legacy_page.id
    finally:
        wiki._pool.release(conn)


def test_reindex_refresh_does_not_create_a_second_page(wiki):
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    conn = wiki._raw()
    try:
        compiler = WikiCompiler(conn, WikiStore(conn))
        first = compiler.promote_memory(memory_id, 1)["page"]
        current = compiler.promote_memory(memory_id, 1, refresh_existing=True)["page"]
        assert current.id == first.id
        assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 1
        with pytest.raises(MemoryAlreadyPromotedError):
            compiler.promote_memory(memory_id, 1)
    finally:
        wiki._pool.release(conn)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
async def test_status_legacy_repair_waits_for_writer_off_event_loop(wiki, batch):
    memory_id = wiki._insert_memory("legacy source before first status read")
    conn = wiki._raw()
    locker = sqlite3.connect(wiki._db_path, timeout=3)
    try:
        page_id = WikiStore(conn).create_page(
            vault_id=1, title="Legacy promotion", page_type="entity",
            activity_details={"source_memory_id": memory_id},
        ).id
        conn.execute("PRAGMA busy_timeout = 3000")
        locker.execute("BEGIN IMMEDIATE")

        loop = asyncio.get_running_loop()
        waiting_for_lock = asyncio.Event()

        def observe_sql(statement):
            if statement == "BEGIN IMMEDIATE":
                loop.call_soon_threadsafe(waiting_for_lock.set)

        async def allow_read(*_args):
            return True

        conn.set_trace_callback(observe_sql)
        scoped = {"vault_id": 1, "db": conn, "user": {"role": "superadmin"}, "evaluate": allow_read}
        request = (
            batch_memory_wiki_status(body={"memory_ids": [memory_id]}, _csrf_token="test", **scoped)
            if batch else get_memory_wiki_status(memory_id=memory_id, **scoped)
        )
        task = asyncio.create_task(request)
        try:
            await asyncio.wait_for(waiting_for_lock.wait(), timeout=6)
            assert not task.done(), "legacy repair held the event loop while waiting for SQLite"
        finally:
            locker.rollback()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=6)

        status = task.result()
        if batch:
            status = status["statuses"][str(memory_id)]
        assert [page["id"] for page in status["linked_pages"]] == [page_id]
        assert WikiStore(conn).get_memory_promotion(memory_id)["page_id"] == page_id
    finally:
        conn.set_trace_callback(None)
        locker.close()
        wiki._pool.release(conn)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
async def test_status_legacy_repair_returns_retryable_busy_response(wiki, batch):
    from fastapi import HTTPException

    memory_id = wiki._insert_memory("legacy source while another writer is active")
    conn = wiki._raw()
    locker = sqlite3.connect(wiki._db_path, timeout=2)
    try:
        WikiStore(conn).create_page(
            vault_id=1, title="Legacy locked page", page_type="entity",
            activity_details={"source_memory_id": memory_id},
        )
        conn.execute("PRAGMA busy_timeout = 50")
        locker.execute("BEGIN IMMEDIATE")

        async def allow_read(*_args):
            return True

        scoped = {"vault_id": 1, "db": conn, "user": {"role": "superadmin"}, "evaluate": allow_read}
        request = (
            batch_memory_wiki_status(body={"memory_ids": [memory_id]}, _csrf_token="test", **scoped)
            if batch else get_memory_wiki_status(memory_id=memory_id, **scoped)
        )
        with pytest.raises(HTTPException) as exc_info:
            await asyncio.wait_for(request, timeout=2)
        assert exc_info.value.status_code == 503
        assert exc_info.value.detail == "Wiki promotion status is busy; retry shortly"
        assert exc_info.value.headers["Retry-After"] == "1"

        locker.rollback()
        if batch:
            retry = await batch_memory_wiki_status(
                body={"memory_ids": [memory_id]}, _csrf_token="test", **scoped
            )
            status = retry["statuses"][str(memory_id)]
        else:
            status = await get_memory_wiki_status(memory_id=memory_id, **scoped)
        assert len(status["linked_pages"]) == 1
    finally:
        locker.rollback()
        locker.close()
        wiki._pool.release(conn)


def test_repeat_promotion_in_same_vault_returns_authorized_page_id(wiki):
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    request = {"memory_id": memory_id, "vault_id": 1}
    first = wiki.client.post("/api/wiki/promote-memory", json=request)
    assert first.status_code == 200, first.text
    page_id = first.json()["page"]["id"]

    second = wiki.client.post("/api/wiki/promote-memory", json=request)
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["page_id"] == page_id
    conn = wiki._raw()
    try:
        assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM wiki_memory_promotions WHERE memory_id = ?",
            (memory_id,),
        ).fetchone()[0] == 1
    finally:
        wiki._pool.release(conn)
    status = wiki.client.get(f"/api/wiki/memories/{memory_id}/status", params={"vault_id": 1})
    assert status.status_code == 200, status.text
    assert [page["id"] for page in status.json()["linked_pages"]] == [page_id]


def test_deleted_page_retains_the_promotion_tombstone(wiki):
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    conn = wiki._raw()
    try:
        store = WikiStore(conn)
        compiler = WikiCompiler(conn, store)
        page_id = compiler.promote_memory(memory_id, 1)["page"].id
        assert store.delete_page(page_id, 1)
        assert store.get_memory_promotion(memory_id)["page_id"] is None
        with pytest.raises(MemoryAlreadyPromotedError) as exc_info:
            compiler.promote_memory(memory_id, 1)
        assert exc_info.value.page_id is None
        assert conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 0
    finally:
        wiki._pool.release(conn)


def test_deleted_page_route_returns_recoverable_same_vault_conflict(wiki):
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    promoted = wiki.client.post(
        "/api/wiki/promote-memory", json={"memory_id": memory_id, "vault_id": 1}
    )
    assert promoted.status_code == 200, promoted.text
    page_id = promoted.json()["page"]["id"]
    deleted = wiki.client.delete(f"/api/wiki/pages/{page_id}")
    assert deleted.status_code == 204, deleted.text

    refused = wiki.client.post(
        "/api/wiki/promote-memory", json={"memory_id": memory_id, "vault_id": 1}
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {
        "message": "The promoted Wiki page was deleted. This memory cannot be promoted again."
    }


@pytest.mark.parametrize("legacy", [False, True], ids=["durable", "legacy"])
def test_vault_round_trip_stays_detached_until_repromotion(wiki, monkeypatch, legacy):
    monkeypatch.setitem(
        wiki.client.app.dependency_overrides, get_memory_store,
        lambda: SimpleNamespace(embedding_service=None),
    )
    wiki._insert_vault2()
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    if legacy:
        conn = wiki._raw()
        try:
            first_id = WikiStore(conn).create_page(
                vault_id=1, title="Legacy promoted page", page_type="entity",
                activity_details={"source_memory_id": memory_id},
            ).id
        finally:
            wiki._pool.release(conn)
    else:
        first = wiki.client.post(
            "/api/wiki/promote-memory", json={"memory_id": memory_id, "vault_id": 1}
        )
        assert first.status_code == 200, first.text
        first_id = first.json()["page"]["id"]

    moved = wiki.client.put(
        f"/api/memories/{memory_id}", json={"scope": "vault", "vault_id": 2}
    )
    assert moved.status_code == 200, moved.text
    old_page = wiki.client.get(f"/api/wiki/pages/{first_id}")
    assert old_page.status_code == 200, old_page.text
    assert old_page.json()["source_memory_missing"] is True

    status = wiki.client.get(
        f"/api/wiki/memories/{memory_id}/status", params={"vault_id": 2}
    )
    assert status.status_code == 200, status.text
    assert status.json()["linked_pages"] == []
    destination = wiki.client.post(
        "/api/wiki/promote-memory", json={"memory_id": memory_id, "vault_id": 2}
    )
    assert destination.status_code == 200, destination.text
    destination_id = destination.json()["page"]["id"]
    assert destination_id != first_id

    returned = wiki.client.put(
        f"/api/memories/{memory_id}", json={"scope": "vault", "vault_id": 1}
    )
    assert returned.status_code == 200, returned.text
    status = wiki.client.get(
        f"/api/wiki/memories/{memory_id}/status", params={"vault_id": 1}
    )
    assert status.status_code == 200, status.text
    assert status.json()["linked_pages"] == []
    assert wiki.client.get(f"/api/wiki/pages/{first_id}").json()["source_memory_missing"] is True

    second = wiki.client.post(
        "/api/wiki/promote-memory",
        json={"memory_id": memory_id, "vault_id": 1, "target_page_id": first_id},
    )
    assert second.status_code == 200, second.text
    assert second.json()["page"]["id"] == first_id
    assert wiki.client.get(f"/api/wiki/pages/{first_id}").json()["source_memory_missing"] is False

    removed = wiki.client.delete(f"/api/memories/{memory_id}")
    assert removed.status_code == 200, removed.text
    assert wiki.client.get(f"/api/wiki/pages/{first_id}").json()["source_memory_missing"] is True


def test_deleting_ambiguous_legacy_memory_preserves_another_live_source(wiki):
    first_memory = wiki._insert_memory("legacy source that will be deleted")
    remaining_memory = wiki._insert_memory("independent surviving legacy source")
    conn = wiki._raw()
    try:
        store = WikiStore(conn)
        solo = store.create_page(
            vault_id=1, title="Only source", page_type="entity",
            activity_details={"source_memory_id": first_memory},
        )
        shared = store.create_page(
            vault_id=1, title="Shared source", page_type="entity",
            activity_details={"source_memory_id": first_memory},
        )
        store.log_activity(
            1, "page_created", "page", shared.id,
            details={"source_memory_id": remaining_memory},
        )
    finally:
        wiki._pool.release(conn)

    removed = wiki.client.delete(f"/api/memories/{first_memory}")
    assert removed.status_code == 200, removed.text
    conn = wiki._raw()
    try:
        detached = conn.execute(
            "SELECT memory_id, page_id FROM wiki_memory_promotions WHERE page_id = ?",
            (solo.id,),
        ).fetchone()
        assert tuple(detached) == (None, solo.id)
        shared_detached = conn.execute(
            "SELECT memory_id, page_id FROM wiki_memory_promotions WHERE page_id = ?",
            (shared.id,),
        ).fetchall()
        assert len(shared_detached) == 1
        assert tuple(shared_detached[0]) == (None, shared.id)
    finally:
        wiki._pool.release(conn)
    solo_detail = wiki.client.get(f"/api/wiki/pages/{solo.id}")
    shared_detail = wiki.client.get(f"/api/wiki/pages/{shared.id}")
    assert solo_detail.status_code == shared_detail.status_code == 200
    assert solo_detail.json()["source_memory_missing"] is True
    assert shared_detail.json()["source_memory_missing"] is False

    removed_remaining = wiki.client.delete(f"/api/memories/{remaining_memory}")
    assert removed_remaining.status_code == 200, removed_remaining.text
    assert wiki.client.get(f"/api/wiki/pages/{shared.id}").json()["source_memory_missing"] is True


def test_deleted_legacy_source_evidence_is_exact_and_live_sources_suppress_badge(wiki):
    deleted_memory_id = 2**31 + 418
    conn = wiki._raw()
    try:
        store = WikiStore(conn)
        deleted_source = store.create_page(
            vault_id=1, title="Page with deleted historical source", page_type="entity",
            activity_details={"source_memory_id": deleted_memory_id},
        )
        malformed_source = store.create_page(
            vault_id=1, title="Page with malformed source", page_type="entity",
            activity_details={"source_memory_id": str(deleted_memory_id)},
        )
        unrelated = store.create_page(
            vault_id=1, title="Page with unrelated activity", page_type="entity",
        )
        store.log_activity(
            1, "page_updated", "page", unrelated.id,
            details={"source_memory_id": deleted_memory_id},
        )

        live_memory_id = wiki._insert_memory("still-live page source", vault_id=1)
        shared_page = store.create_page(
            vault_id=1, title="Page with live and deleted sources", page_type="entity",
            activity_details={"source_memory_id": deleted_memory_id},
        )
        store.log_activity(
            1, "page_created", "page", shared_page.id,
            details={"source_memory_id": live_memory_id},
        )
    finally:
        wiki._pool.release(conn)

    def page_marker(page_id):
        response = wiki.client.get(f"/api/wiki/pages/{page_id}")
        assert response.status_code == 200, response.text
        return response.json()["source_memory_missing"]

    assert page_marker(deleted_source.id) is True
    assert page_marker(malformed_source.id) is False
    assert page_marker(unrelated.id) is False
    assert page_marker(shared_page.id) is False


@pytest.mark.parametrize(("source_kind", "expected_missing"), [("manual", True), ("memory", False)])
def test_deleted_claim_source_requires_live_memory_provenance(wiki, source_kind, expected_missing):
    deleted_memory_id = 2**31 + 419
    live_memory_id = wiki._insert_memory("live claim source", vault_id=1)
    conn = wiki._raw()
    try:
        store = WikiStore(conn)
        page = store.create_page(vault_id=1, title="Legacy page with claim provenance", page_type="entity")
        store.create_claim(
            vault_id=1,
            page_id=page.id,
            claim_text="Historical claim source",
            source_type="memory",
            sources=[
                {"source_kind": "memory", "memory_id": deleted_memory_id},
                {"source_kind": source_kind, "memory_id": live_memory_id},
            ],
        )
    finally:
        wiki._pool.release(conn)

    response = wiki.client.get(f"/api/wiki/pages/{page.id}")
    assert response.status_code == 200, response.text
    assert response.json()["source_memory_missing"] is expected_missing


def test_global_cross_vault_duplicate_and_ambiguous_status_do_not_leak_page_ids(wiki):
    wiki._insert_vault2()
    memory_id = wiki._insert_memory("global maintenance instructions", vault_id=None)
    first = wiki.client.post(
        "/api/wiki/promote-memory", json={"memory_id": memory_id, "vault_id": 1}
    )
    assert first.status_code == 200, first.text
    page_id = first.json()["page"]["id"]

    duplicate = wiki.client.post(
        "/api/wiki/promote-memory", json={"memory_id": memory_id, "vault_id": 2}
    )
    assert duplicate.status_code == 409, duplicate.text
    detail = duplicate.json()["detail"]
    assert str(page_id) not in str(detail)
    if isinstance(detail, dict):
        assert "page_id" not in detail
        assert "linked_page_id" not in detail

    status = wiki.client.get(
        f"/api/wiki/memories/{memory_id}/status", params={"vault_id": 2}
    )
    assert status.status_code == 200, status.text
    assert status.json()["linked_pages"] == []

    ambiguous_memory = wiki._insert_memory("global legacy source needing review", vault_id=None)
    conn = wiki._raw()
    try:
        store = WikiStore(conn)
        store.create_page(
            vault_id=1, title="First legacy page", page_type="entity",
            activity_details={"source_memory_id": ambiguous_memory},
        )
        store.create_page(
            vault_id=1, title="Second legacy page", page_type="entity",
            activity_details={"source_memory_id": ambiguous_memory},
        )
        conn.commit()
    finally:
        wiki._pool.release(conn)

    ambiguous = wiki.client.get(
        f"/api/wiki/memories/{ambiguous_memory}/status", params={"vault_id": 1}
    )
    assert ambiguous.status_code == 200, ambiguous.text
    assert ambiguous.json()["promotion_needs_review"] is True
    assert ambiguous.json()["linked_pages"] == []


def test_page_update_keeps_removed_source_marker_in_its_response(wiki):
    memory_id = wiki._insert_memory("ordinary maintenance instructions")
    promoted = wiki.client.post(
        "/api/wiki/promote-memory", json={"memory_id": memory_id, "vault_id": 1}
    )
    assert promoted.status_code == 200, promoted.text
    page_id = promoted.json()["page"]["id"]

    removed = wiki.client.delete(f"/api/memories/{memory_id}")
    assert removed.status_code == 200, removed.text

    updated = wiki.client.put(
        f"/api/wiki/pages/{page_id}", json={"title": "Updated source page"}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["source_memory_missing"] is True
