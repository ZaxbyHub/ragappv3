"""KMS response schemas and legacy JSON values, PR #1424 feedback."""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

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


def _resolve(document, schema):
    while "$ref" in schema:
        assert set(schema) == {"$ref"}, schema
        reference = schema["$ref"]
        assert reference.startswith("#/"), reference
        schema = document
        for token in reference[2:].split("/"):
            schema = schema[token.replace("~1", "/").replace("~0", "~")]
    return schema


def _json_types(document, schema):
    schema = _resolve(document, schema)
    assert schema, "an unconstrained schema permits every value"
    if "anyOf" in schema:
        return set().union(
            *(_json_types(document, option) for option in schema["anyOf"])
        )
    declared = schema.get("type")
    assert declared, schema
    return set(declared) if isinstance(declared, list) else {declared}


def _response_schema(document, path, status="200"):
    return _resolve(
        document,
        document["paths"][path]["get"]["responses"][status]["content"][
            "application/json"
        ]["schema"],
    )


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
    actual = _json_types(document, response["properties"][name])
    assert allowed_types <= actual, (name, actual)
    assert name in response["required"]


def _assert_same_json_value(actual, expected):
    # Equality alone treats True and 1 as equal in Python.
    assert type(actual) is type(expected)
    assert actual == expected


def test_kms_entry_routes_preserve_legacy_tag_json(kms_wire_client):
    client, conn = kms_wire_client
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
    assert listing.status_code == 200, listing.text
    entries = {entry["id"]: entry for entry in listing.json()["entries"]}
    assert set(entries) == set(expected)
    for entry_id, value in expected.items():
        _assert_same_json_value(entries[entry_id]["tags"], value)
        detail = client.get(f"/api/kms/entries/{entry_id}")
        assert detail.status_code == 200, detail.text
        _assert_same_json_value(detail.json()["tags"], value)


def test_kms_lease_jobs_preserve_input_json_types(kms_wire_client, monkeypatch):
    client, conn = kms_wire_client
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
    assert listing.status_code == 200, listing.text
    jobs = {job["id"]: job for job in listing.json()["jobs"]}
    assert set(jobs) == set(expected)
    for job_id, value in expected.items():
        detail = client.get(f"/api/kms/jobs/{job_id}", params={"vault_id": 2})
        assert detail.status_code == 200, detail.text
        for job in (jobs[job_id], detail.json()):
            _assert_same_json_value(job["input_json"], value)
            assert job["created_at"] is not None
            assert job["started_at"] is None
            assert job["completed_at"] is None


def test_kms_legacy_jobs_preserve_nullable_and_text_input(kms_wire_client, monkeypatch):
    client, conn = kms_wire_client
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
    assert listing.status_code == 200, listing.text
    jobs = {job["id"]: job for job in listing.json()["jobs"]}
    assert set(jobs) == set(expected)
    for job_id, value in expected.items():
        assert jobs[job_id]["created_at"] is None
        _assert_same_json_value(jobs[job_id]["input_json"], value)
        detail = client.get(f"/api/kms/jobs/{job_id}", params={"vault_id": 2})
        assert detail.status_code == 200, detail.text
        assert detail.json()["created_at"] is None
        _assert_same_json_value(detail.json()["input_json"], value)
