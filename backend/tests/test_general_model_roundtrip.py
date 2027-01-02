"""Exercise Meridian's real model factories with an in-memory provider."""

import asyncio
import hashlib
import json
import logging
from contextlib import aclosing
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app import general_access, general_inference
from app.services import llm_client
from general_chat.claims import PUBLIC_CLAIMS_FORMAT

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
        if body["stream"] and any("long-segment fixture" in m["content"] for m in body["messages"]):
            continued = body["messages"][-1]["content"].startswith("Continue exactly")
            choice = {
                "delta": {"content": "and the conclusion." if continued else "An introductory sentence "},
                "finish_reason": "stop" if continued else "length",
            }
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                text="data: " + json.dumps({"choices": [choice]}) + "\n\ndata: [DONE]\n\n",
            )
        if any("When did Webb launch?" in item["content"] for item in body["messages"]):
            if not body["stream"]:
                starved = body["max_tokens"] < 1024
                return httpx.Response(200, json={"choices": [{
                    "message": {"content": "" if starved else "Research: yes\n- Webb first image release NASA"},
                    "finish_reason": "length" if starved else "stop",
                }]})
            starved = body["max_tokens"] <= 2048
            content = (
                json.dumps({"claims": [{"text": "Carina Nebula", "source_ids": [1]}]})
                if body.get("response_format") == PUBLIC_CLAIMS_FORMAT
                else "Carina Nebula [1]."
            )
            choice = {
                "delta": {"reasoning_content": "hidden"} if starved else {"content": content},
                "finish_reason": "length" if starved else "stop",
            }
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text="data: " + json.dumps({"choices": [choice]}) + "\n\ndata: [DONE]\n\n")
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
@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Linux container sockets")
async def test_length_continuation_through_real_inference_contract(tmp_path, monkeypatch, provider):
    from app.config import settings
    from app.services import admission
    from general_chat import engine
    from general_chat.config import settings as chat_settings

    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_GRANTS", str(tmp_path))
    monkeypatch.setattr(chat_settings, "grant_dir", tmp_path)
    monkeypatch.setattr(admission, "_controller", None)
    monkeypatch.setattr(settings, "general_chat_enabled", True)
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(llm_client.settings, "thinking_max_tokens", 100)
    monkeypatch.setattr(general_access, "_grants", {})
    monkeypatch.setattr(general_access, "_user_generations", {})
    monkeypatch.setattr(general_access, "_generation", 0)
    monkeypatch.setattr(general_access, "_last_global_revoke", 0)
    async with general_access.serve_grants():
        token = general_access.issue(77, "", general_access.generation())
        digest = hashlib.sha256(token.encode()).hexdigest()
        events = [event async for event in engine.run_turn(
            message="long-segment fixture", history=[], files=[], mode="off",
            model="Thinking", model_url="", donsetch_url="", grant_digest=digest,
        )]
    text = "".join(event["text"] for event in events if event["type"] == "delta")
    assert text == "An introductory sentence and the conclusion."
    assert len(provider) == 2
    assert all(body["max_tokens"] == 100 for _, _, body in provider)
    assert provider[1][2]["messages"][-2]["content"] == "An introductory sentence "
    assert not any(event["type"] == "incomplete" for event in events)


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


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Linux container sockets")
@pytest.mark.parametrize("model", ["Thinking", "Instant"])
async def test_auto_followup_with_history_file_and_reasoning_budget(tmp_path, monkeypatch, provider, model, caplog):
    from app.config import settings
    from app.services import admission
    from general_chat import engine, main
    from general_chat.config import settings as chat_settings

    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_GRANTS", str(tmp_path))
    monkeypatch.setattr(chat_settings, "grant_dir", tmp_path)
    monkeypatch.setattr(chat_settings, "data_dir", tmp_path / "conversations")
    monkeypatch.setattr(admission, "_controller", None)
    monkeypatch.setattr(settings, "general_chat_enabled", True)
    monkeypatch.setattr(settings, "users_enabled", True)
    monkeypatch.setattr(llm_client.settings, "thinking_max_tokens", 32768)
    monkeypatch.setattr(llm_client.settings, "instant_max_tokens", 4096)
    for name in ("_grants", "_user_generations"):
        monkeypatch.setattr(general_access, name, {})
    for name in ("_generation", "_last_global_revoke", "_research_revision"):
        monkeypatch.setattr(general_access, name, getattr(general_access, name))
    revision = general_access.research_revision()
    public = []

    async def research(**kwargs):
        public.append(kwargs)
        page = engine.FetchedPage("NASA", "https://science.nasa.gov/", "Carina Nebula")
        for query in kwargs["queries"]:
            yield {"type": "query", "text": query}
        yield {"type": "source", "id": 1, "title": page.title, "url": page.url, "_page": page}

    monkeypatch.setattr(engine, "run_public_research", research)
    caplog.set_level(logging.INFO, logger="app.general_inference")
    async with general_access.serve_grants():
        token = general_access.issue(77, revision, general_access.generation())
        store = main._store()
        thread = store.create_thread("77")["id"]
        assert store.append_message("77", thread, "user", "When did Webb launch?")
        assert store.append_message("77", thread, "assistant", "It launched in 2021.")
        assert store.add_file("77", thread, "mission.txt", "Webb fixture\nPrivate label: PRIVATE_CANARY", max_files=1)
        path = "/api/general/threads/" + thread
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://chat",
            headers={"Authorization": f"Bearer {token}"},
        ) as api:
            turn = await api.post(path + "/turn", json={
                "model": model, "message": "Verify the first image release and a subject.", "mode": "auto",
            })
            events = [json.loads(line) for line in turn.iter_lines()]
            assert events[-1] == {"type": "done"}
            saved = (await api.get(path)).json()["messages"][-1]
            assert saved["content"] == "Carina Nebula [1]."
            assert saved["sources"][0]["title"] == "NASA"
    assert len(public) == 1
    cutoff = public[0]["as_of"]
    assert datetime.fromisoformat(cutoff).utcoffset() == timedelta(0)
    assert public == [
        {
            "donsetch_url": revision,
            "as_of": cutoff,
            "freshness_required": False,
            "allow_scheduled": True,
            "queries": [
                "Webb first image release NASA",
                "Webb first image release NASA official primary source",
            ],
            "deep": False,
        }
    ]
    expected = 8192 if model == "Thinking" else 4096
    assert [body["max_tokens"] for _, _, body in provider] == [2048, expected]
    assert all("response_format" not in body for _, _, body in provider[:-1])
    assert provider[-1][2]["response_format"] == PUBLIC_CLAIMS_FORMAT
    for _, _, body in provider[:-1]:
        assert "Webb fixture" not in str(body["messages"])
    assert "Webb fixture" in str(provider[-1][2]["messages"])
    for _, _, body in provider:
        assert "PRIVATE_CANARY" not in str(body["messages"])
        assert "launched in 2021" in str(body["messages"])
    assert "op=auto_plan max_tokens=2048 finish_reason=stop visible=True" in caplog.text
    assert f"op=public_claims max_tokens={expected} finish_reason=stop visible=True" in caplog.text
    assert "PRIVATE_CANARY" not in caplog.text
