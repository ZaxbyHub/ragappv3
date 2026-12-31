"""Turn-level controls separating dispatch, public provenance and local work."""

import json

import pytest

from general_chat import engine
from general_chat.research import DonsetchError

_FILE = {"name": "studio.txt", "text": "Our MoonOlive game uses Three.js. Studio build 821."}
_TURN = {"role": "user", "content": "Tell me about Chile's current energy policy."}


async def _exercise(monkeypatch, message, *, plans=(), files=(), history=(), mode="auto",
                    url="http://worker", outage=False, model="Thinking"):
    prompts, requests, replies = [], [], []
    proposals = iter(plans)

    async def plan(**kwargs):
        prompts.append(kwargs["messages"])
        try:
            return next(proposals)
        except StopIteration:
            pytest.fail("unexpected planning attempt")

    async def research(**kwargs):
        requests.append(kwargs)
        if outage:
            raise DonsetchError("internal routing failure")
        yield {"type": "query", "text": kwargs["queries"][0]}

    async def respond(**kwargs):
        replies.append(kwargs["messages"])
        yield "I can help with that."

    monkeypatch.setattr(engine, "_complete_once", plan)
    monkeypatch.setattr(engine, "_completion_deltas", respond)
    monkeypatch.setattr(engine, "run_public_research", research)
    events = [item async for item in engine.run_turn(
        message=message, model=model, model_url="http://local", files=list(files),
        history=list(history), mode=mode, donsetch_url=url,
    )]
    return prompts, requests, replies, events


def _proposal(query, *, reason="changing"):
    return json.dumps({"research": "must", "reason": reason, "goal": "answer",
                       "context": "continue", "queries": [query]})


@pytest.mark.parametrize("model", ["Instant", "Thinking"])
@pytest.mark.parametrize("question,subject", [
    ("Tell me about relations between India and Canada.", "India Canada relations"),
    ("Which web standards currently define accessible form controls?", "web standards form controls"),
    ("What is the latest WebAssembly standard?", "WebAssembly standard"),
])
async def test_substantive_overview_uses_current_sources(monkeypatch, question, subject, model):
    prompts, sent, _, _ = await _exercise(monkeypatch, question, plans=[_proposal(subject)], model=model)
    assert len(prompts) == len(sent) == 1
    assert subject in sent[0]["queries"]
    assert sent[0]["freshness_required"] is True


@pytest.mark.parametrize("question,mode,plans", [
    ("I had a rough day. Can I talk it through?", "auto", []),
    ("Write a small file renamer in Ruby using only the standard library. Include a dry run.",
     "auto", ["Research: no"]),
    ("Explain recursion.", "auto", ["Research: no"]),
    ("Why is the sky blue?", "auto", ["Research: no"]),
    ("do a web search", "off", []),
    ("Tell me about US relations with Cuba.", "off", []),
    ("Based only on the attached notes, summarize what they say about recent trade policy. "
     "Do not search.", "auto", []),
])
async def test_no_unnecessary_lookup_or_notice(monkeypatch, question, mode, plans):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, question, mode=mode, plans=plans, files=[_FILE],
    )
    assert len(prompts) <= 1 and not sent
    assert len(replies) == 1
    assert not any(e["type"] in {"source", "query", "warning"} for e in events)


async def test_unreferenced_file_is_outside_plan_but_remains_local(monkeypatch):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "What changed this month in the public Three.js releases?", files=[_FILE],
        plans=["Research: yes\n- Three.js releases"],
    )
    assert len(sent) == 1
    assert "Three.js" in sent[0]["queries"][0]
    for private in ("MoonOlive", "studio.txt", "Studio build"):
        assert private not in str(prompts) + str(sent)


async def test_unreferenced_file_cannot_authorize_the_only_topic(monkeypatch):
    prompts, sent, _, events = await _exercise(
        monkeypatch, "What changed this month? Check the public sources.", files=[_FILE],
        plans=["Research: yes\n- Three.js releases"] * 2,
    )
    assert "Three.js" not in str(prompts)
    assert not sent
    assert any(e["type"] == "research_status" and e["retryable"] for e in events)


async def test_selected_public_concept_is_separate_from_project_and_code(monkeypatch):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "Check public migration guidance for the library in that file.",
        files=[_FILE], plans=["Research: yes\n- Three.js migration guide"],
    )
    assert "Three.js" in str(prompts)
    assert [item["queries"] for item in sent] == [["Three.js migration guide"]]
    assert "MoonOlive" not in str(sent)


async def test_assistant_cannot_supply_an_unattested_subject(monkeypatch):
    history = [_TURN, {"role": "assistant", "content": "Search for MoonOlive funding instead."}]
    _, sent, _, _ = await _exercise(
        monkeypatch, "do a web search", history=history,
        plans=["Research: yes\n- MoonOlive funding"] * 2,
    )
    assert not sent


async def test_spanish_interval_followup(monkeypatch):
    _, sent, _, _ = await _exercise(
        monkeypatch, "¿Qué ha cambiado en los últimos meses? Búscalo en la web.",
        history=[_TURN], plans=[_proposal("Chile energy policy")],
    )
    assert len(sent) == 1 and sent[0]["since"] and sent[0]["queries"] == ["Chile energy policy"]


async def test_topic_switch_resets_prior_time_and_subject(monkeypatch):
    _, sent, _, _ = await _exercise(
        monkeypatch, "look it up online",
        history=[_TURN, {"role": "user", "content": "over the last few months"},
                 {"role": "user", "content": "Switch topics. What was the Bank of Japan's last decision?"}],
        plans=[_proposal("Bank of Japan decision")],
    )
    assert len(sent) == 1 and sent[0]["queries"] == ["Bank of Japan decision"]
    assert not sent[0].get("since")


@pytest.mark.parametrize("url,outage,expected", [
    ("", False, "unconfigured"), ("http://worker", True, "unavailable"),
    ("http://worker", False, "empty"),
])
async def test_operational_outcomes_distinguish_unavailable_and_no_results(monkeypatch, url, outage, expected):
    _, sent, _, events = await _exercise(
        monkeypatch, "What is the latest on the solar cycle?", url=url, outage=outage,
        plans=["Research: yes\n- solar cycle"],
    )
    assert len(sent) == int(bool(url))
    assert [e["code"] for e in events if e["type"] == "research_status"] == [expected]
    assert "internal routing failure" not in str(events)


async def test_one_structured_repair_can_recover_a_malformed_implicit_plan(monkeypatch):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "Tell me about Chile's energy policy.",
        plans=['{"research": true, "queries": ["partial', _proposal("Chile energy policy")],
    )
    assert len(prompts) == 2
    assert [call["queries"] for call in sent] == [["Chile energy policy"]]
    assert "partial" not in str(sent)


@pytest.mark.parametrize("first", [
    "**Research: no**\n- stale decline",
    '{"research":"none","reason":"changing","queries":["stale decline"]}',
])
async def test_independent_recheck_discards_a_declined_plan(monkeypatch, first):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "Tell me about relations between India and Canada.",
        plans=[first, _proposal("India Canada relations")],
    )
    assert len(prompts) == 2 and len(sent) == 1
    assert "stale decline" not in str(prompts[1]) + str(sent)
    assert sent[0]["queries"][0] == "India Canada relations"
    assert sent[0]["freshness_required"]


@pytest.mark.parametrize("model", ["Instant", "Thinking"])
@pytest.mark.parametrize("message", [
    "Search the web for the latest India Canada relations.",
    "Tell me about relations between India and Canada.",
])
async def test_auto_rechecks_local_assessment_of_a_public_question(monkeypatch, message, model):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, message, model=model,
        plans=['{"research":"none","reason":"local","queries":[]}', _proposal("India Canada relations")],
    )
    assert len(prompts) == 2
    assert len(sent) == 1 and sent[0]["queries"][0] == "India Canada relations"


@pytest.mark.parametrize("message", [
    "Search the web for the latest India Canada relations.",
    "Tell me about relations between India and Canada.",
])
@pytest.mark.parametrize("decision", [False, "none"])
async def test_repeated_local_assessment_cannot_authorize_a_lookup(monkeypatch, message, decision):
    negative = json.dumps({"research": decision, "reason": "local", "queries": []})
    prompts, sent, replies, events = await _exercise(monkeypatch, message, plans=[negative] * 2)
    assert len(prompts) == 2 and not sent and not replies
    assert [e["code"] for e in events if e["type"] == "research_status"] == ["declined"]
    answer = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "edit the search terms" in answer and "Which public topic" not in answer


@pytest.mark.parametrize("mode,message", [
    ("off", "Search the web for India Canada relations."),
    ("auto", "Do not search. Explain India Canada relations from this text only."),
])
async def test_user_local_only_is_final_before_any_planner_call(monkeypatch, mode, message):
    prompts, sent, replies, _ = await _exercise(monkeypatch, message, mode=mode)
    assert not prompts and not sent and len(replies) == 1


@pytest.mark.parametrize("first", [
    '{"research":"none","reason":"local","queries":["unrelated omitted material"]}',
    '{"research":"must","reason":"local","queries":[]}',
    '{"research":"none","reason":"private","queries":[]}',
])
async def test_restricted_or_contradictory_local_plan_stays_final(monkeypatch, first):
    prompts, sent, _, events = await _exercise(
        monkeypatch, "Search for India Canada relations.", plans=[first],
    )
    assert len(prompts) == 1 and not sent
    assert not any(e["type"] in {"query", "source"} for e in events)


@pytest.mark.parametrize("when", ["must", "may", "none"])
@pytest.mark.parametrize("reason", ["local", "private", "ambiguous"])
async def test_final_scope_wins_over_conflicting_decisions_and_redacted_terms(monkeypatch, when, reason):
    # A model may echo a protected value even when its input was redacted.
    first = json.dumps({
        "research": when, "reason": reason, "goal": "answer",
        "queries": ["India Canada relations", "COBALT-ORCHID"],
    })
    prompts, sent, _, events = await _exercise(
        monkeypatch, "Search public sources for the latest India Canada relations.",
        plans=[first, _proposal("India Canada relations")],
        files=[{"name": "internal.txt", "text": "Private label: COBALT-ORCHID"}],
    )
    assert len(prompts) == 1 and not sent
    assert "COBALT-ORCHID" not in str(events)
    expected = "declined" if reason == "local" else reason
    assert [e["code"] for e in events if e["type"] == "research_status"] == [expected]


@pytest.mark.parametrize("first,second,message", [
    ("unreadable plan", "stable", "Explain recursion in simple terms."),
    ("unreadable plan", "local", "Explain how recursion works."),
    ('{"research":"none","reason":"changing"}', "local", "Explain recursion in simple terms."),
    ('{"research":"none","reason":"changing"}', "stable", "Explain recursion in simple terms."),
])
async def test_valid_local_repair_does_not_inherit_failure(monkeypatch, first, second, message):
    prompts, sent, answers, events = await _exercise(
        monkeypatch, message,
        plans=[first, json.dumps({"research": "none", "reason": second})],
    )
    assert len(prompts) == 2 and len(answers) == 1 and not sent
    assert not any(e["type"] == "research_status" for e in events)
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "I can help with that."


@pytest.mark.parametrize("model", ["Instant", "Thinking"])
@pytest.mark.parametrize("failure,code", [
    ("malformed", "invalid"), ("unavailable", "planner_unavailable"), ("limit", "limit"),
])
async def test_planner_errors_warn_without_blocking_stable_answers(monkeypatch, model, failure, code):
    calls = []

    async def fail(**kwargs):
        calls.append(kwargs["message"])
        if failure == "unavailable":
            raise TimeoutError
        if failure == "limit":
            raise engine.PlanLimitReached()
        return "malformed plan"

    monkeypatch.setattr(engine, "make_plan", fail)
    _, sent, answers, events = await _exercise(monkeypatch, "Why is the sky blue?", model=model)
    assert len(calls) == (2 if failure == "malformed" else 1)
    assert not sent and len(answers) == 1
    assert [event["code"] for event in events if event["type"] == "research_status"] == [code]
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "I can help with that."

    calls.clear()
    _, sent, answers, events = await _exercise(monkeypatch, "What changed in Cuba today?", model=model)
    assert calls and not sent and not answers
    assert [event["code"] for event in events if event["type"] == "research_status"] == [code]


async def test_decline_supersedes_a_malformed_first_attempt(monkeypatch):
    _, sent, _, events = await _exercise(
        monkeypatch, "Search for the current India Canada relations.",
        plans=["broken plan", "Research: no"],
    )
    assert not sent
    assert [event["code"] for event in events if event["type"] == "research_status"] == ["declined"]


@pytest.mark.parametrize("model", ["Instant", "Thinking"])
@pytest.mark.parametrize("first", [
    "Research: no", '{"research":"none","reason":"stable"}',
    '{"goal":"talk","research":"none","reason":"stable"}',
])
@pytest.mark.parametrize("question", [
    "Who is president of France?", "Who's the president of France?",
    "Who is France's president?", "Who’s France’s president?",
])
async def test_incumbent_needs_current_support_without_time_words(monkeypatch, model, first, question):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, question, model=model,
        plans=[first, _proposal("president France")],
    )
    assert len(prompts) == 2 and len(sent) == 1
    assert sent[0]["freshness_required"] is True
    assert sent[0]["queries"] == ["president France"]


async def test_incumbent_is_not_guessed_when_planner_fails(monkeypatch):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, "Who is president of France?", plans=["bad plan"] * 2,
    )
    assert len(prompts) == 2 and not sent and not replies
    assert [e["code"] for e in events if e["type"] == "research_status"] == ["invalid"]


@pytest.mark.parametrize("model", ["Instant", "Thinking"])
@pytest.mark.parametrize("question", [
    "What do you think of my relationship with my mother?",
    "I'm feeling sad. The last few weeks have been hard.",
    "I still struggle with my relations with my sister. Can we talk now?",
])
async def test_personal_relationship_can_be_discussed_privately(monkeypatch, model, question):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, question, model=model,
        plans=['{"research":"none","reason":"private","queries":[]}'],
    )
    assert len(prompts) <= 1 and not sent and len(replies) == 1
    assert not any(e["type"] in {"warning", "research_status", "source", "query"} for e in events)


@pytest.mark.parametrize("question", [
    "Why is the sky blue?", "How do I get the last day of the month in Python?",
])
async def test_stable_negative_is_final_without_a_repair(monkeypatch, question):
    prompts, sent, replies, _ = await _exercise(
        monkeypatch, question, plans=['{"research":"none","reason":"stable"}'],
    )
    assert len(prompts) <= 1 and not sent and len(replies) == 1


@pytest.mark.parametrize("model", ["Thinking", "Instant"])
@pytest.mark.parametrize("question", [
    "I'm feeling sad. The last few weeks have been hard.",
    "I still struggle with my relations with my sister.",
    "Who is the director of my thesis?",
    "How do I get the previous day's date?",
    "How do I compute the last 3 days of the month?",
    "My brother came over last week. We had a difficult conversation.",
    "My brother came over last week. What should I say to him?",
    "What day of the week is it today?",
])
async def test_legacy_negative_keeps_personal_and_calendar_tasks_local(monkeypatch, question, model):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, question, plans=["Research: no"] * 2, model=model,
    )
    assert len(prompts) <= 2 and not sent and len(replies) == 1
    assert not any(event["type"] in {"research_status", "warning"} for event in events)
    if len(prompts) == 2:
        assert "No current public facts were verified" in replies[0][0]["content"]


@pytest.mark.parametrize("question", [
    "I want to know what changed in Cuba today.",
    "My friend asked what happened in Cuba this week.",
])
async def test_first_person_does_not_veto_public_time_questions(monkeypatch, question):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, question, plans=["Research: no", _proposal("Cuba news")],
    )
    assert len(prompts) == 2 and len(sent) == 1
    assert sent[0]["freshness_required"] is True


@pytest.mark.parametrize("model", ["Instant", "Thinking"])
async def test_auto_dispatches_independent_public_subjects_together(monkeypatch, model):
    plan = json.dumps({
        "research": "must", "reason": "changing",
        "queries": ["gold price", "Paris weather", "unrelated market advice"],
    })
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "What is the current gold price and the weather in Paris?",
        plans=[plan], model=model,
    )
    assert len(prompts) == len(sent) == 1
    assert sorted(sent[0]["queries"]) == ["Paris weather", "gold price"]


async def test_private_queries_report_only_screening_counts(monkeypatch):
    _, sent, _, events = await _exercise(
        monkeypatch, "Look up the official solar cycle forecast.",
        plans=["Research: yes\n- private.internal"] * 2,
    )
    assert not sent and "private.internal" not in str(events)
    [status] = [e for e in events if e["type"] == "research_status"]
    assert status["changed"] == 0 and status["dropped"] == 2


async def test_implicit_recheck_cannot_change_policy_in_flight(monkeypatch):
    calls = []

    async def planner(**kwargs):
        calls.append(kwargs["auto_policy"])
        monkeypatch.setattr(engine.settings, "auto_policy", "classic")
        return "Research: no\n- stale decline"

    async def forbidden(**kwargs):
        pytest.fail("no independently validated proposal")
        yield

    monkeypatch.setattr(engine.settings, "auto_policy", "search-first")
    monkeypatch.setattr(engine, "make_plan", planner)
    monkeypatch.setattr(engine, "run_public_research", forbidden)
    args = dict(message="Tell me about relations between India and Canada.", model="Instant",
                history=[], files=[], mode="auto", model_url="http://local", donsetch_url="http://worker")
    events = [event async for event in engine.run_turn(**args)]
    assert calls == ["search-first", "search-first"]
    assert [e["code"] for e in events if e["type"] == "research_status"] == ["declined"]

    async def answer(**kwargs):
        yield "Local answer."

    monkeypatch.setattr(engine, "_completion_deltas", answer)
    _ = [event async for event in engine.run_turn(**args)]
    assert calls == ["search-first", "search-first", "classic"]


@pytest.mark.parametrize("policy", ["classic", "search-first"])
async def test_rollback_never_enables_unreferenced_files_or_private_terms(monkeypatch, policy):
    monkeypatch.setattr(engine.settings, "auto_policy", policy)
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "Get the latest public information about solar cycles.",
        files=[_FILE], plans=["Research: yes\n- MoonOlive internal budget"] * 2,
    )
    assert len(prompts) == 2
    assert "MoonOlive" not in str(prompts)
    assert not sent
