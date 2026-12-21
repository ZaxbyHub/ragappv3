"""Boundaries for isolated General Chat planning and public research."""

from __future__ import annotations

import json

import httpx
import pytest

from general_chat import engine, research


def _turn_kwargs(**overrides):
    values = {
        "message": "Compare the current warranty for Widget Q.",
        "history": [],
        "files": [],
        "mode": "auto",
        "model": "local-test-model",
        "model_url": "http://127.0.0.1:1234/v1",
        "donsetch_url": "http://donsetch:8765/mcp",
    }
    values.update(overrides)
    return values


async def _collect_events(**kwargs):
    return [event async for event in engine.run_turn(**_turn_kwargs(**kwargs))]


async def _fake_answer(**_kwargs):
    yield "Local answer."


@pytest.mark.asyncio
async def test_web_off_skips_planning_and_public_research(monkeypatch):
    async def unexpected_plan(**_kwargs):
        raise AssertionError("Web off must not plan research")

    async def unexpected_research(**_kwargs):
        raise AssertionError("Web off must not call the research worker")
        yield {}

    monkeypatch.setattr(engine, "make_plan", unexpected_plan)
    monkeypatch.setattr(engine, "run_public_research", unexpected_research)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)

    events = await _collect_events(mode="off")
    local_only_events = await _collect_events(
        mode="auto", message="Use only supplied material for this answer."
    )

    assert {event["type"] for event in events} == {"progress", "delta"}
    assert not any(
        event["type"] in {"query", "source"} for event in local_only_events
    )
    assert "".join(event["text"] for event in events if event["type"] == "delta") == "Local answer."


@pytest.mark.asyncio
async def test_planner_failure_never_falls_back_to_raw_message(monkeypatch):
    public_calls = []

    async def failed_plan(**_kwargs):
        raise ValueError("planner unavailable")

    async def fake_research(**kwargs):
        public_calls.append(kwargs)
        yield {"type": "query", "text": "unexpected"}

    monkeypatch.setattr(engine, "make_plan", failed_plan)
    monkeypatch.setattr(engine, "run_public_research", fake_research)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)

    events = await _collect_events(message="Search for private account PII-87321")

    assert public_calls == []
    assert not any(event["type"] == "query" for event in events)
    assert any("without web research" in event.get("text", "") for event in events)


@pytest.mark.asyncio
async def test_repeated_question_is_replanned_locally_before_search(monkeypatch):
    question = "What are the current warranty terms for the new Widget Q?"
    plans = []
    sent = []

    async def plan(**kwargs):
        plans.append(kwargs["messages"][0]["content"])
        return "Research: yes\n- " + (question if len(plans) == 1 else "Widget Q warranty")

    async def research_worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "no results"}

    monkeypatch.setattr(engine, "_complete_once", plan)
    monkeypatch.setattr(engine, "run_public_research", research_worker)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)
    await _collect_events(message=question)
    assert len(plans) == 2
    assert "at most six words" in plans[1]
    assert sent == ["Widget Q warranty"]


@pytest.mark.asyncio
async def test_query_filter_removes_credentials_prices_and_rejects_copied_excerpt(monkeypatch):
    public_queries = []

    async def fake_research(**kwargs):
        public_queries.extend(kwargs["queries"])
        yield {"type": "warning", "text": "no result"}

    async def credential_plan(**_kwargs):
        return "Research: yes\n- compare Widget Q API_KEY=sk-demo_secret_123456 price $12,450"

    monkeypatch.setattr(engine, "make_plan", credential_plan)
    monkeypatch.setattr(engine, "run_public_research", fake_research)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)

    await _collect_events()

    assert len(public_queries) == 1
    assert "Widget Q" in public_queries[0]
    assert "sk-demo_secret_123456" not in public_queries[0]
    assert "12,450" not in public_queries[0]

    copied = "North division support renewal begins after customer equipment inspection"

    async def copied_plan(**_kwargs):
        return f"Research: yes\n- {copied}"

    public_queries.clear()
    monkeypatch.setattr(engine, "make_plan", copied_plan)
    events = await _collect_events(files=[{"name": "quote.txt", "text": copied}])

    assert public_queries == []
    assert any("no web request was sent" in event.get("text", "") for event in events)


@pytest.mark.asyncio
async def test_run_turn_only_sends_safe_queries_and_allows_fetched_citation_ids(monkeypatch):
    public_calls = []
    source = research.FetchedPage(
        title="Widget warranty terms",
        url="https://example.com/warranty",
        text="The warranty covers replacement for two years.",
    )

    async def fake_plan(**_kwargs):
        return "Research: yes\n- Widget Q warranty terms API_KEY=secret1234"

    async def fake_research(**kwargs):
        public_calls.append(kwargs)
        yield {"type": "query", "text": kwargs["queries"][0]}
        yield {
            "type": "source",
            "id": 1,
            "title": source.title,
            "url": source.url,
            "_page": source,
        }

    async def answer_with_bad_citation(**_kwargs):
        yield "The term is two years [1]. Unsupported source [9]."

    monkeypatch.setattr(engine, "make_plan", fake_plan)
    monkeypatch.setattr(engine, "run_public_research", fake_research)
    monkeypatch.setattr(engine, "_completion_deltas", answer_with_bad_citation)

    events = await _collect_events()
    answer = "".join(event["text"] for event in events if event["type"] == "delta")

    assert public_calls[0]["queries"] == ["Widget Q warranty terms"]
    assert public_calls[0]["deep"] is False
    assert "[1]" in answer
    assert "[9]" not in answer
    assert any(event["type"] == "source" and event["id"] == 1 for event in events)


@pytest.mark.asyncio
async def test_make_plan_returns_editable_lines_and_uses_prior_answer_context(monkeypatch):
    captured = {}

    async def fake_completion(**kwargs):
        captured.update(kwargs)
        return "Research: yes\n- Widget Q warranty terms"

    monkeypatch.setattr(engine, "_complete_once", fake_completion)
    result = await engine.make_plan(
        message="What about the warranty?",
        history=[
            {"role": "user", "content": "Compare Widget Q."},
            {"role": "assistant", "content": "The prior answer discussed Widget Q."},
        ],
        files=[{"name": "quote.txt", "text": "Widget Q model information."}],
        model="local-test-model",
        model_url="http://127.0.0.1:1234/v1",
    )

    assert result.startswith("Research: yes\n-")
    assert any(
        item["role"] == "assistant" and "Prior assistant answer for context only" in item["content"]
        for item in captured["messages"]
    )
    assert engine._parse_plan(result) == (True, ["Widget Q warranty terms"])


@pytest.mark.asyncio
async def test_deep_public_worker_runs_primary_and_conflict_followups(monkeypatch):
    searches = []
    fetches = []

    class FakeDonsetch:
        def __init__(self, endpoint):
            assert endpoint == "http://donsetch:8765/mcp"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def search(self, query):
            searches.append(query)
            url = f"https://public.example/source-{len(searches)}"
            return [research.SearchCandidate(f"Source {len(searches)}", url)]

        async def fetch(self, url, *, focus=""):
            fetches.append((url, focus))
            return research.FetchedPage(
                title=url.rsplit("/", 1)[-1],
                url=url,
                text="Source says the terms differ; however independent verification is needed.",
            )

    monkeypatch.setattr(research, "DonsetchMCPClient", FakeDonsetch)
    events = [
        event
        async for event in research.run_public_research(
            donsetch_url="http://donsetch:8765/mcp",
            queries=["Widget Q warranty terms"],
            deep=True,
        )
    ]

    assert searches == [
        "Widget Q warranty terms",
        "Widget Q warranty terms official primary source",
        "Widget Q warranty terms conflicting evidence",
    ]
    assert len(fetches) == 3
    assert all(url.startswith("https://public.example/") for url, _focus in fetches)
    assert sum(event["type"] == "source" for event in events) == 3


@pytest.mark.asyncio
async def test_donsetch_streamable_http_uses_exact_endpoint_and_negotiated_header(monkeypatch):
    requests = []
    original_client = httpx.AsyncClient

    def handler(request):
        requests.append(request)
        payload = json.loads(request.content)
        if payload["method"] == "initialize":
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/json",
                    "MCP-Session-Id": "session-test",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"protocolVersion": "2025-11-25"},
                },
            )
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        assert payload["method"] == "tools/call"
        assert payload["params"]["name"] == "web_search"
        assert payload["params"]["arguments"]["intent"] == "web"
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": '[meta] {"ok":true}\n[Widget source](https://example.com/widget)',
                        }
                    ]
                },
            },
        )

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(research.httpx, "AsyncClient", client_factory)
    endpoint = "http://127.0.0.1:8765/custom/mcp"
    async with research.DonsetchMCPClient(endpoint) as client:
        results = await client.search("Widget Q warranty")
        with pytest.raises(research.DonsetchError, match="not enabled"):
            await client._call("web_screenshot", {"url": "https://example.com"})

    assert requests
    assert all(str(request.url) == endpoint for request in requests)
    assert requests[1].headers["mcp-session-id"] == "session-test"
    assert requests[1].headers["mcp-protocol-version"] == "2025-11-25"
    assert results[0].url == "https://example.com/widget"
