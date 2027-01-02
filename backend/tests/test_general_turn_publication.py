"""Publication must roll back an answer when its final gate rejects it."""

import asyncio
import threading

import pytest
from fastapi import HTTPException

from general_chat import main
from general_chat.auth import AuthorizationUnavailable
from general_chat.store import GeneralStore
from general_chat.turns import mark_turn_failed


@pytest.mark.asyncio
@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("outcome", ["cancel", "revoked", "unavailable"])
async def test_publication_gate_rolls_back_inflight_answer(tmp_path, monkeypatch, keyed, outcome):
    store = GeneralStore(tmp_path)
    thread = store.create_thread("alice")["id"]
    key = "request" if keyed else None
    assert store.append_message("alice", thread, "user", "question", turn_key=key,
                                fingerprint="fingerprint", turn_scope={})
    entered, release = threading.Event(), threading.Event()

    def final_authorization(request, owner):
        entered.set()
        assert release.wait(5)
        if outcome == "revoked":
            raise HTTPException(401)
        if outcome == "unavailable":
            raise AuthorizationUnavailable()

    monkeypatch.setattr(main, "reauthorize_sync", final_authorization)
    task = asyncio.create_task(main._append(
        store, "alice", thread, "assistant", "answer", turn_key=key,
        fingerprint="fingerprint", turn_trace=[] if keyed else None,
        publication=True, publication_request=object(),
    ))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if outcome == "cancel":
            task.cancel()
            await asyncio.sleep(0)
        release.set()
        expected = {"cancel": asyncio.CancelledError, "revoked": HTTPException,
                    "unavailable": AuthorizationUnavailable}[outcome]
        with pytest.raises(expected):
            await asyncio.wait_for(task, 5)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    with store._connection() as conn:
        rows = conn.execute("SELECT role, content FROM messages WHERE thread_id=?", (thread,)).fetchall()
        assert [(row["role"], row["content"]) for row in rows] == [("user", "question")]
        if keyed:
            row = conn.execute("SELECT status, answer FROM gc_turns WHERE thread_id=?", (thread,)).fetchone()
            assert (row["status"], row["answer"]) == ("pending", None)
    if keyed:
        assert mark_turn_failed(store, "alice", thread, key, "fingerprint")
