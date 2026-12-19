"""Issue #686 supplementary check — AC9 pagination contract.

The frozen AC9 check pins only that the response is bounded; this test pins
the paging behavior: default page is the newest 200 rows, ``offset`` pages,
small ``limit`` values are honored, and the bound rejects limit>500 with 422.
"""

import pytest
from _a04_env import RouteEnv

CSRF_TEST_POLICY = "naive"


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def _seed_rows(env, count):
    """Seed ``count`` rows with distinct, increasing created_at stamps.

    Row ``i`` (0-based) is ``i`` minutes older than now, so row 0 is the
    newest. created_at has second resolution, so explicit distinct stamps
    keep ORDER BY created_at DESC deterministic.
    """
    conn = env.pool.get_connection()
    try:
        for i in range(count):
            conn.execute(
                "INSERT INTO memories "
                "(content, category, tags, source, vault_id, importance, created_at, updated_at) "
                "VALUES (?, NULL, NULL, NULL, 1, 0.5, datetime('now', ?), datetime('now', ?))",
                (f"a04 page row {i}", f"-{i} minutes", f"-{i} minutes"),
            )
        conn.commit()
    finally:
        env.pool.release_connection(conn)


def test_default_page_is_newest_two_hundred(env):
    _seed_rows(env, 250)

    resp = env.client.get("/api/memories?vault_id=1")
    assert resp.status_code == 200, resp.text
    items = resp.json()["memories"]
    assert len(items) == 200
    # Newest-first: row 0 is the newest, row 199 is the 200th newest.
    assert items[0]["content"] == "a04 page row 0"
    assert items[199]["content"] == "a04 page row 199"
    # Newest-first ordering: item 0 is the newest row, item 199 the oldest
    # on the default page.
    assert items[0]["created_at"] >= items[199]["created_at"]


def test_offset_pages_the_tail(env):
    _seed_rows(env, 250)

    resp = env.client.get("/api/memories?vault_id=1&offset=200")
    assert resp.status_code == 200, resp.text
    items = resp.json()["memories"]
    assert len(items) == 50
    assert items[0]["content"] == "a04 page row 200"


def test_small_limit_honored(env):
    _seed_rows(env, 10)

    resp = env.client.get("/api/memories?vault_id=1&limit=1")
    assert resp.status_code == 200, resp.text
    items = resp.json()["memories"]
    assert len(items) == 1
    assert items[0]["content"] == "a04 page row 0"


def test_limit_above_max_rejected(env):
    resp = env.client.get("/api/memories?vault_id=1&limit=501")
    assert resp.status_code == 422
