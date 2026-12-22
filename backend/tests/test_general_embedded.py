"""Meridian's fixed, grant-only socket transport and embedded readiness gates."""
import json
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import general_access
from app.api.routes import general_access as access
from app.api.routes import general_bridge as bridge
from app.config import settings
from general_chat import auth, main, worker

ENDPOINT = "http://dedicated:8080/mcp"


@pytest.fixture
def embedded(tmp_path, monkeypatch):
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", ENDPOINT)
    monkeypatch.setenv("GENERAL_CHAT_GRANTS", str(tmp_path))
    monkeypatch.delenv("GENERAL_CHAT_ORIGIN", raising=False)
    monkeypatch.delenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT", raising=False)
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(settings, "general_chat_enabled", True)
    monkeypatch.setattr(settings, "donsetch_url", ENDPOINT)
    monkeypatch.setattr(bridge, "broker_available", lambda: True)
    monkeypatch.setattr(access, "broker_available", lambda: True)
    monkeypatch.setattr(main.settings, "data_dir", tmp_path / "isolated")
    monkeypatch.setattr(main.settings, "grant_dir", tmp_path / "grants")
    monkeypatch.setattr(main.settings, "models", ("local",))
    monkeypatch.setattr(main.settings, "model_url", "http://model/v1")
    assert main.settings.configured()

    def read_wire_grant(digest):
        return json.loads(json.dumps(general_access.resolve_grant(digest)))

    monkeypatch.setattr(auth, "read_grant", read_wire_grant)
    monkeypatch.setattr(worker, "_POLICY", tmp_path / "policy.json")
    monkeypatch.setattr(bridge, "_client", lambda: httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://chat",
    ))
    app = FastAPI()
    app.include_router(bridge.router, prefix="/api")
    try:
        with TestClient(app) as client:
            yield client
    finally:
        general_access.revoke()


def _headers(user):
    token = general_access.issue(user, "", general_access.generation())
    return {"Authorization": f"Bearer {token}"}


def test_scoped_transport_ownership_mode_and_revocation(embedded, monkeypatch):
    client = embedded
    url = "/api/general/threads"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"Authorization": "Bearer meridian.jwt"}).status_code == 401
    alice, bob = _headers(41), _headers(42)
    result = client.post(url, headers=alice, json={})
    assert result.status_code == 200, result.text
    thread = result.json()
    path = url + "/" + thread["id"]
    assert client.get(url, headers=bob).json() == []
    assert client.post(path + "/mode", headers=alice, json={"mode": "off"}).json() == {"mode": "off"}
    assert client.post(path + "/mode", headers=bob, json={"mode": "auto"}).status_code == 404
    assert client.get(path, headers=alice).json()["mode"] == "off"
    assert client.get(path, headers=bob).status_code == 404
    assert client.get("/api/general/ready", headers=alice).status_code == 404
    assert client.get("/api/general/threads?url=x", headers=alice).status_code == 404
    assert client.get("/api/general/assets/index.js", headers=alice).status_code == 404
    general_access.revoke(41)
    assert client.get(path, headers=alice).status_code == 401
    assert client.get(url, headers=bob).json() == []
    monkeypatch.setattr(bridge, "broker_available", lambda: False)
    assert client.get(url, headers=bob).status_code == 503
    monkeypatch.setattr(settings, "general_chat_enabled", False)
    assert client.get(url, headers=bob).status_code == 404


def test_bridge_strips_parent_session_and_upstream_headers(embedded, monkeypatch):
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(
            200, json={"models": []},
            headers={"Set-Cookie": "fake=1", "Location": "/api/settings"},
        )

    monkeypatch.setattr(bridge, "_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(upstream), base_url="http://chat",
    ))
    headers = _headers(1)
    result = embedded.get("/api/general/config", headers={
        **headers, "Cookie": "parent=synthetic", "X-CSRF-Token": "synthetic",
        "Referer": "https://example.test/meridian/chat", "X-Forwarded-For": "192.0.2.1",
    })
    assert result.json() == {"models": []}
    assert not {"location", "set-cookie"}.intersection(result.headers)
    assert result.headers["x-content-type-options"] == "nosniff"
    assert result.headers["cache-control"] == "no-store"
    assert "sandbox" in result.headers["content-security-policy"]
    assert len(seen) == 1 and str(seen[0].url) == "http://chat/api/general/config"
    assert seen[0].headers["authorization"] == headers["Authorization"]
    assert not {"cookie", "x-csrf-token", "referer", "x-forwarded-for"}.intersection(seen[0].headers)


def test_embedded_attachment_and_stream_stay_owner_scoped(embedded, monkeypatch):
    from general_chat import files

    async def extract(_url, name, content):
        assert name == "note.txt"
        return content.decode()

    async def local_answer(**kwargs):
        assert kwargs["donsetch_url"] == ""
        assert "synthetic content" in str(kwargs["files"])
        yield {"type": "delta", "text": "Local reply"}

    monkeypatch.setattr(main.settings, "parser_url", "unix:///app/parser/worker.sock")
    monkeypatch.setattr(files, "_extract_with_parser", extract)
    monkeypatch.setattr(main, "run_turn", local_answer)
    alice, bob = _headers(41), _headers(42)
    url = "/api/general/threads"
    path = url + "/" + embedded.post(url, headers=alice, json={}).json()["id"]
    upload = {"file": ("note.txt", b"synthetic content", "text/plain")}
    saved = embedded.post(path + "/files", headers=alice, files=upload)
    assert saved.status_code == 200 and saved.json()["name"] == "note.txt"
    assert embedded.post(path + "/files", headers=bob, files=upload).status_code == 404
    file_url = path + "/files/" + str(saved.json()["id"])
    assert embedded.delete(file_url, headers=bob).status_code == 404
    payload = {"message": "Summarize the note", "model": "local", "mode": "off"}
    assert embedded.post(path + "/turn", headers=bob, json=payload).status_code == 404
    answer = embedded.post(path + "/turn", headers=alice, json=payload)
    assert answer.headers["content-type"] == "application/x-ndjson"
    events = [json.loads(line) for line in answer.iter_lines()]
    assert {"type": "delta", "text": "Local reply"} in events
    assert events[-1]["type"] == "done"
    detail = embedded.get(path, headers=alice)
    assert "synthetic content" not in detail.text
    assert detail.json()["messages"][-1]["content"] == "Local reply"
    assert embedded.delete(file_url, headers=alice).json() == {"deleted": True}


def test_grant_resolution_failure_ends_active_access(embedded, monkeypatch):
    headers = _headers(41)
    url = "/api/general/config"
    assert embedded.get(url, headers=headers).json()["models"] == ["local"]

    def unavailable(_digest):
        raise OSError("broker stopped")

    monkeypatch.setattr(auth, "read_grant", unavailable)
    assert embedded.get(url, headers=headers).status_code == 503
    assert embedded.get("/api/general/threads", headers=headers).status_code == 503
    assert embedded.post("/api/general/threads", headers=headers, json={}).status_code == 503


def test_embedded_capability_and_policy_are_independent(embedded, monkeypatch):
    monkeypatch.setattr(access, "readiness", lambda: (False, False))
    assert access.capabilities({"id": 1}, discovery=True) == {"enabled": True, "embedded": True}
    assert access.capabilities({"id": 1}) == {
        "enabled": True, "embedded": True, "ready": False, "web_ready": False,
    }
    monkeypatch.setattr(access, "readiness", lambda: (True, True))
    assert access.capabilities({"id": 1})["ready"]
    assert not access.capabilities({"id": 1})["web_ready"]
    assert access._endpoint() == ""
    monkeypatch.setenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT", ENDPOINT)
    assert access._endpoint() == ENDPOINT
    assert access.capabilities({"id": 1})["web_ready"]
    assert not worker._permitted(ENDPOINT)
    proof = dict(endpoint=ENDPOINT, checked_at=int(time.time()), dns_public_only=True,
                 connections_public_only=True, redirects_public_only=True,
                 renderer="disabled", search_ready=True, fetch_ready=True)
    worker._POLICY.write_text(json.dumps(proof), encoding="utf8")
    assert worker._permitted(ENDPOINT)
    for key, value in (("checked_at", 1), ("dns_public_only", False), ("renderer", "enabled"),
                       ("connections_public_only", False), ("redirects_public_only", False),
                       ("endpoint", ENDPOINT + "/other"), ("fetch_ready", False)):
        worker._POLICY.write_text(json.dumps({**proof, key: value}), encoding="utf8")
        assert not worker._permitted(ENDPOINT)
    with TestClient(worker.app) as client:
        response = client.post("/research", json={
            "endpoint": ENDPOINT, "queries": ["public question"], "deep": False,
        })
        assert response.status_code == 403
