"""Issue #686 supplementary checks — AC4 acceptance and race-window coverage.

The frozen C4 check pins only the stale-token-after-a-visible-bump path.
These tests close the two coverage gaps the implementation review exposed
by mutation: (1) a CURRENT token is accepted (200) — otherwise a fix that
rejects every tokened update would pass the suite; (2) a write landing in
the read-check-BEGIN window is still caught by the authoritative
in-transaction re-check (otherwise the pre-transaction check alone, which
reads before the lock, would satisfy every frozen check while leaving the
AC4 window unguarded).
"""

import pytest
from _a04_env import RouteEnv, app

CSRF_TEST_POLICY = "naive"


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def _create_memory(env, content):
    resp = env.client.post(
        "/api/memories", json={"content": content, "vault_id": 1}
    )
    assert resp.status_code == 200, resp.text
    return int(resp.json()["id"])


def test_fresh_token_update_is_accepted(env):
    """A CURRENT expected_updated_at is accepted: 200, content updated."""
    memory_id = _create_memory(env, "a04 fresh token original")
    stored = env.fetch_row(
        "SELECT updated_at FROM memories WHERE id = ?", (memory_id,)
    )

    resp = env.client.put(
        f"/api/memories/{memory_id}",
        json={
            "content": "a04 fresh token edited",
            "expected_updated_at": stored[0],
        },
    )
    assert resp.status_code == 200, resp.text
    kept = env.fetch_row(
        "SELECT content FROM memories WHERE id = ?", (memory_id,)
    )
    assert kept[0] == "a04 fresh token edited"


def test_write_in_check_begin_window_is_caught(env):
    """A write landing between the pre-check and BEGIN IMMEDIATE is caught.

    The pre-transaction token check reads BEFORE the write lock, so only the
    authoritative in-transaction re-check can see this bump. The bump is
    injected on the route's own connection (proxied by get_db) at the
    moment BEGIN IMMEDIATE executes.
    """
    from app.api.deps import get_db

    memory_id = _create_memory(env, "a04 window original")
    stored = env.fetch_row(
        "SELECT updated_at FROM memories WHERE id = ?", (memory_id,)
    )
    token = stored[0]

    class _BumpingConn:
        """Bumps updated_at right before the route's transaction opens."""

        def __init__(self, base, memory_id):
            self._base = base
            self._memory_id = memory_id

        def execute(self, sql, params=()):
            if sql.strip() == "BEGIN IMMEDIATE":
                self._base.execute(
                    "UPDATE memories SET updated_at = datetime('now', '+1 hour') "
                    "WHERE id = ?",
                    (self._memory_id,),
                )
                self._base.commit()
            return self._base.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._base, name)

    def bumping_get_db():
        conn = _BumpingConn(env.pool.get_connection(), memory_id)
        try:
            yield conn
        finally:
            env.pool.release_connection(conn._base)

    original = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = bumping_get_db
    try:
        resp = env.client.put(
            f"/api/memories/{memory_id}",
            json={"content": "late write", "expected_updated_at": token},
        )
    finally:
        app.dependency_overrides[get_db] = original

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Memory was modified by another session"
    kept = env.fetch_row(
        "SELECT content FROM memories WHERE id = ?", (memory_id,)
    )
    assert kept[0] == "a04 window original"
