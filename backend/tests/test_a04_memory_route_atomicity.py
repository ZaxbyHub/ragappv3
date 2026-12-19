"""Issue #686 A04 acceptance checks — memory route transactional atomicity.

ACs covered here:
- AC1: a DELETE that fails mid-route must not leave claim stale-markings behind.
- AC2: a stale-marking failure must abort the DELETE itself (no partial work).
- AC3: an update whose claim invalidation fails must keep the old content.
"""

from unittest.mock import patch

import pytest
from _a04_env import RouteEnv

CSRF_TEST_POLICY = "naive"


def _seed_sole_source_claim(env, memory_id, text="a04 sole-source claim"):
    conn = env.pool.get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO wiki_claims (vault_id, claim_text, source_type, status) "
            "VALUES (1, ?, 'memory', 'active')",
            (text,),
        )
        claim_id = cur.lastrowid
        conn.execute(
            "INSERT INTO wiki_claim_sources (claim_id, source_kind, memory_id) "
            "VALUES (?, 'memory', ?)",
            (claim_id, memory_id),
        )
        conn.commit()
        return claim_id
    finally:
        env.pool.release_connection(conn)


@pytest.fixture()
def env():
    test_env = RouteEnv()
    yield test_env
    test_env.close()


def test_delete_failure_after_stale_marking_commits_nothing(env):
    """AC1: when the DELETE itself fails, the stale-marking done just before
    it must not persist — the claim must still be active."""
    memory_id = env.create_memory("ac1 claim content")
    claim_id = _seed_sole_source_claim(env, memory_id, "ac1 seeded sole-source claim")

    env.execute(
        "CREATE TRIGGER fail_delete BEFORE DELETE ON memories "
        "BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )

    resp = env.quiet_client.delete(f"/api/memories/{memory_id}")
    assert resp.status_code >= 500

    row = env.fetch_row("SELECT status FROM wiki_claims WHERE id = ?", (claim_id,))
    assert row[0] == "active"


def test_stale_marking_failure_aborts_delete(env):
    """AC2: when claim stale-marking raises, the DELETE must be aborted — the
    memory row must survive."""
    memory_id = env.create_memory("ac2 claim content")
    _seed_sole_source_claim(env, memory_id, "ac2 seeded sole-source claim")

    with patch(
        "app.services.wiki_store.WikiStore.mark_claims_stale_by_memory",
        side_effect=RuntimeError("injected marking failure"),
    ):
        env.quiet_client.delete(f"/api/memories/{memory_id}")

    row = env.fetch_row(
        "SELECT COUNT(*) FROM memories WHERE id = ?", (memory_id,)
    )
    assert row[0] == 1


def test_update_with_failing_claim_invalidation_keeps_old_content(env):
    """AC3: when claim invalidation raises during an update, the new content
    must not be persisted."""
    memory_id = env.create_memory("old text")

    with patch(
        "app.services.wiki_store.WikiStore.mark_claims_stale_by_memory",
        side_effect=RuntimeError("injected marking failure"),
    ):
        env.client.put(f"/api/memories/{memory_id}", json={"content": "new text"})

    row = env.fetch_row("SELECT content FROM memories WHERE id = ?", (memory_id,))
    assert row[0] == "old text"
