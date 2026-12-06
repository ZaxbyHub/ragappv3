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
attributes the off-loop entry and must be zero after the fix.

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


def _build_client(counting_pool, maintenance_service=None):
    pool = counting_pool["pool"]
    app = FastAPI()
    app.include_router(documents_router, prefix="/api")
    app.state.db_pool = pool
    app.state.vector_store = SimpleNamespace()
    app.state.embedding_service = SimpleNamespace()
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
    assert counts["checkout_async"] == 0, (
        f"1217: no off-loop pool checkout may remain on the upload path; got "
        f"{counts['checkout_async']}"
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


def _post(client, path, name, body):
    return client.post(
        f"{path}?vault_id={VAULT_ID}",
        files={"file": (name, body, "text/plain")},
    )


@pytest.mark.parametrize("path", ["/api/documents/upload", "/api/documents/"])
def test_success_single_checkout_release(counting_pool, path):
    """Success leg: 200, row queued, job row + audit row written, 1/1."""
    client = _build_client(counting_pool)
    _reset(counting_pool)
    body = b"issue 1217 single-connection upload body"

    response = _post(client, path, "ok_1217.txt", body)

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
