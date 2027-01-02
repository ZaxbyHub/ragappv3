"""The planner proposes public topics. Only a confirmed positive plan may dispatch."""

import json

import httpx
import pytest
from test_general_service import service as service

from general_chat import engine


@pytest.mark.parametrize("decision", [
    "**Research: no**", "Research: no.", "- Research: no", "1. **Research:** No.",
    "research: false", "Research: yes\n- Research: no", "Research: no\nResearch: yes",
])
async def test_decorated_no_is_no(monkeypatch, decision):
    raw = decision + "\n- residual public query"
    assert engine.parse_proposal(raw, engine.TurnIntent()).decision == "none"
    assert engine._parse_plan(raw) == (False, [])
    sent = []

    async def forbidden(**kwargs):
        sent.append(kwargs)
        yield {"type": "query", "text": "unexpected"}

    async def writer(**_kwargs):
        yield "Local reply."

    monkeypatch.setattr(engine, "run_public_research", forbidden)
    monkeypatch.setattr(engine, "_completion_deltas", writer)
    events = [event async for event in engine.run_turn(
        message="Check the latest public communications.", history=[], files=[], mode="deep",
        model="Instant", model_url="http://local", donsetch_url="http://worker", plan=raw,
    )]
    assert not sent
    assert not any(item["type"] in {"source", "query"} for item in events)


@pytest.mark.parametrize("bullet", ["- ", "* ", "1. ", "• "])
def test_auto_accepts_only_labelled_bullets_while_edits_allow_plain_lines(bullet):
    intent = engine.TurnIntent()
    subject = "Public transport statistics"
    proposal = engine.parse_proposal("Research: yes\n" + bullet + subject, intent)
    assert proposal.positive and proposal.queries == (subject,)
    text = "Research: yes\n" + subject
    assert engine.parse_proposal(text, intent).decision == "invalid"
    assert engine.parse_proposal(text, intent, editable=True).queries == (subject,)
    assert engine.parse_proposal(bullet + subject, intent).decision == "invalid"


def test_embedded_plan_limit_frame_stays_distinct_from_failure_and_revocation():
    from general_chat import inference_client

    for code, expected in (
        ("plan_limit", inference_client.PlanLimitReached),
        ("unauthorized", inference_client.InferenceUnauthorized),
        ("unavailable", inference_client.InferenceUnavailable),
    ):
        frame = json.dumps({"error": code}).encode()
        with pytest.raises(expected) as caught:
            inference_client._decode_frame(frame)
        assert type(caught.value) is expected


@pytest.mark.parametrize("query", [
    "[RFC 9110] HTTP semantics", "[C++] templates", "[2024] election results", "[3D] printing techniques",
])
def test_public_subject_labels_are_not_json(query):
    from general_chat.conversation import TurnIntent
    from general_chat.planning import parse_proposal

    assert parse_proposal("Research: yes\n- " + query, TurnIntent()).queries == (query,)
    assert engine._parse_plan(query) == (True, [query])
    assert engine._safe_query(query, [], []) == query


@pytest.mark.parametrize("raw", ['["unfinished"', '[true] research', '[{"topic": "tests"}', '[2024]'])
def test_malformed_array_cannot_turn_into_edited_lines(raw):
    from general_chat.conversation import TurnIntent
    from general_chat.planning import parse_proposal

    assert parse_proposal(raw, TurnIntent(), editable=True).decision == "invalid"


@pytest.mark.parametrize("value", [
    '{"research":false,"reason":"Not Applicable","queries":["ignored"]}',
    '{"research":"NO","reason":{},"queries":["ignored"]}',
    '{"research":"none","reason":"PRIVATE","queries":["ignored"]}',
    "No research is needed.",
    "Research: yes\nQueries:\n- ignored\nNo web research required.",
])
def test_refusal_survives_optional_metadata_and_edits(value):
    for editable in (True, False):
        proposal = engine.parse_proposal(value, engine.TurnIntent(), editable=editable)
        assert proposal.decision == "none"
        assert proposal.queries == ()
        assert not proposal.local_assessment


def test_queries_heading_does_not_authorize_unclear_instructions():
    proposal = engine.parse_proposal("Research: yes\nQueries:\n- solar activity", engine.TurnIntent())
    assert proposal.queries == ("solar activity",)
    for text in ("Queries:\n- residual", "```Research: no\n- residual\n```"):
        assert engine.parse_proposal(text, engine.TurnIntent(), editable=True).decision == "invalid"


def test_plain_lines_are_queries():
    assert engine._parse_plan("official climate summary\n\nclimate observations") == (
        True, ["official climate summary", "climate observations"],
    )


def test_plan_limit_is_a_stated_error(service, monkeypatch):
    client, _, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]
    sent = []

    def limit(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "length", "message": {"content": "Research: yes\n- invisible partial"},
        }]})

    client_class = httpx.AsyncClient

    def factory(**kwargs):
        kwargs["transport"] = httpx.MockTransport(limit)
        return client_class(**kwargs)

    monkeypatch.setattr(engine.httpx, "AsyncClient", factory)
    monkeypatch.setattr(engine, "embedded", lambda: False)
    monkeypatch.setattr(main.settings, "model_url", "http://model.test/v1")
    response = client.post(f"/api/general/threads/{thread_id}/plan", json={
        "message": "Research the solar cycle", "model": "test-model", "mode": "deep",
    })
    assert len(sent) == 1
    assert response.status_code == 502
    assert "limit" in response.json()["detail"].casefold()
    assert "invisible partial" not in response.text
    assert main._store().get_thread("alice", thread_id)["messages"] == []


@pytest.mark.parametrize("proposal", [
    '{"research":"no", "queries":["stale"]}',
    '{"research":false, "research":true, "queries":["stale"]}',
    '{"research":true, "queries":["stale", false]}',
    '{"research":true, "queries":["stale"]',
    '{"goal":"answer","queries":["stale"]}',
    "Research: pending\n- stale",
    "Research: no, but search anyway\n- stale",
    "Research: yes\n- stale\nGoal: answer",
])
def test_bad_plan_cannot_turn_into_a_query(proposal):
    _, search, queries = engine._auto_plan(proposal, engine.TurnIntent())
    assert not search
    assert not queries


@pytest.mark.parametrize("kind", ["must", "may", "none"])
def test_typed_plan_keeps_reasoning_and_task_out_of_queries(kind):
    raw = json.dumps({"goal": "create", "context": "new", "research": kind,
                      "reason": "changing", "queries": ["Rust language stable version"]})
    intent, search, queries = engine._auto_plan(raw, engine.TurnIntent())
    assert intent.goal == "create"
    assert search is (kind != "none")
    assert queries == ([] if kind == "none" else ["Rust language stable version"])
