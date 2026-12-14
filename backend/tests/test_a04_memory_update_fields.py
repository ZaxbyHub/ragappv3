"""Issue #686 A04 acceptance checks — memory update field handling.

ACs covered here:
- AC5: an identical-content save must keep the stored embedding.
- AC6: an explicit JSON null category must clear the category column.
"""

import pytest
from _a04_env import RouteEnv

CSRF_TEST_POLICY = "naive"


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def test_identical_content_save_keeps_embedding(env):
    """AC5: re-saving the SAME content is a no-op for content — the stored
    embedding (and its model signature) must survive the save."""
    memory_id = env.create_memory("stable content")
    env.execute(
        "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ?",
        (b"\x01\x02\x03probesig", "test-model", memory_id),
    )

    resp = env.client.put(
        f"/api/memories/{memory_id}",
        json={"content": "stable content", "tags": "x"},
    )
    assert resp.status_code == 200, resp.text

    row = env.fetch_row("SELECT embedding FROM memories WHERE id = ?", (memory_id,))
    assert row[0] == b"\x01\x02\x03probesig"


def test_explicit_null_clears_category(env):
    """AC6: an explicit JSON null for category must clear the stored category
    (omission preserves it; null clears it)."""
    memory_id = env.create_memory("c", category="work")

    resp = env.client.put(f"/api/memories/{memory_id}", json={"category": None})
    assert resp.status_code == 200, resp.text

    row = env.fetch_row("SELECT category FROM memories WHERE id = ?", (memory_id,))
    assert row[0] is None
