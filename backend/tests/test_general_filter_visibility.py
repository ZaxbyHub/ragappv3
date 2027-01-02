"""A user can see what was screened without exposing rejected material."""

import json

import pytest
from test_general_service import service as service

from general_chat import engine
from general_chat.query_safety import is_screened_query, strip_sensitive_terms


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
    "password: abc", "secret=x", "api_key is 7",
])
def test_secret_values_are_still_removed(query):
    assert engine._safe_query(f"dictionaries {query}", [], []) == "dictionaries"
    assert not is_screened_query(f"dictionaries {query}")


def test_ipv4_embedded_in_ipv6_is_checked_as_one_address():
    for address in ("::ffff:192.168.50.4", "::ffff:10.50.2.1"):
        query = f"routes {address} docs"
        assert strip_sensitive_terms(query).split() == ["routes", "docs"]
        assert not is_screened_query(query)
    public = "routes ::ffff:93.184.216.34 docs"
    assert strip_sensitive_terms(public) == public
    assert is_screened_query(public)


def test_full_site_list_preserves_room_for_local_designations(monkeypatch):
    terms = tuple(f"LocalTerm{i:02d}" for i in range(64))
    monkeypatch.setattr(engine.settings, "private_terms", terms)
    screen = engine.QueryScreen.for_turn("Private label: COBALT-ORCHID", [], [], "Other Project")
    for private in (terms[0], terms[-1], "COBALT-ORCHID", "Other Project"):
        assert screen.screen([f"{private} policy"], 6) == engine.Screened([], dropped=1)
    assert screen.screen(["lunar missions"], 6).queries == ["lunar missions"]
    with pytest.raises(ValueError, match="too many"):
        engine.PrivacyFilter([f"Designated{i:02d}" for i in range(65)], configured=terms)


@pytest.mark.parametrize("query", [
    "2026 Supreme Court ruling", "contract 2026", "US Secret Service pay rules",
    "event on 2026-01-15", "C++ vs C# performance", "[Web] standards comparison",
    "best password manager 2026", "mortgage rate 2026 forecast",
    "precio del oro 2026", "Euro 2024 finals", "coste 2026", "European Council 2026",
    "2024 Euros final", "UEFA 2024 Euros quarter-finals results",
])
def test_public_terms_survive_screening_and_the_editable_plan(query):
    checked = engine.QueryScreen.for_turn("Compare topics", [], [], "").screen([query], 16)
    assert checked.queries == [query]
    assert checked.changed == checked.dropped == 0
    preview = engine.preview_plan(json.dumps({"queries": [query]}), "Compare topics", [], [], "")
    assert engine._parse_plan(preview["plan"]) == (True, [query])


@pytest.mark.parametrize("part,disallowed", [
    ("bid 2050 dollars", "2050"), ("price 2000 EUR", "2000"), ("cost12450", "12450"),
    ("precio 5000 euros", "5000"), ("5000 euros", "5000"), ("coste de 3.200,50", "3.200"),
    ("importe 2000 EUR", "2000"), ("4 200 dólares", "200"), ("EUR 5000", "5000"),
    ("2024 euros final payment", "2024"), ("price 2024 Euros final", "2024"),
    ("coût de 4 200 €", "200"), ("5.000,50 pesos", "5.000"), ("₹२३००", "२३००"),
    ("password manager-synthetic-value", "synthetic-value"),
    ("password: [synthetic-value]", "synthetic-value"),
    ("password: #synthetic-value", "synthetic-value"),
    ("contract id 2026", "2026"), ("invoice 2026-01-15", "2026-01"),
])
def test_private_terms_cannot_survive_final_screen(part, disallowed):
    result = engine.QueryScreen.for_turn("Compare topics", [], [], "").screen(["solar cycle " + part], 6)
    assert result.changed + result.dropped == 1
    assert disallowed not in str(result)


@pytest.mark.parametrize("query", [
    "Acme-Falcon policy", "Acme_Falcon policy", "ＡＣＭＥ ＦＡＬＣＯＮ policy",
])
def test_configured_terms_are_normalized_on_edited_queries(monkeypatch, query):
    monkeypatch.setattr(engine.settings, "private_terms", ("Acme Falcon",))
    screen = engine.QueryScreen.for_turn("Search public sources.", [], [], "")
    assert screen.screen([query], 6) == engine.Screened([], dropped=1)
    with pytest.raises(engine.NoPublicQuery):
        engine.preview_plan(query, "Search public sources.", [], [], "")


@pytest.mark.parametrize("private", [
    "local edition contains seven consecutive private words",
    "édition locale contient sept termes privés consécutifs",
    "内部资料只允许本地整理不得向外发送",
])
def test_copied_passages_do_not_become_public_queries(private):
    item = {"name": "notes.txt", "text": "Start. " + private + ". End."}
    screen = engine.QueryScreen.for_turn("Find references", [], [item], "")
    assert screen.screen([private], 6) == engine.Screened([], dropped=1)


def test_preview_does_not_offer_a_query_that_will_become_plan_metadata():
    result = engine.preview_plan(
        json.dumps({"queries": ["Research: no", "Webb launch"]}), "Find public dates", [], [], "",
    )
    assert result == {"plan": "Webb launch", "screening": {"changed": 0, "dropped": 1}}
    assert engine._parse_plan(result["plan"]) == (True, ["Webb launch"])


def test_preview_screens_fully_redacted_bullets_individually():
    result = engine.preview_plan(
        "Research: yes\n- [REDACTED]\n- Webb launch\n- [redacted]", "Find launch dates", [], [], "",
    )
    assert result == {
        "plan": "Research: yes\n- Webb launch",
        "screening": {"changed": 0, "dropped": 2},
    }
    with pytest.raises(engine.NoPublicQuery):
        engine.preview_plan("Research: yes\n- [REDACTED]", "Find launch dates", [], [], "")


def test_redaction_marker_does_not_relax_metadata_or_decline_rules():
    plan = "Research: yes\n- [REDACTED]\n- Webb launch"
    with pytest.raises(engine.InvalidPlan):
        engine.preview_plan(plan + "\n- [true]", "Find launch dates", [], [], "")
    assert engine.preview_plan(plan + "\nResearch: no", "Find launch dates", [], [], "") == {
        "plan": "Research: no",
    }


def test_screening_counts_both_the_input_and_public_query_limits():
    queries = [f"topic {n}" for n in range(19)]
    result = engine.QueryScreen.for_turn("Compare topics", [], [], "").screen(queries, 6)
    assert result == engine.Screened(queries[:6], dropped=13)


def test_fully_screened_plan_says_what_was_blocked(service, monkeypatch):
    client, _, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]

    async def propose(**kwargs):
        return "Research: yes\n- private.internal"

    monkeypatch.setattr(main, "make_plan", propose)
    result = client.post(f"/api/general/threads/{thread_id}/plan", json={
        "message": "Check public information about Webb", "model": "test-model", "mode": "deep",
    })
    assert result.status_code == 422
    assert "screening" in result.json()["detail"] and "private.internal" not in result.text
    assert main._store().get_thread("alice", thread_id)["messages"] == []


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
