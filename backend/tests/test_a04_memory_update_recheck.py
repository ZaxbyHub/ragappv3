"""Issue #686 supplementary check — AC4 response contracts.

Pins the 409 body shape for a stale expected_updated_at token, and the
in-transaction re-check contract: when the memory row disappears between
the pre-check and the in-transaction re-read (deleted concurrently on the
SAME connection, so the write lock cannot block it), the update returns
404 — not 409 and not a lost-update success.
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


def test_conflict_response_body_is_pinned(env):
    memory_id = _create_memory(env, "a04 recheck body pin")
    stored = env.fetch_row(
        "SELECT updated_at FROM memories WHERE id = ?", (memory_id,)
    )
    stale_token = "2000-01-01 00:00:00"
    assert stored[0] != stale_token

    resp = env.client.put(
        f"/api/memories/{memory_id}",
        json={"content": "should not land", "expected_updated_at": stale_token},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Memory was modified by another session"
    kept = env.fetch_row(
        "SELECT content FROM memories WHERE id = ?", (memory_id,)
    )
    assert kept[0] == "a04 recheck body pin"


def test_row_deleted_before_recheck_returns_404(env):
    """The in-transaction re-read finds the row gone: 404, not 409/500.

    The concurrent delete is injected on the SAME connection (the route's
    own pooled conn, proxied by get_db) at the moment the re-check SELECT
    runs — a second connection's DELETE would block on our RESERVED lock.
    """
    from app.api.deps import get_db

    memory_id = _create_memory(env, "a04 vanished row content")
    stored = env.fetch_row(
        "SELECT updated_at FROM memories WHERE id = ?", (memory_id,)
    )
    token = stored[0]

    class _VanishingConn:
        """Deletes the row right before the in-txn re-check SELECT."""

        def __init__(self, base, memory_id):
            self._base = base
            self._memory_id = memory_id

        def execute(self, sql, params=()):
            if sql.strip().startswith("SELECT updated_at"):
                self._base.execute(
                    "DELETE FROM memories WHERE id = ?", (self._memory_id,)
                )
                self._base.commit()
            return self._base.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._base, name)

    def vanishing_get_db():
        conn = _VanishingConn(env.pool.get_connection(), memory_id)
        try:
            yield conn
        finally:
            env.pool.release_connection(conn._base)

    original = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = vanishing_get_db
    try:
        resp = env.client.put(
            f"/api/memories/{memory_id}",
            json={"content": "late write", "expected_updated_at": token},
        )
    finally:
        app.dependency_overrides[get_db] = original

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == f"Memory with id {memory_id} not found"
