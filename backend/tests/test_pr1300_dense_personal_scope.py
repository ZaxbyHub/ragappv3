"""PR #1300 review F-003: the dense arm's personal-scope predicate.

Issue #1168 restricts a personal memory to its author in both retrieval arms.
The FTS arm is covered by ``test_audit1115_k1_memory_scope.py``; there no
embedder is configured, so ``MemoryStore._dense_search`` never ran and a leak
in its personal clause went unnoticed. Here embeddings are written straight
onto personal, vault and global rows of a real migrated database, and every
``_dense_search`` SQL branch (vault-only, vault + global, no vault) is driven
directly and through ``search_memories`` with a precomputed query embedding
and a query text no FTS row matches, so only the dense arm can return rows.
"""

import json
import sqlite3

import pytest
from _db_pool import SimpleConnectionPool

from app.models.database import run_migrations
from app.services.memory_store import MemoryStore

ALPHA, BETA = 10, 20
ALICE, CAROL = 3, 5
VEC = [0.1] * 8
# No memory contains this token, so the FTS arm returns nothing.
NO_FTS_MATCH = "xylophonequartz"

# (key, content, vault_id, scope, created_by)
_ROWS = [
    ("alice_p_alpha", "alice personal alpha", ALPHA, "personal", ALICE),
    ("alice_p_any", "alice personal anywhere", None, "personal", ALICE),
    ("alice_p_beta", "alice personal beta", BETA, "personal", ALICE),
    ("vault_alpha", "shared alpha fact", ALPHA, "vault", ALICE),
    ("global_row", "shared global fact", None, "global", ALICE),
]

# (vault_id, include_global) for the three SQL branches of _dense_search.
BRANCHES = [
    pytest.param(ALPHA, False, id="vault-only"),
    pytest.param(ALPHA, True, id="vault-include-global"),
    pytest.param(None, False, id="no-vault"),
]


@pytest.fixture()
def store_ids(tmp_path):
    db_path = str(tmp_path / "app.db")
    run_migrations(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        for uid, name in ((ALICE, "alice"), (CAROL, "carol")):
            conn.execute(
                "INSERT INTO users (id, username, hashed_password, full_name, role, is_active) "
                "VALUES (?, ?, 'x', ?, 'member', 1)",
                (uid, name, name.title()),
            )
        for vid, name in ((ALPHA, "Alpha"), (BETA, "Beta")):
            conn.execute(
                "INSERT INTO vaults (id, name, description) VALUES (?, ?, '')", (vid, name)
            )
        ids = {}
        for key, content, vault_id, scope, author in _ROWS:
            cur = conn.execute(
                "INSERT INTO memories (content, vault_id, scope, created_by, embedding) "
                "VALUES (?, ?, ?, ?, ?)",
                (content, vault_id, scope, author, json.dumps(VEC)),
            )
            ids[key] = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    pool = SimpleConnectionPool(db_path)
    try:
        yield MemoryStore(pool), ids
    finally:
        pool.close_all()


def _expected(ids, vault_id, include_global, user_id):
    """Rows the scope rules allow ``user_id`` to retrieve in this branch."""
    allowed = set()
    for key, _content, row_vault, scope, author in _ROWS:
        if scope == "personal":
            if author != user_id:
                continue
            if vault_id is not None and row_vault not in (vault_id, None):
                continue
        elif vault_id is not None:
            if row_vault != vault_id and not (include_global and row_vault is None):
                continue
        allowed.add(ids[key])
    return allowed


def _personal_ids(ids):
    return {ids[k] for k, _c, _v, scope, _a in _ROWS if scope == "personal"}


@pytest.mark.parametrize("vault_id,include_global", BRANCHES)
def test_dense_search_returns_personal_rows_only_to_their_author(
    store_ids, vault_id, include_global
):
    store, ids = store_ids

    def dense(user_id):
        return {
            r.id
            for r in store._dense_search(
                VEC, 50, vault_id, include_global=include_global, user_id=user_id
            )
        }

    carol = dense(CAROL)
    # Positive control: the dense arm does return the shared rows to carol.
    assert ids["vault_alpha"] in carol
    assert carol & _personal_ids(ids) == set()
    assert carol == _expected(ids, vault_id, include_global, CAROL)
    # A caller without a user id matches no personal row.
    assert dense(None) & _personal_ids(ids) == set()

    alice = dense(ALICE)
    assert ids["alice_p_alpha"] in alice and ids["alice_p_any"] in alice
    assert alice == _expected(ids, vault_id, include_global, ALICE)


@pytest.mark.parametrize("vault_id,include_global", BRANCHES)
def test_search_memories_dense_arm_keeps_personal_rows_to_their_author(
    store_ids, vault_id, include_global
):
    store, ids = store_ids

    def search(user_id):
        records = store.search_memories(
            NO_FTS_MATCH,
            limit=50,
            vault_id=vault_id,
            include_global=include_global,
            query_embedding=VEC,
            user_id=user_id,
        )
        # Only the dense arm can have produced these.
        assert all(r.score_type == "dense" for r in records), records
        return {r.id for r in records}

    carol = search(CAROL)
    assert ids["vault_alpha"] in carol
    assert carol & _personal_ids(ids) == set()
    assert carol == _expected(ids, vault_id, include_global, CAROL)

    alice = search(ALICE)
    assert ids["alice_p_alpha"] in alice and ids["alice_p_any"] in alice
    assert alice == _expected(ids, vault_id, include_global, ALICE)
