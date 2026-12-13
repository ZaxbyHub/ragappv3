"""Issue #1217: one pooled SQLite connection per upload request.

The upload handlers (``upload_document_root`` / ``upload_document`` in
``app/api/routes/documents.py``) resolve ``require_vault_permission("write")``
-> ``get_current_active_user`` -> ``Depends(get_db)``: one pooled connection
held for the whole request. Before the fix, the request ALSO checked out
further connections, in sequence, while that one was live:

- ``_do_upload``'s Phase-1 duplicate check + row insert
  (``db_pool.get_connection_async()``);
- the queued-phase write (``set_phase`` -> ``document_progress.write_session``);
- the durable job-row insert (``background_processor.enqueue`` ->
  ``_insert_job`` -> ``pool.connection()``, lease mode is the default), and,
  on a maintenance-flag cache miss, the enqueue-time flag read
  (``check_enqueue_maintenance`` -> ``MaintenanceService.get_flag``);
- the upload audit row (``_record_upload_audit`` -> ``db_pool.get_connection()``);
- on a post-registration failure, the compensation helper
  (``_compensate_failed_registration`` -> ``db_pool.get_connection_async()``).

The fix threads the request-scoped ``Depends(get_db)`` connection through
all of them, so the pool sees exactly one checkout and one release per
upload request.

AC1 (behavioral): a counting wrapper over the live ``SQLiteConnectionPool``
(the ``test_p02c_orgs_pool_single_connection.py`` harness) records every
``get_connection`` / ``get_connection_async`` checkout and every
``release_connection`` (and whether the connection is released with a
transaction still open) while the REAL upload routes run through
``TestClient``: success (both route spellings), duplicate-content conflict
(409), and a post-registration failure that runs the compensation path
(enqueue refused under maintenance mode -> 503, row deleted, bytes removed).
``get_connection_async`` funnels into exactly one ``get_connection`` call,
so ``checkout`` counts each checkout once; ``checkout_async`` only
attributes the off-loop entry. Since issue #1220 the request-scoped
``get_db`` dependency itself checks out through ``get_connection_async``,
so that entry must be exactly one: the ``get_db`` checkout, and no other.

AC2 (structural, test names contain ``acquisition``): an AST walk over the
upload call chain proves no standalone pool acquisition is reachable — the
handlers and every same-module function they transitively call carry no
acquisition at all, the route hands its connection to ``set_phase`` and
``background_processor.enqueue``, and the shared helpers those reach
(``document_progress.set_phase`` / ``write_session`` and
``BackgroundProcessor.enqueue``'s ``_insert_job``) only check out in the
branch where no caller connection was supplied.
"""

import ast
import hashlib
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import documents as documents_module
from app.api.routes.documents import router as documents_router
from app.config import settings
from app.models.database import get_pool, run_migrations
from app.services import background_tasks as background_tasks_module
from app.services import document_progress as document_progress_module
from app.services.auth_service import (
    compute_client_fingerprint,
    create_access_token,
    hash_password,
)
from app.services.background_tasks import BackgroundProcessor

VAULT_ID = 1
ACQUIRE_ATTRS = {
    "get_connection_async",
    "get_connection",
    "connection_async",
    "connection",
}
RELEASE_ATTRS = {"release_connection"}


class _FakeSecretManager:
    """HMAC key source for the upload audit row (no pool access)."""

    def get_hmac_key(self, version=None):
        return b"1217-upload-audit-key", "v1"


class _MaintenanceOn:
    """Maintenance provider whose flag read never touches the pool.

    Isolates the route's own checkouts: the enqueue-time maintenance check
    refuses the upload AFTER its files row committed, which drives the
    route's compensation path.
    """

    def get_flag_cached(self, conn=None):
        return SimpleNamespace(enabled=True)


@pytest.fixture()
def counting_pool(monkeypatch, tmp_path):
    """Migrated temp DB, one admin + one vault, counting wrapper on the pool."""
    from app.models.database import _pool_cache, _pool_cache_lock

    with _pool_cache_lock:
        for _path, pool_obj in list(_pool_cache.items()):
            pool_obj.close_all()
        _pool_cache.clear()

    db_path = str(tmp_path / "app.db")
    monkeypatch.setattr("app.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(
        "app.config.settings.jwt_secret_key",
        "test-secret-key-for-testing-only-min-32-chars!!",
    )
    monkeypatch.setattr("app.config.settings.users_enabled", True)
    monkeypatch.setattr("app.config.settings.ingestion_job_lease_enabled", True)

    run_migrations(db_path)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "INSERT INTO users (id, username, hashed_password, full_name, role,"
        " is_active) VALUES (?, ?, ?, ?, ?, 1)",
        (2, "admin1", hash_password("testpass"), "Admin One", "admin"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO vaults (id, name, description) VALUES (?, ?, '')",
        (VAULT_ID, "upload-1217"),
    )
    conn.commit()
    conn.close()

    pool = get_pool(str(settings.sqlite_path))
    counts = {
        "checkout": 0,
        "checkout_async": 0,
        "release": 0,
        "dirty_release": 0,
        "db_path": db_path,
    }
    real_get = pool.get_connection
    real_get_async = pool.get_connection_async
    real_release = pool.release_connection

    def counting_get(*args, **kwargs):
        counts["checkout"] += 1
        return real_get(*args, **kwargs)

    async def counting_get_async(*args, **kwargs):
        counts["checkout_async"] += 1
        return await real_get_async(*args, **kwargs)

    def counting_release(released, *args, **kwargs):
        counts["release"] += 1
        # A transaction still open at release means a write on the shared
        # request connection was neither committed nor rolled back.
        if released.in_transaction:
            counts["dirty_release"] += 1
        return real_release(released, *args, **kwargs)

    monkeypatch.setattr(pool, "get_connection", counting_get)
    monkeypatch.setattr(pool, "get_connection_async", counting_get_async)
    monkeypatch.setattr(pool, "release_connection", counting_release)
    counts["pool"] = pool

    yield counts

    with _pool_cache_lock:
        if db_path in _pool_cache:
            _pool_cache[db_path].close_all()
            del _pool_cache[db_path]


def _build_client(
    counting_pool,
    maintenance_service=None,
    *,
    audit=True,
    middleware_service=None,
):
    pool = counting_pool["pool"]
    app = FastAPI()
    app.include_router(documents_router, prefix="/api")
    if middleware_service is not None:
        from app.middleware.maintenance import MaintenanceMiddleware

        app.add_middleware(MaintenanceMiddleware, service=middleware_service)
    app.state.db_pool = pool
    app.state.vector_store = SimpleNamespace()
    app.state.embedding_service = SimpleNamespace()
    if audit:
        app.state.secret_manager = _FakeSecretManager()
    processor = BackgroundProcessor(pool=pool, maintenance_service=maintenance_service)
    assert processor._ingest_lease_enabled, "lease mode must be on (default)"
    app.state.background_processor = processor
    tc = TestClient(app, raise_server_exceptions=False)
    tc.headers["user-agent"] = ""
    tc.headers["Authorization"] = "Bearer " + create_access_token(
        2, "admin1", "admin", client_fingerprint=compute_client_fingerprint("")
    )
    return tc


def _reset(counts):
    counts["checkout"] = 0
    counts["checkout_async"] = 0
    counts["release"] = 0
    counts["dirty_release"] = 0


def _assert_single_checkout_release(counts):
    assert counts["checkout"] == 1, (
        f"1217: expected exactly ONE pooled checkout per upload request; got "
        f"{counts['checkout']} (checkout_async={counts['checkout_async']}, "
        f"release={counts['release']}) — an upload helper stacks its own "
        f"pooled connection on top of the auth chain's Depends(get_db) one"
    )
    assert counts["release"] == 1, (
        f"1217: expected exactly ONE pooled release per upload request; got "
        f"{counts['release']} (checkout={counts['checkout']}, "
        f"checkout_async={counts['checkout_async']})"
    )
    # The one async checkout is get_db's own (issue #1220: get_db awaits
    # get_connection_async). Any upload helper checking out on its own would
    # raise this above one, and checkout above one too.
    assert counts["checkout_async"] == 1, (
        f"1217: the only off-loop pool checkout on the upload path must be the "
        f"request-scoped get_db one; got {counts['checkout_async']}"
    )
    assert counts["dirty_release"] == 0, (
        "1217: the request connection was released mid-transaction — an "
        "upload write left its transaction open on the shared connection"
    )


def _query(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _post(client, path, name, body, *, batch_id=None):
    return client.post(
        f"{path}?vault_id={VAULT_ID}",
        data={"batch_id": batch_id} if batch_id is not None else None,
        files={"file": (name, body, "text/plain")},
    )


@pytest.mark.parametrize("path", ["/api/documents/upload", "/api/documents/"])
def test_success_single_checkout_release(counting_pool, path):
    """Both upload paths persist multipart batch and audit identity in one checkout."""
    client = _build_client(counting_pool)
    _reset(counting_pool)
    body = b"issue 1217 single-connection upload body"
    batch_id = "12345678-1234-4234-8234-123456789abc"

    response = _post(client, path, "ok_1217.txt", body, batch_id=batch_id)

    assert response.status_code == 200, response.text
    payload = response.json()
    file_id = payload["file_id"]
    assert payload["status"] == "pending"
    _assert_single_checkout_release(counting_pool)

    db_path = counting_pool["db_path"]
    rows = _query(
        db_path,
        "SELECT status, phase, phase_message, file_hash, file_path FROM files"
        " WHERE id = ?",
        (file_id,),
    )
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["phase"] == "queued"
    assert rows[0]["phase_message"] == "Queued for processing"
    assert rows[0]["file_hash"] == hashlib.sha256(body).hexdigest()
    assert Path(rows[0]["file_path"]).read_bytes() == body
    jobs = _query(
        db_path,
        "SELECT status FROM jobs WHERE CAST(json_extract(payload_json,"
        " '$.file_id') AS INTEGER) = ?",
        (file_id,),
    )
    assert [j["status"] for j in jobs] == ["pending"], (
        "the durable ingestion job row must be committed by the request"
    )
    attempts = _query(
        db_path,
        "SELECT batch_id, actor_id, original_filename, origin FROM file_ingest_attempts WHERE file_id = ?",
        (file_id,),
    )
    assert [tuple(attempt) for attempt in attempts] == [(batch_id, "2", "ok_1217.txt", "upload")]
    actions = _query(
        db_path,
        "SELECT action, status, user_id FROM document_actions WHERE file_id = ?",
        (file_id,),
    )
    assert [tuple(a) for a in actions] == [("upload", "success", "2")]


def test_success_cold_maintenance_cache_single_checkout_release(counting_pool):
    """Success leg with a REAL MaintenanceService whose flag cache is cold.

    ``enqueue`` -> ``check_enqueue_maintenance`` -> ``get_flag_cached`` misses
    the cache and reads the flag; that read must run on the request
    connection, not a second pooled checkout.
    """
    from app.services.maintenance import MaintenanceService

    maintenance = MaintenanceService(counting_pool["pool"])
    assert maintenance._flag_cache is None, "cache must start cold"
    client = _build_client(counting_pool, maintenance_service=maintenance)
    _reset(counting_pool)

    response = _post(
        client, "/api/documents/upload", "cold_1217.txt", b"issue 1217 cold cache"
    )

    assert response.status_code == 200, response.text
    _assert_single_checkout_release(counting_pool)
    assert maintenance._flag_cache is not None, (
        "the enqueue-time maintenance read must have run (and populated the "
        "cache) on this request"
    )
    assert maintenance._flag_cache.enabled is False


def test_maintenance_read_on_caller_connection_leaves_no_transaction(
    counting_pool,
):
    """``get_flag_cached(conn=...)`` reads on the caller's connection: no
    checkout/release, no commit, and no transaction left open; a cache hit
    does not touch the connection again."""
    from app.services.maintenance import MaintenanceService

    pool = counting_pool["pool"]
    maintenance = MaintenanceService(pool)
    conn = pool.get_connection()
    try:
        _reset(counting_pool)
        assert conn.isolation_level == "", "pool connections use legacy isolation"
        assert not conn.in_transaction
        flag = maintenance.get_flag_cached(conn=conn)
        assert flag.enabled is False
        assert not conn.in_transaction, "the flag SELECT opened a transaction"
        assert counting_pool["checkout"] == 0 and counting_pool["release"] == 0
        maintenance.set_flag(True, "1217")  # invalidates the cache
        _reset(counting_pool)
        assert maintenance.get_flag_cached(conn=conn).enabled is True
        assert counting_pool["checkout"] == 0 and counting_pool["release"] == 0
        assert maintenance.get_flag_cached().enabled is True  # cache hit
        assert counting_pool["checkout"] == 0
    finally:
        pool.release_connection(conn)


def test_duplicate_conflict_single_checkout_release(counting_pool):
    """Duplicate leg: same content again -> 409, copy removed, 1/1."""
    client = _build_client(counting_pool)
    body = b"issue 1217 duplicate upload body"
    first = _post(client, "/api/documents/upload", "dup_1217.txt", body)
    assert first.status_code == 200, first.text
    _reset(counting_pool)

    second = _post(client, "/api/documents/upload", "dup_copy_1217.txt", body)

    assert second.status_code == 409, second.text
    assert "already exists" in second.json()["detail"]
    _assert_single_checkout_release(counting_pool)
    rows = _query(
        counting_pool["db_path"],
        "SELECT id FROM files WHERE file_hash = ?",
        (hashlib.sha256(body).hexdigest(),),
    )
    assert [r["id"] for r in rows] == [first.json()["file_id"]]
    upload_dir = settings.vault_uploads_dir(VAULT_ID)
    assert not (upload_dir / "dup_copy_1217.txt").exists()
    assert (upload_dir / "dup_1217.txt").exists()


def test_compensation_failure_single_checkout_release(counting_pool):
    """Failure leg: enqueue refused after the row committed -> compensation.

    The maintenance check inside ``enqueue`` raises after ``_do_upload``
    committed the files row, so ``_compensate_failed_registration`` deletes
    the row this request created and unlinks its bytes; the route answers
    503. Still exactly one checkout and one release.
    """
    client = _build_client(counting_pool, maintenance_service=_MaintenanceOn())
    _reset(counting_pool)
    body = b"issue 1217 compensation upload body"

    response = _post(client, "/api/documents/upload", "comp_1217.txt", body)

    assert response.status_code == 503, response.text
    _assert_single_checkout_release(counting_pool)
    db_path = counting_pool["db_path"]
    assert _query(
        db_path,
        "SELECT id FROM files WHERE file_hash = ?",
        (hashlib.sha256(body).hexdigest(),),
    ) == []
    assert _query(db_path, "SELECT id FROM jobs") == []
    assert not (settings.vault_uploads_dir(VAULT_ID) / "comp_1217.txt").exists()
    # The compensation transaction closed: a re-upload after maintenance
    # ends is not blocked by an orphaned row.
    client2 = _build_client(counting_pool)
    retry = _post(client2, "/api/documents/upload", "comp_1217.txt", body)
    assert retry.status_code == 200, retry.text


# -- Failure injection on the shared request connection ----------------------
#
# The request connection outlives each upload step, so every step that used
# to rely on the pool's release-time rollback must close its own transaction.
# Each leg below injects a REAL failure that leaves a transaction open and
# asserts it is rolled back where it happens (``dirty_release == 0``).


def _exec(db_path, sql):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _jobs_for(db_path, file_id):
    return [
        j["status"]
        for j in _query(
            db_path,
            "SELECT status FROM jobs WHERE CAST(json_extract(payload_json,"
            " '$.file_id') AS INTEGER) = ?",
            (file_id,),
        )
    ]


def test_failed_phase_write_rolls_back_and_job_row_survives(counting_pool, caplog):
    """(a) The queued-phase UPDATE aborts mid-transaction (trigger RAISE).

    ``set_phase`` swallows the error; ``write_session`` must roll the shared
    connection back, or ``_insert_job`` sees an open transaction, skips its
    BEGIN/commit, and the job row is lost at release while ``enqueue``
    reports success. No audit commit follows (no secret manager), so nothing
    else could commit the job row by accident.
    """
    db_path = counting_pool["db_path"]
    _exec(
        db_path,
        "CREATE TRIGGER t1217_phase BEFORE UPDATE OF phase ON files"
        " WHEN NEW.phase = 'queued'"
        " BEGIN SELECT RAISE(ABORT, '1217 injected phase failure'); END",
    )
    client = _build_client(counting_pool, audit=False)
    _reset(counting_pool)

    with caplog.at_level("WARNING"):
        response = _post(
            client, "/api/documents/upload", "phase_1217.txt", b"1217 phase fail"
        )

    assert response.status_code == 200, response.text
    assert any(
        "set_phase failed" in r.getMessage() and "1217 injected" in r.getMessage()
        for r in caplog.records
    ), "the injected phase failure must actually have fired"
    _assert_single_checkout_release(counting_pool)
    file_id = response.json()["file_id"]
    assert _jobs_for(db_path, file_id) == ["pending"], (
        "the durable job row must survive a failed phase write"
    )
    rows = _query(db_path, "SELECT phase FROM files WHERE id = ?", (file_id,))
    assert rows[0]["phase"] != "queued"


def test_failed_audit_write_rolls_back_and_upload_succeeds(counting_pool, caplog):
    """(b) The audit INSERT aborts mid-transaction: rolled back, still 200."""
    db_path = counting_pool["db_path"]
    _exec(
        db_path,
        "CREATE TRIGGER t1217_audit BEFORE INSERT ON document_actions"
        " BEGIN SELECT RAISE(ABORT, '1217 injected audit failure'); END",
    )
    client = _build_client(counting_pool)
    _reset(counting_pool)

    with caplog.at_level("WARNING"):
        response = _post(
            client, "/api/documents/upload", "audit_1217.txt", b"1217 audit fail"
        )

    assert response.status_code == 200, response.text
    assert any(
        "Upload audit logging failed" in r.getMessage() for r in caplog.records
    )
    _assert_single_checkout_release(counting_pool)
    file_id = response.json()["file_id"]
    assert _query(db_path, "SELECT id FROM document_actions") == []
    assert _jobs_for(db_path, file_id) == ["pending"]
    rows = _query(db_path, "SELECT status FROM files WHERE id = ?", (file_id,))
    assert [r["status"] for r in rows] == ["pending"]


def test_phase1_failure_after_insert_rolls_back(counting_pool, monkeypatch):
    """(c) Phase 1 fails AFTER a real files INSERT, before any commit."""

    def insert_then_fail(self, file_path, file_hash, conn, vault_id, *a, **k):
        conn.execute(
            "INSERT INTO files (vault_id, file_path, file_name, file_hash,"
            " file_size, status) VALUES (?, ?, ?, ?, 1, 'pending')",
            (vault_id, file_path, Path(file_path).name, file_hash),
        )
        assert conn.in_transaction
        raise RuntimeError("1217 injected failure after INSERT")

    monkeypatch.setattr(
        documents_module.DocumentProcessor,
        "_insert_or_get_file_record",
        insert_then_fail,
    )
    client = _build_client(counting_pool)
    _reset(counting_pool)
    body = b"1217 phase-1 failure body"

    response = _post(client, "/api/documents/upload", "p1_1217.txt", body)

    assert response.status_code == 500, response.text
    _assert_single_checkout_release(counting_pool)
    db_path = counting_pool["db_path"]
    assert _query(
        db_path,
        "SELECT id FROM files WHERE file_hash = ?",
        (hashlib.sha256(body).hexdigest(),),
    ) == []
    assert _query(db_path, "SELECT id FROM jobs") == []
    assert not (settings.vault_uploads_dir(VAULT_ID) / "p1_1217.txt").exists()


def test_phase1_entry_clears_dangling_transaction(counting_pool, monkeypatch):
    """(d) A transaction left open on the request connection before
    ``_do_upload`` is rolled back at Phase-1 entry, not committed by it."""
    real_do_upload = documents_module._do_upload

    async def dangling_then_upload(*args, **kwargs):
        db = kwargs["db"]
        db.execute("UPDATE vaults SET description = '1217-dangling' WHERE id = ?",
                   (VAULT_ID,))
        assert db.in_transaction
        return await real_do_upload(*args, **kwargs)

    monkeypatch.setattr(documents_module, "_do_upload", dangling_then_upload)
    client = _build_client(counting_pool)
    _reset(counting_pool)

    response = _post(
        client, "/api/documents/upload", "entry_1217.txt", b"1217 entry body"
    )

    assert response.status_code == 200, response.text
    _assert_single_checkout_release(counting_pool)
    rows = _query(
        counting_pool["db_path"],
        "SELECT description FROM vaults WHERE id = ?",
        (VAULT_ID,),
    )
    assert rows[0]["description"] != "1217-dangling", (
        "Phase 1's commit must not publish a write it did not make"
    )


class _LegacyMaintenanceOn:
    """A maintenance provider whose read lacks the ``conn`` keyword."""

    def get_flag_cached(self):
        return SimpleNamespace(enabled=True)


def test_legacy_provider_without_conn_still_enforces_maintenance(
    counting_pool, caplog
):
    """U-03: a provider whose read lacks the ``conn`` keyword is called
    without it, so enqueue-time maintenance is still enforced on the upload
    path (no TypeError, no fail-open): the upload is refused and
    compensated, with no job row and one checkout/release."""
    client = _build_client(counting_pool, maintenance_service=_LegacyMaintenanceOn())
    _reset(counting_pool)
    body = b"1217 legacy"

    with caplog.at_level("WARNING"):
        response = _post(client, "/api/documents/upload", "legacy_1217.txt", body)

    assert response.status_code == 503, response.text
    assert not [r for r in caplog.records if "failing open" in r.getMessage()]
    _assert_single_checkout_release(counting_pool)
    db_path = counting_pool["db_path"]
    assert _query(
        db_path,
        "SELECT id FROM files WHERE file_hash = ?",
        (hashlib.sha256(body).hexdigest(),),
    ) == []
    assert _query(db_path, "SELECT id FROM jobs") == []


def test_maintenance_middleware_blocks_upload_at_http_layer(counting_pool):
    """The HTTP-layer gate rejects the upload POST before the handler runs."""
    from app.services.maintenance import MaintenanceService

    service = MaintenanceService(counting_pool["pool"])
    service.set_flag(True, "1217")
    client = _build_client(counting_pool, middleware_service=service)
    body = b"1217 middleware body"

    response = _post(client, "/api/documents/upload", "mw_1217.txt", body)

    assert response.status_code == 503, response.text
    assert response.json()["error"] == "maintenance"
    assert _query(
        counting_pool["db_path"],
        "SELECT id FROM files WHERE file_hash = ?",
        (hashlib.sha256(body).hexdigest(),),
    ) == []


# -- AC2: structural acquisition checks ---------------------------------------


def _parse(module):
    with open(module.__file__, encoding="utf-8") as handle:
        return ast.parse(handle.read())


def _module_functions(tree):
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _calls_with_attrs(node, attrs):
    return [
        (c.lineno, c.func.attr)
        for c in ast.walk(node)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr in attrs
    ]


def _reachable_same_module(functions, roots):
    """Transitive closure of same-module function calls from ``roots``."""
    seen = set()
    stack = list(roots)
    while stack:
        name = stack.pop()
        if name in seen or name not in functions:
            continue
        seen.add(name)
        for node in ast.walk(functions[name]):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                stack.append(node.func.id)
    return seen


def _calls_named(node, name):
    out = []
    for c in ast.walk(node):
        if not isinstance(c, ast.Call):
            continue
        func = c.func
        if (isinstance(func, ast.Name) and func.id == name) or (
            isinstance(func, ast.Attribute) and func.attr == name
        ):
            out.append(c)
    return out


def _passes_name_as(call, keyword, name):
    return any(
        kw.arg == keyword and isinstance(kw.value, ast.Name) and kw.value.id == name
        for kw in call.keywords
    )


def _parents(root):
    parents = {}
    for node in ast.walk(root):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


def _is_none_test(test, var):
    """'is' / 'is not' for ``<var> is [not] None`` tests, else None."""
    if (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == var
        and len(test.ops) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    ):
        if isinstance(test.ops[0], ast.Is):
            return "is"
        if isinstance(test.ops[0], ast.IsNot):
            return "is not"
    return None


def _guarded_by_absent_conn(call, parents, var):
    """True when ``call`` only runs in the branch where ``var`` is None."""
    child = call
    node = parents.get(call)
    while node is not None:
        if isinstance(node, (ast.If, ast.IfExp)):
            kind = _is_none_test(node.test, var)
            in_body = (
                child in node.body if isinstance(node, ast.If) else child is node.body
            )
            in_else = (
                child in node.orelse
                if isinstance(node, ast.If)
                else child is node.orelse
            )
            if (kind == "is" and in_body) or (kind == "is not" and in_else):
                return True
        child, node = node, parents.get(node)
    return False


def test_upload_chain_acquisition_free_in_route_module():
    """AC2: no acquisition/release anywhere in the route module's chain.

    Starts at both upload handlers and follows every same-module call
    transitively (``_do_upload``, ``_record_upload_audit``,
    ``_compensate_failed_registration`` and their own helpers).
    """
    functions = _module_functions(_parse(documents_module))
    reached = _reachable_same_module(
        functions, ["upload_document_root", "upload_document"]
    )
    for required in (
        "_do_upload",
        "_record_upload_audit",
        "_compensate_failed_registration",
    ):
        assert required in reached, f"{required} no longer on the upload chain"
    offenders = {
        name: _calls_with_attrs(functions[name], ACQUIRE_ATTRS | RELEASE_ATTRS)
        for name in sorted(reached)
    }
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, (
        "1217: standalone pool acquisition/release still reachable from the "
        f"upload handlers: {offenders}"
    )


def test_upload_handlers_declare_request_connection_acquisition():
    """AC2: both handlers take ``Depends(get_db)`` and pass it down."""
    functions = _module_functions(_parse(documents_module))
    for handler in ("upload_document_root", "upload_document"):
        fn = functions[handler]
        defaults = list(fn.args.defaults) + [d for d in fn.args.kw_defaults if d]
        assert any(
            isinstance(d, ast.Call)
            and isinstance(d.func, ast.Name)
            and d.func.id == "Depends"
            and d.args
            and isinstance(d.args[0], ast.Name)
            and d.args[0].id == "get_db"
            for d in defaults
        ), f"{handler} must declare Depends(get_db)"
        for callee in ("_do_upload", "_record_upload_audit"):
            calls = _calls_named(fn, callee)
            assert calls and all(
                any(
                    isinstance(a, ast.Name) and a.id == "db"
                    for a in list(c.args) + [kw.value for kw in c.keywords]
                )
                for c in calls
            ), f"{handler} must hand its request connection to {callee}"


def test_progress_and_job_insert_acquisition_use_route_connection():
    """AC2: the shared helpers reached from ``_do_upload`` get its connection,
    and only check out of the pool when no caller connection is supplied."""
    route_fns = _module_functions(_parse(documents_module))
    do_upload = route_fns["_do_upload"]
    set_phase_calls = _calls_named(do_upload, "set_phase")
    enqueue_calls = _calls_named(do_upload, "enqueue")
    compensate_calls = _calls_named(do_upload, "_compensate_failed_registration")
    assert set_phase_calls and enqueue_calls and compensate_calls
    for call in set_phase_calls + enqueue_calls:
        assert _passes_name_as(call, "conn", "db"), (
            f"_do_upload line {call.lineno}: must pass the request connection"
            " as conn=db"
        )
    for call in compensate_calls:
        assert any(
            isinstance(a, ast.Name) and a.id == "db"
            for a in list(call.args) + [kw.value for kw in call.keywords]
        ), f"_do_upload line {call.lineno}: compensation must get db"

    progress_fns = _module_functions(_parse(document_progress_module))
    ws_calls = _calls_named(progress_fns["set_phase"], "write_session")
    assert ws_calls and all(_passes_name_as(c, "conn", "conn") for c in ws_calls)
    assert not _calls_with_attrs(progress_fns["set_phase"], ACQUIRE_ATTRS)
    write_session = progress_fns["write_session"]
    parents = _parents(write_session)
    unguarded = [
        c.lineno
        for c in ast.walk(write_session)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr in ACQUIRE_ATTRS | RELEASE_ATTRS
        and not _guarded_by_absent_conn(c, parents, "conn")
    ]
    assert not unguarded, (
        f"write_session checks out/releases at lines {unguarded} even when a "
        "caller connection is supplied"
    )

    bp_tree = _parse(background_tasks_module)
    bp_class = next(
        n
        for n in bp_tree.body
        if isinstance(n, ast.ClassDef) and n.name == "BackgroundProcessor"
    )
    enqueue = next(
        n
        for n in bp_class.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "enqueue"
    )
    assert "conn" in [a.arg for a in enqueue.args.kwonlyargs]
    maint_calls = _calls_named(enqueue, "check_enqueue_maintenance")
    assert maint_calls and all(
        _passes_name_as(c, "conn", "conn") for c in maint_calls
    ), "enqueue must hand its conn to the maintenance-flag read"
    insert_job = next(
        n
        for n in ast.walk(enqueue)
        if isinstance(n, ast.FunctionDef) and n.name == "_insert_job"
    )
    parents = _parents(insert_job)
    acquisitions = [
        c
        for c in ast.walk(insert_job)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr in ACQUIRE_ATTRS
    ]
    assert acquisitions, "_insert_job no longer has a pool fallback to check"
    unguarded = [
        c.lineno
        for c in acquisitions
        if not _guarded_by_absent_conn(c, parents, "caller_conn")
    ]
    assert not unguarded, (
        f"_insert_job checks out at lines {unguarded} even when enqueue was "
        "given the caller's connection"
    )


def test_retry_retains_original_and_collision_filename(counting_pool):
    client = _build_client(counting_pool)
    batch_id = "12345678-1234-4234-8234-123456789abc"
    first = _post(client, "/api/documents/upload", "collision.txt", b"first upload", batch_id=batch_id)
    second = _post(client, "/api/documents/upload", "collision.txt", b"second upload", batch_id=batch_id)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    file_id = second.json()["file_id"]
    db_path = counting_pool["db_path"]
    file_row = _query(db_path, "SELECT file_path FROM files WHERE id = ?", (file_id,))[0]
    assert Path(file_row["file_path"]).name == "collision_1.txt"

    with sqlite3.connect(db_path) as db:
        db.execute(
            "UPDATE jobs SET status='failed' WHERE id=(SELECT job_id FROM file_ingest_attempts WHERE file_id=?)",
            (file_id,),
        )
        db.execute("UPDATE file_ingest_attempts SET settled_status='error' WHERE file_id=?", (file_id,))
    processor = client.app.state.background_processor
    processor._running = True
    client.app.dependency_overrides[documents_module.require_ingest_ready] = lambda: None
    try:
        response = client.post(f"/api/documents/admin/retry/{file_id}")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "scheduled"
    finally:
        processor._running = False

    attempts = _query(
        db_path,
        "SELECT attempt_number, origin, original_filename FROM file_ingest_attempts "
        "WHERE file_id=? ORDER BY attempt_number",
        (file_id,),
    )
    assert [tuple(row) for row in attempts] == [
        (1, "upload", "collision.txt"),
        (2, "retry", "collision_1.txt"),
    ]
