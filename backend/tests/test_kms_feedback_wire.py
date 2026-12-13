"""KMS response schemas and legacy JSON values, PR #1424 feedback."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from kms_schema_assertions import assert_kms_schema, resolve_kms_schema

from app.api.deps import get_current_active_user, get_db, get_evaluate_policy
from app.api.routes import kms
from app.config import settings
from app.main import app
from app.models.database import init_db, run_migrations
from app.security import csrf_protect
from app.services.job_lease import ensure_jobs_schema
from app.services.kms_store import KMSStore


@pytest.fixture
def kms_wire_client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "kms-wire.db")
    init_db(db_path)
    run_migrations(db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("INSERT INTO vaults (id, name) VALUES (2, 'Wire Contract')")
    conn.commit()

    async def allow(*_args):
        return True

    def get_test_db():
        yield conn

    monkeypatch.setitem(app.dependency_overrides, get_db, get_test_db)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_active_user, lambda: {"id": 1}
    )
    monkeypatch.setitem(app.dependency_overrides, get_evaluate_policy, lambda: allow)
    monkeypatch.setitem(app.dependency_overrides, kms.require_kms_enabled, lambda: None)
    monkeypatch.setitem(app.dependency_overrides, csrf_protect, lambda: "test-token")

    client = TestClient(app)
    try:
        yield client, conn
    finally:
        client.close()
        conn.close()


def _json_types(document, schema):
    schema = resolve_kms_schema(schema, document)
    assert schema, "an unconstrained schema permits every value"
    if "anyOf" in schema:
        return set().union(
            *(_json_types(document, option) for option in schema["anyOf"])
        )
    declared = schema.get("type")
    assert declared, schema
    return set(declared) if isinstance(declared, list) else {declared}


def _response_schema(document, path, status="200"):
    schema = document["paths"][path]["get"]["responses"][status]["content"][
        "application/json"
    ]["schema"]
    return resolve_kms_schema(schema, document)


def _validate_wire_response(response, document, path):
    assert response.status_code == 200, response.text
    payload = response.json()
    assert_kms_schema(payload, _response_schema(document, path), document)
    return payload


@pytest.mark.parametrize(
    ("path", "name"),
    (
        ("/api/kms/entries/{entry_id}", "tags"),
        ("/api/kms/jobs/{job_id}", "input_json"),
    ),
)
def test_kms_wire_schema_describes_all_preserved_json_types(path, name):
    document = app.openapi()
    response = _response_schema(document, path)
    allowed_types = {"array", "object", "string", "number", "boolean", "null"}
    field = response["properties"][name]
    actual = _json_types(document, field)
    assert allowed_types <= actual, (name, actual)
    assert name in response["required"]

    reversed_field = dict(field, anyOf=list(reversed(field["anyOf"])))
    for value, kind in ((True, "boolean"), (2.75, "number")):
        assert_kms_schema(value, field, document)
        assert_kms_schema(value, reversed_field, document)
        remaining = [option for option in field["anyOf"] if option["type"] != kind]
        with pytest.raises(AssertionError, match="does not match any allowed schema"):
            assert_kms_schema(value, dict(field, anyOf=remaining), document)


def _assert_same_json_value(actual, expected):
    # Equality alone treats True and 1 as equal in Python.
    assert type(actual) is type(expected)
    assert actual == expected


def test_kms_entry_routes_preserve_legacy_tag_json(kms_wire_client):
    client, conn = kms_wire_client
    document = app.openapi()
    values = [
        ["normal", "tags"],
        ["mixed", 2, None, {"nested": [True]}],
        {"legacy": [1, False]},
        "legacy-string",
        7,
        1.25,
        True,
        None,
    ]
    store = KMSStore(conn)
    expected = {}
    for index, value in enumerate(values):
        entry = store.create_entry(
            vault_id=2,
            title=f"Tag example {index}",
            body="Visible entry",
            tags=["initial"],
        )
        conn.execute(
            "UPDATE kms_entries SET tags_json = ? WHERE id = ?",
            (json.dumps(value), entry.id),
        )
        expected[entry.id] = value
    broken = store.create_entry(
        vault_id=2,
        title="Invalid tags",
        body="Visible entry",
        tags=["initial"],
    )
    conn.execute(
        "UPDATE kms_entries SET tags_json = ? WHERE id = ?", ("[broken", broken.id)
    )
    expected[broken.id] = []
    conn.commit()

    listing = client.get("/api/kms/entries", params={"vault_id": 2, "per_page": 50})
    payload = _validate_wire_response(listing, document, "/api/kms/entries")
    entries = {entry["id"]: entry for entry in payload["entries"]}
    assert set(entries) == set(expected)
    for entry_id, value in expected.items():
        _assert_same_json_value(entries[entry_id]["tags"], value)
        detail = client.get(f"/api/kms/entries/{entry_id}")
        payload = _validate_wire_response(
            detail, document, "/api/kms/entries/{entry_id}"
        )
        _assert_same_json_value(payload["tags"], value)


def test_kms_lease_jobs_preserve_input_json_types(kms_wire_client, monkeypatch):
    client, conn = kms_wire_client
    document = app.openapi()
    monkeypatch.setattr(settings, "wiki_kms_job_lease_enabled", True)
    ensure_jobs_schema(conn)
    values = [
        '{"file_id": 11}',
        None,
        {"file_id": 11, "flags": [True, None]},
        ["legacy", 3, {"nested": False}],
        11,
        2.75,
        False,
    ]
    expected = {}
    for value in values:
        payload = json.dumps(
            {"vault_id": 2, "trigger_type": "manual", "input_json": value}
        )
        row = conn.execute(
            "INSERT INTO jobs (queue, payload_json) VALUES ('kms', ?)", (payload,)
        )
        expected[row.lastrowid] = value
    conn.commit()

    listing = client.get("/api/kms/jobs", params={"vault_id": 2})
    payload = _validate_wire_response(listing, document, "/api/kms/jobs")
    jobs = {job["id"]: job for job in payload["jobs"]}
    assert set(jobs) == set(expected)
    for job_id, value in expected.items():
        detail = client.get(f"/api/kms/jobs/{job_id}", params={"vault_id": 2})
        payload = _validate_wire_response(detail, document, "/api/kms/jobs/{job_id}")
        for job in (jobs[job_id], payload):
            _assert_same_json_value(job["input_json"], value)
            assert job["created_at"] is not None
            assert job["started_at"] is None
            assert job["completed_at"] is None


def test_kms_legacy_jobs_preserve_nullable_and_text_input(kms_wire_client, monkeypatch):
    client, conn = kms_wire_client
    document = app.openapi()
    monkeypatch.setattr(settings, "wiki_kms_job_lease_enabled", False)
    expected = {}
    for value in (None, '{"file_id": 11}'):
        row = conn.execute(
            "INSERT INTO kms_compile_jobs "
            "(vault_id, trigger_type, status, input_json, created_at) "
            "VALUES (2, 'manual', 'pending', ?, NULL)",
            (value,),
        )
        expected[row.lastrowid] = value
    conn.commit()

    listing = client.get("/api/kms/jobs", params={"vault_id": 2})
    payload = _validate_wire_response(listing, document, "/api/kms/jobs")
    jobs = {job["id"]: job for job in payload["jobs"]}
    assert set(jobs) == set(expected)
    for job_id, value in expected.items():
        assert jobs[job_id]["created_at"] is None
        _assert_same_json_value(jobs[job_id]["input_json"], value)
        detail = client.get(f"/api/kms/jobs/{job_id}", params={"vault_id": 2})
        payload = _validate_wire_response(detail, document, "/api/kms/jobs/{job_id}")
        assert payload["created_at"] is None
        _assert_same_json_value(payload["input_json"], value)
