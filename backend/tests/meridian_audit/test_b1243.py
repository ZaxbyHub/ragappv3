"""Acceptance tests for Editorial's write-only settings (#1412)."""

import json
import sqlite3
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import settings as settings_routes
from app.services import llm_client

_THINKING_URL = "https://thinking.example.test/v1"
_EDITORIAL_URL = "https://editorial.example.test/v1"
_EDITORIAL_KEY = "fictional-editorial-test-token"


@pytest.fixture
def editorial_settings(monkeypatch):
    configured = settings_routes.settings.model_copy(
        update={
            "ollama_chat_url": _THINKING_URL,
            "chat_model": "thinking-model",
            "chat_api_key": "",
            "editorial_chat_url": "",
            "editorial_chat_model": "",
            "wiki_llm_curator_enabled": False,
        }
    )
    monkeypatch.setattr(settings_routes, "settings", configured)
    monkeypatch.setattr(llm_client, "settings", configured)
    monkeypatch.setattr(llm_client, "assert_url_safe", lambda _url: None)
    return configured


@pytest.fixture
def settings_api(editorial_settings, monkeypatch):
    app = FastAPI()
    app.state.limiter = settings_routes.limiter
    app.include_router(settings_routes.router, prefix="/api")
    user = {"id": 1, "role": "admin", "is_active": 1}
    app.dependency_overrides[settings_routes.get_current_active_user] = lambda: user
    app.dependency_overrides[settings_routes.csrf_protect] = lambda: "test-token"
    monkeypatch.setattr(settings_routes, "assert_url_safe", lambda _url: None)
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as conn:
        conn.execute(
            "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
        )
        app.dependency_overrides[settings_routes.get_db] = lambda: conn
        with TestClient(app) as client:
            yield client, conn, user


def test_b1243_ac01(editorial_settings, monkeypatch):
    # Validate positive selection of an explicitly configured Editorial
    # credential without starting an HTTP client or connecting to a provider.
    configured = editorial_settings.model_copy(
        update={
            "editorial_chat_url": _EDITORIAL_URL,
            "editorial_chat_model": "editorial-model",
            "editorial_api_key": _EDITORIAL_KEY,
        }
    )
    monkeypatch.setattr(llm_client, "settings", configured)

    editorial = llm_client.create_editorial_client()
    thinking = llm_client.create_thinking_client()
    assert (editorial.base_url, editorial.model) == (_EDITORIAL_URL, "editorial-model")
    assert (thinking.base_url, thinking.model, thinking.api_key) == (
        _THINKING_URL,
        "thinking-model",
        None,
    )
    assert editorial.api_key == _EDITORIAL_KEY


def _kv(conn, key):
    row = conn.execute("SELECT value FROM settings_kv WHERE key = ?", (key,)).fetchone()
    assert row is not None, key
    return json.loads(row[0])


def test_b1243_ac02(settings_api, editorial_settings):
    client, conn, user = settings_api
    saved = client.put(
        "/api/settings",
        json={
            "editorial_chat_url": _EDITORIAL_URL,
            "editorial_chat_model": "editorial-model",
            "editorial_api_key": _EDITORIAL_KEY,
        },
    )
    assert saved.status_code == 200
    assert _EDITORIAL_KEY not in saved.text
    assert saved.json()["editorial_api_key"] == ""
    assert saved.json()["editorial_api_key_set"] is True
    assert _kv(conn, "editorial_api_key") == _EDITORIAL_KEY
    assert llm_client.create_editorial_client().api_key == _EDITORIAL_KEY

    user["role"] = "member"
    member = client.get("/api/settings")
    assert member.status_code == 200
    assert member.json()["editorial_api_key"] == ""
    assert member.json()["editorial_api_key_set"] is False
    assert "editorial_api_key" not in member.json()["effective_sources"]
    user["role"] = "admin"

    cleared = client.put("/api/settings", json={"editorial_api_key": ""})
    assert cleared.status_code == 200
    assert cleared.json()["editorial_api_key_set"] is False
    assert _kv(conn, "editorial_api_key") == ""
    assert llm_client.create_editorial_client().api_key is None

    editorial_settings.chat_api_key = "fictional-shared-test-token"
    use_shared = client.put("/api/settings", json={"editorial_chat_url": ""})
    assert use_shared.status_code == 200
    assert llm_client.create_editorial_client().api_key == editorial_settings.chat_api_key


def test_b1243_ac03(settings_api, monkeypatch):
    client, conn, user = settings_api
    prior = {
        "editorial_chat_url": _EDITORIAL_URL,
        "editorial_chat_model": "editorial-model",
    }
    saved = client.put("/api/settings", json=prior)
    assert saved.status_code == 200
    admin = client.get("/api/settings").json()
    for key, value in prior.items():
        assert admin[key] == value
        assert admin["effective_sources"][key] == "kv"

    user["role"] = "member"
    member = client.get("/api/settings").json()
    for key in prior:
        assert member[key] == ""
        assert key not in member["effective_sources"]

    def reject_candidate(_url):
        raise settings_routes.URLBlocked("injected setup failure")

    user["role"] = "admin"
    monkeypatch.setattr(settings_routes, "assert_url_safe", reject_candidate)
    rejected = client.put(
        "/api/settings",
        json={
            "editorial_chat_url": "https://replacement.example.test/v1",
            "editorial_chat_model": "replacement-model",
        },
    )
    assert rejected.status_code == 422
    current = client.get("/api/settings").json()
    for key, value in prior.items():
        assert current[key] == _kv(conn, key) == value
