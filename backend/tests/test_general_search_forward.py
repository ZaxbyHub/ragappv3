"""Turn-level controls separating dispatch, public provenance and local work."""

import json
from datetime import UTC, datetime

import pytest

from general_chat import engine
from general_chat.research import DonsetchError

_FILE = {"name": "studio.txt", "text": "Our MoonOlive game uses Three.js. Studio build 821."}
_TURN = {"role": "user", "content": "Tell me about Chile's current energy policy."}


async def _exercise(monkeypatch, message, *, plans=(), files=(), history=(), mode="auto",
                    url="http://worker", outage=False, model="Thinking",
                    answer="I can help with that.", edited="", as_of=None):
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
        yield answer

    monkeypatch.setattr(engine, "_complete_once", plan)
    monkeypatch.setattr(engine, "_completion_deltas", respond)
    monkeypatch.setattr(engine, "run_public_research", research)
    events = [item async for item in engine.run_turn(
        message=message, model=model, model_url="http://local", files=list(files),
        history=list(history), mode=mode, donsetch_url=url, plan=edited, as_of=as_of,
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


@pytest.mark.parametrize("as_of", [None, "2023-03-12T12:00:00+00:00"])
async def test_future_calendar_period_checks_announcements_without_inverting_the_evidence_window(
    monkeypatch, as_of,
):
    message = "Find public events in December 2035."
    now = datetime(2024, 8, 31, 15, tzinfo=UTC)
    clock = engine.research_clock("UTC", message, as_of, observed=now)
    cutoff = datetime.fromisoformat(as_of) if as_of else now
    assert clock.future_period
    assert clock.requested_since.date().isoformat() == "2035-12-01"
    assert clock.requested_until.date().isoformat() == "2035-12-31"
    assert clock.evidence_until == cutoff
    monkeypatch.setattr(engine, "research_clock", lambda *a, **kw: clock)
    _, sent, _, events = await _exercise(
        monkeypatch, message, plans=[_proposal("December 2035 public events")], as_of=as_of,
    )
    assert len(sent) == 1
    assert sent[0]["as_of"] == cutoff.isoformat()
    assert "since" not in sent[0] and sent[0]["allow_scheduled"]
    status = next(event for event in events if event.get("code") == "window")
    assert "since" not in status and status["until"] == cutoff.date().isoformat()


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


@pytest.mark.parametrize("period", ["over the last 5000 days", "for the last 5,000 days"])
async def test_unapplied_range_is_visible_before_search_without_reusing_old_dates(monkeypatch, period):
    _, sent, _, events = await _exercise(
        monkeypatch, f"Search the web for Chile energy policy {period}.",
        history=[_TURN, {"role": "user", "content": "over the last 3 months"}],
        plans=[_proposal("Chile energy policy")],
    )
    assert len(sent) == 1 and sent[0]["freshness_required"]
    assert "since" not in sent[0]
    notices = [
        event for event in events if event["type"] == "warning"
        and "couldn't apply the requested date range" in event["text"]
    ]
    assert len(notices) == 1
    first_query = next(i for i, event in enumerate(events) if event["type"] == "query")
    assert events.index(notices[0]) < first_query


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
    statuses = [e for e in events if e["type"] == "research_status"]
    assert [e["code"] for e in statuses] == [expected]
    assert [e["text"] for e in events if e["type"] == "warning"] == [statuses[0]["text"]]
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
async def test_planner_errors_warn_without_blocking_stable_answers(monkeypatch, caplog, model, failure, code):
    caplog.set_level("INFO", logger=engine.logger.name)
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
    diagnostics = [
        record.getMessage() for record in caplog.records
        if record.name == engine.logger.name and record.getMessage().startswith("General Chat automatic planning")
    ]
    assert diagnostics == [f"General Chat automatic planning outcome={code}"] * 2
    assert all(private not in caplog.text for private in ("Why is the sky blue?", "Cuba today", "malformed plan"))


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
@pytest.mark.parametrize("first", ["Research: no", '{"research":"none","reason":"local","queries":[]}'])
@pytest.mark.parametrize("model", ["Thinking", "Instant"])
async def test_first_person_does_not_veto_public_time_questions(monkeypatch, question, first, model):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, question, plans=[first, _proposal("Cuba news")], model=model,
    )
    assert len(prompts) == 2 and len(sent) == 1
    assert "Independently assess" in prompts[1][0]["content"]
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


async def test_auto_keeps_public_query_after_entire_bullet_is_redacted(monkeypatch):
    monkeypatch.setattr(engine.settings, "private_terms", ("Acme Falcon",))
    prompts, sent, _, events = await _exercise(
        monkeypatch, "Tell me about relations between India and Canada.",
        plans=["Research: yes\n- Acme Falcon\n- India Canada relations"],
    )
    assert len(prompts) == len(sent) == 1
    assert sent[0]["queries"] == ["India Canada relations"]
    assert "Acme Falcon" not in str(sent) + str(events)
    assert "[REDACTED]" not in str(sent) + str(events)
    warnings = [e["text"] for e in events if e["type"] == "warning" and "dropped" in e["text"]]
    assert len(warnings) == 1 and "0 changed, 1 dropped" in warnings[0]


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


# The Auto output contract in backend/general_chat/engine.py at
# ffcd17769b6b4446f0b66320fa40773568b36e56, before the policy switch.
# Keep this independent of the active planner constant.
_PRE_SWITCH_AUTO_FORMAT = """Decide what the user wants separately from the search decision.
Return one JSON object with these four fields and no other text:
{"goal":"answer","context":"continue","research":false,"queries":[]}
Choose goal "talk" for conversation, "answer" for information, "create" for
producing something, "rewrite" for transforming existing material or "review"
for inspection and testing. Any medium or language is valid. Use "new" for an
independent subject and "continue" if earlier constraints matter. Only set
research to true when a public lookup is useful. Put public queries in queries."""


@pytest.mark.parametrize("model", ["Thinking", "Instant"])
@pytest.mark.parametrize("message,attempts,dispatch", [
    ("Tell me about relations between India and Canada.", 1, False),
    ("Check the latest relations between India and Canada.", 2, True),
    ("Search the web for India Canada relations.", 2, True),
])
async def test_classic_preserves_pre_switch_dispatch_after_a_negative(
    monkeypatch, message, attempts, dispatch, model,
):
    # The pre-switch Auto flow retried an explicit lookup only, then sent
    # the accepted second proposal through the same screening as the first.
    monkeypatch.setattr(engine.settings, "auto_policy", "classic")
    prompts, sent, answers, events = await _exercise(
        monkeypatch, message, model=model,
        plans=["Research: no", "Research: yes\n- India Canada relations"],
    )
    assert len(prompts) == attempts
    assert all(_PRE_SWITCH_AUTO_FORMAT in messages[0]["content"] for messages in prompts)
    assert len(sent) == int(dispatch)
    if dispatch:
        assert sent[0]["queries"] == ["India Canada relations"]
    else:
        assert len(answers) == 1
        assert not any(e["type"] in {"query", "research_status", "warning"} for e in events)


async def test_explicit_api_cutoff_gets_one_public_recheck(monkeypatch):
    cutoff = "2025-02-03T12:00:00+00:00"
    for policy in ("classic", "search-first"):
        monkeypatch.setattr(engine.settings, "auto_policy", policy)
        prompts, sent, _, _ = await _exercise(
            monkeypatch, "Tell me about the James Webb Space Telescope.", as_of=cutoff,
            plans=["Research: no", "Research: yes\n- James Webb Space Telescope"],
        )
        assert len(prompts) == 2
        assert len(sent) == 1 and sent[0]["queries"] == ["James Webb Space Telescope"]
        assert sent[0]["as_of"] == cutoff and sent[0]["freshness_required"]


async def test_inherited_or_invalid_cutoff_is_not_a_lookup_instruction(monkeypatch):
    monkeypatch.setattr(engine.settings, "auto_policy", "classic")
    previous = {"role": "user", "content": "Tell me about the Webb telescope as of 2025-02-03."}
    followup = "Tell me more."
    for cutoff in (None, "not-a-date"):
        clock = engine._research_clock(followup, [previous], "UTC", cutoff)
        assert clock.requested_until and clock.requested_until.date().isoformat() == "2025-02-03"
        prompts, sent, answers, _ = await _exercise(
            monkeypatch, followup, history=[previous], as_of=cutoff, plans=["Research: no"],
        )
        assert len(prompts) == len(answers) == 1 and not sent


async def test_explicit_cutoff_cannot_override_local_or_file_scope(monkeypatch):
    for message, files, mode, attempts in [
        ("Tell me about the Webb telescope.", [], "off", 0),
        ("Don't search. Tell me about the Webb telescope.", [], "auto", 0),
        ("What does the attached file say?", [_FILE], "auto", 1),
    ]:
        prompts, sent, answers, _ = await _exercise(
            monkeypatch, message, files=files, mode=mode, as_of="2025-02-03",
            plans=["Research: no"] * attempts,
        )
        assert len(prompts) == attempts and not sent and len(answers) == 1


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


@pytest.mark.parametrize("message", [
    "Don't look this up online. Explain the last message.",
    "Please don’t do a web search, just rewrite my note.",
    "Please do not use the internet.",
    "No-web, please. Write something reassuring.",
    "Web-off. What did I tell you?",
    "Ne cherche pas sur internet, résume mes notes.",
    "Bitte nicht im Internet suchen. Erkläre das Dokument.",
])
async def test_local_instructions_never_reach_planning(monkeypatch, message):
    prompts, sent, replies, events = await _exercise(monkeypatch, message, files=[_FILE])
    assert not prompts and not sent and len(replies) == 1
    assert not any(item["type"] == "research_status" for item in events)


@pytest.mark.parametrize("message", [
    "Look up the renewal date in the attached contract.",
    "Que dit la citation dans le document ?",
    "Summarize the report.",
])
async def test_file_lookup_is_answered_from_local_material(monkeypatch, message):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, message, files=[_FILE],
        plans=['{"research":false,"reason":"local","queries":[]}'],
    )
    assert len(prompts) == 1 and not sent and len(replies) == 1
    assert "Three.js" in str(prompts) and "Three.js" in str(replies)
    assert not any(event["type"] == "research_status" for event in events)


async def test_file_fact_survives_planner_outage(monkeypatch):
    async def interrupted(**kwargs):
        raise TimeoutError

    monkeypatch.setattr(engine, "make_plan", interrupted)
    _, sent, replies, events = await _exercise(
        monkeypatch, "What is the current renewal date in the attached contract?",
        files=[{"name": "contract.txt", "text": "Renewal date is 14 March 2028."}],
    )
    assert not sent and len(replies) == 1
    assert "14 March 2028" in str(replies[0])
    assert [e["code"] for e in events if e["type"] == "research_status"] == ["planner_unavailable"]


@pytest.mark.parametrize("model", ["Instant", "Thinking"])
async def test_mixed_file_question_reassesses_only_the_public_lookup(monkeypatch, model):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "Check public sources for Three.js releases and compare with the attached report.",
        files=[_FILE], model=model,
        plans=['{"research":"none","reason":"local","queries":[]}', _proposal("Three.js releases")],
    )
    assert len(prompts) == 2 and len(sent) == 1
    assert "Independently assess" in prompts[1][0]["content"]
    assert "previous plan did not" not in prompts[1][0]["content"]
    assert sent[0]["queries"][0] == "Three.js releases"
    assert all(term not in str(sent) for term in ("MoonOlive", "studio.txt", "821"))


async def test_ambiguous_file_reference_keeps_both_files_out_of_planning(monkeypatch):
    other = {"name": "history.txt", "text": "Privately researching Ganymede"}
    prompts, sent, replies, _ = await _exercise(
        monkeypatch, "Summarize the attached report.", files=[_FILE, other],
        plans=['{"research":"none","reason":"ambiguous"}'],
    )
    assert not sent and len(replies) == 1
    assert "Several local attachments" in str(prompts)
    assert "Three.js" not in str(prompts) and "Ganymede" not in str(prompts)
    assert engine._referenced_files("Study studio.txt", [_FILE, other]) == [_FILE]
    assert engine._referenced_files("Study both files", [_FILE, other]) == [_FILE, other]
    third = {"name": "other.txt", "text": "Another attachment"}
    assert engine._referenced_files("Study both files", [_FILE, other, third]) == []
    assert engine._referenced_files("Study all files", [_FILE, other, third]) == [_FILE, other, third]


@pytest.mark.parametrize("message", [
    "Who is the president of my chess club?",
    "Who leads our hiking group?",
    "What's a web search?",
    "Help me get through today.",
    "I'm tired today.",
    "Which one is better?",
])
async def test_local_question_or_conversation_does_not_trigger_search_repair(monkeypatch, message):
    reason = "ambiguous" if "better" in message else "stable"
    prompts, sent, replies, events = await _exercise(
        monkeypatch, message, plans=[json.dumps({"research": False, "reason": reason})],
    )
    assert len(prompts) <= 1 and not sent and len(replies) == 1
    assert not any(e["type"] in {"research_status", "warning"} for e in events)


async def test_declined_club_role_does_not_need_public_verification(monkeypatch):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, "Who is the president of my chess club?", plans=["Research: no"] * 2,
    )
    assert len(prompts) <= 2 and not sent and len(replies) == 1
    assert not any(e["type"] in {"research_status", "warning"} for e in events)


@pytest.mark.parametrize("request_text", ["Help me get through today", "Help me make it through tonight"])
async def test_personal_support_after_news_stays_local(monkeypatch, request_text):
    answer = "What has been the hardest part of today?"
    prompts, sent, replies, events = await _exercise(
        monkeypatch, request_text,
        history=[_TURN, {"role": "assistant", "content": "We were discussing energy policy."}],
        plans=["Research: no"] * 2, answer=answer,
    )
    assert len(prompts) <= 1 and not sent and len(replies) == 1
    assert "".join(e["text"] for e in events if e["type"] == "delta") == answer
    assert not any(e["type"] in {"research_status", "warning"} for e in events)


async def test_new_explicit_followup_uses_the_user_subject_after_a_decline(monkeypatch):
    question = "Tell me about relations between India and Canada."
    declined = '{"research":"none","reason":"changing","queries":["stale decline"]}'
    _, sent, _, events = await _exercise(monkeypatch, question, plans=[declined, declined])
    assert not sent and "stale decline" not in str(events)
    reply = "".join(e["text"] for e in events if e["type"] == "delta")
    assert reply
    prompts, sent, _, events = await _exercise(
        monkeypatch, "Search the web for it.",
        history=[{"role": "user", "content": question}, {"role": "assistant", "content": reply}],
        plans=[_proposal("India Canada relations")],
    )
    assert question in str(prompts[0])
    assert [request["queries"] for request in sent] == [["India Canada relations"]]
    assert "stale decline" not in str(prompts) + str(sent) + str(events)


async def test_mixed_deliverable_survives_a_planner_outage(monkeypatch):
    async def interrupted(**kwargs):
        raise TimeoutError

    monkeypatch.setattr(engine, "make_plan", interrupted)
    answer = "Subject: Schedule update\nPlease confirm the launch time with the team."
    _, sent, replies, events = await _exercise(
        monkeypatch, "Draft an email about the latest Webb schedule. Ask the team to confirm launch timing.",
        answer=answer,
    )
    assert not sent and len(replies) == 1
    assert "".join(e["text"] for e in events if e["type"] == "delta") == answer
    statuses = [e for e in events if e["type"] == "research_status"]
    assert [e["code"] for e in statuses] == ["planner_unavailable"]
    assert "No public sources were checked" in statuses[0]["text"]

    _, sent, replies, events = await _exercise(monkeypatch, "What is the latest Webb schedule?")
    assert not sent and not replies
    assert [e["text"] for e in events if e["type"] == "research_status"] == [statuses[0]["text"]]
    assert any(e["type"] == "delta" and "Deep Research" in e["text"] for e in events)


async def test_unsupported_current_claim_in_deliverable_is_guarded_but_code_survives(monkeypatch):
    async def interrupted(**kwargs):
        raise TimeoutError

    monkeypatch.setattr(engine, "make_plan", interrupted)
    code = "~~~js\nconst days = [1, 2];\n~~~"
    _, sent, replies, events = await _exercise(
        monkeypatch, "Draft an email with the latest Webb launch date. Include a short JavaScript example.",
        answer="Webb launched on July 12, 2034.\n" + code,
    )
    assert not sent and len(replies) == 1
    visible = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "2034" not in visible
    assert code in visible
    assert any(e.get("code") == "planner_unavailable" for e in events)


async def test_valid_second_stable_assessment_allows_explanation(monkeypatch):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, "What is the relation between force and mass?",
        plans=['{"research":false,"reason":"stable"}'] * 2,
    )
    assert not sent and len(replies) == 1 and 1 <= len(prompts) <= 2
    assert not any(e["type"] == "research_status" for e in events)


async def test_negative_observation_is_not_a_web_off_instruction(monkeypatch):
    prompts, sent, _, _ = await _exercise(
        monkeypatch, "No research supports this claim about Webb. Search the web for Webb evidence.",
        plans=[_proposal("Webb evidence")],
    )
    assert len(prompts) == 1 and len(sent) == 1


async def test_old_date_does_not_force_a_fresh_search_for_a_rewrite(monkeypatch):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, "Explain that more simply.",
        history=[_TURN, {"role": "user", "content": "As of January 12, 2026."}],
        plans=["Research: no"],
    )
    assert len(prompts) <= 1 and not sent and len(replies) == 1
    assert not any(e["type"] == "research_status" for e in events)


async def test_classic_preserves_explicit_latest_lookup(monkeypatch):
    monkeypatch.setattr(engine.settings, "auto_policy", "classic")
    prompts, sent, replies, events = await _exercise(
        monkeypatch, "What is the latest release of Zig?", plans=["Research: no"] * 2,
    )
    assert len(prompts) == 2 and not sent and not replies
    assert [e["code"] for e in events if e["type"] == "research_status"] == ["declined"]


async def test_fictional_character_keeps_the_name_given_by_the_user(monkeypatch):
    answer = "Captain Mira Voss took command of Starfall Station at dawn."
    prompts, sent, replies, events = await _exercise(
        monkeypatch, "Write a story about Captain Mira Voss, who leads Starfall Station.",
        plans=['{"research":"none","reason":"stable","queries":[]}'], answer=answer,
    )
    assert not sent and len(prompts) <= 1 and len(replies) == 1
    assert "".join(e["text"] for e in events if e["type"] == "delta") == answer
    assert not any(e["type"] in {"research_status", "warning"} for e in events)


async def test_edited_deep_decline_is_final_and_visible(monkeypatch):
    prompts, sent, replies, events = await _exercise(
        monkeypatch, "Research the solar cycle.", mode="deep", edited="Research: no",
    )
    assert not prompts and not sent and len(replies) == 1
    [status] = [e for e in events if e["type"] == "research_status"]
    assert status["code"] == "plan_declined" and status["retryable"] is False
