"""Issue #686 A04 acceptance check — AC9: memory list is bounded.

The memory list endpoint must cap how many rows a single response returns —
an unbounded SELECT serializes every row in the vault into one response.
"""

import pytest
from _a04_env import RouteEnv

CSRF_TEST_POLICY = "naive"


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def test_list_is_bounded(env):
    """AC9: listing a vault with 2000 memories must not return all 2000 rows
    in a single response."""
    rows = [(f"a04 bulk memory {i}", 0.5) for i in range(2000)]
    conn = env.pool.get_connection()
    try:
        conn.executemany(
            "INSERT INTO memories (content, category, tags, source, vault_id, importance) "
            "VALUES (?, NULL, NULL, NULL, 1, ?)",
            rows,
        )
        conn.commit()
    finally:
        env.pool.release_connection(conn)

    resp = env.client.get("/api/memories?vault_id=1")
    assert resp.status_code == 200
    assert len(resp.json()["memories"]) < 2000
