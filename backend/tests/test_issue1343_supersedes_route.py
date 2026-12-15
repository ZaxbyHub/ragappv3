"""Issue #1343: PUT /api/documents/{file_id}/supersedes and supersedes_file_id.

Drives the real route through the shared app on a migrated SQLite database:
set / clear, the vault-admin gate, the identical 404 for a missing target
and any target in another vault (readable or not), the 400s (self, cycle),
the audit rows, CSRF enforcement, ``supersedes_file_id`` on GET and on the list,
and the superseded-set lookup every retrieval path shares.
"""

import pytest
from fastapi.testclient import TestClient

from app.api.deps import (
    get_current_active_user,
    get_current_user_or_service_account,
    get_db,
    get_evaluate_policy,
)
from app.main import app
from app.models.database import SQLiteConnectionPool, init_db, run_migrations
from app.security import csrf_protect

CSRF_TEST_POLICY = "manages"

ADMIN_VAULT = 1
OTHER_VAULT = 2  # caller may read it, not administer it
HIDDEN_VAULT = 3  # caller may not read it


class _AuditSecrets:
    def get_hmac_key(self):
        return b"k" * 32, 1


@pytest.fixture
def client(tmp_path):
    db_path = str(tmp_path / "app.db")
    init_db(db_path)
    run_migrations(db_path)
    pool = SQLiteConnectionPool(db_path, max_size=4)
    conn = pool.get_connection()
    try:
        for vid in (ADMIN_VAULT, OTHER_VAULT, HIDDEN_VAULT):
            conn.execute(
                "INSERT OR IGNORE INTO vaults (id, name, description) VALUES (?, ?, '')",
                (vid, f"vault-{vid}"),
            )
        for fid, vid in ((1, ADMIN_VAULT), (2, ADMIN_VAULT), (3, ADMIN_VAULT),
                         (20, OTHER_VAULT), (30, HIDDEN_VAULT)):
            conn.execute(
                "INSERT INTO files (id, file_name, file_path, file_size, status, vault_id)"
                " VALUES (?, ?, ?, 100, 'indexed', ?)",
                (fid, f"doc-{fid}.md", f"/uploads/doc-{fid}.md", vid),
            )
        conn.commit()
    finally:
        pool.release_connection(conn)

    def override_db():
        c = pool.get_connection()
        try:
            yield c
        finally:
            pool.release_connection(c)

    async def evaluate(user, resource_type, resource_id, action):
        if resource_id == ADMIN_VAULT:
            return True
        if resource_id == OTHER_VAULT:
            return action == "read"
        return False

    user = {"id": 7, "username": "vault-admin", "role": "member", "is_active": True}
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = lambda: user
    app.dependency_overrides[get_current_user_or_service_account] = lambda: user
    app.dependency_overrides[get_evaluate_policy] = lambda: evaluate
    app.dependency_overrides[csrf_protect] = lambda: "token"
    previous_sm = getattr(app.state, "secret_manager", None)
    app.state.secret_manager = _AuditSecrets()
    try:
        yield TestClient(app), pool
    finally:
        app.state.secret_manager = previous_sm
        for dep in (get_db, get_current_active_user, get_current_user_or_service_account,
                    get_evaluate_policy, csrf_protect):
            app.dependency_overrides.pop(dep, None)
        pool.close_all()


def _put(c, file_id, target):
    return c.put(f"/api/documents/{file_id}/supersedes", json={"supersedes_file_id": target})


def _stored(pool, file_id):
    conn = pool.get_connection()
    try:
        return conn.execute(
            "SELECT supersedes_file_id FROM files WHERE id = ?", (file_id,)
        ).fetchone()[0]
    finally:
        pool.release_connection(conn)


def test_set_clear_and_get_round_trip(client):
    c, pool = client
    resp = _put(c, 2, 1)
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == 2 and resp.json()["supersedes_file_id"] == 1
    assert _stored(pool, 2) == 1
    assert c.get("/api/documents/2").json()["supersedes_file_id"] == 1

    resp = _put(c, 2, None)
    assert resp.status_code == 200 and resp.json()["supersedes_file_id"] is None
    assert _stored(pool, 2) is None
    assert c.get("/api/documents/2").json()["supersedes_file_id"] is None

    conn = pool.get_connection()
    try:
        actions = [
            tuple(r) for r in conn.execute(
                "SELECT file_id, action, status, user_id FROM document_actions ORDER BY id"
            ).fetchall()
        ]
    finally:
        pool.release_connection(conn)
    assert actions == [
        (2, "supersedes_set", "success", "7"),
        (2, "supersedes_clear", "success", "7"),
    ]


def test_rejections(client):
    c, pool = client
    # Not a vault admin of the document's vault.
    assert _put(c, 20, None).status_code == 403
    # Missing document.
    assert _put(c, 999, 1).status_code == 404
    # Self.
    assert _put(c, 1, 1).status_code == 400
    # Missing target, readable other-vault target and unreadable
    # other-vault target: identical 404 status and body.
    missing, readable, hidden = _put(c, 2, 999), _put(c, 2, 20), _put(c, 2, 30)
    assert missing.status_code == readable.status_code == hidden.status_code == 404
    assert missing.json() == readable.json() == hidden.json() == {
        "detail": "Superseded document not found"
    }
    assert _stored(pool, 2) is None
    # Cycle: 3 -> 2 -> 1, then 1 -> 3 is refused.
    assert _put(c, 2, 1).status_code == 200
    assert _put(c, 3, 2).status_code == 200
    assert _put(c, 1, 3).status_code == 400
    assert _stored(pool, 1) is None
    # A body without the field is a validation error, not a silent clear.
    assert c.put("/api/documents/2/supersedes", json={}).status_code == 422
    assert _stored(pool, 2) == 1


def test_requires_csrf(client):
    c, pool = client
    app.dependency_overrides.pop(csrf_protect, None)
    resp = _put(c, 2, 1)
    # csrf_protect rejects the request (503 here only because this harness
    # does not run the lifespan that creates the CSRF manager).
    assert resp.status_code in (403, 503)
    assert "csrf" in resp.text.lower()
    assert _stored(pool, 2) is None


def test_list_reports_supersedes_file_id(client):
    """The document page derives "superseded by" from the vault list."""
    c, _pool = client
    assert _put(c, 2, 1).status_code == 200
    resp = c.get("/api/documents", params={"vault_id": ADMIN_VAULT, "per_page": 50})
    assert resp.status_code == 200, resp.text
    links = {doc["id"]: doc["supersedes_file_id"] for doc in resp.json()["documents"]}
    assert links == {1: None, 2: 1, 3: None}


def test_superseded_set_hides_only_behind_an_indexed_same_vault_successor(client):
    """``superseded_file_ids_for`` (shared by every retrieval path): only a
    fully indexed successor in the same vault hides the older file."""
    from app.services.document_retrieval import superseded_file_ids_for

    _c, pool = client
    conn = pool.get_connection()
    try:
        conn.execute("UPDATE files SET supersedes_file_id = 1 WHERE id = 2")
        assert superseded_file_ids_for(conn, ADMIN_VAULT) == {"1"}
        assert superseded_file_ids_for(conn, None) == {"1"}
        assert superseded_file_ids_for(conn, OTHER_VAULT) == set()
        # A partial (or still processing) successor leaves the older file
        # retrievable; the currency warning covers that case.
        for status in ("partial", "processing"):
            conn.execute("UPDATE files SET status = ? WHERE id = 2", (status,))
            assert superseded_file_ids_for(conn, ADMIN_VAULT) == set(), status
        # A cross-vault link (never written by the route) hides nothing.
        conn.execute("UPDATE files SET status = 'indexed', supersedes_file_id = NULL WHERE id = 2")
        conn.execute("UPDATE files SET supersedes_file_id = 1 WHERE id = 20")
        assert superseded_file_ids_for(conn, None) == set()
        conn.rollback()
    finally:
        pool.release_connection(conn)


def test_oversized_target_id_is_a_validation_error(client):
    """Bounded to SQLite's INTEGER range: 2**63 is a 422, not a 500."""
    c, pool = client
    for target in (2**63, 0, -1):
        resp = _put(c, 2, target)
        assert resp.status_code == 422, (target, resp.text)
    assert _put(c, 2, 2**63 - 1).status_code == 404
    assert _stored(pool, 2) is None


def test_enrichment_toggle_response_keeps_supersedes_file_id(client):
    c, _pool = client
    assert _put(c, 2, 1).status_code == 200
    resp = c.put("/api/documents/2/enrichment-toggle", json={"enabled": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["supersedes_file_id"] == 1


async def test_concurrent_opposite_links_cannot_form_a_cycle(client):
    """PUT 2->3 and PUT 3->2 at once: the cycle check and the write share
    one write transaction, so exactly one wins and the other is a 400."""
    import asyncio

    import httpx

    _c, pool = client
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        for trial in range(10):
            results = await asyncio.gather(
                ac.put("/api/documents/2/supersedes", json={"supersedes_file_id": 3}),
                ac.put("/api/documents/3/supersedes", json={"supersedes_file_id": 2}),
            )
            codes = sorted(r.status_code for r in results)
            assert codes == [200, 400], (trial, [r.text for r in results])
            links = {fid: _stored(pool, fid) for fid in (2, 3)}
            assert None in links.values(), (trial, links)
            for fid in (2, 3):
                assert _put(_c, fid, None).status_code == 200
