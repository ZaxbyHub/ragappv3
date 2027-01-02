"""Public claim checking uses a second local pass with no tools or private context."""

import json

import pytest

from general_chat import engine
from general_chat.inference_client import InferenceUnauthorized
from general_chat.public_support import check_public_support
from general_chat.research import FetchedPage

CUTOFF = "2026-12-28T19:00:00+00:00"
SOURCES = [
    (1, FetchedPage("Agenda", "https://example.org/a", "The board proposed a change to the rules.")),
    (2, FetchedPage("Vote", "https://example.org/b", "The motion passed, with two abstentions.")),
    (3, FetchedPage("Unrelated", "https://example.org/c", "Unrelated passage.")),
]


@pytest.mark.asyncio
async def test_uncited_prose_is_distinguished_from_verified_text_and_code():
    async def verify(messages):
        payload = json.loads(messages[-1]["content"])
        assert len(payload["claims"]) == 1
        assert payload["claims"][0]["citations"] == [1]
        assert "unverified" not in str(payload)
        return '["yes"]'

    checked = "The board proposed a change [1].\n"
    code = "~~~text\nindex[1] = 2\n~~~\n"
    for extra, expected in (
        (code, False), ("An unverified statement.\n" + code, True),
        ("`rows[1]`.\n", False), ("An unverified statement with `rows[1]`.\n", True),
    ):
        draft = "## Overview\n" + checked + extra
        result = await check_public_support(
            draft, SOURCES, complete=verify, cutoff=CUTOFF, freshness_required=True,
        )
        assert result.text == draft
        assert result.uncited_prose is expected
        assert not result.omitted and not result.unavailable


@pytest.mark.asyncio
async def test_partial_support_uses_only_referenced_sources_and_rechecks_only_uncertain_claims():
    batches = []

    async def check(messages):
        assert [item["role"] for item in messages] == ["system", "user"]
        batch = json.loads(messages[1]["content"])
        batches.append(batch)
        return '["yes","unclear","no"]' if len(batches) == 1 else '["yes"]'

    result = await check_public_support(
        "The board suggested new rules [1]. Two abstained [2]. The board cancelled its vote [2].",
        SOURCES, complete=check, cutoff=CUTOFF, freshness_required=True,
    )
    assert result.text == "The board suggested new rules [1]. Two abstained [2]."
    assert result.omitted == 1 and not result.unavailable
    assert len(batches) == 2
    assert [item["id"] for item in batches[0]["sources"]] == [1, 2]
    assert batches[0]["cutoff"] == CUTOFF
    assert batches[1]["claims"] == [{"statement": "Two abstained.", "citations": [2]}]
    assert [item["id"] for item in batches[1]["sources"]] == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["unreviewed prose", '["yes","yes"]', "[true]", '{"answer":"yes"}'])
async def test_invalid_decisions_never_publish_a_guessed_claim_or_checker_output(bad):
    calls = []

    async def unavailable(messages):
        calls.append(messages)
        return bad

    result = await check_public_support(
        "A change was approved [1].", SOURCES, complete=unavailable, cutoff=CUTOFF, freshness_required=False,
    )
    assert len(calls) == 2
    assert not result.text and result.unavailable and result.omitted == 1


@pytest.mark.asyncio
async def test_review_never_interprets_code_indexes_as_citations_or_accepts_substrings_as_quotes():
    code = "~~~unknown\r\n  tab[0][1] = grid[99]\r\n~~~"
    seen = []

    async def check(messages):
        seen.append(messages)
        return '["no"]'

    result = await check_public_support(
        "The motion passed [2].\n" + code, SOURCES, complete=check, cutoff=CUTOFF, freshness_required=False,
    )
    assert len(seen) == 1 and "grid" not in str(seen)
    assert result.text == code


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "deep"])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("outcome", ["accepted", "unsupported", "timeout", "revoked"])
async def test_cited_draft_never_escapes_before_review_finishes(monkeypatch, mode, mixed, outcome):
    finished = checked = False
    literal = "~~~example\r\n  private_payload[9][0] = 'Δ'  \r\n~~~\r\n"
    sent = []
    displayed = []

    async def research(**kwargs):
        sent.append(kwargs["queries"])
        i, page = SOURCES[0]
        yield {"type": "source", "id": i, "url": page.url, "title": page.title, "_page": page}

    async def stream(**kwargs):
        nonlocal finished
        if mixed:
            assert not kwargs["structured"]
            yield "The rules were changed [1].\n" + literal
        elif mode == "auto":
            yield '{"claims":[{"text":"The rules were changed.","source_ids":[1]}]}'
        else:
            yield "The rules were changed [1]."
        finished = True

    async def complete(**kwargs):
        nonlocal checked
        assert kwargs["verify"] and kwargs["model"] == "Instant" and finished
        assert not displayed
        assert "private note" not in str(kwargs["messages"])
        assert "private_payload" not in str(kwargs["messages"])
        checked = True
        if outcome == "revoked":
            raise InferenceUnauthorized
        if outcome == "timeout":
            raise TimeoutError
        return '["yes"]' if outcome == "accepted" else '["no"]'

    monkeypatch.setattr(engine, "embedded", lambda: True)
    monkeypatch.setattr(engine, "_complete_once", complete)
    monkeypatch.setattr(engine, "_completion_deltas", stream)
    monkeypatch.setattr(engine, "run_public_research", research)

    async def consume():
        async for event in engine.run_turn(
            message=("Write a program using the latest public rules." if mixed
                     else "What are the latest public rules?"),
            mode=mode, model="Instant",
            files=[{"name": "notes.txt", "text": "A private note"}], history=[],
            model_url="", grant_digest="a" * 64, donsetch_url="http://worker.invalid",
            plan="Research: yes\n- official rules",
        ):
            if event["type"] == "delta":
                assert checked
                displayed.append(event["text"])

    if outcome == "revoked":
        with pytest.raises(InferenceUnauthorized):
            await consume()
        assert not displayed
    else:
        await consume()
        assert displayed
        if mixed:
            assert "".join(displayed).endswith(literal)
    assert checked and sent == [["official rules"]]
    assert ("rules were changed" in "".join(displayed)) == (outcome == "accepted")
