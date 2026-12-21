"""Exercise live grant checks over the deployment socket where supported."""
import asyncio

import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient

from app.api.routes.general_access import capabilities, launch
from app.api.routes.settings import SettingsUpdate, _redact_infra_for_non_admin
from app.config import settings
from app.general_access import (
    generation,
    grant_file,
    resolve_grant,
    revoke,
    serve_grants,
)
from general_chat import auth
from general_chat.auth import current_user
from general_chat.config import settings as isolated

ENDPOINT = "https://research.example.org/mcp"


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    monkeypatch.setenv("GENERAL_CHAT_GRANTS", str(tmp_path))
    monkeypatch.setenv("GENERAL_CHAT_ORIGIN", "https://chat.example.org")
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", ENDPOINT)
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(settings, "general_chat_enabled", True)
    monkeypatch.setattr(settings, "donsetch_url", ENDPOINT)
    monkeypatch.setattr(isolated, "grant_dir", tmp_path)
    monkeypatch.setattr(isolated, "data_dir", tmp_path / "chat-data")
    monkeypatch.setattr(isolated, "models", ("local",))
    monkeypatch.setattr(isolated, "model_url", "http://inference:8080/v1")
    monkeypatch.setattr(isolated, "endpoints", (ENDPOINT,))
    assert isolated.configured()
    if hasattr(asyncio, "start_unix_server"):
        with TestClient(FastAPI(lifespan=lambda app: serve_grants())):
            assert grant_file().is_socket()
            yield
    else:
        # Windows CI exercises the same grant policy without the Linux transport.
        monkeypatch.setattr(auth, "read_grant", resolve_grant)
        try:
            yield
        finally:
            revoke()


def bearer(token):
    return Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})


def test_isolated_grant_scope_and_revocation(deployment):
    response = Response()
    grant = launch(response, generation(), {"id": 42}, "csrf")
    assert response.headers["cache-control"] == "no-store"
    assert set(grant) == {"origin", "token"}
    request = bearer(grant["token"])
    assert current_user(request) == "42"
    assert request.state.donsetch_url == ENDPOINT
    revoke(99)
    assert current_user(request) == "42"
    revoke(42)
    with pytest.raises(HTTPException) as expired:
        current_user(request)
    assert expired.value.status_code == 401


def test_denies_unapproved_or_expired_grants(deployment, monkeypatch):
    request = bearer(launch(Response(), generation(), {"id": 2}, "csrf")["token"])
    monkeypatch.setattr(isolated, "endpoints", ())
    with pytest.raises(HTTPException) as unavailable:
        current_user(request)
    assert unavailable.value.status_code == 503
    revoke()
    with pytest.raises(HTTPException) as expired:
        current_user(request)
    assert expired.value.status_code == 401


def test_broker_outage_fails_closed(deployment, monkeypatch, tmp_path):
    request = bearer(launch(Response(), generation(), {"id": 2}, "csrf")["token"])
    monkeypatch.setattr(isolated, "grant_dir", tmp_path / "missing")
    if not hasattr(asyncio, "start_unix_server"):
        def unavailable_broker(_digest):
            raise ConnectionRefusedError

        monkeypatch.setattr(auth, "read_grant", unavailable_broker)
    with pytest.raises(HTTPException) as unavailable:
        current_user(request)
    assert unavailable.value.status_code == 503


def test_gate_and_admin_only_endpoint(deployment, monkeypatch):
    assert capabilities({"id": 42}) == {"enabled": True}
    monkeypatch.setattr(settings, "general_chat_enabled", False)
    assert capabilities({"id": 42}) == {"enabled": False}
    with pytest.raises(HTTPException):
        launch(Response(), generation(), {"id": 42}, "csrf")
    assert SettingsUpdate(donsetch_url=ENDPOINT).donsetch_url == ENDPOINT
    with pytest.raises(ValueError):
        SettingsUpdate(donsetch_url="https://unapproved.example.org/mcp")
    assert not _redact_infra_for_non_admin({"donsetch_url": ENDPOINT}, "viewer")["donsetch_url"]


def test_revocation_during_authentication_prevents_late_issue(deployment):
    from app.api.deps import get_current_active_user
    from app.api.routes.general_access import router
    from app.security import csrf_protect

    def concurrent_logout():
        revoke(42)
        return {"id": 42}

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_active_user] = concurrent_logout
    app.dependency_overrides[csrf_protect] = lambda: "csrf"
    with TestClient(app) as client:
        result = client.post("/general-chat/launch")
    assert result.status_code == 409
    assert "token" not in result.json()


def test_invalidation_clears_active_state_before_advancing_grant_epoch(monkeypatch):
    from app import general_access
    from app.api import deps

    key = deps._build_active_user_cache_key(42)
    monkeypatch.setattr(deps, "_ACTIVE_USER_CACHE", {key: ({"id": 42}, float("inf"))})
    monkeypatch.setattr(deps, "_ACTIVE_USER_CACHE_GENERATION", 0)
    observed = []

    def observe_at_revocation(user_id):
        # Model a launch that authenticates just after the grant epoch changes.
        revoke(user_id)
        observed.append((user_id, key in deps._ACTIVE_USER_CACHE, deps._ACTIVE_USER_CACHE_GENERATION))

    monkeypatch.setattr(general_access, "revoke", observe_at_revocation)
    deps.invalidate_active_user_cache(42)
    assert observed == [(42, False, 1)]
