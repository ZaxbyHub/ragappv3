"""A user can see what was screened without exposing rejected material."""

import pytest
from test_general_service import service as service

from general_chat import engine


@pytest.mark.parametrize("query", [
    "mortgage rate 2026 forecast", "best password manager 2026",
    "C++ vs C# performance", "Kubernetes secret rotation guide",
])
def test_public_examples_survive(query):
    assert engine._safe_query(query, [], []) == query


@pytest.mark.parametrize("query", [
    "password: synthetic-secret", "secret=synthetic-secret",
    "api_key synthetic-secret", "password is synthetic-secret",
    "password manager=synthetic-secret", "password: manager",
])
def test_secret_values_are_still_removed(query):
    assert engine._safe_query(f"dictionaries {query}", [], []) == "dictionaries"


def test_plan_is_filtered(service, monkeypatch):
    client, _, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]

    async def propose(**kwargs):
        return "Research: yes\n- solar cycle contact@example.org\n- private.internal\n- solar cycle dates"

    monkeypatch.setattr(main, "make_plan", propose)
    response = client.post(f"/api/general/threads/{thread_id}/plan", json={
        "message": "Compare solar cycle dates", "model": "test-model", "mode": "deep",
    })
    assert response.status_code == 200
    assert response.json()["screening"] == {"changed": 1, "dropped": 1}
    assert engine._parse_plan(response.json()["plan"]) == (True, ["solar cycle", "solar cycle dates"])
    assert "contact@" not in response.text and "private.internal" not in response.text
    assert main._store().get_thread("alice", thread_id)["messages"] == []


async def test_partial_drop_is_reported(monkeypatch):
    calls = []

    async def worker(**kwargs):
        calls.append(kwargs["queries"])
        yield {"type": "query", "text": kwargs["queries"][0]}

    monkeypatch.setattr(engine, "run_public_research", worker)
    events = [event async for event in engine.run_turn(
        message="Find solar cycle dates", model="local", model_url="http://local",
        history=[], files=[], mode="deep", donsetch_url="http://worker",
        plan="solar cycle dates contact@sample.org\nprivate.internal\nsolar cycle",
    )]
    assert calls == [["solar cycle dates", "solar cycle"]]
    assert "private.internal" not in str(events) and "contact@" not in str(events)
    changed = [event for event in events if event["type"] == "warning" and "dropped" in event["text"]]
    assert len(changed) == 1
    assert "1 changed" in changed[0]["text"] and "1 dropped" in changed[0]["text"]


def test_no_viable_preview_keeps_unsafe_plan_private(service, monkeypatch):
    client, _, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]

    async def rejected(**_kwargs):
        return "Research: yes\n- private.internal"

    monkeypatch.setattr(main, "make_plan", rejected)
    response = client.post(f"/api/general/threads/{thread_id}/plan", json={
        "message": "Check the public notices", "model": "test-model", "mode": "deep",
    })
    assert response.status_code == 422
    assert "public" in response.json()["detail"]
    assert "private.internal" not in response.text
