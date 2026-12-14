"""Issue #1399 KMS response and registered-export contracts."""

from __future__ import annotations

import copy
import importlib.util
import inspect
import sqlite3
import time
from pathlib import Path

import coverage
import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_active_user, get_db, get_evaluate_policy
from app.api.routes import kms
from app.main import app
from app.models.database import init_db, run_migrations
from app.security import csrf_protect
from app.services.kms_store import KMSStore

ROOT = Path(__file__).resolve().parents[3]


def _resolve(schema, document):
    while "$ref" in schema:
        assert set(schema) == {"$ref"}
        ref = schema["$ref"]
        assert ref.startswith("#/"), ref
        schema = document
        for piece in ref[2:].split("/"):
            schema = schema[piece.replace("~1", "/").replace("~0", "~")]
    return schema


def _validate(value, schema, document):
    """Validate the subset of JSON Schema emitted by the entry response models."""
    schema = _resolve(schema, document)
    assert isinstance(schema, dict)
    supported = {
        "type",
        "title",
        "description",
        "properties",
        "required",
        "items",
        "anyOf",
    }
    unsupported = set(schema) - supported
    if unsupported:
        raise RuntimeError(f"unsupported schema keywords: {sorted(unsupported)}")
    if "anyOf" in schema:
        for child in schema["anyOf"]:
            try:
                _validate(value, child, document)
            except AssertionError:
                continue
            break
        else:
            raise AssertionError(f"{value!r} does not match any allowed schema")

    type_name = schema.get("type")
    if type_name is None:
        return  # {} is JSON Schema's unconstrained Any.
    if type_name == "null":
        assert value is None
    elif type_name == "object":
        assert isinstance(value, dict), value
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            assert key in value, f"required field {key} missing"
        for key, child in properties.items():
            if key in value:
                _validate(value[key], child, document)
    elif type_name == "array":
        assert isinstance(value, list)
        for item in value:
            _validate(item, schema["items"], document)
    elif type_name == "string":
        assert isinstance(value, str), value
    elif type_name == "integer":
        assert isinstance(value, int) and not isinstance(value, bool)
    else:
        raise RuntimeError(f"unsupported schema type: {type_name!r}")


def _json_schema(document, path, method, status):
    response = document["paths"][path][method]["responses"][str(status)]
    schema = response["content"]["application/json"]["schema"]
    assert schema, f"{method} {path} {status} response schema is empty"
    return schema


def _schemas(document):
    result = {}
    for path, method, status in [
        ("/api/kms/entries", "get", 200),
        ("/api/kms/entries", "post", 201),
        ("/api/kms/entries/{entry_id}", "get", 200),
        ("/api/kms/entries/{entry_id}", "put", 200),
        ("/api/kms/search", "get", 200),
    ]:
        result[(path, method)] = _json_schema(document, path, method, status)
    delete = document["paths"]["/api/kms/entries/{entry_id}"]["delete"]["responses"][
        "204"
    ]
    assert not delete.get("content"), delete
    return result


def test_b1006_ac01():
    document = app.openapi()
    schemas = _schemas(document)
    list_schema = _resolve(schemas[("/api/kms/entries", "get")], document)
    properties = list_schema["properties"]
    assert {"entries", "total"} <= properties.keys()
    assert {"entries", "total"} <= set(list_schema["required"])
    item = _resolve(properties["entries"]["items"], document)
    assert {"body", "body_chars"} <= item["properties"].keys()
    assert {"body", "body_chars"} <= set(item["required"])

    # Removing the advertised response must trip the same guard.
    missing = copy.deepcopy(document)
    missing["paths"]["/api/kms/entries"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"] = {}
    with pytest.raises(AssertionError, match="response schema is empty"):
        _schemas(missing)


@pytest.fixture
def kms_client(tmp_path):
    path = str(tmp_path / "kms.db")
    init_db(path)
    run_migrations(path)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute(
        "INSERT INTO vaults (id, name, description) VALUES (2, 'Contracts', '')"
    )
    conn.commit()
    entry = KMSStore(conn).create_entry(
        vault_id=2, title="Schema Article", body="A useful body", tags=["schema"]
    )

    async def allow(*_args):
        return True

    def db_override():
        yield conn

    saved = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_active_user] = lambda: {"id": 1}
    app.dependency_overrides[get_evaluate_policy] = lambda: allow
    app.dependency_overrides[kms.require_kms_enabled] = lambda: None
    app.dependency_overrides[csrf_protect] = lambda: "test-token"
    client = TestClient(app)
    try:
        yield client, entry
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        conn.close()


def test_b1006_ac02(kms_client):
    client, entry = kms_client
    document = client.get("/openapi.json").json()
    schemas = _schemas(document)
    listing = client.get("/api/kms/entries", params={"vault_id": 2})
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 1
    assert len(body["entries"]) == 1
    assert body["entries"][0]["id"] == entry.id
    assert body["entries"][0]["body"] == "A useful body"
    assert body["entries"][0]["body_chars"] == len("A useful body")
    _validate(body, schemas[("/api/kms/entries", "get")], document)

    detail = client.get(f"/api/kms/entries/{entry.id}")
    assert detail.status_code == 200
    assert detail.json()["body"] == "A useful body"
    assert detail.json()["body_chars"] is None
    _validate(detail.json(), schemas[("/api/kms/entries/{entry_id}", "get")], document)

    created = client.post(
        "/api/kms/entries",
        json={"vault_id": 2, "title": "Schema second", "body": "Another body"},
    )
    assert created.status_code == 201
    _validate(created.json(), schemas[("/api/kms/entries", "post")], document)

    updated = client.put(
        f"/api/kms/entries/{created.json()['id']}", json={"title": "Schema revised"}
    )
    assert updated.status_code == 200
    _validate(updated.json(), schemas[("/api/kms/entries/{entry_id}", "put")], document)

    search = client.get("/api/kms/search", params={"vault_id": 2, "q": "schema"})
    assert search.status_code == 200
    _validate(search.json(), schemas[("/api/kms/search", "get")], document)

    for key in ("body", "body_chars"):
        broken = copy.deepcopy(body)
        del broken["entries"][0][key]
        with pytest.raises(AssertionError, match="required field"):
            _validate(broken, schemas[("/api/kms/entries", "get")], document)


def test_b1006_ac03(monkeypatch, capsys, tmp_path):
    checker_path = ROOT / "scripts" / "check_kms_exports.py"
    assert checker_path.is_file(), "KMS export inventory checker missing"
    spec = importlib.util.spec_from_file_location("check_kms_exports", checker_path)
    checker = importlib.util.module_from_spec(spec)
    previous_collector = coverage.Coverage.current()
    tracer = coverage.Coverage(
        data_file=str(tmp_path / ".coverage-kms"),
        source=[str(checker_path.parent)],
        config_file=False,
    )
    start = time.perf_counter()
    tracer.start()
    try:
        spec.loader.exec_module(checker)
        assert checker.unused_kms_exports(kms) == []
        assert checker.main() == 0
        cold_elapsed = time.perf_counter() - start
        capsys.readouterr()

        async def unused_kms_export_probe():
            return None

        unused_kms_export_probe.__module__ = kms.__name__
        monkeypatch.setattr(
            kms, "unused_kms_export_probe", unused_kms_export_probe, raising=False
        )
        assert inspect.isfunction(kms.unused_kms_export_probe)
        assert checker.unused_kms_exports(kms) == ["unused_kms_export_probe"]
        assert checker.main() != 0
        result = capsys.readouterr()
        assert "unused_kms_export_probe" in result.out + result.err
    finally:
        tracer.stop()
    assert coverage.Coverage.current() is previous_collector
    tracer.save()
    measured = tracer.get_data().lines(str(checker_path))
    assert measured, "checker did not execute under coverage"
    print(f"KMS export inventory cold duration: {cold_elapsed:.3f}s")
