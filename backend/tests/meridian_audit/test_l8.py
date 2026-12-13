"""Public promotion and legacy source lifecycle checks for issue #1365."""

import pytest
import test_wiki_routes as fixtures
from fastapi.testclient import TestClient

from app.models.database import run_migrations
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


def _seed_legacy_page_created_evidence(harness, memory_id: int, title: str) -> int:
    """Create a legacy page with explicit page_created source-memory proof."""
    conn = harness._raw()
    try:
        page = WikiStore(conn).create_page(
            vault_id=1,
            title=title,
            page_type="entity",
            markdown=f"Legacy page {title}",
            activity_details={"source_memory_id": memory_id},
        )
        return page.id
    finally:
        harness._pool.release(conn)


def _single_status(harness, memory_id: int, vault_id: int = 1) -> dict:
    response = harness.client.get(
        f"/api/wiki/memories/{memory_id}/status", params={"vault_id": vault_id}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _batch_status(harness, memory_id: int, vault_id: int = 1) -> dict:
    response = harness.client.post(
        "/api/wiki/memories/batch-status",
        params={"vault_id": vault_id},
        json={"memory_ids": [memory_id]},
    )
    assert response.status_code == 200, response.text
    return response.json()["statuses"][str(memory_id)]


def _promote(harness, memory_id: int, vault_id: int = 1, target_page_id=None):
    payload = {"memory_id": memory_id, "vault_id": vault_id}
    if target_page_id is not None:
        payload["target_page_id"] = target_page_id
    return harness.client.post("/api/wiki/promote-memory", json=payload)


def test_l8_ac01(wiki):
    page_ids = {}
    for page_type in ("manual", "procedure", "entity"):
        memory_id = wiki._insert_memory("Routine maintenance note. Nothing else.")
        target = wiki._create_page(title=f"Restart {page_type}", page_type=page_type)
        promoted = _promote(wiki, memory_id, target_page_id=target["id"])
        assert promoted.status_code == 200, promoted.text
        assert promoted.json()["page"]["id"] == target["id"]
        page_ids[memory_id] = target["id"]

    # Close all test-owned client/store connections, then reopen the same DB path.
    wiki.client.close()
    wiki._pool.close_all()
    wiki._pool = fixtures._SimplePool(wiki._db_path)
    wiki.client = TestClient(fixtures.app)

    for memory_id, expected_page_id in page_ids.items():
        single = _single_status(wiki, memory_id)
        batch = _batch_status(wiki, memory_id)
        assert single["wiki_status"] == "promoted"
        assert batch["wiki_status"] == "promoted"
        assert {page["id"] for page in single["linked_pages"]} == {expected_page_id}
        assert {page["id"] for page in batch["linked_pages"]} == {expected_page_id}


def test_l8_ac02(wiki):
    memory_id = wiki._insert_memory(
        "AFOMIS stands for Air Force Operational Medicine Information Systems."
    )
    first = _promote(wiki, memory_id)
    assert first.status_code == 200, first.text
    page_id = first.json()["page"]["id"]

    second = _promote(wiki, memory_id, target_page_id=page_id)
    assert second.status_code in (200, 409), second.text
    if second.status_code == 200:
        assert second.json()["page"]["id"] == page_id
    for status in (_single_status(wiki, memory_id), _batch_status(wiki, memory_id)):
        assert {page["id"] for page in status["linked_pages"]} == {page_id}

    page_list = wiki.client.get("/api/wiki/pages", params={"vault_id": 1})
    assert page_list.status_code == 200, page_list.text
    assert sum(page["id"] == page_id for page in page_list.json()["pages"]) == 1


def test_l8_ac03(wiki):
    memory_id = wiki._insert_memory("Routine maintenance note. Nothing else.")
    page_id = _seed_legacy_page_created_evidence(wiki, memory_id, "Legacy unique source")
    unrelated_memory_id = wiki._insert_memory("Different unrelated note.")
    unrelated_page_id = _seed_legacy_page_created_evidence(
        wiki, unrelated_memory_id, "Unrelated source"
    )

    single = _single_status(wiki, memory_id)
    batch = _batch_status(wiki, memory_id)
    assert {page["id"] for page in single["linked_pages"]} == {page_id}
    assert {page["id"] for page in batch["linked_pages"]} == {page_id}
    assert unrelated_page_id not in {page["id"] for page in single["linked_pages"]}


def test_l8_ac04(wiki):
    memory_id = wiki._insert_memory("Routine maintenance note. Nothing else.")
    candidate_ids = {
        _seed_legacy_page_created_evidence(wiki, memory_id, "Legacy candidate one"),
        _seed_legacy_page_created_evidence(wiki, memory_id, "Legacy candidate two"),
    }

    for status in (_single_status(wiki, memory_id), _batch_status(wiki, memory_id)):
        assert status["linked_pages"] == []
        assert status.get("linked_page_id") not in candidate_ids
        assert status["promotion_needs_review"] is True


def test_l8_ac05(wiki):
    memory_id = wiki._insert_memory("Routine maintenance note. Nothing else.")
    promoted = _promote(wiki, memory_id)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["claims"] == []
    page_id = promoted.json()["page"]["id"]

    for status in (_single_status(wiki, memory_id), _batch_status(wiki, memory_id)):
        assert status["wiki_status"] == "promoted"
        assert status["claims_count"] == 0
        assert {page["id"] for page in status["linked_pages"]} == {page_id}


def test_l8_ac06(wiki):
    wiki._insert_vault2()
    memory_id = wiki._insert_memory("Routine maintenance note. Nothing else.", vault_id=None)
    conn = wiki._raw()
    try:
        conn.execute("UPDATE memories SET scope = 'global' WHERE id = ?", (memory_id,))
        conn.commit()
    finally:
        wiki._pool.release(conn)
    first = _promote(wiki, memory_id, vault_id=1)
    assert first.status_code == 200, first.text
    first_page_id = first.json()["page"]["id"]
    assert first.json()["page"]["vault_id"] == 1

    unrelated = wiki._create_page(vault_id=2, title="Unrelated vault two page")
    second = _promote(wiki, memory_id, vault_id=2)
    assert second.status_code == 409, second.text
    detail = second.json()["detail"]
    if isinstance(detail, dict):
        assert detail.get("page_id") is None
    assert _single_status(wiki, memory_id, vault_id=2)["linked_pages"] == []
    assert {page["id"] for page in _single_status(wiki, memory_id)["linked_pages"]} == {first_page_id}
    assert {page["id"] for page in _batch_status(wiki, memory_id)["linked_pages"]} == {first_page_id}
    vault_two = wiki.client.get("/api/wiki/pages", params={"vault_id": 2})
    assert vault_two.status_code == 200, vault_two.text
    assert {page["id"] for page in vault_two.json()["pages"]} == {unrelated["id"]}


def test_l8_ac07(wiki):
    memory_id = wiki._insert_memory(
        "AFOMIS stands for Air Force Operational Medicine Information Systems."
    )
    promoted = _promote(wiki, memory_id)
    assert promoted.status_code == 200, promoted.text
    page_id = promoted.json()["page"]["id"]
    before = wiki.client.get(f"/api/wiki/pages/{page_id}")
    assert before.status_code == 200, before.text
    assert before.json()["id"] == page_id

    deleted = wiki.client.delete(f"/api/memories/{memory_id}")
    assert deleted.status_code == 200, deleted.text
    after = wiki.client.get(f"/api/wiki/pages/{page_id}")
    assert after.status_code == 200, after.text
    assert after.json()["id"] == page_id
    assert after.json()["source_memory_missing"] is True


def test_l8_ac08(wiki):
    for page_type in ("manual", "procedure", "entity"):
        memory_id = wiki._insert_memory("Routine maintenance note. Nothing else.")
        target = wiki._create_page(title=f"Zero claim {page_type}", page_type=page_type)
        promoted = _promote(wiki, memory_id, target_page_id=target["id"])
        assert promoted.status_code == 200, promoted.text
        assert promoted.json()["claims"] == []
        assert promoted.json()["page"]["id"] == target["id"]

        for status in (_single_status(wiki, memory_id), _batch_status(wiki, memory_id)):
            assert {page["id"] for page in status["linked_pages"]} == {target["id"]}
