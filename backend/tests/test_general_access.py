"""Exercise live grant checks over the deployment socket where supported."""
import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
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


def test_owner_pause_fences_overlapping_launches_without_blocking_other_users():
    import hashlib

    from app.general_access import issue, pause_owner

    revoke()
    try:
        before = generation()
        existing = issue(401, "", before)
        digest = hashlib.sha256(existing.encode()).digest()
        assert resolve_grant(digest) is not None
        with pause_owner(401):
            during = generation()
            assert issue(401, "", during) is None
            assert resolve_grant(digest) is None
            assert issue(402, "", during) is not None
            with pause_owner(401):
                assert issue(401, "", generation()) is None
            assert issue(401, "", generation()) is None
        assert resolve_grant(digest) is not None
        assert issue(401, "", before) is None
        assert issue(401, "", during) is None
        assert issue(401, "", generation()) is not None
    finally:
        revoke()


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


def test_private_socket_keeps_ownership_separate_from_server(monkeypatch, tmp_path):
    from app import general_inference

    closed = []
    removed = []

    class RestrictedServer:
        __slots__ = ()

        def close(self):
            closed.append("close")

        async def wait_closed(self):
            closed.append("wait_closed")

    class FakePath:
        def __fspath__(self):
            return str(tmp_path / "restricted.sock")

        def stat(self):
            return SimpleNamespace(st_dev=7, st_ino=11)

        def lstat(self):
            return self.stat()

        def unlink(self):
            removed.append(True)

    path = FakePath()
    expected_path = path
    server = RestrictedServer()

    async def start_restricted_server(handler, *, path, limit):
        assert path is expected_path
        assert limit == 128
        return server

    monkeypatch.setattr(
        general_inference.asyncio,
        "start_unix_server",
        start_restricted_server,
        raising=False,
    )
    monkeypatch.setattr(general_inference.os, "chmod", lambda path, mode: None)

    async def exercise():
        private_socket = await general_inference.start_private_socket(
            path, lambda reader, writer: None, 128
        )
        assert private_socket.server is server
        assert private_socket.socket_identity == (7, 11)
        await general_inference.stop_private_socket(private_socket, path)

    asyncio.run(exercise())
    assert closed == ["close", "wait_closed"]
    assert removed == [True]


def test_private_socket_starts_and_stops_under_uvloop(tmp_path):
    uvloop = pytest.importorskip("uvloop")
    from app import general_inference

    path = tmp_path / "private.sock"

    async def unused_handler(reader, writer):
        return None

    async def exercise():
        private_socket = await general_inference.start_private_socket(
            path, unused_handler, 128
        )
        try:
            assert path.is_socket()
        finally:
            await general_inference.stop_private_socket(private_socket, path)
        assert not path.exists()

    loop = uvloop.new_event_loop()
    try:
        loop.run_until_complete(exercise())
    finally:
        loop.close()


def bearer(token):
    return Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})


def launch(response, epoch, user, csrf):
    request = Request({"type": "http", "headers": []})
    with closing(_identity_database(user["id"])) as db:
        return asyncio.run(launch_route(response, request, epoch, user, csrf, db))


def _identity_database(user_id, *, without_unixepoch=False):
    from app.models.database import (
        _GENERAL_IDENTITY_DDL,
        migrate_add_general_chat_identities,
    )

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    if without_unixepoch:
        # Exercise both installation and identity lookup without SQLite 3.38's shortcut.
        conn.create_function("unixepoch", -1, None)
    conn.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE users(id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                           is_active INTEGER DEFAULT 1);
    """)
    conn.execute("INSERT INTO users (id) VALUES (?)", (user_id,))
    conn.executescript(_GENERAL_IDENTITY_DDL)
    migrate_add_general_chat_identities(conn)
    return conn


def test_isolated_grant_scope_and_revocation(deployment):
    response = Response()
    grant = launch(response, generation(), {"id": 42}, "csrf")
    assert response.headers["cache-control"] == "no-store"
    assert set(grant) == {"origin", "token"}
    request = bearer(grant["token"])
    # Durable chat grants bind to an installation and a user incarnation.
    subject = current_user(request)
    assert len(subject) == 65 and subject[32] == "."
    assert request.state.legacy_identity[0] == "42"
    assert request.state.donsetch_url == ENDPOINT
    revoke(99)
    assert current_user(request) == subject
    revoke(42)
    with pytest.raises(HTTPException) as expired:
        current_user(request)
    assert expired.value.status_code == 401


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Linux grant socket")
def test_config_reports_remaining_time_across_reload_without_extending_grant(deployment, monkeypatch):
    from app import general_access
    from general_chat import main

    instant = 10_000.0
    monkeypatch.setattr(general_access, "time", SimpleNamespace(monotonic=lambda: instant))
    monkeypatch.setattr(main, "embedded", lambda: False)
    monkeypatch.setattr(main, "_store", lambda: None)
    monkeypatch.setattr(main, "web_preference", lambda *args: False)
    token = general_access.issue(42, "", generation())
    assert token
    for elapsed in (0, 1499, 1500, 1799):
        instant = 10_000.0 + elapsed
        request = bearer(token)
        owner = current_user(request)
        result = asyncio.run(main.get_config(request, owner))
        assert result["grant_expires_in_seconds"] == 1800 - elapsed
        assert token not in json.dumps(result)
    instant = 11_800.0
    with pytest.raises(HTTPException) as expired:
        current_user(bearer(token))
    assert expired.value.status_code == 401


def test_legacy_grant_has_no_invented_expiry(deployment, monkeypatch):
    monkeypatch.setattr(auth, "read_grant", lambda digest: ["42", ENDPOINT])
    request = bearer("a" * 43)
    assert current_user(request) == "42"
    assert not hasattr(request.state, "grant_remaining")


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


def test_donsetch_key_validation_is_embedded_write_only_and_url_bound(
    deployment, monkeypatch
):
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    with pytest.raises(ValueError):
        SettingsUpdate(donsetch_api_key="bearer-token")
    update = SettingsUpdate(donsetch_url=ENDPOINT, donsetch_api_key="a" * 2048)
    assert update.donsetch_api_key == "a" * 2048
    assert "a" * 128 not in repr(update)
    for invalid_key in (
        "token with spaces",
        'token"quote',
        "token\\backslash",
        "token\twith-tab",
        "nonascii-\u00e9",
        "x" * 2049,
    ):
        with pytest.raises(ValueError):
            SettingsUpdate(donsetch_url=ENDPOINT, donsetch_api_key=invalid_key)

    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "0")
    with pytest.raises(ValueError):
        SettingsUpdate(donsetch_url=ENDPOINT, donsetch_api_key="bearer-token")


def test_donsetch_key_redaction_keeps_presence_admin_only(deployment, monkeypatch):
    from app.api.routes.settings import (
        SettingsResponse,
        _build_settings_dict,
        _redact_infra_for_non_admin,
    )

    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setattr(settings, "donsetch_api_key", "private-bearer")
    admin = _redact_infra_for_non_admin(_build_settings_dict(), "admin")
    assert admin["donsetch_api_key"] == ""
    assert admin["donsetch_api_key_set"] is True
    assert admin["general_chat_embedded"] is True
    SettingsResponse.model_validate(admin)

    member = _redact_infra_for_non_admin(admin, "member")
    assert member["donsetch_url"] == ""
    assert member["donsetch_api_key"] == ""
    assert member["donsetch_api_key_set"] is False
    assert member["general_chat_embedded"] is False
    SettingsResponse.model_validate(member)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("donsetch_api_key", "private-bearer-value"),
        ("donsetch_url", "https://user:password@research.example.org/mcp"),
    ],
)
def test_settings_validation_errors_do_not_echo_donsetch_secrets(field, value):
    from app.api.routes.documents import validation_exception_handler

    request = Request(
        {"type": "http", "method": "PUT", "path": "/api/settings", "headers": []}
    )
    error = RequestValidationError(
        [
            {
                "loc": ("body", field),
                "msg": "Invalid value",
                "type": "value_error",
                "input": value,
            }
        ]
    )
    response = asyncio.run(validation_exception_handler(request, error))
    assert value.encode() not in response.body


def test_donsetch_endpoint_rotation_clears_key_and_revokes_grants(
    deployment, monkeypatch
):
    from app import general_access
    from app.api.routes.settings import (
        SettingsUpdate,
        _apply_validated_settings,
        _persist_settings,
        _validate_settings_update,
    )

    next_endpoint = "https://next-research.example.org/mcp"
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", f"{ENDPOINT},{next_endpoint}")
    monkeypatch.setattr(settings, "donsetch_api_key", "old-bearer")
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO settings_kv (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
        [
            ("donsetch_url", json.dumps(ENDPOINT)),
            ("donsetch_api_key", json.dumps("old-bearer")),
            ("donsetch_api_key_url", json.dumps(ENDPOINT)),
        ],
    )
    update = SettingsUpdate(donsetch_url=next_endpoint)
    values = _persist_settings(conn, update, _validate_settings_update(update))

    assert values["donsetch_api_key"] == ""
    assert json.loads(
        conn.execute(
            "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key'"
        ).fetchone()[0]
    ) == ""
    assert json.loads(
        conn.execute(
            "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key_url'"
        ).fetchone()[0]
    ) == ""

    revoked = []
    monkeypatch.setattr(general_access, "revoke", lambda: revoked.append(True))
    _apply_validated_settings(values)
    assert settings.donsetch_url == next_endpoint
    assert settings.donsetch_api_key == ""
    assert revoked == [True]
    conn.close()


def test_explicit_donsetch_key_clear_persists_and_revokes_grants(
    deployment, monkeypatch
):
    from app import general_access
    from app.api.routes.settings import (
        SettingsUpdate,
        _apply_validated_settings,
        _persist_settings,
        _validate_settings_update,
    )

    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setattr(settings, "donsetch_api_key", "old-bearer")
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO settings_kv (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
        [
            ("donsetch_url", json.dumps(ENDPOINT)),
            ("donsetch_api_key", json.dumps("old-bearer")),
            ("donsetch_api_key_url", json.dumps(ENDPOINT)),
        ],
    )
    update = SettingsUpdate(donsetch_url=ENDPOINT, donsetch_api_key="")
    values = _persist_settings(conn, update, _validate_settings_update(update))
    assert json.loads(
        conn.execute(
            "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key'"
        ).fetchone()[0]
    ) == ""
    assert json.loads(
        conn.execute(
            "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key_url'"
        ).fetchone()[0]
    ) == ""

    revoked = []
    monkeypatch.setattr(general_access, "revoke", lambda: revoked.append(True))
    _apply_validated_settings(values)
    assert settings.donsetch_api_key == ""
    assert revoked == [True]
    conn.close()


def test_donsetch_key_persists_with_exact_endpoint_and_restores_on_startup(
    deployment, monkeypatch, tmp_path
):
    from app import lifespan
    from app.api.routes.settings import (
        SettingsUpdate,
        _persist_settings,
        _validate_settings_update,
    )

    next_endpoint = "https://next-research.example.org/mcp"
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", f"{ENDPOINT},{next_endpoint}")
    conn = sqlite3.connect(tmp_path / "settings.sqlite")
    conn.execute(
        "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
    )
    update = SettingsUpdate(
        donsetch_url=next_endpoint,
        donsetch_api_key="replacement-bearer",
    )
    _persist_settings(conn, update, _validate_settings_update(update))
    assert json.loads(
        conn.execute(
            "SELECT value FROM settings_kv WHERE key = 'donsetch_url'"
        ).fetchone()[0]
    ) == next_endpoint
    assert json.loads(
        conn.execute(
            "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key'"
        ).fetchone()[0]
    ) == "replacement-bearer"
    assert json.loads(
        conn.execute(
            "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key_url'"
        ).fetchone()[0]
    ) == next_endpoint
    conn.commit()
    conn.close()

    startup_settings = settings.model_copy(deep=True)
    startup_settings.donsetch_url = ENDPOINT
    startup_settings.donsetch_api_key = "stale-environment-key"
    monkeypatch.setattr(lifespan, "settings", startup_settings)
    lifespan._load_persisted_settings(str(tmp_path / "settings.sqlite"))
    assert startup_settings.donsetch_url == next_endpoint
    assert startup_settings.donsetch_api_key == "replacement-bearer"


def test_startup_clears_key_bound_to_previous_donsetch_url(
    deployment, monkeypatch, tmp_path
):
    from app import lifespan

    next_endpoint = "https://next-research.example.org/mcp"
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", f"{ENDPOINT},{next_endpoint}")
    startup_settings = settings.model_copy(deep=True)
    startup_settings.donsetch_url = ENDPOINT
    startup_settings.donsetch_api_key = "environment-bearer"
    monkeypatch.setattr(lifespan, "settings", startup_settings)
    db_path = tmp_path / "rotated-settings.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO settings_kv (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
        [
            ("donsetch_url", json.dumps(next_endpoint)),
            ("donsetch_api_key", json.dumps("old-bearer")),
            ("donsetch_api_key_url", json.dumps(ENDPOINT)),
        ],
    )
    conn.commit()
    conn.close()

    lifespan._load_persisted_settings(str(db_path))
    assert startup_settings.donsetch_url == next_endpoint
    assert startup_settings.donsetch_api_key == ""
    conn = sqlite3.connect(db_path)
    try:
        assert json.loads(
            conn.execute(
                "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key'"
            ).fetchone()[0]
        ) == "old-bearer"
        assert json.loads(
            conn.execute(
                "SELECT value FROM settings_kv WHERE key = 'donsetch_api_key_url'"
            ).fetchone()[0]
        ) == ENDPOINT
    finally:
        conn.close()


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
    with closing(_identity_database(42)) as db, TestClient(app) as client:
        app.dependency_overrides[get_db] = lambda: db
        result = client.post("/general-chat/launch")
    assert result.status_code == 409
    assert "token" not in result.json()


def test_durable_owner_binding_is_stable_and_never_recovers_a_reused_id():
    from app.general_access import chat_identity
    from app.models.database import migrate_add_general_chat_identities

    with closing(_identity_database(42, without_unixepoch=True)) as db, closing(_identity_database(42)) as other:
        original = chat_identity(db, 42)
        assert original.legacy_since is not None
        assert isinstance(original.legacy_since, int)
        assert db.execute("SELECT typeof(installed_at) FROM general_chat_installation").fetchone() == ("integer",)
        assert chat_identity(other, 42).owner != original.owner
        migrate_add_general_chat_identities(db)
        assert chat_identity(db, 42) == original
        db.execute("DELETE FROM users WHERE id=42")
        assert chat_identity(db, 42) is None
        db.execute("INSERT INTO users (id) VALUES (42)")
        db.commit()
        migrate_add_general_chat_identities(db)
        new = chat_identity(db, 42)
        assert new.owner != original.owner
        assert new.legacy_since is None
        db.execute("UPDATE users SET is_active=0")
        assert chat_identity(db, 42) is None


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
