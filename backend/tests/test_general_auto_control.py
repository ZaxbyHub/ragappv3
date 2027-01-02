"""Automatic public lookup controls for General Chat follow-ups."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from general_chat import engine

_OBSERVED_AT = datetime(2026, 12, 15, 12, 30, tzinfo=UTC)
_SIX_MONTH_START = datetime(2026, 6, 15, 0, 0, tzinfo=UTC)
_ORIGINAL_RESEARCH_CLOCK = engine.research_clock


async def _run_turn(
    monkeypatch, *, message, plans, history=None, model="instant",
    answer_text="I could not verify this yet.",
):
    planner_calls = []
    worker_calls = []
    answer_calls = []
    scripted_plans = iter(plans)

    async def planner(**kwargs):
        planner_calls.append({
            "message": kwargs["message"],
            "history": kwargs["history"],
            "retry_short": kwargs.get("retry_short", False),
        })
        try:
            return next(scripted_plans)
        except StopIteration:
            pytest.fail("run_turn requested an unplanned planner attempt")

    async def worker(**kwargs):
        worker_calls.append(kwargs)
        yield {"type": "warning", "text": "No public results."}

    async def answer(**kwargs):
        answer_calls.append(kwargs)
        for char in answer_text:
            yield char

    def fixed_clock(timezone_name, clock_message, as_of=None, *, observed=None):
        return _ORIGINAL_RESEARCH_CLOCK(
            timezone_name, clock_message, as_of, observed=_OBSERVED_AT,
        )

    monkeypatch.setattr(engine, "research_clock", fixed_clock)
    monkeypatch.setattr(engine, "make_plan", planner)
    monkeypatch.setattr(engine, "run_public_research", worker)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    monkeypatch.setattr(engine, "embedded", lambda: True)
    events = [event async for event in engine.run_turn(
        message=message,
        history=history or [],
        files=[],
        mode="auto",
        model=model,
        model_url="http://localhost/v1",
        donsetch_url="http://worker",
    )]
    return planner_calls, worker_calls, answer_calls, events


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["instant", "thinking"])
async def test_auto_preserves_us_cuba_subject_in_public_query(monkeypatch, model):
    message = "tell me about us relations with cuba"
    planner_calls, worker_calls, _, _ = await _run_turn(
        monkeypatch,
        message=message,
        model=model,
        plans=["Research: yes\n- US Cuba relations latest news"],
    )

    assert [call["message"] for call in planner_calls] == [message]
    assert [call["retry_short"] for call in planner_calls] == [False]
    assert [call["queries"] for call in worker_calls] == [["US Cuba relations latest news"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message,plans,expected_queries",
    [
        (
            "Find the current gold price and Paris weather.",
            ["Research: yes\n- gold price\n- Paris weather"],
            ["Paris weather", "gold price"],
        ),
        (
            "Find the current gold price; check Paris weather.",
            ["Research: yes\n- gold price\n- Paris weather"],
            ["Paris weather", "gold price"],
        ),
        (
            "Compara el precio actual del oro y el tiempo en París.",
            ["Research: yes\n- precio del oro\n- tiempo en París"],
            ["tiempo en París", "precio del oro"],
        ),
        (
            "Find the current gold price and Paris weather.",
            ["Research: no\n-", "Research: yes\n- gold price\n- Paris weather"],
            ["Paris weather", "gold price"],
        ),
        (
            "Find the current gold price and Paris weather.",
            [
                "Research: no, but search anyway\n- stale",
                "Research: yes\n- gold price\n- Paris weather",
            ],
            ["Paris weather", "gold price"],
        ),
        (
            "Compare Tesla and NVIDIA.",
            ["unreadable proposal", "Research: yes\n- Tesla\n- NVIDIA"],
            ["Tesla", "NVIDIA"],
        ),
        (
            "Find the current gold price and Paris weather.",
            ["Research: yes\n- unrelated old item", "Research: yes\n- Paris weather"],
            ["Paris weather"],
        ),
    ],
)
async def test_auto_worker_payload_matches_independent_tasks_and_recheck(
    monkeypatch, message, plans, expected_queries,
):
    planner_calls, worker_calls, _, _ = await _run_turn(
        monkeypatch, message=message, plans=plans,
    )

    assert len(planner_calls) == len(plans)
    assert [call["queries"] for call in worker_calls] == [expected_queries]


@pytest.mark.asyncio
async def test_current_date_coding_question_stays_local_after_stable_declines(monkeypatch):
    message = "How do I get the current date in Python?"
    stable_no = (
        '{"goal":"answer","context":"new","research":"none",'
        '"reason":"stable","queries":[]}'
    )
    planner_calls, worker_calls, answer_calls, events = await _run_turn(
        monkeypatch,
        message=message,
        plans=[stable_no, stable_no],
        answer_text="Use datetime.date.today() to read the local date.",
    )

    assert [call["retry_short"] for call in planner_calls] == [False, True]
    assert worker_calls == []
    assert len(answer_calls) == 1
    reply = "".join(event["text"] for event in events if event["type"] == "delta")
    assert "datetime.date.today()" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["instant", "thinking"])
async def test_auto_reuses_subject_and_six_month_window_for_web_search_followups(monkeypatch, model):
    first_user = "tell me about us relations with cuba"
    second_user = "you can tell me about the last several months, you have access to web search"
    history_after_a1 = [
        {"role": "user", "content": first_user},
        {"role": "assistant", "content": "I could not access web search to answer that."},
    ]
    history_after_a2 = [
        *history_after_a1,
        {"role": "user", "content": second_user},
        {"role": "assistant", "content": "I still could not browse for current information."},
    ]
    no_plan = 'Research: no\n-'
    sent = []

    for message, history, proposal in (
        (second_user, history_after_a1, "US Cuba relations latest news"),
        ("do a web search", history_after_a2, "United States Cuba relations"),
    ):
        planner_calls, worker_calls, _, _ = await _run_turn(
            monkeypatch,
            message=message,
            history=history,
            model=model,
            plans=[no_plan, f"Research: yes\n- {proposal}"],
        )
        assert [call["message"] for call in planner_calls] == [message, message]
        assert [call["history"] for call in planner_calls] == [history, history]
        assert [call["retry_short"] for call in planner_calls] == [False, True]
        assert len(worker_calls) == 1
        worker_call = worker_calls[0]
        assert worker_call["queries"] == [proposal]
        assert worker_call["freshness_required"] is True
        assert isinstance(worker_call.get("since"), str)
        since = datetime.fromisoformat(worker_call["since"].replace("Z", "+00:00"))
        assert since == _SIX_MONTH_START
        sent.append((worker_call["queries"], worker_call["since"]))

    assert sent[0][0] == ["US Cuba relations latest news"]
    assert sent[1][0] == ["United States Cuba relations"]
    assert sent[0][1] == sent[1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["instant", "thinking"])
@pytest.mark.parametrize(
    "message,history,proposals",
    [
        ("Tell me about relations.", [], ["US Cuba relations latest news"]),
        ("What is the latest on Canada relations?", [], ["US Cuba relations latest news"]),
        (
            "What is the latest on relations?",
            [{"role": "user", "content": "Tell me about Cuba and Haiti relations."}],
            ["Cuba relations latest", "Haiti relations latest"],
        ),
    ],
    ids=["missing-country", "unrelated-country", "ambiguous-prior-subjects"],
)
async def test_auto_does_not_guess_missing_or_unrelated_country_subjects(
    monkeypatch, model, message, history, proposals,
):
    plan = "Research: yes\n- " + "\n- ".join(proposals)
    planner_calls, worker_calls, _, events = await _run_turn(
        monkeypatch,
        message=message,
        history=history,
        model=model,
        plans=[plan] * 2,
    )

    assert [call["retry_short"] for call in planner_calls] == [False, True]
    assert worker_calls == []
    assert any(
        event["type"] == "warning" and "no web request was sent" in event["text"].lower()
        for event in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["instant", "thinking"])
async def test_stable_international_relations_concept_stays_local(monkeypatch, model):
    planner_calls, worker_calls, answer_calls, events = await _run_turn(
        monkeypatch,
        message="What does international relations mean?",
        model=model,
        plans=["Research: no\n-"],
    )

    assert len(planner_calls) <= 1
    assert worker_calls == []
    assert len(answer_calls) == 1
    assert not any(event["type"] in {"source", "query"} for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["instant", "thinking"])
async def test_latest_html_standard_remains_an_eligible_public_lookup(monkeypatch, model):
    planner_calls, worker_calls, _, _ = await _run_turn(
        monkeypatch,
        message="Find the latest HTML standard from the standards body.",
        model=model,
        plans=["Research: yes\n- HTML standard latest"],
    )

    assert [call["retry_short"] for call in planner_calls] == [False]
    assert len(worker_calls) == 1
    assert worker_calls[0]["queries"] == ["HTML standard latest"]
    assert worker_calls[0]["freshness_required"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["instant", "thinking"])
async def test_three_turn_auto_walkthrough_reaches_current_cited_text(monkeypatch, model):
    """A synthetic provider and source exercise the real planner, worker and claim pipeline."""
    import json

    from general_chat import research

    issued = []
    reads = []
    history = []
    fact = "The US and Cuba issued a joint bulletin on December 12, 2026."
    topic = "Cuba United States relations"

    class WorkerTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return _OBSERVED_AT.astimezone(tz)

    class PublicFixture:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def search(self, query):
            issued.append(query)
            return [research.SearchCandidate("Fictional joint bulletin", "https://example.org/news")]

        async def fetch(self, url, *, focus):
            reads.append(url)
            return research.FetchedPage(
                "Fictional joint bulletin", url, fact, event_date="2026-12-12", published_at="2026-12-13",
            )

    async def complete(**kwargs):
        assert kwargs["model"] == model
        if kwargs.get("verify"):
            batch = json.loads(kwargs["messages"][-1]["content"])
            return json.dumps(["yes"] * len(batch["claims"]))
        assert "Private-Zinnia" not in str(kwargs["messages"])
        return json.dumps({
            "goal": "answer", "context": "continue", "research": "must",
            "reason": "changing", "queries": [topic],
        })

    async def answer(**kwargs):
        assert kwargs["structured"]
        assert fact in str(kwargs["messages"])
        yield json.dumps({"claims": [{"text": fact, "source_ids": [1]}]})

    def fixed_clock(zone, message, as_of=None, *, observed=None):
        return _ORIGINAL_RESEARCH_CLOCK(zone, message, as_of, observed=_OBSERVED_AT)

    monkeypatch.setattr(research, "datetime", WorkerTime)
    monkeypatch.setattr(engine, "research_clock", fixed_clock)
    monkeypatch.setattr(engine, "embedded", lambda: True)
    monkeypatch.setattr(engine, "_complete_once", complete)
    monkeypatch.setattr(engine, "stream_embedded_answer", answer)
    monkeypatch.setattr(engine, "run_public_research", research.run_public_research)
    monkeypatch.setattr(research, "DonsetchMCPClient", PublicFixture)
    questions = [
        "tell me about us relations with cuba",
        "you can tell me about the last several months, you have access to web search",
        "do a web search",
    ]
    for index, question in enumerate(questions):
        events = [event async for event in engine.run_turn(
            message=question, history=history, model=model, model_url="http://fixture.invalid",
            mode="auto", files=[{"name": "fixture.txt", "text": "Private label: Private-Zinnia"}],
            donsetch_url="http://worker",
        )]
        assert [event["text"] for event in events if event["type"] == "query"] == [topic]
        assert any(event["type"] == "source" and event["id"] == 1 for event in events)
        visible = "".join(event["text"] for event in events if event["type"] == "delta")
        assert "Cuba" in visible and "December 12, 2026" in visible and "[1]" in visible
        if index:
            assert any(
                event.get("since") == "2026-06-15" and event.get("until") == "2026-12-15"
                for event in events if event["type"] == "research_status"
            )
        history.extend(({"role": "user", "content": question}, {"role": "assistant", "content": visible}))
    assert issued == [topic] * 3
    assert reads == ["https://example.org/news"] * 3
