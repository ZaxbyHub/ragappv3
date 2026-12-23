"""Exercise Meridian's real model factories with an in-memory provider."""

import asyncio
import hashlib
import json
import logging
from contextlib import aclosing
from unittest.mock import AsyncMock

import httpx
import pytest

from app import general_access, general_inference
from app.services import llm_client

MESSAGES = [{"role": "user", "content": "synthetic general chat prompt"}]


@pytest.fixture
def provider(monkeypatch):
    from app.services import ssrf_transport

    calls = []
    cfg = llm_client.settings
    monkeypatch.setattr(general_inference, "settings", cfg)
    for key, value in {
        "llm_topology": "split",
        "default_chat_mode": "instant",
        "ollama_chat_url": "http://thinking.invalid",
        "chat_model": "synthetic-model",
        "chat_api_key": "synthetic-thinking",
        "instant_chat_url": "http://instant.invalid",
        "instant_chat_model": "fast-model",
        "instant_api_key": "synthetic-instant",
    }.items():
        monkeypatch.setattr(cfg, key, value)
    monkeypatch.setattr(llm_client, "assert_url_safe", lambda *args: None)
    monkeypatch.setattr(llm_client, "authorize_request_url", AsyncMock())

    def respond(request):
        body = json.loads(request.content)
        calls.append((request.url.host, request.headers.get("authorization"), body))
        if body["messages"][0]["content"] == "provider error":
            return httpx.Response(400, text="synthetic echoed private content")
        if not body["stream"]:
            return httpx.Response(200, json={"choices": [
                {"message": {"content": "Research: no"}, "finish_reason": "stop"}
            ]})
        events = [{"reasoning_content": "hidden"}, {"content": "one "}, {"content": "two"}]
        data = "".join("data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"
                       for delta in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=data + "data: [DONE]\n\n")

    monkeypatch.setattr(ssrf_transport, "SSRFSafeTransport",
                        lambda **kwargs: httpx.MockTransport(respond))
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["plan", "answer"])
async def test_provider_errors_do_not_log_chat_content(provider, caplog, op):
    caplog.set_level(logging.DEBUG, logger="app.services.llm_client")
    request = {"model": "Thinking", "op": op,
               "messages": [{"role": "user", "content": "provider error"}]}
    with pytest.raises(llm_client.LLMError):
        await general_inference._generate(request, None, b"")
    assert len(provider) == 1
    assert "synthetic echoed private content" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Linux container sockets")
async def test_live_grant_to_existing_model_clients(tmp_path, monkeypatch, provider):
    from app.config import settings
    from app.services import admission
    from general_chat import inference_client, main
    from general_chat.config import settings as chat_settings

    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_GRANTS", str(tmp_path))
    monkeypatch.setattr(chat_settings, "grant_dir", tmp_path)
    monkeypatch.setattr(chat_settings, "data_dir", tmp_path / "conversations")
    monkeypatch.setattr(admission, "_controller", None)
    monkeypatch.setattr(settings, "general_chat_enabled", True)
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(general_access, "_grants", {})
    monkeypatch.setattr(general_access, "_user_generations", {})
    monkeypatch.setattr(general_access, "_generation", 0)
    monkeypatch.setattr(general_access, "_last_global_revoke", 0)
    async with general_access.serve_grants():
        assert (tmp_path / "inference.sock").stat().st_mode & 0o777 == 0o600
        assert await inference_client.list_embedded_models() == ["Instant", "Thinking"]
        assert provider == []
        token = general_access.issue(77, "", general_access.generation())
        digest = hashlib.sha256(token.encode()).hexdigest()
        plan = await inference_client.embedded_plan(
            digest=digest, model="Thinking", messages=MESSAGES,
        )
        assert plan == "Research: no"
        async with aclosing(inference_client.stream_embedded_answer(
            digest=digest, model="Instant", messages=MESSAGES,
        )) as stream:
            assert "".join([text async for text in stream]) == "one two"
        assert [(host, auth, body["model"]) for host, auth, body in provider] == [
            ("thinking.invalid", "Bearer synthetic-thinking", "synthetic-model"),
            ("instant.invalid", "Bearer synthetic-instant", "fast-model"),
        ]
        for _, _, body in provider:
            assert body["messages"] == MESSAGES
            assert "tools" not in body
            assert token not in str(body) and digest not in str(body)
        monkeypatch.setattr(llm_client.settings, "llm_topology", "unified")
        monkeypatch.setattr(llm_client.settings, "chat_model", "replacement-model")
        await inference_client.embedded_plan(digest=digest, model="Instant", messages=MESSAGES)
        assert provider[-1][:2] == ("thinking.invalid", "Bearer synthetic-thinking")
        assert provider[-1][2]["model"] == "replacement-model"
        # Drive the actual HTTP dependency, planner, answer generator and
        # store. No provider URLs or credentials are configured on the child.
        monkeypatch.setattr(chat_settings, "model_url", "")
        monkeypatch.setattr(chat_settings, "models", ())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://chat",
            headers={"Authorization": f"Bearer {token}"},
        ) as api:
            config = await api.get("/api/general/config")
            assert config.json()["models"] == ["Instant", "Thinking"]
            assert "synthetic-thinking" not in config.text and ".invalid" not in config.text
            thread = await api.post("/api/general/threads", json={})
            path = "/api/general/threads/" + thread.json()["id"]
            payload = {"model": "Thinking", "message": "Tell me a story", "mode": "deep"}
            plan_response = await api.post(path + "/plan", json=payload)
            assert plan_response.json() == {"plan": "Research: no"}
            turn = await api.post(path + "/turn", json={**payload, "mode": "off"})
            events = [json.loads(line) for line in turn.iter_lines()]
            assert events[-1]["type"] == "done"
            assert "".join(e["text"] for e in events if e["type"] == "delta") == "one two"
            assert len(provider) == 5
            general_access.revoke(77)
            denied = await api.post(path + "/turn", json=payload)
            assert denied.status_code == 401 and len(provider) == 5
    assert not (tmp_path / "inference.sock").exists()
    assert not (tmp_path / "grants.sock").exists()
