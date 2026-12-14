# ruff: noqa: F811 -- pytest imports the env fixture for collection.
"""Focused route regressions for chat turn isolation and canonical output (#1252)."""
import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

# Reuse the existing real SQLite/event-log fixture and its stream helpers.
from test_chat_stream_replay import _await_for, _collect_all, _make_gen, env

from app.api.routes import chat as chat_routes

pytestmark = pytest.mark.asyncio


async def test_new_turn_purge_spares_live_sibling_turn_frames(env):
    live_id = "live-sibling"
    finished_id = "finished-sibling"
    gate = asyncio.Event()

    def gated_query(*args, **kwargs):
        async def gen():
            yield {"type": "content", "content": "live-before-gate"}
            await gate.wait()
            yield {"type": "done", "sources": [], "memories_used": []}
        return gen()

    env.engine.query = MagicMock(
        side_effect=[gated_query(), _make_gen("new-turn-content")()]
    )
    live_response = env.make_stream(live_id)
    live_reader = asyncio.create_task(_collect_all(live_response))
    try:
        assert await _await_for(lambda: len(env.event_rows(live_id)) >= 2)
        assert (
            chat_routes._turn_registry().get((env.session_id, live_id))
            is not None
        )

        # Seed a finished sibling only after the live generation is registered
        # and has persisted frames. Prove it exists immediately before turn B.
        chat_routes._log_stream_event_sync(
            env.pool, env.session_id, finished_id, 1,
            json.dumps({"type": "done", "content": "finished-frame"}),
        )
        expected_finished = json.dumps(
            {"type": "done", "content": "finished-frame"}
        )
        assert env.event_rows(finished_id) == [(1, expected_finished)]
        assert any("live-before-gate" in row[1] for row in env.event_rows(live_id))

        await _collect_all(env.make_stream("new-turn"))

        assert env.event_rows(finished_id) == []
        assert any("live-before-gate" in row[1] for row in env.event_rows(live_id))
        assert await _await_for(
            lambda: chat_routes._turn_registry().get((env.session_id, live_id))
            is not None
        )
    finally:
        gate.set()
        await asyncio.wait_for(live_reader, timeout=5)


async def test_admission_rejected_regenerate_never_replays_stale_frames(env, monkeypatch):
    turn_id = "reject-regenerate"
    await _collect_all(env.make_stream(turn_id))
    assert await _await_for(lambda: len(env.event_rows(turn_id)) == 4)
    assert await _await_for(
        lambda: chat_routes._turn_registry().get((env.session_id, turn_id)) is None
    )
    monkeypatch.setattr(chat_routes, "CHAT_HEARTBEAT_INTERVAL", 0.01)
    from app.services.admission import AdmissionClass, AdmissionRejected

    class Saturated:
        def admit(self, cls):
            if cls is AdmissionClass.CHAT:
                raise AdmissionRejected("queue_full")
            raise AssertionError(f"unexpected admission class {cls}")

        async def queue_depth(self, cls):
            return 0

    with patch(
        "app.api.routes.chat.get_admission_controller", return_value=Saturated()
    ):
        frames = await _collect_all(env.make_stream(turn_id))

    payloads = [
        json.loads(line[6:])
        for line in "".join(frames).splitlines()
        if line.startswith("data:")
    ]
    assert [item.get("code", item.get("type")) for item in payloads] == [
        "ADMISSION_REJECTED", "done",
    ]
    assert payloads[0]["type"] == "error"
    assert payloads[1]["turn_id"] == turn_id
    assert not any(
        '"alpha "' in frame or '"beta "' in frame for frame in frames
    )


async def test_slow_admission_regenerate_never_replays_stale_frames(env, monkeypatch):
    turn_id = "slow-regenerate"
    await _collect_all(env.make_stream(turn_id))
    assert await _await_for(lambda: len(env.event_rows(turn_id)) == 4)
    assert await _await_for(
        lambda: chat_routes._turn_registry().get((env.session_id, turn_id)) is None
    )
    monkeypatch.setattr(chat_routes, "CHAT_HEARTBEAT_INTERVAL", 0.01)
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowAdmission:
        def admit(self, cls):
            @asynccontextmanager
            async def wait_for_slot():
                entered.set()
                await release.wait()
                yield
            return wait_for_slot()

        async def queue_depth(self, cls):
            return 0

    env.engine.query = MagicMock(side_effect=_make_gen("gamma ", "delta "))
    observed = []
    async def collect_observed(response):
        async for chunk in response.body_iterator:
            observed.append(
                chunk if isinstance(chunk, str) else chunk.decode("utf-8", "replace")
            )

    with patch(
        "app.api.routes.chat.get_admission_controller", return_value=SlowAdmission()
    ):
        response = env.make_stream(turn_id)
        consumer = asyncio.create_task(collect_observed(response))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.sleep(0.03)  # exceed the patched reader start gate
            assert not any(
                '"alpha "' in frame or '"beta "' in frame for frame in observed
            )
        finally:
            release.set()
        await asyncio.wait_for(consumer, 5)
    assert not any('"alpha "' in frame or '"beta "' in frame for frame in observed)
    assert any('"gamma "' in frame for frame in observed)


async def test_stream_wiki_compile_receives_canonical_content(env, monkeypatch):
    raw_answer = "<answer>Canonical answer.</answer>"
    sources = [{"source_label": "S1", "name": "reference.pdf"}]
    # Enable the real wiki enqueue gate; replace only the enqueue side effect
    # to capture the route's actual assistant_answer argument.
    monkeypatch.setattr(chat_routes.settings, "wiki_enabled", True)
    monkeypatch.setattr(chat_routes.settings, "wiki_compile_on_query", True)
    captured = []
    async def enqueue(**kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(chat_routes, "_enqueue_wiki_compile_job", enqueue)
    # Provide evidence so the route takes its enqueue branch.
    env.engine.query = MagicMock(return_value=_query_with_sources(raw_answer, sources))
    await _collect_all(env.make_stream("canonical-wiki"))
    assert await _await_for(lambda: bool(captured))
    assert await _await_for(lambda: any(row[0] == "assistant" for row in env.rows()))
    assistant = [row for row in env.rows() if row[0] == "assistant"]
    assert assistant[0][4] == "Canonical answer."
    assert captured[0]["assistant_answer"] == assistant[0][4]


def _query_with_sources(content, sources):
    async def gen():
        yield {"type": "content", "content": content}
        yield {"type": "done", "sources": sources, "memories_used": []}
    return gen()


async def test_finalize_skips_row_when_content_sanitizes_empty(env):
    turn_id = "sanitized-empty"
    state = {
        "payload": {
            "session_id": env.session_id,
            "turn_id": turn_id,
            "content": "<think>only reasoning</think>",
        },
        "collected_content": [],
        "finalized": False,
    }
    assert chat_routes._finalize_durable_turn_sync(env.pool, state, "complete") is True
    assert state["finalized"] is True
    assert not [row for row in env.rows() if row[0] == "assistant"]


async def test_non_stream_error_chunk_maps_to_503(env):
    async def query(*args, **kwargs):
        yield {"type": "content", "content": "partial answer"}
        yield {"type": "error", "message": "provider failed", "code": "LLM_ERROR"}

    env.engine.query = query
    with pytest.raises(HTTPException) as exc_info:
        await chat_routes.non_stream_chat_response(
            "question", [], env.engine, vault_id=1,
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Chat processing failed"
