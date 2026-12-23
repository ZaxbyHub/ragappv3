"""Meridian's fixed, grant-only socket transport and embedded readiness gates."""
import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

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
    from general_chat import inference_client

    async def models():
        return ["Thinking"]

    monkeypatch.setattr(inference_client, "list_embedded_models", models)
    monkeypatch.setattr(main.settings, "models", ())
    monkeypatch.setattr(main.settings, "model_url", "")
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


def test_authorization_outage_is_distinct_from_operational_failure(embedded, monkeypatch):
    headers = _headers(41)
    monkeypatch.setattr(auth, "read_grant", lambda _digest: (_ for _ in ()).throw(OSError()))
    result = embedded.get("/api/general/config", headers=headers)
    assert result.status_code == 503
    assert result.json()["code"] == "authorization_unavailable"
    monkeypatch.setattr(bridge, "broker_available", lambda: False)
    result = embedded.get("/api/general/config", headers=headers)
    assert result.status_code == 503
    assert result.json()["code"] == "authorization_unavailable"
    monkeypatch.setattr(bridge, "broker_available", lambda: True)
    monkeypatch.setattr(bridge, "_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(500, text="private")),
        base_url="http://chat",
    ))
    result = embedded.get("/api/general/config", headers=headers)
    assert result.status_code == 503
    assert "code" not in result.json()
    assert "private" not in result.text


def test_preference_key_stable_per_owner(embedded):
    alice, bob = _headers(41), _headers(42)
    first = embedded.get("/api/general/config", headers=alice).json()["preference_key"]
    assert embedded.get("/api/general/config", headers=alice).json()["preference_key"] == first
    assert embedded.get("/api/general/config", headers=bob).json()["preference_key"] != first


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"location": "http://example.test"}),
    httpx.Response(200, text="not json"),
    httpx.Response(200, stream=httpx.ByteStream(b"{}"), headers={"content-type": "application/json", "content-encoding": "gzip"}),
    httpx.Response(502, json={"detail": "upstream failed"}),
])
def test_bridge_rejects_unexpected_upstream_response(embedded, monkeypatch, response):
    monkeypatch.setattr(bridge, "_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: response), base_url="http://chat",
    ))
    result = embedded.get("/api/general/config", headers=_headers(41))
    assert result.status_code == 503
    assert result.json() == {"detail": "General Chat unavailable"}


def test_bridge_passes_operational_503_without_authorization_code(embedded, monkeypatch):
    monkeypatch.setattr(bridge, "_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(503, json={"detail": "busy"})),
        base_url="http://chat",
    ))
    result = embedded.get("/api/general/config", headers=_headers(41))
    assert result.status_code == 503
    assert result.json() == {"detail": "busy"}


def test_standalone_broker_failure_and_signed_out(embedded, monkeypatch):
    def unavailable(_digest):
        raise OSError("private socket details")

    monkeypatch.setattr(auth, "read_grant", unavailable)
    with TestClient(main.app) as client:
        assert client.get("/api/general/config").status_code == 401
        result = client.get("/api/general/config", headers=_headers(41))
    assert result.status_code == 503
    assert result.json() == {"detail": "Sign-in unavailable", "code": "authorization_unavailable"}


@pytest.mark.parametrize(("error", "status"), [(TimeoutError, 408), (ClientDisconnect, 400)])
def test_request_stream_failures_are_handled(embedded, monkeypatch, error, status):
    async def stream():
        raise error()
        yield b""  # pragma: no cover

    monkeypatch.setattr(bridge, "resolve_grant", lambda _digest: ("41", ""))
    request = SimpleNamespace(
        method="POST", url=SimpleNamespace(query=""), stream=stream,
        headers={"authorization": "Bearer " + "a" * 43, "content-length": "2",
                 "content-type": "application/json"},
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(bridge.relay("threads", request))
    assert exc.value.status_code == status


def test_response_cap_aborts_stream_with_safe_log(embedded, monkeypatch, caplog):
    monkeypatch.setattr(bridge, "_MAX_RESPONSE_BYTES", 2)
    monkeypatch.setattr(bridge, "_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"private": "value"})),
        base_url="http://chat",
    ))
    app = FastAPI()
    app.include_router(bridge.router, prefix="/api")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/general/config", headers=_headers(41))
    assert response.status_code == 200
    assert b"private" not in response.content
    assert "General Chat relay stream failed" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize("value, expected", [
    (b"0", (True, False)), (b"1", (True, True)), (b"x", (False, False)), (b"01", (False, False)),
])
def test_bridge_readiness_uses_private_probe(monkeypatch, value, expected):
    monkeypatch.setattr(bridge, "broker_available", lambda: True)

    def probe(request):
        assert str(request.url) == "http://chat/ready"
        return httpx.Response(200, stream=httpx.ByteStream(value), headers={"Content-Length": "1"})

    def transport(**kwargs):
        assert kwargs == {"uds": "/app/general-api/chat.sock", "trust_env": False}
        return httpx.MockTransport(probe)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    assert bridge.readiness() == expected


def test_relay_uses_only_the_private_socket(monkeypatch):
    calls = []

    def transport(**kwargs):
        calls.append(kwargs)
        return httpx.MockTransport(lambda request: httpx.Response(200))

    monkeypatch.setattr(bridge.httpx, "AsyncHTTPTransport", transport)

    async def inspect_client():
        async with bridge._client() as client:
            assert not client.trust_env
            assert not client.follow_redirects
            assert client.base_url.host == "chat"

    asyncio.run(inspect_client())
    assert calls == [{"uds": "/app/general-api/chat.sock", "trust_env": False}]


def test_relay_rejects_bad_payloads_before_forwarding(embedded):
    url = "/api/general/threads"
    headers = _headers(41)
    assert embedded.post(url, headers=headers, content=b"{}").status_code == 415
    for length, status in [("1", 413), ("3", 400), ("524289", 413)]:
        result = embedded.post(url, headers={**headers, "Content-Length": length}, json={})
        assert result.status_code == status
    thread = embedded.post(url, headers=headers, json={}).json()
    mode = url + "/" + thread["id"] + "/mode"
    assert embedded.post(mode, headers=headers, json={"mode": "bogus"}).status_code == 422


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
    payload = {"message": "Summarize the note", "model": "Thinking", "mode": "off"}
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
    assert embedded.get(url, headers=headers).json()["models"] == ["Thinking"]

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
