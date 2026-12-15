"""Regression checks for #1412 using isolated settings and no provider transport."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event, Lock

import httpx
import pytest
import test_b1243
from fastapi.exceptions import RequestValidationError
from starlette.requests import Request

from app.api.routes import settings as settings_routes
from app.api.routes.documents import validation_exception_handler
from app.lifespan import _load_persisted_settings
from app.services import llm_client
from app.services.ssrf import URLBlocked

editorial_settings = test_b1243.editorial_settings
settings_api = test_b1243.settings_api

_EDITORIAL_URL = "https://editorial.example.test/v1"
_NEW_URL = "https://new-editorial.example.test/v1"
_KEY = "fictional-editorial-test-token"


def test_explicit_url_even_when_matching_thinking_uses_its_own_key(editorial_settings):
    editorial_settings.chat_api_key = "fictional-thinking-test-token"
    editorial_settings.editorial_chat_url = editorial_settings.ollama_chat_url
    assert llm_client.create_editorial_client().api_key is None
    editorial_settings.editorial_api_key = _KEY
    assert llm_client.create_editorial_client().api_key == _KEY


def test_editorial_credential_origin_uses_the_transport_hostname():
    url = "https://bücher.example.test:8443/v1"
    transport_url = httpx.URL(url)
    assert settings_routes._editorial_origin(url) == (
        transport_url.scheme,
        transport_url.raw_host,
        transport_url.port,
    )
    assert settings_routes._same_editorial_origin(
        url, "https://xn--bcher-kva.example.test:8443/other"
    )
    assert not settings_routes._same_editorial_origin(
        url, "https://books.example.test:8443/v1"
    )


def test_editorial_credential_origin_uses_transport_parser_result(monkeypatch):
    endpoint = "https://editorial.example.test:8443/v1"
    parsed = httpx.URL("https://canonical.example.test:8443/v1")

    def parse_url(url):
        assert url == endpoint
        return parsed

    monkeypatch.setattr(settings_routes.httpx, "URL", parse_url)
    assert settings_routes._editorial_origin(endpoint) == ("https", parsed.raw_host, 8443)


def test_provider_change_requires_explicit_key_choice(settings_api):
    client, conn, _ = settings_api
    assert client.put(
        "/api/settings", json={"editorial_chat_url": _EDITORIAL_URL, "editorial_api_key": _KEY}
    ).status_code == 200
    same_origin = "https://EDITORIAL.example.test.:443/other/v1"
    assert client.put("/api/settings", json={"editorial_chat_url": same_origin}).status_code == 200
    assert client.put("/api/settings", json={"editorial_chat_url": _NEW_URL}).status_code == 422
    current = client.get("/api/settings").json()
    assert current["editorial_chat_url"] == same_origin
    assert current["editorial_api_key_set"] is True
    assert client.put("/api/settings", json={"editorial_chat_url": ""}).status_code == 200
    assert client.put("/api/settings", json={"editorial_chat_url": _NEW_URL}).status_code == 422
    assert test_b1243._kv(conn, "editorial_chat_url") == ""
    assert test_b1243._kv(conn, "editorial_api_key") == _KEY
    assert not conn.in_transaction
    saved = client.put(
        "/api/settings", json={"editorial_chat_url": _NEW_URL, "editorial_api_key": ""}
    )
    assert saved.status_code == 200
    assert saved.json()["editorial_api_key_set"] is False
    assert llm_client.create_editorial_client().api_key is None
    replaced = client.put(
        "/api/settings", json={"editorial_chat_url": _EDITORIAL_URL, "editorial_api_key": _KEY}
    )
    assert replaced.status_code == 200
    assert llm_client.create_editorial_client().api_key == _KEY


def test_replay_does_not_apply_key_when_persisted_url_is_rejected(
    editorial_settings, monkeypatch, tmp_path
):
    monkeypatch.setattr("app.lifespan.settings", editorial_settings)
    database = tmp_path / "settings.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany(
            "INSERT INTO settings_kv (key, value) VALUES (?, ?)",
            [("editorial_chat_url", json.dumps(_EDITORIAL_URL)),
             ("editorial_api_key", json.dumps(_KEY))],
        )
        conn.commit()

    def reject_stored_url(_url):
        raise URLBlocked("injected startup validation failure")

    monkeypatch.setattr("app.lifespan.assert_url_safe", reject_stored_url)
    _load_persisted_settings(str(database))
    assert editorial_settings.editorial_chat_url == ""
    assert editorial_settings.editorial_api_key == ""
    monkeypatch.setattr("app.lifespan.assert_url_safe", lambda _url: None)
    _load_persisted_settings(str(database))
    assert editorial_settings.editorial_chat_url == _EDITORIAL_URL
    assert editorial_settings.editorial_api_key == _KEY


@pytest.mark.asyncio
async def test_validation_omits_editorial_key_from_error_input():
    errors = [{
        "loc": ("body", "editorial_api_key"),
        "msg": "Invalid key",
        "type": "value_error",
        "input": _KEY,
    }]
    request = Request({"type": "http", "path": "/api/settings"})
    response = await validation_exception_handler(request, RequestValidationError(errors))
    assert response.status_code == 422
    assert _KEY.encode() not in response.body
    assert "input" not in json.loads(response.body)["detail"][0]


def test_factory_waits_for_consistent_live_settings(editorial_settings, monkeypatch):
    writer_entered, reader_waiting, publish = Event(), Event(), Event()
    native_lock = Lock()
    writing = Event()
    assign = type(editorial_settings).__setattr__

    def check_publication(instance, field, value):
        if instance is editorial_settings and field in {"editorial_chat_url", "editorial_api_key"}:
            assert writing.is_set()
        assign(instance, field, value)

    monkeypatch.setattr(type(editorial_settings), "__setattr__", check_publication)

    class WriterLock:
        def __enter__(self):
            assert native_lock.acquire(timeout=5)
            writer_entered.set()
            assert publish.wait(timeout=5)
            writing.set()

        def __exit__(self, *_error):
            writing.clear()
            native_lock.release()

    class ReaderLock:
        def __enter__(self):
            reader_waiting.set()
            assert native_lock.acquire(timeout=5)

        def __exit__(self, *_error):
            native_lock.release()

    assert settings_routes.settings_publication_lock is llm_client.settings_publication_lock
    monkeypatch.setattr(settings_routes, "settings_publication_lock", WriterLock())
    monkeypatch.setattr(llm_client, "settings_publication_lock", ReaderLock())
    with ThreadPoolExecutor(max_workers=2) as workers:
        writer = workers.submit(
            settings_routes._apply_validated_settings,
            {"editorial_chat_url": _EDITORIAL_URL, "editorial_api_key": _KEY},
        )
        try:
            assert writer_entered.wait(timeout=5)
            reader = workers.submit(llm_client.create_editorial_client)
            assert reader_waiting.wait(timeout=5)
            assert not reader.done()
        finally:
            publish.set()
        writer.result(timeout=5)
        client = reader.result(timeout=5)
    assert (client.base_url, client.api_key) == (_EDITORIAL_URL, _KEY)



@pytest.mark.parametrize(
    ("stored", "expected_url", "expected_key"),
    [
        ({"editorial_chat_url": _NEW_URL}, _NEW_URL, ""),
        ({"editorial_chat_url": "https://EDITORIAL.example.test.:443/changed"},
         "https://EDITORIAL.example.test.:443/changed", _KEY),
        ({"editorial_api_key": "fictional-unpaired-key"}, _EDITORIAL_URL, _KEY),
    ],
)
def test_restart_keeps_environment_key_at_its_configured_origin(
    settings_api, editorial_settings, monkeypatch, tmp_path, stored, expected_url, expected_key
):
    _, conn, _ = settings_api
    editorial_settings.editorial_chat_url = _EDITORIAL_URL
    editorial_settings.editorial_api_key = _KEY
    monkeypatch.setattr("app.lifespan.settings", editorial_settings)
    monkeypatch.setattr("app.lifespan.assert_url_safe", lambda _url: None)
    conn.executemany(
        "INSERT INTO settings_kv (key, value) VALUES (?, ?)",
        [(field, json.dumps(value)) for field, value in stored.items()],
    )
    conn.commit()
    path = tmp_path / "startup.db"
    with closing(sqlite3.connect(path)) as snapshot:
        conn.backup(snapshot)
    _load_persisted_settings(str(path))
    assert editorial_settings.editorial_chat_url == expected_url
    assert editorial_settings.editorial_api_key == expected_key


@pytest.mark.parametrize("endpoint_update", [{}, {"editorial_chat_url": ""}])
def test_key_requires_an_explicit_editorial_endpoint(settings_api, editorial_settings, endpoint_update):
    client, conn, _ = settings_api
    assert not editorial_settings.editorial_chat_url

    response = client.put("/api/settings", json={"editorial_api_key": _KEY, **endpoint_update})
    assert response.status_code == 422
    assert conn.execute("SELECT key FROM settings_kv").fetchall() == []
    assert not conn.in_transaction
    assert not editorial_settings.editorial_api_key

    assert client.put("/api/settings", json={"editorial_chat_url": _EDITORIAL_URL}).status_code == 200
    assert client.put("/api/settings", json={"editorial_api_key": _KEY}).status_code == 200
    assert test_b1243._kv(conn, "editorial_api_key") == _KEY


def test_key_only_save_pins_restart_endpoint(
    settings_api, editorial_settings, monkeypatch, tmp_path
):
    client, conn, _ = settings_api
    editorial_settings.editorial_chat_url = _EDITORIAL_URL
    assert client.put("/api/settings", json={"editorial_api_key": _KEY}).status_code == 200
    assert test_b1243._kv(conn, "editorial_chat_url") == _EDITORIAL_URL
    path = tmp_path / "startup.db"
    with closing(sqlite3.connect(path)) as snapshot:
        conn.backup(snapshot)
    editorial_settings.editorial_chat_url = _NEW_URL
    editorial_settings.editorial_api_key = ""
    monkeypatch.setattr("app.lifespan.settings", editorial_settings)
    monkeypatch.setattr("app.lifespan.assert_url_safe", lambda _url: None)
    _load_persisted_settings(str(path))
    assert editorial_settings.editorial_chat_url == _EDITORIAL_URL
    assert editorial_settings.editorial_api_key == _KEY


def test_key_only_save_rejects_stale_worker_origin(settings_api, editorial_settings):
    client, conn, _ = settings_api
    assert client.put("/api/settings", json={"editorial_chat_url": _NEW_URL}).status_code == 200
    editorial_settings.editorial_chat_url = _EDITORIAL_URL
    response = client.put("/api/settings", json={"editorial_api_key": _KEY})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "Reload settings and verify the saved endpoint" in detail
    assert "restart the stale worker" in detail
    assert test_b1243._kv(conn, "editorial_chat_url") == _NEW_URL
    assert conn.execute(
        "SELECT value FROM settings_kv WHERE key = 'editorial_api_key'"
    ).fetchone() is None
    assert not conn.in_transaction

    # A restarted worker reads the saved endpoint before handling the retry.
    editorial_settings.editorial_chat_url = _NEW_URL
    assert client.put("/api/settings", json={"editorial_api_key": _KEY}).status_code == 200
    assert test_b1243._kv(conn, "editorial_api_key") == _KEY
