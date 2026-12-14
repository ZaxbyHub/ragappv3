"""Issue #686 A04 acceptance check — AC4: stale-token concurrent updates.

A save carrying an ``expected_updated_at`` token captured BEFORE a
concurrent edit must be rejected (409) and must not clobber the concurrent
editor's content.
"""

import time

import pytest
from _a04_env import RouteEnv

CSRF_TEST_POLICY = "naive"


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def test_stale_token_update_is_rejected(env):
    """AC4: tab A saves with tab B's edit already committed — the stale
    expected_updated_at token must reject tab A's write, leaving tab B's
    content stored."""
    memory_id = env.create_memory("old text")

    original_updated_at = env.fetch_row(
        "SELECT updated_at FROM memories WHERE id = ?", (memory_id,)
    )[0]

    # Tab B saves successfully. CURRENT_TIMESTAMP has 1s resolution, so wait
    # past that boundary to make tab B's updated_at bump observable.
    time.sleep(1.1)
    tab_b = env.client.put(
        f"/api/memories/{memory_id}", json={"content": "tab B text"}
    )
    assert tab_b.status_code == 200, tab_b.text

    # Tab A still holds the pre-tab-B updated_at token.
    resp = env.client.put(
        f"/api/memories/{memory_id}",
        json={"content": "tab A text", "expected_updated_at": original_updated_at},
    )

    row = env.fetch_row("SELECT content FROM memories WHERE id = ?", (memory_id,))
    assert row[0] == "tab B text"
    assert resp.status_code == 409
