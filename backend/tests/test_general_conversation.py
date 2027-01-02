"""Conversation, code fidelity and mixed-research regressions for General Chat."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from general_chat import engine
from general_chat.conversation import TurnIntent
from general_chat.research import FetchedPage
from general_chat.store import GeneralStore

_GAME = """```python
head = [snake[0][0] + direction[0], snake[0][1] + direction[1]]
if [dr, dc] != [-direction[0], -direction[1]]:
    stdscr.addch(seg[0], seg[1], ord('o'))
# Café 🐍 [99] and [1]
```"""
_PS = """~~~~powershell
$points = @(1, 2, 3)
Write-Host $points[0] $points[1] $points[99]
~~~~"""
_JS = """````js
const grid = [[0], [1], [99]];
const example = '```';
const text = '[1](https://example.org)';
````"""


def _filter(chunks, allowed):
    stream = engine._CitationFilter(allowed)
    return "".join(stream.feed(chunk) for chunk in chunks) + stream.feed("", final=True)


@pytest.mark.parametrize("allowed", [set(), {1}, {1, 99}])
@pytest.mark.parametrize("literal", [
    _GAME, _PS, _JS, _GAME.replace("\n", "\r\n"),
    "`[99]` and ``data[0] + `tick` + data[1]``",
    "snake[0][1] + direction[1] + data[99]",
    "[1](https://example.org) and \\[99] and [^1]",
    "    items = [99]\n    print(items[0])\n",
    "> ~~~custom\n> return [99]\n> ~~~",
    "- ```\r\n  return [99]\r\n  ```",
    "1. ```notation\n   send [99]\n   ```",
    "```python\nitems = [99]\nprint(items[0])",  # still streaming
])
def test_preserve_literals_at_every_stream_boundary(literal, allowed):
    raw = f"Read this [1].\n\n{literal}\n\n"
    expected = raw if 1 in allowed else raw.replace("Read this [1]", "Read this ")
    assert _filter(raw, allowed) == expected
    for split in range(len(raw) + 1):
        assert _filter((raw[:split], raw[split:]), allowed) == expected


def test_filter_resumes_after_fence_and_does_not_coerce_arbitrary_numbers():
    text = _GAME + "\nA real reference [1] and a missing reference [99]."
    assert _filter(text, {1}) == text.replace("missing reference [99]", "missing reference ")
    assert _filter(["`[²]`", " x[1234567890]"], set()) == "`[²]` x[1234567890]"


def test_inline_index_cannot_supply_support_from_an_uncited_source():
    from general_chat.grounding import GroundingFilter

    pages = [
        (1, FetchedPage("Source one", "https://example.org/one", "Launched January 7, 2026.")),
        (2, FetchedPage("Source two", "https://example.org/two", "Launched January 8, 2026.")),
    ]
    text = "For `values[1]`, the launch was January 7, 2026 [2]."
    ground = GroundingFilter(pages)
    assert "January 7" not in ground.feed(text, final=True)
    supported = text.replace("January 7", "January 8")
    assert GroundingFilter(pages).feed(supported, final=True) == supported


def test_planner_can_resolve_a_named_public_library_without_receiving_pasted_code():
    request = "Check the latest `example-kit` documentation.\n```\nprivate_variable[1]\n```"
    projected = engine._messages_for_plan(request, [], [])[-1]["content"]
    assert "example-kit" in projected and "private_variable" not in projected


async def _turn(monkeypatch, *, message, reply, history=None, files=None, mode="auto",
                plan="", planner=None, worker=None, embedded=True, model="local"):
    calls = []

    def forbidden(**kwargs):
        pytest.fail("unexpected planner or web call")

    async def answer(**kwargs):
        calls.append(kwargs)
        for char in reply:
            yield char

    async def verify(**kwargs):
        assert kwargs["verify"] is True
        batch = json.loads(kwargs["messages"][1]["content"])
        passages = {item["id"]: item["passage"] for item in batch["sources"]}
        return json.dumps([
            "yes" if all(
                claim["statement"].strip() == passages[i].strip() for i in claim["citations"]
            ) else "no"
            for claim in batch["claims"]
        ])

    monkeypatch.setattr(engine, "make_plan", planner or forbidden)
    monkeypatch.setattr(engine, "run_public_research", worker or forbidden)
    monkeypatch.setattr(engine, "_completion_deltas", answer)
    monkeypatch.setattr(engine, "_complete_once", verify)
    monkeypatch.setattr(engine, "embedded", lambda: embedded)
    events = [event async for event in engine.run_turn(
        message=message, history=history or [], files=files or [], mode=mode,
        model=model, model_url="http://localhost/v1", donsetch_url="http://worker", plan=plan,
    )]
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    return text, calls, events


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["instant", "thinking"])
@pytest.mark.parametrize("message,reply", [
    ("I’ve had a rough day. I just want to vent.", "That sounds exhausting. I'm listening."),
    ("Give me three funny names for a cat.", "Chairman Meow, Biscuit, and Count Scratchula."),
    ("Make this paragraph warmer and keep it to two sentences.", "Thanks for the update. I appreciate it."),
    ("Write a PowerShell script to group this CSV by team and sum hours.", _PS),
    ("Build a small sorting game in Python.", _GAME),
])
async def test_direct_auto_does_not_plan_or_demand_evidence(monkeypatch, message, reply, model):
    text, calls, events = await _turn(
        monkeypatch, message=message, reply=reply, model=model,
        files=[{"name": "notes.txt", "text": "Material to use."}],
    )
    assert text == reply
    assert len(calls) == 1 and not calls[0]["structured"]
    assert "Cite each fact" not in calls[0]["messages"][0]["content"]
    assert "Material to use." in calls[0]["messages"][-1]["content"]
    assert not any(e["type"] in {"source", "query", "warning"} for e in events)


@pytest.mark.asyncio
async def test_ambiguous_conversation_does_not_announce_research_that_never_happened(monkeypatch):
    async def planner(**kwargs):
        return json.dumps({"goal": "talk", "context": "continue", "research": False, "queries": []})

    reply = "It sounds like the waiting is wearing you down. What happened after lunch?"
    text, calls, events = await _turn(
        monkeypatch, message="And the rest of the afternoon dragged on forever.",
        history=[{"role": "user", "content": "I waited three hours to hear back."}],
        planner=planner, reply=reply,
    )
    assert text == reply and "Listen and respond" in calls[0]["messages"][0]["content"]
    assert "three hours" in str(calls[0]["messages"])
    assert all(e["type"] in {"delta", "progress"} for e in events)
    assert not any("research" in e["text"].lower() for e in events if e["type"] == "progress")


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [[], [
    {"role": "user", "content": "Tell me the latest diplomatic developments."},
    {"role": "assistant", "content": "An earlier unrelated news answer [1]."},
]])
async def test_unavailable_docs_do_not_replace_the_requested_work(monkeypatch, prior):
    plans = []

    async def planner(**kwargs):
        plans.append(kwargs)
        return json.dumps({
            "goal": "create", "context": "new", "research": True, "queries": ["[REDACTED]"],
        })

    text, calls, events = await _turn(
        monkeypatch, history=prior, planner=planner,
        message="Write me a snake game in Python using the latest in three.js techniques.",
        reply="Should I use Python for the game logic and Three.js for the browser?\n" + _GAME,
    )
    assert len(plans) == 2 and any(e["type"] == "warning" for e in events)
    assert len(calls) == 1 and not calls[0]["structured"]
    assert text.startswith("Should I use Python") and text.endswith(_GAME)
    assert "unrelated news" not in str(calls[0]["messages"])
    assert "no usable public passages" in str(calls[0]["messages"]).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "deep"])
async def test_mixed_answer_separates_grounded_prose_from_code(monkeypatch, mode):
    searches = []

    async def worker(**kwargs):
        searches.append(kwargs)
        page = FetchedPage(title="Example docs", url="https://example.org/docs",
                           text="The release date is January 1, 2026.")
        yield {"type": "source", "id": 1, "url": page.url, "title": page.title, "_page": page}

    async def planner(**kwargs):
        return "Research: yes\n- example docs release date"

    reply = "The release date is January 1, 2026 [1].\n" + _GAME + "\nIt shipped May 7, 2099 [1]."
    text, calls, events = await _turn(
        monkeypatch, message="Check the latest Example release date and write a Python game.",
        reply=reply, planner=planner, worker=worker, mode=mode,
        plan="Research: yes\n- example docs release date" if mode == "deep" else "",
    )
    assert len(searches) == 1 and searches[0]["deep"] == (mode == "deep")
    assert not calls[0]["structured"]
    assert _GAME in text and "January 1, 2026 [1]" in text
    assert "2099" not in text and "couldn’t verify" not in text
    assert any(e["type"] == "warning" and "left out" in e["text"] for e in events)


@pytest.mark.asyncio
async def test_code_still_passes_private_and_hidden_reasoning_filters(monkeypatch):
    text, _, _ = await _turn(
        monkeypatch, mode="off", message="Write a script. Private label: COBALT-ORCHID",
        reply="<think>secret internal steps</think>\n```ps1\n$x[0] = 'COBALT-ORCHID'\n```",
    )
    assert "internal steps" not in text and "COBALT" not in text
    assert "$x[0] = '[REDACTED]'" in text


def test_prior_code_survives_planning_and_bounded_answer_context(monkeypatch):
    fixed_now = datetime(2035, 4, 5, 23, 59, 59, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(engine, "datetime", FrozenDateTime)
    code = "```python\n" + "x = items[1]\n" * 500 + "return items[99]\n```"
    history = [{"role": "assistant", "content": code}]
    answer = engine._messages_for_answer("Now do QA on the program.", history, [], [], False)
    assert answer[1]["content"] == code
    assert "not run" in answer[0]["content"].lower()
    plan = engine._messages_for_plan("Check the latest API.", history, [])
    assert "x = items\n" not in plan[1]["content"]
    assert "Today's date (UTC) is 2035-04-05." in plan[0]["content"]


@pytest.mark.asyncio
async def test_stream_save_and_reload_keep_code_identical(monkeypatch, tmp_path):
    from general_chat import main

    raw = "\n\n".join((_GAME, _PS, _JS)) + "\n"
    store = GeneralStore(tmp_path)
    key = store.create_thread("alice")["id"]

    async def answer(**kwargs):
        for char in raw:
            yield char

    monkeypatch.setattr(engine, "_completion_deltas", answer)
    frames = [json.loads(line) async for line in main._turn_events(
        store=store, owner="alice", thread_id=key, message="Write a game in Python.",
        model="Instant", mode="off", plan="", history=[], files=[], donsetch_url="",
    )]
    assert frames[-1] == {"type": "done"}
    assert "".join(e["text"] for e in frames if e["type"] == "delta") == raw
    for _ in range(2):
        reopened = GeneralStore(tmp_path)
        assert reopened.get_thread("alice", key)["messages"][0]["content"].encode() == raw.encode()
        assert reopened.get_thread("bob", key) is None


@pytest.mark.asyncio
async def test_vent_followup_is_local_but_change_to_news_still_searches(monkeypatch):
    history = [{"role": "user", "content": "I just want to vent."},
               {"role": "assistant", "content": "I'm here. What happened?"}]
    text, calls, _ = await _turn(
        monkeypatch, history=history, message="My presentation went badly.", reply="That sounds hard.",
    )
    assert text == "That sounds hard."
    assert "What happened?" in str(calls[0]["messages"])

    async def planner(**kwargs):
        return "Research: yes\n- transit strike current status"

    searches = []

    async def worker(**kwargs):
        searches.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, history=history, message="What's the latest on the transit strike?",
        planner=planner, worker=worker, reply="I couldn't confirm a change.",
    )
    assert searches == ["transit strike current status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "deep"])
async def test_public_search_keeps_project_identifiers_local_without_losing_the_topic(monkeypatch, mode):
    raw = "Research: yes\n- Blue Bird migration\n- Sea-Glass upgrade\n- Comet42 guide\n- Three.js migration guide"
    sent = []

    async def planner(**kwargs):
        return raw

    async def worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    _, calls, _ = await _turn(
        monkeypatch, mode=mode, message="Look up the latest Three.js migration guide.",
        planner=planner, plan=raw if mode == "deep" else "", worker=worker,
        history=[{"role": "user", "content": "The codename is Comet42."}],
        files=[{"name": "notes.md", "text": 'Project Bluebird needs a migration guide. Project "Sea Glass".',
                "source": "project"}],
        reply="I can still help with Bluebird locally.",
    )
    assert sent == ["Three.js migration guide"]
    assert "Bluebird" in str(calls[0]["messages"])
    assert "Sea Glass" in str(calls[0]["messages"])


@pytest.mark.asyncio
async def test_fresh_auto_drops_unrelated_short_context_terms_but_keeps_requested_parts(monkeypatch):
    sent = []

    async def planner(**kwargs):
        return "Research: yes\n- OrbitBus timetable\n- Citrine staffing\n- OrbitBus fares"

    async def worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, mode="auto", message="Check the latest OrbitBus timetable and fares.",
        files=[{"name": "notes.txt", "text": "Discuss Citrine staffing internally."}],
        planner=planner, worker=worker, reply="I could not verify the current fares.",
    )
    assert sent == ["OrbitBus timetable", "OrbitBus fares"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first,files,history", [
    ("Citrine staffing", [], []),
    ("OrbitBus timetable Citrine staffing", [], []),
    ("OrbitBus timetable Citrine", [{"name": "memo.txt", "text": "Discuss Citrine internally."}], []),
    ("OrbitBus timetable Citrine", [], [{"role": "user", "content": "Discuss Citrine internally."}]),
])
async def test_auto_checks_the_first_candidate_even_on_a_fresh_thread(monkeypatch, first, files, history):
    sent = []

    async def planner(**kwargs):
        return f"Research: yes\n- {first}\n- OrbitBus timetable"

    async def worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, message="Check the latest OrbitBus timetable.", files=files, history=history,
        planner=planner, worker=worker, reply="I could not verify that timetable.",
    )
    assert sent == ["OrbitBus timetable"]


@pytest.mark.asyncio
@pytest.mark.parametrize("files", [[], [{"name": "notes.txt", "text": "Discuss Citrine staffing internally."}]])
async def test_auto_cannot_append_an_unrequested_topic_to_a_requested_part(monkeypatch, files):
    sent = []

    async def planner(**kwargs):
        return (
            "Research: yes\n- OrbitBus timetable\n- OrbitBus fares Citrine staffing"
            "\n- OrbitBus fares"
        )

    async def worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, message="Check the latest OrbitBus timetable and fares.", files=files,
        planner=planner, worker=worker, reply="I could not verify the current fares.",
    )
    assert sent == ["OrbitBus timetable", "OrbitBus fares"]


@pytest.mark.asyncio
async def test_auto_rechecks_retry_and_never_sends_an_unrelated_short_query(monkeypatch):
    attempts = []

    async def planner(**kwargs):
        attempts.append(kwargs.get("retry_short", False))
        return "Research: yes\n- Citrine staffing"

    _, _, events = await _turn(
        monkeypatch, message="OrbitBus fares?", planner=planner, reply="I cannot verify the fares.",
    )
    assert attempts == [False, True]
    assert any("no web request was sent" in event.get("text", "") for event in events)


def test_public_project_name_in_user_question_remains_searchable():
    request = "What are the latest releases from Project Gutenberg?"
    assert not engine.PrivacyFilter.from_context(request, for_query=True).contains("Project Gutenberg")
    private = [{"text": "Project Bluebird needs the Three.js migration guide."}]
    screened = engine.PrivacyFilter.from_context(request, files=private, for_query=True)
    assert screened.contains("BLUE-BIRD")
    assert not screened.contains("Three.js migration guide")
    assert not engine.PrivacyFilter.from_context(request, files=private).contains("Bluebird")


@pytest.mark.asyncio
async def test_auto_does_not_substitute_another_subject_for_a_named_one(monkeypatch):
    queries, attempts = [], []

    async def planner(**kwargs):
        attempts.append(kwargs.get("retry_short", False))
        return "Research: yes\n- " + ("OrbitBus timetable" if attempts[-1] else "Citrine timetable")

    async def worker(**kwargs):
        queries.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, message="Check the latest OrbitBus timetable.", planner=planner, worker=worker,
        reply="I could not verify the timetable.",
    )
    assert queries == ["OrbitBus timetable"]
    assert attempts == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["OrbitBus Citrine fares", "Citrine OrbitBus fares"])
async def test_auto_inherits_only_the_requested_subject_not_a_collection_of_prior_terms(monkeypatch, extra):
    queries = []

    async def planner(**kwargs):
        return f"Research: yes\n- OrbitBus timetable\n- {extra}\n- OrbitBus fares"

    async def worker(**kwargs):
        queries.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, message="Check the latest timetable and fares.",
        history=[{"role": "user", "content": "Let's discuss OrbitBus and Citrine internally."}],
        planner=planner, worker=worker, reply="I could not verify those details.",
    )
    assert queries == ["OrbitBus timetable", "OrbitBus fares"]


@pytest.mark.asyncio
async def test_auto_does_not_guess_between_competing_inherited_subjects(monkeypatch):
    calls = []

    async def planner(**kwargs):
        calls.append(kwargs.get("retry_short", False))
        return "Research: yes\n- OrbitBus timetable\n- Citrine timetable"

    await _turn(
        monkeypatch, message="Check the latest timetable.",
        history=[{"role": "user", "content": "Let's discuss OrbitBus and Citrine internally."}],
        planner=planner, reply="Which timetable do you mean?",
    )
    assert calls == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("message,previous,query", [
    ("When did it first ship?", "Tell me about Python 3.12.", "Python 3.12 release date"),
    ("What is the latest news on artificial intelligence?", "", "AI latest news"),
    ("東京の最新の天気は？", "", "東京 天気"),
])
async def test_auto_recognizes_a_resolved_subject_without_replaying_the_prompt(monkeypatch, message, previous, query):
    queries = []

    async def planner(**kwargs):
        assert not kwargs.get("retry_short")
        return "Research: yes\n- " + query

    async def worker(**kwargs):
        queries.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, message=message, history=[{"role": "user", "content": previous}] if previous else [],
        planner=planner, worker=worker, reply="I don't have a verified answer.",
    )
    assert queries == [query]


@pytest.mark.asyncio
async def test_auto_retries_a_translation_using_the_original_public_name(monkeypatch):
    prompts, sent = [], []

    async def complete(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        return "Research: yes\n- " + ("Germany latest news" if len(prompts) == 1 else "Alemania últimas noticias")

    async def worker(**kwargs):
        sent.extend(kwargs["queries"])
        yield {"type": "warning", "text": "No public results."}

    monkeypatch.setattr(engine, "_complete_once", complete)
    monkeypatch.setattr(engine, "run_public_research", worker)
    _ = [event async for event in engine.run_turn(
        message="¿Cuáles son las últimas noticias de Alemania?", history=[], files=[], mode="auto",
        model="local", model_url="http://localhost/v1", donsetch_url="http://worker",
    )]
    assert len(prompts) == 2 and "original language" in prompts[1]
    assert sent == ["Alemania últimas noticias"]


@pytest.mark.asyncio
async def test_auto_resolves_a_public_subject_from_a_referenced_file_and_keeps_the_cutoff(monkeypatch):
    sent = []
    message = "Find the migration guide for the library in the attached file as of 2026-12-28."
    clock = engine.research_clock("UTC", message, observed=datetime(2026, 12, 29, tzinfo=UTC))
    monkeypatch.setattr(engine, "research_clock", lambda *_: clock)

    async def planner(**kwargs):
        return "Research: yes\n- Three.js migration guide 2026-12-28"

    async def worker(**kwargs):
        sent.append((kwargs["queries"], kwargs["as_of"], kwargs["freshness_required"]))
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, message=message,
        files=[{"name": "notes.txt", "text": "Project Bluebird uses Three.js."}],
        planner=planner, worker=worker, reply="I could not verify the migration guide.",
    )
    # A valid calendar date is a public search term. Keep the exact,
    # timezone-aware cutoff separate so it remains binding on the worker.
    assert sent == [(["Three.js migration guide 2026-12-28"], "2026-12-28T23:59:59.999999+00:00", True)]


@pytest.mark.asyncio
async def test_auto_preserves_the_prior_public_topic_when_the_user_corrects_the_date(monkeypatch):
    message = "as of December 28th 2026"
    clock = engine.research_clock("UTC", message, observed=datetime(2026, 12, 29, tzinfo=UTC))
    monkeypatch.setattr(engine, "research_clock", lambda *_: clock)
    sent = []

    async def planner(**kwargs):
        return "Research: yes\n- US Cuba relations latest news"

    async def worker(**kwargs):
        sent.append((kwargs["queries"], kwargs["as_of"], kwargs["freshness_required"]))
        yield {"type": "warning", "text": "No public results."}

    await _turn(
        monkeypatch, message=message,
        history=[{"role": "user", "content": "Tell me the latest on US relations with Cuba."}],
        planner=planner, worker=worker, reply="I could not verify the latest developments.",
    )
    assert sent == [(["US Cuba relations latest news"], "2026-12-28T23:59:59.999999+00:00", True)]


@pytest.mark.asyncio
async def test_project_name_stays_local_even_without_a_selected_file(monkeypatch):
    planned = []

    async def complete(**kwargs):
        planned.extend(kwargs["messages"])
        return "Research: yes\n- Sea Glass release notes\n- Three.js migration guide"

    monkeypatch.setattr(engine, "_complete_once", complete)
    result = await engine.make_plan(
        message="In Sea Glass, look up the latest Three.js migration guide.", history=[], files=[],
        model="local", model_url="http://localhost/v1", project_name="Sea Glass",
    )
    assert planned and "Sea Glass" not in str(planned)
    assert "Sea Glass" not in result and "Three.js migration guide" in result


@pytest.mark.asyncio
async def test_oversize_history_disclosed_instead_of_truncated_program(monkeypatch):
    code = "```python\n" + "z = private_array[1]\n" * 1_500 + "return z\n```"
    _, calls, _ = await _turn(
        monkeypatch, history=[{"role": "assistant", "content": code}],
        message="Review this program.", reply="Could you attach the source?",
    )
    messages = calls[0]["messages"]
    assert "private_array" not in str(messages)
    assert "did not fit" in messages[0]["content"]


@pytest.mark.asyncio
async def test_unclosed_researched_block_does_not_hide_invented_facts(monkeypatch):
    async def worker(**kwargs):
        page = FetchedPage(title="Docs", url="https://example.org/docs", text="Released in 2025.")
        yield {"type": "source", "id": 1, "url": page.url, "title": page.title, "_page": page}

    text, _, _ = await _turn(
        monkeypatch, worker=worker, message="Write a Python example with the latest release date.",
        plan="Research: yes\n- official release date", reply="```text\nIt shipped June 4, 2099 [1].",
    )
    assert "2099" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["Elixir", "F#", "Julia", "Gleam", "ExampleLang", ""])
async def test_local_build_does_not_depend_on_a_language_catalog(monkeypatch, language):
    request = "Build a function to count equal adjacent pairs"
    if language:
        request += f" in {language}"
    literal = f"```{language}\nvalues[0] == values[1]\n```"
    text, calls, _ = await _turn(monkeypatch, message=request, reply=literal)
    assert text == literal
    assert calls[0]["messages"][-1]["content"].endswith(request)
    assert not calls[0]["structured"]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_text, response", [
    ("Rewrite this letter in a gentle tone.", "Dear Sam, thank you for listening."),
    ("Compose a poem about an old railway station.", "The clock keeps time for empty trains."),
    ("Tell me a story about the moon.", "Once, the moon asked for a night off."),
])
async def test_writing_gets_the_requested_output_without_public_planning(monkeypatch, request_text, response):
    text, calls, _ = await _turn(monkeypatch, message=request_text, reply=response)
    assert text == response
    assert "requested format" in calls[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_locally_planned_unfamiliar_task_keeps_the_work_and_checks_public_facts(monkeypatch):
    async def planner(**kwargs):
        return json.dumps({
            "goal": "create", "context": "new", "research": True,
            "queries": ["regional train schedule effective date"],
        })

    queries = []

    async def worker(**kwargs):
        queries.extend(kwargs["queries"])
        page = FetchedPage(title="Timetable", url="https://example.org/train",
                           text="The timetable takes effect on March 2, 2026.")
        yield {"type": "source", "id": 1, "url": page.url, "title": page.title, "_page": page}

    answer = "The timetable takes effect on March 2, 2026 [1].\n```diagram\nA[99] --> B[1]\n```"
    text, calls, _ = await _turn(
        monkeypatch, planner=planner, worker=worker, reply=answer,
        message="A diagram of the current regional train schedule, please.",
        history=[{"role": "user", "content": "An unrelated topic."}],
    )
    assert queries == ["regional train schedule effective date"]
    assert "unrelated topic" not in str(calls[0]["messages"])
    assert not calls[0]["structured"] and text == answer


@pytest.mark.asyncio
async def test_mixed_email_keeps_private_notes_local_and_researches_a_quoted_subject(monkeypatch):
    async def planner(**kwargs):
        return json.dumps({
            "goal": "create", "context": "continue", "research": True,
            "queries": ["SampleKit official release"],
        })

    queries = []

    async def worker(**kwargs):
        queries.extend(kwargs["queries"])
        page = FetchedPage(title="Bulletin", url="https://example.org/news",
                           text="SampleKit shipped on March 2, 2026.")
        yield {"type": "source", "id": 1, "url": page.url, "title": page.title, "_page": page}

    draft = "Hi team,\nSampleKit shipped on March 2, 2026 [1].\nSee you in the north room!"
    text, calls, _ = await _turn(
        monkeypatch, planner=planner, worker=worker, reply=draft,
        message="Draft a friendly email about the latest `SampleKit` update using my notes.",
        files=[{"name": "meeting.txt", "text": "We will meet in the north room."}],
    )
    assert queries == ["SampleKit official release"]
    assert "north room" in calls[0]["messages"][-1]["content"]
    assert text == draft and not calls[0]["structured"]


@pytest.mark.parametrize("invalid", [
    '{"goal":"create","research":true,"queries":["partial',
    '{"goal":"create","queries":["missing decision"]}',
    'Internal note\n{"research":true,"queries":["raw"]}',
    'Research: yes\nGoal: create\n- raw',
    '{"research":false,"queries":["stale"]}',
])
def test_automatic_planner_never_searches_routing_metadata(invalid):
    _, enabled, queries = engine._auto_plan(invalid, TurnIntent())
    assert not enabled and not queries


def test_followup_keeps_the_exact_file_beyond_the_recent_window():
    history = [
        {"role": "user", "content": "Keep the name choose_item."},
        {"role": "assistant", "content": _JS},
        *[{"role": "user", "content": f"Side topic {i}"} for i in range(25)],
        {"role": "user", "content": "Correction: use choose_point instead."},
    ]
    result = engine._messages_for_answer("Rename the function in my file.", history, [], [], False)
    assert result[1]["content"] == "Keep the name choose_item."
    assert result[2]["content"] == _JS
    assert result[-2]["content"] == "Correction: use choose_point instead."
    assert len(result) <= 2 + engine._MAX_HISTORY_MESSAGES


def test_followup_prefers_a_named_older_file_over_a_recent_example():
    history = [
        {"role": "user", "content": "Use a stable sort in ledger.fn."},
        {"role": "assistant", "content": "```example\nledger[1]\n```"},
        *[{"role": "user", "content": f"Side topic {i}"} for i in range(25)],
        {"role": "assistant", "content": "demo.xx\n```unrelated\nrows[3]\n```"},
    ]
    result = engine._messages_for_answer("Edit ledger.fn to use the new key.", history, [], [], False)
    assert result[1:3] == history[:2]


@pytest.mark.parametrize("artifact", ["The original letter with all three dates.", _JS])
def test_long_detour_does_not_displace_a_named_document_or_its_correction(artifact):
    history = [
        {"role": "user", "content": "Save this draft as agenda.xyz."},
        {"role": "assistant", "content": artifact},
        {"role": "user", "content": "Unrelated question."},
        {"role": "assistant", "content": "aside " * 5_000},
        {"role": "user", "content": "Correction: use Thursday instead."},
    ]
    messages = engine._messages_for_answer("Edit agenda.xyz with that correction.", history, [], [], False)
    assert messages[1:-1] == [*history[:2], history[-1]]


def test_unrelated_draft_does_not_retrieve_an_old_program():
    history = [
        {"role": "assistant", "content": _JS},
        *[{"role": "user", "content": f"Side topic {i}"} for i in range(25)],
    ]
    messages = engine._messages_for_answer("Write an invitation for the team.", history, [], [], False)
    assert history[0] not in messages


@pytest.mark.asyncio
async def test_implied_followup_keeps_the_prior_exchange_and_correction(monkeypatch):
    history = [
        {"role": "user", "content": "Let Sam know that the meeting moved to Tuesday."},
        {"role": "assistant", "content": "Will it still be at noon?"},
        {"role": "user", "content": "Yes. Correction, make that Wednesday."},
    ]
    _, calls, _ = await _turn(
        monkeypatch, message="Write a follow-up email.", history=history,
        reply="Hi Sam, see you on Wednesday at noon.",
    )
    assert calls[0]["messages"][1:-1] == history
    assert "latest correction" in calls[0]["messages"][0]["content"]
    assert "Wednesday" in str(engine._messages_for_plan("Write a summary.", history, []))


def test_current_pasted_input_is_not_silently_cut_off_after_10000_characters():
    message = "Edit this file.\n```\n" + "x = [1]\n" * 1500 + "return x[0]\n```\nChange only the last line."
    result = engine._messages_for_answer(message, [], [], [], False)
    assert result[-1]["content"].endswith(message)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["", "custom-build-language", "raku", "haskell"])
async def test_program_text_does_not_request_research(monkeypatch, label):
    sample = f"```{label}\nsearch('latest release'); current = buffer[1]\n```"
    message = f"Please refactor this.\n{sample}"
    text, calls, _ = await _turn(monkeypatch, message=message, reply=sample)
    assert text == sample
    assert sample in calls[0]["messages"][-1]["content"]
    plan = engine._messages_for_plan(f"{message}\nCheck the official docs.", [], [])
    assert "buffer" not in plan[-1]["content"] and "official docs" in plan[-1]["content"]


@pytest.mark.parametrize("question", [
    "What port does the service use?",
    "What is the format of a public report?",
    "How do tides make a current?",
    "When was the last launch of the test program?",
])
def test_factual_questions_containing_action_words_remain_questions(question):
    assert engine.turn_intent(question, []) == TurnIntent()


@pytest.mark.asyncio
async def test_web_off_takes_precedence_and_still_delivers_the_work(monkeypatch):
    draft = "Hello team, here’s the proposed agenda."
    text, calls, events = await _turn(
        monkeypatch, mode="off", message="Draft an email using the latest recommendations.",
        reply=draft, plan="Research: yes\n- current recommendations",
    )
    assert text == draft
    assert "Web access is off" in calls[0]["messages"][0]["content"]
    assert not any(e["type"] in {"query", "source", "warning"} for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "Write a binary search function for a sorted array.",
    "Refactor `search('latest release')` to return an empty list on error.",
])
async def test_search_as_a_program_operation_stays_local(monkeypatch, message):
    text, calls, _ = await _turn(monkeypatch, message=message, reply="Here is one approach.")
    assert text == "Here is one approach."
    assert message in calls[0]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_review_cannot_turn_a_model_claim_into_a_test_receipt(monkeypatch):
    sample = '```example\noutput("All tests passed.")\nreturn items[1]\n```'
    text, calls, events = await _turn(
        monkeypatch, message="Can you run QA on that program?",
        history=[{"role": "assistant", "content": sample}],
        reply="I ran it. All tests passed.\nCheck the empty input case.\n" + sample,
    )
    assert text.startswith("**Static review only.** No code was run.")
    assert "I ran it" not in text and "All tests passed." not in text.split("```")[0]
    assert "Check the empty input case." in text and text.endswith(sample)
    assert "No execution results" in calls[0]["messages"][0]["content"]
    assert all("I ran it" not in event.get("text", "") for event in events)


@pytest.mark.asyncio
async def test_reviewing_a_letter_does_not_produce_a_programming_report(monkeypatch):
    reply = "The date is clear. I’d put the invitation first."
    text, calls, _ = await _turn(
        monkeypatch, message="Please review this letter for tone.", reply=reply,
        history=[{"role": "assistant", "content": _JS}],
    )
    assert text == reply
    assert "Static review only" not in calls[0]["messages"][0]["content"]
