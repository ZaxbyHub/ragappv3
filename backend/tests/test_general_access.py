"""Exercise live grant checks over the deployment socket where supported."""
import asyncio
import json

import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.testclient import TestClient

from app.api.routes.general_access import capabilities
from app.api.routes.general_access import launch as launch_route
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
        def read_wire_grant(digest):
            return json.loads(json.dumps(resolve_grant(digest)))

        monkeypatch.setattr(auth, "read_grant", read_wire_grant)
        monkeypatch.setattr("app.api.routes.general_access.broker_available", lambda: True)
        try:
            yield
        finally:
            revoke()


def bearer(token):
    return Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})


def launch(response, epoch, user, csrf):
    request = Request({"type": "http", "headers": []})
    return asyncio.run(launch_route(response, request, epoch, user, csrf, None))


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


@pytest.mark.parametrize("row", [[], {}, 1, "42", ["42"], ["42", 7], [42, ""], ["", ""], ["42", "", ""]])
def test_malformed_broker_rows_deny_access(deployment, monkeypatch, row):
    monkeypatch.setattr(auth, "read_grant", lambda _digest: row)
    request = bearer("x" * 43)
    with pytest.raises(HTTPException) as denied:
        current_user(request)
    assert denied.value.status_code == 503
    assert not hasattr(request.state, "donsetch_url")


@pytest.mark.parametrize("host", [
    "[::1", "chat.example.org:bad", "chat.example.org:65536", "chat.example.org:0",
    "chat.example.org:", "chat\t.example.org", "chat example.org", "chât.example.org",
    "%65xample.org", "user@chat.example.org", "chat.example.org/path",
])
def test_invalid_chat_origin_disables_capabilities_and_launch(deployment, monkeypatch, host):
    monkeypatch.setenv("GENERAL_CHAT_ORIGIN", "https://" + host)
    assert capabilities({"id": 42}) == {"enabled": False}
    with pytest.raises(HTTPException) as unavailable:
        launch(Response(), generation(), {"id": 42}, "csrf")
    assert unavailable.value.status_code == 404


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
    from app.api.deps import get_current_active_user, get_db
    from app.api.routes.general_access import router
    from app.security import csrf_protect

    def concurrent_logout():
        revoke(42)
        return {"id": 42}

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_active_user] = concurrent_logout
    app.dependency_overrides[csrf_protect] = lambda: "csrf"
    app.dependency_overrides[get_db] = lambda: None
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


def test_user_generation_isolated_and_global_revocation():
    from app.general_access import issue

    before = generation()
    revoke(2)
    assert issue(1, ENDPOINT, before) is not None
    assert issue(2, ENDPOINT, before) is None
    before = generation()
    revoke()
    assert issue(1, ENDPOINT, before) is None


def test_profile_only_invalidation_keeps_grant():
    import hashlib

    from app.api.deps import invalidate_active_user_cache
    from app.general_access import issue

    token = issue(42, ENDPOINT, generation())
    invalidate_active_user_cache(42, revoke_grants=False)
    assert resolve_grant(hashlib.sha256(token.encode()).digest()) is not None
    invalidate_active_user_cache(42)
    assert resolve_grant(hashlib.sha256(token.encode()).digest()) is None


def test_settings_change_revokes_existing_grants(deployment, monkeypatch):
    import hashlib

    from app.api.routes.settings import _apply_validated_settings
    from app.general_access import issue

    token = issue(42, ENDPOINT, generation())
    monkeypatch.setattr(settings, "general_chat_enabled", True)
    _apply_validated_settings({"general_chat_enabled": False})
    assert resolve_grant(hashlib.sha256(token.encode()).digest()) is None


def test_launch_audit_excludes_grant_and_endpoint(deployment, monkeypatch):
    events = []

    async def record(_db, **event):
        events.append(event)

    monkeypatch.setattr("app.api.routes.general_access.safe_record_security_event", record)
    grant = launch(Response(), generation(), {"id": 42}, "csrf")
    assert len(events) == 1
    assert events[0]["event_type"] == "general_chat.launch"
    assert grant["token"] not in repr(events)
    assert ENDPOINT not in repr(events)


def test_broker_bind_failure_does_not_abort_lifespan(monkeypatch, tmp_path):
    from app.general_access import broker_available

    monkeypatch.setenv("GENERAL_CHAT_GRANTS", str(tmp_path))
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(settings, "general_chat_enabled", True)

    async def fail_bind(*_args, **_kwargs):
        raise OSError("bind failed")

    monkeypatch.setattr(asyncio, "start_unix_server", fail_bind, raising=False)

    async def check():
        async with serve_grants():
            assert not broker_available()

    asyncio.run(check())


def test_broker_starts_after_runtime_enable(monkeypatch, tmp_path):
    from app.general_access import broker_available

    monkeypatch.setenv("GENERAL_CHAT_GRANTS", str(tmp_path))
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(settings, "general_chat_enabled", False)

    class Server:
        def is_serving(self):
            return True

        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def bind(*_args, **_kwargs):
        return Server()

    monkeypatch.setattr(asyncio, "start_unix_server", bind, raising=False)

    async def check():
        async with serve_grants():
            assert not broker_available()
            settings.general_chat_enabled = True
            async with asyncio.timeout(3):
                while not broker_available():
                    await asyncio.sleep(0.05)

    asyncio.run(check())
