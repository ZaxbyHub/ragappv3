"""Acceptance checks for issue #1410 (meridian audit b1222 — tags/folders batch limits).

RED at base: this regression spec does not exist (file absent), so a base run
errors with file-not-found. GREEN after the fix: each check asserts the
published issue semantics — 422s with limit-specific messages, no persisted
change on decline, consistent per-tag document counts across document-detail,
tag-list and documents-listing views, atomic exact-limit application, and a
maximum-size assign batch whose event loop stays responsive for the duration of
the per-pair insert work.

Self-contained by construction (mirrors test_b1243.py / test_tags_routes.py):
plain pytest, an in-memory sqlite connection built from the application's own
SCHEMA, and the FastAPI TestClient pattern with dependency overrides for auth
(superadmin), CSRF and the vault evaluate callback. Only routes are mounted,
never the production app.

Chosen-ceiling assumption (frozen issue contract — do not reinterpret): the
single-document set route (PUT /api/tags/documents/{id}) carries the issue's
stated chosen ceiling of 100 tag_ids. 100 is an assumption recorded here, not
an implementation constant — the issue fixes this bound only as "100", and the
repo's bulk assign route enforces the same 100-tag ceiling in TagAssignRequest.
"""

import asyncio
import re
import sqlite3
import sys
import threading

# Stub optional heavy deps exactly like test_tags_routes.py so importing the
# documents router is cheap in CI.
try:
    import lancedb  # noqa: F401
except ImportError:
    import types

    sys.modules["lancedb"] = types.ModuleType("lancedb")
try:
    import pyarrow  # noqa: F401
except ImportError:
    import types

    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_current_active_user, get_db, get_evaluate_policy
from app.api.routes import documents as documents_routes
from app.api.routes import folders as folders_routes
from app.api.routes import tags as tags_routes
from app.security import csrf_protect
from app.services.tag_store import TagStore

# Issue's stated chosen ceiling for the single-document set route
# (see file docstring — recorded assumption, not a production constant).
_DOC_SET_TAG_CEILING = 100

# Bulk-assign / folder-move ceilings (existing repo bounds, unchanged):
_FILE_CEILING = 1000
_TAG_CEILING = 100

_PROBE_BOUND_SECONDS = 5.0
_RECONCILE_BOUND_SECONDS = 120.0


# ------------------------------------------------------------------------------
# Harness
# ------------------------------------------------------------------------------


def _build_connection():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    from app.models.database import SCHEMA

    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO vaults (id, name, description) VALUES (2, 'Write Vault', 'w')"
    )
    conn.commit()
    return conn


def _build_app(conn):
    app = FastAPI()
    app.include_router(tags_routes.router, prefix="/api")
    app.include_router(folders_routes.router, prefix="/api")
    app.include_router(documents_routes.router, prefix="/api")

    superadmin = {"id": 1, "role": "superadmin", "is_active": 1}

    async def _evaluate(principal, resource_type, resource_id, action):
        return True

    app.dependency_overrides[get_current_active_user] = lambda: superadmin
    app.dependency_overrides[csrf_protect] = lambda: "test-csrf"
    app.dependency_overrides[get_evaluate_policy] = lambda: _evaluate

    def _override_get_db():
        yield conn

    app.dependency_overrides[get_db] = _override_get_db

    # Lightweight, DB-free liveness probe used by AC05: proves the event loop
    # is responsive while the batch work runs. Test-local scaffolding only —
    # never a production route.
    @app.get("/api/__liveness")
    async def _liveness():
        return {"ok": True}

    return app


@pytest.fixture
def harness():
    conn = _build_connection()
    app = _build_app(conn)
    try:
        yield app, conn
    finally:
        conn.close()


@pytest.fixture
def client(harness):
    app, conn = harness
    with TestClient(app) as test_client:
        yield test_client, conn


# ------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------


def _seed_file(conn, vault_id=2, name="f.txt"):
    cur = conn.execute(
        "INSERT INTO files (vault_id, file_path, file_name, file_size, status) "
        "VALUES (?, ?, ?, ?, 'indexed')",
        (vault_id, f"/uploads/{name}", name, 10),
    )
    conn.commit()
    return cur.lastrowid


def _seed_files_bulk(conn, vault_id, count):
    conn.executemany(
        "INSERT INTO files (vault_id, file_path, file_name, file_size, status) "
        "VALUES (?, ?, ?, ?, 'indexed')",
        [
            (vault_id, f"/uploads/bulk-{i}.txt", f"bulk-{i}.txt", 10)
            for i in range(count)
        ],
    )
    conn.commit()
    rows = conn.execute(
        "SELECT id FROM files WHERE vault_id = ? ORDER BY id DESC LIMIT ?",
        (vault_id, count),
    ).fetchall()
    return [r[0] for r in reversed(rows)]


def _make_tag(client, vault_id, name):
    resp = client.post("/api/tags", json={"vault_id": vault_id, "name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _make_tag_sql(conn, vault_id, name):
    cur = conn.execute(
        "INSERT INTO tags (vault_id, name, color, created_at, updated_at) "
        "VALUES (?, ?, '', '', '')",
        (vault_id, name),
    )
    conn.commit()
    return cur.lastrowid


def _document_tag_ids(conn, file_ids):
    placeholders = ",".join("?" * len(file_ids))
    rows = conn.execute(
        f"SELECT tag_id FROM document_tags WHERE file_id IN ({placeholders})",
        tuple(file_ids),
    ).fetchall()
    return {r[0] for r in rows}


def _detail_text(resp):
    """Flatten a 422 body to the human-facing detail text for message assertions."""
    detail = resp.json().get("detail")
    if isinstance(detail, list):
        parts = []
        for item in detail:
            if isinstance(item, dict):
                parts.append(str(item.get("msg", "")))
            else:
                parts.append(str(item))
        return " ".join(p for p in parts if p)
    return str(detail)


def _assert_limit_specific(resp, axis_pattern, bound):
    """A limit-specific message naming the axis and the bound, not the bare
    pydantic string (e.g. 'List should have at most 1000 items')."""
    text = _detail_text(resp)
    assert re.search(axis_pattern, text, re.IGNORECASE), (
        f"limit message must name the axis ({axis_pattern!r}), got: {text!r}"
    )
    assert bound in text, f"limit message must name the bound ({bound}), got: {text!r}"
    bare = f"list should have at most {bound} items"
    assert text.strip().lower() != bare, (
        "limit message must not be the bare pydantic string"
    )


# ------------------------------------------------------------------------------
# Tests
# ------------------------------------------------------------------------------


def test_b1222_ac01(client):
    """RED at base: file absent -> file-not-found ERROR.

    GREEN after the fix (issue #1410 AC01): PUT /api/tags/documents/{id}
    carrying more tag_ids than the chosen ceiling (100, documented assumption)
    returns 422 and persists NO change.
    """
    test_client, conn = client
    f = _seed_file(conn, 2, "a.txt")

    original_tags = [_make_tag(test_client, 2, "seed-1"), _make_tag(test_client, 2, "seed-2")]
    resp = test_client.post(
        "/api/tags/assign",
        json={"vault_id": 2, "file_ids": [f], "tag_ids": original_tags},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["assigned"] == 2

    extra_tags = [
        _make_tag_sql(conn, 2, f"x-{i:03d}") for i in range(_DOC_SET_TAG_CEILING - 1)
    ]
    over_ceiling = original_tags + extra_tags
    at_ceiling = over_ceiling[:-1]
    assert len(at_ceiling) == _DOC_SET_TAG_CEILING
    resp = test_client.put(
        f"/api/tags/documents/{f}",
        json={"vault_id": 2, "tag_ids": at_ceiling},
    )
    assert resp.status_code == 200, resp.text
    assert {tag["id"] for tag in resp.json()["tags"]} == set(at_ceiling)
    assert _document_tag_ids(conn, [f]) == set(at_ceiling)

    resp = test_client.put(
        f"/api/tags/documents/{f}",
        json={"vault_id": 2, "tag_ids": over_ceiling},
    )
    assert resp.status_code == 422, resp.text

    # The document's tag set is unchanged, exactly as before the request.
    resp = test_client.get(f"/api/tags/documents/{f}?vault_id=2")
    assert resp.status_code == 200, resp.text
    assert {t["id"] for t in resp.json()["tags"]} == set(at_ceiling)
    assert _document_tag_ids(conn, [f]) == set(at_ceiling)


def test_b1222_ac02(client):
    """RED at base: file absent -> file-not-found ERROR.

    GREEN after the fix (issue #1410 AC02): bulk selection exceeding the server
    ceiling returns a limit-specific message naming the axis and the bound —
    never the bare pydantic 'List should have at most N items' string.

    Mounted legs (folders move is cheap — same app, no extra setup):
      - /api/tags/assign — files leg: 1001 file_ids (> _FILE_CEILING=1000)
      - /api/tags/assign — tags leg: 101 tag_ids (> _TAG_CEILING=100)
      - /api/folders/move — files leg: 1001 file_ids (> _FILE_CEILING=1000)

    Nothing is persisted by any declined request.
    """
    test_client, conn = client
    _seed_file(conn, 2, "a.txt")
    t1 = _make_tag(test_client, 2, "alpha")

    # Files leg on /api/tags/assign.
    resp = test_client.post(
        "/api/tags/assign",
        json={
            "vault_id": 2,
            "file_ids": list(range(1, _FILE_CEILING + 2)),
            "tag_ids": [t1],
        },
    )
    assert resp.status_code == 422, resp.text
    _assert_limit_specific(resp, r"file(_ids|s)", "1000")

    # Tags leg on /api/tags/assign.
    resp = test_client.post(
        "/api/tags/assign",
        json={
            "vault_id": 2,
            "file_ids": [1],
            "tag_ids": list(range(1, _TAG_CEILING + 2)),
        },
    )
    assert resp.status_code == 422, resp.text
    _assert_limit_specific(resp, r"tag(_ids|s)", "100")

    # Folders move leg (files over 1000).
    resp = test_client.post(
        "/api/folders/move",
        json={
            "vault_id": 2,
            "file_ids": list(range(1, _FILE_CEILING + 2)),
            "folder_id": None,
        },
    )
    assert resp.status_code == 422, resp.text
    _assert_limit_specific(resp, r"file(_ids|s)", "1000")

    # Nothing was persisted anywhere.
    assert conn.execute("SELECT COUNT(*) FROM document_tags").fetchone()[0] == 0


def test_b1222_ac03(client):
    """RED at base: file absent -> file-not-found ERROR.

    GREEN after the fix (issue #1410 AC03): two documents share a tag; one is
    detached; the count reports 2 then 1 consistently from document-detail,
    the tag list, and the documents listing (both plain and tag_id-filtered —
    the filtered view that attaches tags at documents.py:1323-1333), with no
    hard-coded zero.
    """
    test_client, conn = client
    f1 = _seed_file(conn, 2, "a.txt")
    f2 = _seed_file(conn, 2, "b.txt")
    t = _make_tag(test_client, 2, "shared")

    resp = test_client.post(
        "/api/tags/assign",
        json={"vault_id": 2, "file_ids": [f1, f2], "tag_ids": [t]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["assigned"] == 2

    def counts():
        detail = test_client.get(f"/api/documents/{f1}").json()
        detail_count = next(x for x in detail["tags"] if x["id"] == t)["document_count"]

        tags_list = test_client.get("/api/tags?vault_id=2").json()["tags"]
        list_count = next(x for x in tags_list if x["id"] == t)["document_count"]

        docs = test_client.get("/api/documents?vault_id=2").json()["documents"]
        doc_item = next(d for d in docs if d["id"] == f1)
        listed_count = next(x for x in doc_item["tags"] if x["id"] == t)["document_count"]

        filtered = test_client.get(
            "/api/documents?vault_id=2&tag_id=%d" % t
        ).json()["documents"]
        filtered_item = next(d for d in filtered if d["id"] == f1)
        filtered_count = next(x for x in filtered_item["tags"] if x["id"] == t)["document_count"]

        return detail_count, list_count, listed_count, filtered_count

    # Both files share the tag: every view reports 2.
    assert counts() == (2, 2, 2, 2)

    # Detach one document; every view reports 1.
    resp = test_client.delete(f"/api/tags/{t}/documents/{f2}?vault_id=2")
    assert resp.status_code == 204, resp.text
    assert counts() == (1, 1, 1, 1)


def test_b1222_ac04(client):
    """RED at base: file absent -> file-not-found ERROR.

    GREEN after the fix (issue #1410 AC04): submitting exactly the supported
    selection limit applies one atomic change; the larger request is declined
    and the previous state is retained.

    Ceiling-count semantics (honest note): the frozen ceiling for the file
    axis is 1000 files, and the file-ceiling exact-limit case is already
    covered at the repo level by test_assign_at_file_batch_limit_exact_pairs_and_retry
    (tests/test_tags_routes.py). To avoid a 1000-file seed, this check exercises
    the exact-limit path at the TAG ceiling by submitting exactly 100 tag_ids
    to /api/tags/assign (the tags axis ceiling), asserting all 100 pairs are
    assigned atomically, then verifying a larger request is declined with the
    previous pair set retained.

    Discrimination (AMEND, owner-authorized 2026-12-25): the over-ceiling leg
    additionally asserts the 422 detail carries the limit-specific
    axis-and-bound message ("Too many tags: ... (max 100)"). At base the same
    101-id request is also declined (bare pydantic max_length=100 from #1187)
    but with pydantic's generic too_long string, so this assertion is what
    makes the check RED at base and GREEN after the fix.
    """
    test_client, conn = client
    f = _seed_file(conn, 2, "a.txt")

    tag_ids = [_make_tag_sql(conn, 2, f"t-{i:03d}") for i in range(_TAG_CEILING)]

    resp = test_client.post(
        "/api/tags/assign",
        json={"vault_id": 2, "file_ids": [f], "tag_ids": tag_ids},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["assigned"] == _TAG_CEILING
    # Exactly the 100 pairs, nothing partial or extra.
    assert _document_tag_ids(conn, [f]) == set(tag_ids)

    # One-over request is declined atomically and previous state is retained.
    request_extra = _make_tag_sql(conn, 2, "t-extra")
    assert request_extra not in tag_ids
    resp = test_client.post(
        "/api/tags/assign",
        json={"vault_id": 2, "file_ids": [f], "tag_ids": tag_ids + [request_extra]},
    )
    assert resp.status_code == 422, resp.text
    # Limit-specific axis-and-bound message (discriminates the fix).
    detail = resp.json()["detail"]
    msgs = " ".join(d["msg"] for d in detail)
    assert "Too many tags" in msgs, resp.text
    assert "max 100" in msgs, resp.text
    # Previous state retained: the same 100 pairs, unchanged.
    assert _document_tag_ids(conn, [f]) == set(tag_ids)


    # Fail the second insert after the first appears on this same connection.
    rollback_file = _seed_file(conn, 2, "rollback.txt")
    conn.executescript(
        """CREATE TEMP TRIGGER reject_second_assignment
           BEFORE INSERT ON document_tags
           WHEN EXISTS (SELECT 1 FROM document_tags WHERE file_id = NEW.file_id)
           BEGIN
               SELECT RAISE(ABORT, 'second assignment rejected');
           END;"""
    )
    with pytest.raises(sqlite3.IntegrityError, match="second assignment rejected"):
        TagStore(conn).assign_tags(2, [rollback_file], tag_ids[:2])
    assert not conn.in_transaction
    conn.commit()
    assert _document_tag_ids(conn, [rollback_file]) == set()
    assert _document_tag_ids(conn, [f]) == set(tag_ids)


def test_b1222_ac05(harness):
    """Serve a heartbeat during a full 1000-file by 100-tag assignment."""
    app, conn = harness
    files = _seed_files_bulk(conn, 2, _FILE_CEILING)
    tag_ids = [_make_tag_sql(conn, 2, f"tag-{i:03d}") for i in range(_TAG_CEILING)]
    payload = {"vault_id": 2, "file_ids": files, "tag_ids": tag_ids}

    async def run():
        loop = asyncio.get_running_loop()
        loop_thread_id = threading.get_ident()
        insert_started = asyncio.Event()
        resume_insert = threading.Event()
        insert_thread_ids: list[int] = []

        def pause_first_insert():
            if insert_thread_ids:
                return
            insert_thread_id = threading.get_ident()
            insert_thread_ids.append(insert_thread_id)
            if insert_thread_id == loop_thread_id:
                raise RuntimeError("assignment ran on the event-loop thread")
            loop.call_soon_threadsafe(insert_started.set)
            if not resume_insert.wait(timeout=2 * _PROBE_BOUND_SECONDS):
                raise TimeoutError("heartbeat did not release the first insert")

        conn.create_function("pause_first_insert", 0, pause_first_insert)
        conn.executescript(
            """CREATE TEMP TRIGGER pause_assignment
               AFTER INSERT ON document_tags
               BEGIN
                   SELECT pause_first_insert();
               END;"""
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://probe.test") as ac:
            batch = asyncio.create_task(ac.post("/api/tags/assign", json=payload))
            try:
                await asyncio.wait_for(insert_started.wait(), timeout=_PROBE_BOUND_SECONDS)
                heartbeat = await asyncio.wait_for(
                    ac.get("/api/__liveness"), timeout=_PROBE_BOUND_SECONDS
                )
                assert heartbeat.status_code == 200
                assert heartbeat.json() == {"ok": True}
                assert not batch.done()
            finally:
                resume_insert.set()
                response = await asyncio.wait_for(batch, timeout=_RECONCILE_BOUND_SECONDS)
            assert insert_thread_ids and insert_thread_ids[0] != loop_thread_id
            assert response.status_code == 200, response.text
            return response.json()["assigned"]

    assigned = asyncio.run(run())
    assert assigned == _FILE_CEILING * _TAG_CEILING
    assert _document_tag_pairs_for(conn, files) == {
        (file_id, tag_id) for file_id in files for tag_id in tag_ids
    }


def _document_tag_pairs_for(conn, file_ids):
    placeholders = ",".join("?" * len(file_ids))
    rows = conn.execute(
        f"SELECT file_id, tag_id FROM document_tags WHERE file_id IN ({placeholders})",
        tuple(file_ids),
    ).fetchall()
    return {(r[0], r[1]) for r in rows}
