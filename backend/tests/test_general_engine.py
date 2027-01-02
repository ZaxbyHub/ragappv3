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
@pytest.mark.parametrize("mode", ["auto", "off"])
async def test_document_headings_are_not_private_label_declarations(monkeypatch, mode):
    async def plan(**kwargs):
        return "Research: no"

    async def answer(**kwargs):
        assert "private: true" in str(kwargs["messages"])
        yield "The flag is true."

    monkeypatch.setattr(engine, "_complete_once", plan)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    files = [{"text": "private: true\nConfidential: " + "ordinary text " * 40}]
    events = await _collect_events(
        message="Use only the supplied file to answer whether private is true.",
        mode=mode,
        files=files,
    )
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "The flag is true."


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "off"])
async def test_explicit_label_overflow_stops_with_actionable_notice(monkeypatch, mode):
    def unexpected(**kwargs):
        pytest.fail("Do not send context when label filtering failed")

    monkeypatch.setattr(engine, "make_plan", unexpected)
    monkeypatch.setattr(engine, "_completion_deltas", unexpected)
    events = await _collect_events(mode=mode, files=[{"text": "Private label: " + "x" * 257}])
    assert [e["type"] for e in events] == ["warning", "delta"]
    assert "64 labels" in events[-1]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["thinking", "instant"])
@pytest.mark.parametrize("message", ["Hello!", "  HELLO！ ", "Hi there 👋"])
async def test_auto_greeting_does_not_resume_prior_research(monkeypatch, model, message):
    async def answer(**kwargs):
        assert "launch" not in str(kwargs["messages"][1:])
        yield "Hello!"

    def unexpected(**kwargs):
        pytest.fail("A greeting must not invoke a planner or worker")

    monkeypatch.setattr(engine, "make_plan", unexpected)
    monkeypatch.setattr(engine, "run_public_research", unexpected)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    events = await _collect_events(
        message=message, model=model,
        history=[{"role": "user", "content": "When was the launch?"}],
        files=[{"name": "launch.txt", "text": "prior launch"}],
    )
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Hello!"


@pytest.mark.asyncio
async def test_auto_replans_off_topic_followup_and_filters_private_stream(monkeypatch):
    attempts = []
    sent = []

    async def plan(**kwargs):
        attempts.append(kwargs["messages"])
        assert "COBALT-ORCHID" not in str(kwargs["messages"])
        if len(attempts) == 1:
            return "Research: yes\n- summer rental cabins"
        return "Research: yes\n- Voyager mission discovery date"

    async def worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "no results"}

    async def answer(**kwargs):
        assert "COBALT-ORCHID" not in str(kwargs["messages"])
        assert "Voyager" in str(kwargs["messages"])
        yield "Answer: COB"
        yield "ALT‑Or"
        yield "chid. End."

    monkeypatch.setattr(engine, "_complete_once", plan)
    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    events = await _collect_events(
        message="Hello! Verify its discovery date and name one instrument.",
        history=[{"role": "user", "content": "When did Voyager launch?"}],
        files=[{"name": "mission.txt", "text": "Voyager\nPrivate label: COBALT-ORCHID"}],
    )
    assert len(attempts) == 2
    assert sent == ["Voyager mission discovery date"]
    visible = "".join(e["text"] for e in events if e["type"] == "delta")
    assert visible == (
        "Public verification is unavailable. The details below are based only "
        "on the supplied conversation and files: Answer: [REDACTED]. End."
    )


def test_public_lookup_intent_excludes_local_only_and_equation_checks():
    assert not engine._explicit_public_lookup_requested("Verify this equation: 2 + 2 = 4.")
    assert not engine._explicit_public_lookup_requested("How do web browsers cache content?")
    assert not engine._explicit_public_lookup_requested(
        "Use only the supplied file to answer the latest status."
    )
    assert engine._explicit_public_lookup_requested("Verify the current status online and cite sources.")


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", ["don't look online", "keep this offline", "no internet"])
async def test_offline_directives_override_public_words(monkeypatch, phrase):
    async def forbidden(**_kwargs):
        raise AssertionError("offline requests must not plan or search")
        yield

    monkeypatch.setattr(engine, "make_plan", forbidden)
    monkeypatch.setattr(engine, "run_public_research", forbidden)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)
    events = await _collect_events(message=f"Latest public sources: {phrase}.")
    assert any(event.get("text") == "Local answer." for event in events)


@pytest.mark.asyncio
async def test_file_local_current_and_citations_do_not_retry_declined_plan(monkeypatch):
    plans = []

    async def planner(**kwargs):
        plans.append(kwargs)
        return "Research: no"

    async def forbidden(**_kwargs):
        raise AssertionError("no public lookup should occur")
        yield

    monkeypatch.setattr(engine, "make_plan", planner)
    monkeypatch.setattr(engine, "run_public_research", forbidden)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)
    events = await _collect_events(
        message="Summarize the current status in the attached document and cite references.",
        files=[{"name": "notes.txt", "text": "The status is ready."}],
    )
    assert len(plans) == 1
    assert any(event.get("text") == "Local answer." for event in events)
    assert engine._explicit_public_lookup_requested(
        "Summarize the attached document.\nSearch online for current status.", file_local=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk", ["  ", "<think>private reasoning</think>"])
async def test_empty_structured_stream_fails_instead_of_synthesizing_answer(monkeypatch, chunk):
    async def planner(**_kwargs):
        return "Research: yes\n- Voyager launch history"

    async def worker(**_kwargs):
        page = research.FetchedPage("Mission", "https://example.com", "Voyager launched in 1977.")
        yield {"type": "source", "id": 1, "url": page.url, "title": page.title, "_page": page}

    async def empty(**kwargs):
        assert kwargs["structured"] is True
        yield chunk

    monkeypatch.setattr(engine, "make_plan", planner)
    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "embedded", lambda: True)
    monkeypatch.setattr(engine, "_completion_deltas", empty)
    with pytest.raises(ValueError, match="could not complete"):
        await _collect_events(message="Research Voyager launch history online.")


@pytest.mark.asyncio
async def test_empty_required_public_research_without_local_evidence_is_deterministic(monkeypatch):
    async def plan(**_kwargs):
        return "Research: yes\n- current Widget Q warranty terms"

    async def worker(**_kwargs):
        yield {"type": "warning", "text": "Donsetch unavailable"}

    async def unexpected_answer(**_kwargs):
        pytest.fail("No free-form answer is allowed without public or local evidence")
        yield ""

    monkeypatch.setattr(engine, "make_plan", plan)
    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "_completion_deltas", unexpected_answer)

    events = await _collect_events(message="Research online and cite the current Widget Q warranty terms.")
    answer = "".join(event["text"] for event in events if event["type"] == "delta")
    assert answer == "I couldn't verify this with public sources because no usable public evidence was returned."


@pytest.mark.asyncio
async def test_explicit_public_lookup_retries_planner_decline_with_safe_query(monkeypatch):
    attempts = []
    sent_queries = []

    async def plan(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            return "Research: no"
        return "Research: yes\n- public Webb release date source"

    async def worker(**kwargs):
        sent_queries.extend(kwargs["queries"])
        yield {"type": "warning", "text": "Donsetch unavailable"}

    async def unexpected_answer(**_kwargs):
        pytest.fail("No free-form answer is allowed without public or local evidence")
        yield ""

    message = "Please research online and cite the current Webb release date."
    monkeypatch.setattr(engine, "make_plan", plan)
    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "_completion_deltas", unexpected_answer)

    events = await _collect_events(message=message)
    answer = "".join(event["text"] for event in events if event["type"] == "delta")
    assert len(attempts) == 2
    assert attempts[1]["retry_short"] is True
    assert sent_queries == ["public Webb release date source"]
    assert message not in sent_queries
    assert answer == "I couldn't verify this with public sources because no usable public evidence was returned."


@pytest.mark.asyncio
async def test_empty_public_research_keeps_supported_local_details_and_filters_others(monkeypatch):
    async def plan(**_kwargs):
        return "Research: yes\n- Webb release date"

    async def worker(**_kwargs):
        yield {"type": "warning", "text": "No usable public pages"}

    async def answer(**kwargs):
        prompt = str(kwargs["messages"])
        assert "clearly label those details as supplied material" in prompt
        yield "The note gives July 2022. "
        yield "The release was announced July 12, 2024."

    monkeypatch.setattr(engine, "make_plan", plan)
    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "_completion_deltas", answer)

    events = await _collect_events(
        message="Research online and cite the current Webb release date.",
        history=[{"role": "user", "content": "The note says July 2022."}],
        files=[{"name": "notes.txt", "text": "Webb release context."}],
    )
    visible = "".join(event["text"] for event in events if event["type"] == "delta")
    assert visible.startswith("Public verification is unavailable.")
    assert "The note gives July 2022." in visible
    assert "The release was announced July 12, 2024." not in visible
    assert "I couldn’t verify that detail in the available sources." in visible


def test_auto_prioritizes_named_subject_over_dependent_query_fragment():
    message = "What is the latest PostgreSQL major version and when did that version first ship?"
    safe = ["when did that version first ship", "PostgreSQL latest stable release"]
    selected = engine._select_auto_query(safe, message, [])
    assert selected == ["PostgreSQL latest stable release"]
    assert engine._auto_followup(selected[0], message, safe) == [
        "PostgreSQL latest stable release",
        "PostgreSQL latest stable release official primary source",
    ]


def test_auto_followup_uses_complementary_public_query_only_for_multipart_request():
    primary = "Voyager launch date"
    safe = [primary, "camping gear", "Voyager science instruments"]
    assert engine._auto_followup(primary, "When did Voyager launch?", safe) == [primary]
    assert engine._auto_followup(primary, "Give its launch date and instruments.", safe) == [
        primary, "Voyager science instruments",
    ]


def test_auto_rejects_stale_history_only_query_and_prefers_current_topic():
    previous = ["Find summer rental cabins."]
    request = "When was Apollo 11 launched?"
    assert engine._select_auto_query(["summer rental cabins"], request, previous) == []
    assert engine._select_auto_query(
        ["summer rental cabins", "Apollo 11 launch"], request, previous
    ) == ["Apollo 11 launch"]


@pytest.mark.asyncio
async def test_edited_plan_rejects_normalized_label_without_rewriting_other_queries(monkeypatch):
    sent = []

    async def worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "no results"}

    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)
    await _collect_events(
        mode="deep", plan="Research: yes\n- COBALT ORCHID discovery\n- Voyager discovery",
        files=[{"name": "notes.txt", "text": "Private label: COBALT-ORCHID"}],
    )
    assert sent == ["Voyager discovery"]


@pytest.mark.asyncio
async def test_redaction_cannot_change_a_negative_research_decision(monkeypatch):
    async def plan(**kwargs):
        return "Research: no\n- Voyager discovery"

    def unexpected(**kwargs):
        pytest.fail("Private labels cannot override Research: no")

    monkeypatch.setattr(engine, "_complete_once", plan)
    monkeypatch.setattr(engine, "run_public_research", unexpected)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)
    await _collect_events(files=[{"name": "data.txt", "text": "Private label: no"}])


@pytest.mark.asyncio
async def test_auto_does_not_credit_a_date_only_source_for_an_unseen_subject(monkeypatch):
    async def plan(**kwargs):
        return "Research: yes\n- Webb release images NASA"

    async def worker(**kwargs):
        page = research.FetchedPage(
            "Release", "https://example.org/release",
            "The first images were released July 12, 2022.",
        )
        yield {"type": "source", "id": 1, "title": page.title, "url": page.url, "_page": page}

    async def answer(**kwargs):
        yield "The images were released July 12, 2022 [1]. "
        yield "They included the Carina Ne"
        yield "bula [1]."

    async def check(**kwargs):
        assert kwargs["verify"]
        batch = json.loads(kwargs["messages"][-1]["content"])
        assert len(batch["claims"]) == 1
        assert "July 12, 2022" in batch["claims"][0]["statement"]
        assert "Carina" not in str(batch)
        return '["yes"]'

    monkeypatch.setattr(engine, "_complete_once", check)
    monkeypatch.setattr(engine, "make_plan", plan)
    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    events = await _collect_events(message="When were the Webb images released? Name one subject.")
    visible = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "July 12, 2022 [1]" in visible
    assert "Carina" not in visible


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction", [
    "Use only supplied material for this answer.",
    "Hello. Please reply with a short greeting and do not research.",
    "Don’t use the web to verify the latest status.",
    "Summarize this research without online research.",
    "Do not ＳＥＡＲＣＨ for this topic.",
])
async def test_web_off_skips_planning_and_public_research(monkeypatch, instruction):
    async def unexpected_plan(**_kwargs):
        raise AssertionError("Web off must not plan research")

    async def unexpected_research(**_kwargs):
        raise AssertionError("Web off must not call the research worker")
        yield {}

    monkeypatch.setattr(engine, "make_plan", unexpected_plan)
    monkeypatch.setattr(engine, "run_public_research", unexpected_research)
    monkeypatch.setattr(engine, "_completion_deltas", _fake_answer)

    events = await _collect_events(mode="off")
    local_only_events = await _collect_events(mode="auto", message=instruction)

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
    assert not any(event["type"] in {"query", "source"} for event in events)
    statuses = [event for event in events if event["type"] == "research_status"]
    assert [status["code"] for status in statuses] == ["planner_unavailable"]
    assert statuses[0]["retryable"] is True
    assert "No public sources were checked" in statuses[0]["text"]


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
async def test_embedded_auto_streams_cited_claims_and_local_material(monkeypatch):
    async def planner(**kwargs):
        return "Research: yes\n- Voyager launch history"

    async def research_worker(**kwargs):
        page = research.FetchedPage(
            "NASA mission record", "https://example.com/mission", "Voyager launched in 1977."
        )
        yield {"type": "source", "id": 2, "url": page.url, "title": page.title, "_page": page}

    async def stream(**kwargs):
        assert kwargs["structured"] is True
        assert "Local evidence is allowed." in kwargs["messages"][0]["content"]
        assert "COBALT-ORCHID" not in str(kwargs["messages"])
        yield '{"claims":[{"text":"Voyager launched in 1977.","source_ids":['
        yield '2]},{"text":"From your materials: The folder is blue.","source_ids":[]},'
        yield '{"text":"This claim has no matching source.","source_ids":[99]}]}'

    monkeypatch.setattr(engine, "embedded", lambda: True)
    monkeypatch.setattr(engine, "make_plan", planner)
    monkeypatch.setattr(engine, "run_public_research", research_worker)
    monkeypatch.setattr(engine, "stream_embedded_answer", stream)
    events = await _collect_events(
        message="Look up the Voyager launch year and tell me my folder color.",
        files=[{"name": "notes.txt", "text": "The folder is blue.\nPrivate label: COBALT-ORCHID"}],
    )
    output = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "Voyager launched in 1977 [2]." in output
    assert "From your materials: The folder is blue." in output
    assert "no matching source" not in output and "source_ids" not in output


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

    async def check(**kwargs):
        assert kwargs["verify"]
        batch = json.loads(kwargs["messages"][-1]["content"])
        assert [item["citations"] for item in batch["claims"]] == [[1]]
        return '["yes"]'

    monkeypatch.setattr(engine, "_complete_once", check)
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
        def __init__(self, endpoint, *, api_key, config_guard):
            assert endpoint == "http://donsetch:8765/mcp"
            assert not api_key and config_guard is None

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
        if request.method == "DELETE":
            assert request.headers["mcp-session-id"] == "session-test"
            assert not request.content
            return httpx.Response(204)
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
        if payload["method"] == "tools/list":
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"tools": [{"name": "web_search"}, {"name": "web_fetch"}]},
            })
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

    assert [request.method for request in requests] == ["POST", "POST", "POST", "POST", "DELETE"]
    assert [json.loads(r.content)["method"] for r in requests[:-1]] == [
        "initialize", "notifications/initialized", "tools/list", "tools/call",
    ]
    assert all(str(request.url) == endpoint for request in requests)
    assert requests[1].headers["mcp-session-id"] == "session-test"
    assert requests[1].headers["mcp-protocol-version"] == "2025-11-25"
    assert results[0].url == "https://example.com/widget"


def test_history_budget_keeps_newest_messages_in_chronological_order():
    plan_history = [
        {"role": "user", "content": f"turn-{index:02d}:" + "x" * 3_992}
        for index in range(16)
    ]
    plan_messages = engine._messages_for_plan("current", plan_history, [])
    plan_turns = plan_messages[1:-1]
    assert [item["content"][:7] for item in plan_turns] == [
        f"turn-{index:02d}" for index in range(10, 16)
    ]

    answer_history = [
        {"role": "user", "content": f"turn-{index:02d}:" + "x" * 4_993}
        for index in range(16)
    ]
    answer_messages = engine._messages_for_answer(
        "current", answer_history, [], [], False
    )
    answer_turns = answer_messages[1:-1]
    assert [item["content"][:7] for item in answer_turns] == [
        f"turn-{index:02d}" for index in range(11, 16)
    ]


@pytest.mark.parametrize(
    "private_detail",
    [
        "person@example.org",
        "https://example.org/private?topic=confidential",
        "+1 (202) 555-0123",
        "1234567890123",
        "invoice ID AB1234",
        "company: Example Company",
        "123 Example Street",
        r"\\internal\team\report.txt",
        "confidential.pdf",
        "[fd00::1]:9091",
        "127.0.0.1",
    ],
)
def test_query_scrubbers_keep_public_topic_without_private_detail(private_detail):
    query = engine._safe_query("battery recycling " + private_detail, ["confidential.pdf"], [])
    assert query == "battery recycling"


def test_query_filter_scrubs_private_hosts_paths_ips_and_operator_terms(monkeypatch):
    monkeypatch.setattr(engine.settings, "private_terms", ("Acme Falcon",))
    query = engine._safe_query(
        "Acme Falcon privacy policy and policy 2024; 10.20.30.40:8080 "
        "cache.internal C:\\Users\\Brett\\notes.txt",
        [],
        [],
    )
    assert query == "privacy policy and policy 2024"
    assert engine._safe_query("read /data/customer/file /app/private/file TCP/IP", [], []) == "read TCP/IP"
    assert engine._safe_query("policy number AB1234", [], []) == ""
    assert engine._safe_query("policy #AB1234", [], []) == ""
    assert engine._safe_query(" " * 20_000, [], []) == ""
    assert engine._safe_query("q " + "x" * 20_000 + "@private.example", [], []) == "q"


@pytest.mark.asyncio
async def test_planner_label_only_output_triggers_local_replan(monkeypatch):
    plans = iter(("Research: yes", "Research: yes\n- current Widget Q warranty terms"))
    planner_calls = []
    sent_queries = []

    async def fake_plan(**kwargs):
        planner_calls.append(kwargs)
        return next(plans)

    async def fake_research(**kwargs):
        sent_queries.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public sources were found."}

    async def fake_answer(**_kwargs):
        yield "Local answer."

    monkeypatch.setattr(engine, "make_plan", fake_plan)
    monkeypatch.setattr(engine, "run_public_research", fake_research)
    monkeypatch.setattr(engine, "_completion_deltas", fake_answer)

    events = [
        event
        async for event in engine.run_turn(
            **_turn_kwargs(message="What are the current Widget Q warranty terms?")
        )
    ]
    assert len(planner_calls) == 2
    assert planner_calls[1]["retry_short"] is True
    assert sent_queries == ["current Widget Q warranty terms"]
    assert all(event["type"] != "error" for event in events)


@pytest.mark.asyncio
async def test_think_and_citation_filters_hold_chunked_private_markers():
    think = engine._ThinkFilter()
    output = [think.feed("Visible <thi"), think.feed("nk>private</think> after <think>hidden")]
    output.append(think.feed("", final=True))
    visible = "".join(output)
    assert "Visible" in visible and "after" in visible
    assert "private" not in visible and "hidden" not in visible

    citations = engine._CitationFilter({1})
    citation_output = [citations.feed("Supported [1] and unsupported ["), citations.feed("99]", final=True)]
    visible = "".join(citation_output)
    assert "[1]" in visible
    assert "[99]" not in visible


@pytest.mark.asyncio
async def test_read_limited_enforces_response_body_limit():
    assert await engine._read_limited(httpx.Response(200, content=b"abc"), 3) == b"abc"
    with pytest.raises(ValueError, match="size limit"):
        await engine._read_limited(httpx.Response(200, content=b"abcd"), 3)


@pytest.mark.asyncio
async def test_completion_deltas_parses_sse_transport(monkeypatch):
    requests = []
    original_client = httpx.AsyncClient

    def handler(request):
        requests.append(request)
        body = (
            b'data: {"choices":[{"delta":{"content":"public text"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(engine.httpx, "AsyncClient", client_factory)
    deltas = [
        delta
        async for delta in engine._completion_deltas(
            model="local-test-model",
            model_url="http://model.example/v1",
            messages=[{"role": "user", "content": "hello"}],
        )
    ]
    assert deltas == ["public text"]
    assert json.loads(requests[0].content)["stream"] is True


@pytest.mark.asyncio
async def test_completion_deltas_accepts_finish_reason_without_done(monkeypatch):
    original_client = httpx.AsyncClient

    def handler(_request):
        body = b'data: {"choices":[{"delta":{"content":"complete"},"finish_reason":"stop"}]}\n\n'
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(engine.httpx, "AsyncClient", client_factory)
    deltas = [
        delta
        async for delta in engine._completion_deltas(
            model="local-test-model",
            model_url="http://model.example/v1",
            messages=[{"role": "user", "content": "hello"}],
        )
    ]
    assert deltas == ["complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
            "ended before completion",
        ),
        (b"data: {invalid json}\n\n", "invalid stream data"),
        (b'data: {"choices":[{"finish_reason":"length"}]}\n\ndata: [DONE]\n\n', ""),
        (b'data: {"choices":[{"finish_reason":"content_filter"}]}\n\n', "stopped before"),
        (b'data: {"choices":[{"finish_reason":"tool_calls"}]}\n\n', "stopped before"),
        (b'data: {"error":{"message":"lost"}}\n\ndata: [DONE]\n\n', "reported an error"),
    ],
)
async def test_completion_deltas_rejects_partial_or_invalid_sse(monkeypatch, body, message):
    original_client = httpx.AsyncClient

    def handler(_request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(engine.httpx, "AsyncClient", client_factory)
    with pytest.raises(ValueError, match=message):
        [
            delta
            async for delta in engine._completion_deltas(
                model="local-test-model",
                model_url="http://model.example/v1",
                messages=[{"role": "user", "content": "hello"}],
            )
        ]


@pytest.mark.asyncio
async def test_json_truncation_is_rejected_for_plans_and_answers(monkeypatch):
    original_client = httpx.AsyncClient

    def handler(_request):
        choice = {"message": {"content": "partial"}, "finish_reason": "length"}
        return httpx.Response(200, json={"choices": [choice]})

    def client_factory(**kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(**kwargs)

    monkeypatch.setattr(engine.httpx, "AsyncClient", client_factory)
    args = {"model": "local", "model_url": "http://model.example/v1", "messages": []}
    with pytest.raises(ValueError, match="stopped before"):
        await engine._complete_once(**args, max_tokens=5)
    with pytest.raises(engine.InferenceLength):
        [text async for text in engine._completion_deltas(**args)]


@pytest.mark.asyncio
async def test_answer_stream_failure_propagates_for_terminal_sse_error(monkeypatch):
    partial = (
        "This partial completion contains enough ordinary words to pass both "
        "streaming filters before the transport fails."
    )

    async def partial_then_fail(**_kwargs):
        yield partial
        raise httpx.ReadError("transport closed")

    monkeypatch.setattr(engine, "_completion_deltas", partial_then_fail)
    observed = []

    with pytest.raises(ValueError, match="could not complete"):
        async for event in engine.run_turn(**_turn_kwargs(mode="off")):
            observed.append(event)

    visible = "".join(event["text"] for event in observed if event["type"] == "delta")
    assert visible.startswith("This partial completion contains enough ordinary words")
    assert all(event["type"] != "warning" for event in observed)


@pytest.mark.asyncio
async def test_manual_continue_verifies_saved_public_passages_without_fresh_egress(monkeypatch):
    calls = []

    async def forbidden(**kwargs):
        pytest.fail("Continue must never start a search")
        yield

    async def writer(**kwargs):
        assert "The library added export in May." in str(kwargs["messages"])
        yield "The library added export in June [3]."

    async def verify(**kwargs):
        assert kwargs["verify"] is True
        calls.append(json.loads(kwargs["messages"][-1]["content"]))
        return '["no"]'

    monkeypatch.setattr(engine, "run_public_research", forbidden)
    monkeypatch.setattr(engine, "_completion_deltas", writer)
    monkeypatch.setattr(engine, "_complete_once", verify)
    events = await _collect_events(
        mode="off", continuing=True, message="Continue the interrupted answer.",
        history=[
            {"role": "user", "content": "Describe the library release."},
            {"role": "assistant", "content": "The release included new features [3].",
             "incomplete": True, "sources": [
                 {"id": 3, "url": "https://example.org/releases", "title": "Release",
                  "passage": "The library added export in May."},
             ]},
        ],
    )
    assert [e["id"] for e in events if e["type"] == "source"] == [3]
    assert not any(e["type"] == "query" for e in events)
    assert calls and calls[0]["sources"][0]["passage"] == "The library added export in May."
    assert "June" not in "".join(e["text"] for e in events if e["type"] == "delta")


@pytest.mark.asyncio
async def test_manual_continue_includes_end_of_oversized_code_answer(monkeypatch):
    previous = "```python\n" + "x = 1\n" * 5000 + "last_line = 42\n"
    requests = []

    async def writer(**kwargs):
        requests.append(kwargs["messages"])
        yield "print(last_line)\n"

    monkeypatch.setattr(engine, "_completion_deltas", writer)
    await _collect_events(
        mode="off", continuing=True, message="Continue the interrupted answer.",
        history=[{"role": "user", "content": "Write Python code."},
                 {"role": "assistant", "content": previous, "incomplete": True, "sources": []}],
    )
    assert "a suffix, not the entire answer" in requests[0][-1]["content"]
    assert "last_line = 42" in requests[0][-1]["content"]


@pytest.mark.asyncio
async def test_manual_continue_removes_replayed_saved_answer(monkeypatch):
    previous = "The original answer starts here. "

    async def segment(**_kwargs):
        yield previous[:12]
        yield previous[12:] + "It ends here."

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    output = [part async for part in engine._continued_answer(
        messages=[], model="test", prior_answer=previous,
    )]
    assert "".join(output) == "It ends here."


@pytest.mark.parametrize("previous", [
    {},
    {"role": "assistant", "incomplete": False, "sources": []},
    {"role": "assistant", "incomplete": True, "sources": [{"id": 1}]},
])
def test_manual_continue_rejects_missing_or_stale_evidence(previous):
    with pytest.raises(ValueError):
        engine._saved_evidence([previous])


@pytest.mark.asyncio
async def test_length_limited_answer_is_kept_with_notice(monkeypatch):
    calls = []

    async def segment(**kwargs):
        calls.append(kwargs["messages"])
        yield f"Part {len(calls)}. "
        raise engine.InferenceLength

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    events = [event async for event in engine.run_turn(**_turn_kwargs(mode="off"))]
    text = "".join(event["text"] for event in events if event["type"] == "delta")
    assert "Part 1." in text and "Part 4." in text
    assert text.rstrip() == "Part 1. Part 2. Part 3. Part 4."
    assert events[-1] == {"type": "incomplete", "reason": "length"}
    assert len(calls) == 4
    assert calls[1][-2]["content"] == "Part 1. "
    assert all(event.get("text") != "Answer complete." for event in events)


@pytest.mark.asyncio
async def test_generation_budget_expiry_during_segment_fails_and_closes_provider(monkeypatch):
    import asyncio

    closed = asyncio.Event()

    async def stalled(**_kwargs):
        try:
            yield "Keep this complete sentence. "
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(engine, "_ANSWER_BUDGET_SECONDS", 0.5)
    monkeypatch.setattr(engine, "_completion_deltas", stalled)
    events = []
    with pytest.raises(ValueError, match="could not complete"):
        async with asyncio.timeout(5):
            async for event in engine.run_turn(**_turn_kwargs(mode="off")):
                events.append(event)
    assert closed.is_set()
    assert all(e["type"] != "incomplete" for e in events)


@pytest.mark.asyncio
async def test_expired_generation_budget_without_text_is_a_failure(monkeypatch):
    async def unused(**_kwargs):
        pytest.fail("The provider must not start with an exhausted budget")
        yield ""

    monkeypatch.setattr(engine, "_ANSWER_BUDGET_SECONDS", 0)
    monkeypatch.setattr(engine, "_completion_deltas", unused)
    with pytest.raises(ValueError, match="could not complete"):
        await _collect_events(mode="off")


@pytest.mark.asyncio
async def test_provider_timeout_after_text_does_not_become_an_incomplete_answer(monkeypatch):
    async def failed(**_kwargs):
        yield "Some text. "
        raise TimeoutError("upstream read failed")

    monkeypatch.setattr(engine, "_completion_deltas", failed)
    events = []
    with pytest.raises(ValueError, match="could not complete"):
        async for event in engine.run_turn(**_turn_kwargs(mode="off")):
            events.append(event)
    assert any(e["type"] == "delta" for e in events)
    assert all(e["type"] != "incomplete" for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, ValueError])
async def test_provider_failure_after_deadline_is_not_a_length_stop(monkeypatch, failure):
    import asyncio

    async def failed(**_kwargs):
        yield "Some text. "
        await asyncio.sleep(0.02)
        raise failure("provider failed")

    async def unchecked_deadline(stream, _deadline):
        async for item in stream:
            yield item

    monkeypatch.setattr(engine, "_ANSWER_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(engine, "_completion_deltas", failed)
    monkeypatch.setattr(engine, "_answer_deadline", unchecked_deadline)
    events = []
    with pytest.raises(ValueError, match="could not complete"):
        async for event in engine.run_turn(**_turn_kwargs(mode="off")):
            events.append(event)
    assert all(e["type"] != "incomplete" for e in events)


@pytest.mark.asyncio
async def test_character_backstop_during_segment_fails_and_closes_provider(monkeypatch):
    closed = []

    async def segment(**_kwargs):
        try:
            yield "Keep this complete sentence. "
            yield "Overflowing content that must not be saved."
            pytest.fail("The exhausted stream must be closed")
        finally:
            closed.append(True)

    monkeypatch.setattr(engine, "_MAX_ASSEMBLED_CHARS", 32)
    monkeypatch.setattr(engine, "_completion_deltas", segment)
    events = []
    with pytest.raises(ValueError, match="could not complete"):
        async for event in engine.run_turn(**_turn_kwargs(mode="off")):
            events.append(event)
    assert all(e["type"] != "incomplete" for e in events)
    assert closed == [True]


@pytest.mark.asyncio
async def test_character_budget_at_confirmed_length_keeps_prefix(monkeypatch):
    async def segment(**_kwargs):
        yield "Verified prefix."
        raise engine.InferenceLength

    monkeypatch.setattr(engine, "_MAX_ASSEMBLED_CHARS", len("Verified prefix."))
    monkeypatch.setattr(engine, "_completion_deltas", segment)
    events = await _collect_events(mode="off")
    assert events[-1] == {"type": "incomplete", "reason": "length"}
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Verified prefix."


@pytest.mark.asyncio
async def test_expired_budget_at_confirmed_length_keeps_prefix(monkeypatch):
    import asyncio

    async def segment(**_kwargs):
        yield "Verified prefix."
        await asyncio.sleep(0.02)
        raise engine.InferenceLength

    async def unchecked_deadline(stream, _deadline):
        async for item in stream:
            yield item

    monkeypatch.setattr(engine, "_ANSWER_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(engine, "_completion_deltas", segment)
    monkeypatch.setattr(engine, "_answer_deadline", unchecked_deadline)
    events = await _collect_events(mode="off")
    assert events[-1] == {"type": "incomplete", "reason": "length"}
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Verified prefix."


@pytest.mark.asyncio
async def test_incomplete_answer_withholds_partial_reasoning_marker(monkeypatch):
    calls = 0

    async def segment(**_kwargs):
        nonlocal calls
        calls += 1
        yield f"Part {calls}. " + ("<thi" if calls == 4 else "")
        raise engine.InferenceLength

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    events = await _collect_events(mode="off")
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert text == "Part 1. Part 2. Part 3. Part 4. "
    assert events[-1] == {"type": "incomplete", "reason": "length"}


@pytest.mark.asyncio
async def test_reasoning_marker_split_across_segments_is_filtered(monkeypatch):
    calls = 0

    async def segment(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            yield "Visible <thi"
            raise engine.InferenceLength
        yield "nk>secret reasoning</think> answer."

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    events = await _collect_events(mode="off")
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Visible  answer."


@pytest.mark.asyncio
async def test_failure_after_confirmed_length_does_not_retain_prefix(monkeypatch):
    calls = 0

    async def segment(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            yield "First segment. "
            raise engine.InferenceLength
        yield "Later text. "
        raise ValueError("content_filter")

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    events = []
    with pytest.raises(ValueError, match="could not complete"):
        async for event in engine.run_turn(**_turn_kwargs(mode="off")):
            events.append(event)
    assert any(e["type"] == "delta" for e in events)
    assert all(e["type"] != "incomplete" for e in events)


@pytest.mark.asyncio
async def test_first_chunk_over_budget_does_not_create_a_saved_partial(monkeypatch):
    async def segment(**_kwargs):
        yield "This is too long."

    monkeypatch.setattr(engine, "_MAX_ASSEMBLED_CHARS", 5)
    monkeypatch.setattr(engine, "_completion_deltas", segment)
    with pytest.raises(ValueError, match="could not complete"):
        [event async for event in engine.run_turn(**_turn_kwargs(mode="off"))]


def test_similar_code_prefix_is_preserved_on_continuation():
    previous = "function renderComponentFirst() {}\n"
    following = "function renderComponentSecond() {}\n"
    assert engine._without_replay(previous, following) == following
    assert engine._without_replay(previous, previous + following) == following


@pytest.mark.asyncio
async def test_continuation_removes_replayed_prefix_and_stops(monkeypatch):
    calls = []

    async def segment(**kwargs):
        calls.append(kwargs["messages"])
        if len(calls) == 1:
            yield "The original answer starts here. "
            raise engine.InferenceLength
        yield "The original answer starts here. It ends here."

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    result = "".join([part async for part in engine._continued_answer(messages=[], model="test")])
    assert result == "The original answer starts here. It ends here."
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_empty_or_repeated_length_segment_fails(monkeypatch):
    async def segment(**kwargs):
        yield "A repeated answer with sufficient length."
        raise engine.InferenceLength

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    with pytest.raises(ValueError, match="no progress"):
        [part async for part in engine._continued_answer(messages=[], model="test")]


@pytest.mark.asyncio
async def test_first_answer_delta_arrives_before_model_finishes(monkeypatch):
    import asyncio

    release = asyncio.Event()

    async def segment(**_kwargs):
        yield "A visible first sentence. "
        await release.wait()
        yield "The ending."

    monkeypatch.setattr(engine, "_completion_deltas", segment)
    stream = engine.run_turn(**_turn_kwargs(mode="off"))
    try:
        while True:
            event = await asyncio.wait_for(anext(stream), timeout=1)
            if event["type"] == "delta":
                break
        assert "A visible first sentence" in event["text"]
        assert not release.is_set()
        release.set()
        remaining = [event async for event in stream]
        assert any(event.get("text") == "Answer complete." for event in remaining)
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_standalone_length_continues_through_sse_transport(monkeypatch):
    requests = []
    original_client = httpx.AsyncClient

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        choice = {
            "delta": {"content": "Second segment." if len(requests) == 2 else "First segment. "},
            "finish_reason": "stop" if len(requests) == 2 else "length",
        }
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"},
            text="data: " + json.dumps({"choices": [choice]}) + "\n\ndata: [DONE]\n\n",
        )

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(engine, "embedded", lambda: False)
    monkeypatch.setattr(engine.httpx, "AsyncClient", client_factory)
    events = [event async for event in engine.run_turn(**_turn_kwargs(mode="off"))]
    text = "".join(event["text"] for event in events if event["type"] == "delta")
    assert text == "First segment. Second segment."
    assert len(requests) == 2
    assert requests[1]["messages"][-2]["content"] == "First segment. "
    assert not any(event["type"] == "incomplete" for event in events)


@pytest.mark.asyncio
async def test_answer_deadline_survives_task_changes_and_closes_provider():
    import asyncio

    closed = False

    async def provider():
        nonlocal closed
        try:
            yield "first"
            yield "second"
            yield "late"
        finally:
            closed = True

    deadline = asyncio.get_running_loop().time() + 0.05
    stream = engine._answer_deadline(provider(), deadline)
    assert await asyncio.create_task(anext(stream)) == "first"
    assert await asyncio.create_task(anext(stream)) == "second"
    await asyncio.sleep(0.1)
    with pytest.raises(TimeoutError):
        await asyncio.create_task(anext(stream))
    assert closed


@pytest.mark.asyncio
async def test_answer_deadline_closes_provider_on_consumer_exit():
    import asyncio

    closed = False

    async def provider():
        nonlocal closed
        try:
            yield "first"
            await asyncio.Event().wait()
        finally:
            closed = True

    stream = engine._answer_deadline(provider(), asyncio.get_running_loop().time() + 10)
    assert await asyncio.create_task(anext(stream)) == "first"
    await stream.aclose()
    assert closed
