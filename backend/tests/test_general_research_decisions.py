"""Regression coverage for research consent and planner-only controls."""

import json

import httpx
import pytest

from general_chat import engine


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,plan", [
    ("deep", "Research: no\n- residual query"),
    ("deep", '{"research": false, "queries": ["residual query"]}'),
    ("deep", '{"research": "no", "queries": ["residual query"]}'),
    ("deep", '{"research": "false", "queries": ["residual query"]}'),
    ("deep", "Research: no\nResearch: yes\n- residual query"),
    ("deep", ""),
    ("off", "Research: yes\n- residual query"),
])
async def test_no_search_or_unconfirmed_plan_makes_no_research_calls(monkeypatch, mode, plan):
    calls = []
    answer_calls = []

    async def forbidden(**kwargs):
        calls.append(kwargs)
        raise AssertionError("research and planning must not run")
        yield

    async def answer(**kwargs):
        answer_calls.append(kwargs)
        yield "local answer"

    monkeypatch.setattr(engine, "make_plan", forbidden)
    monkeypatch.setattr(engine, "run_public_research", forbidden)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    events = [event async for event in engine.run_turn(
        message="Current weather?", history=[], files=[], mode=mode,
        model="local", model_url="http://localhost/v1", donsetch_url="http://worker", plan=plan,
    )]
    if mode == "off":
        assert any(event.get("text") == "local answer" for event in events)
        assert len(answer_calls) == 1
    else:
        assert "".join(event["text"] for event in events if event["type"] == "delta") == (
            "I couldn't verify this with public sources because no usable public evidence was returned."
        )
        assert answer_calls == []
    assert calls == []
    assert not any(event["type"] in {"query", "source"} for event in events)


@pytest.mark.asyncio
async def test_planner_options_are_opt_in_and_sent_only_to_planner(monkeypatch):
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "Research: no"}}]})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(engine.httpx, "AsyncClient", lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(engine.settings, "planner_reasoning_effort", None)
    monkeypatch.setattr(engine.settings, "planner_enable_thinking", None)
    kwargs = dict(message="hello", history=[], files=[], model="local", model_url="http://localhost/v1")
    await engine.make_plan(**kwargs)
    monkeypatch.setattr(engine.settings, "planner_reasoning_effort", "none")
    monkeypatch.setattr(engine.settings, "planner_enable_thinking", "false")
    await engine.make_plan(**kwargs)
    assert "reasoning_effort" not in payloads[0]
    assert "chat_template_kwargs" not in payloads[0]
    assert payloads[1]["reasoning_effort"] == "none"
    assert payloads[1]["chat_template_kwargs"] == {"enable_thinking": False}
