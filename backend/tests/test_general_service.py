"""Behavioral tests for the isolated General Chat service API."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient


def test_boundary_rejects_oversize_body_before_processing():
    from general_chat.boundary import ChatBoundary

    with TestClient(ChatBoundary(FastAPI())) as client:
        response = client.post("/api/general/threads", content=b"x" * (512 * 1024 + 1))
        assert response.status_code == 413
        assert response.json() == {"detail": "Invalid request size"}
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("path,unexpected", [("/turn", False), ("/turn", True), ("/plan", True)])
async def test_boundary_stops_running_turn_on_revocation(monkeypatch, path, unexpected):
    from fastapi import HTTPException

    from general_chat import boundary

    stopped = asyncio.Event()

    async def stream(scope, receive, send):
        scope["state"]["donsetch_url"] = ""
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    def revoked(request):
        if unexpected:
            raise RuntimeError("broker recheck unavailable")
        raise HTTPException(401)

    monkeypatch.setattr(boundary, "current_user", revoked)
    scope = {"type": "http", "method": "POST", "path": path, "state": {},
             "headers": [(b"content-length", b"1")]}
    sent = []

    async def send(message):
        sent.append(message)

    await asyncio.wait_for(boundary.ChatBoundary(stream)(scope, None, send), 5)
    assert stopped.is_set()
    assert sent[0]["status"] == (503 if unexpected else 401)
    assert json.loads(sent[1]["body"])["code"] == (
        "authorization_unavailable" if unexpected else "access_revoked"
    )


@pytest.mark.asyncio
async def test_cancel_during_response_start_joins_producer_before_first_iteration(monkeypatch):
    from general_chat import main

    key = ("alice", "blocked-start")
    session = main._TurnSession()
    monkeypatch.setattr(main, "_active_turns", {key: session})
    running, stopped, blocked = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def produce():
        try:
            running.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def send(message):
        assert message["type"] == "http.response.start"
        blocked.set()
        await asyncio.Event().wait()

    producer = asyncio.create_task(produce())
    session.task = producer
    response = main._TurnResponse(key, session, asyncio.Queue(32), producer)
    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    request = asyncio.create_task(response(scope, None, send))
    try:
        await asyncio.wait_for(asyncio.gather(running.wait(), blocked.wait()), 3)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, 3)
        assert stopped.is_set() and producer.cancelled()
        assert key not in main._active_turns
    finally:
        request.cancel()
        producer.cancel()
        await asyncio.gather(request, producer, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["done", "error", "incomplete"])
async def test_accepted_terminal_frame_does_not_get_a_second_outcome(monkeypatch, terminal):
    from threading import Event

    from general_chat import auth, boundary

    delivered = Event()
    sent = []

    def check(_request):
        if delivered.is_set():
            raise auth.AuthorizationUnavailable()
        return "alice"

    async def send(message):
        if message.get("body"):
            sent.append(json.loads(message["body"]))
            delivered.set()

    async def stream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/x-ndjson")]})
        record = (json.dumps({"type": terminal}) + "\n").encode()
        await send({"type": "http.response.body", "body": record, "more_body": True})
        # Exercise teardown after the transport has accepted the terminal record.
        scope["state"]["donsetch_url"] = ""
        await asyncio.sleep(0.04)
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    monkeypatch.setattr(boundary, "current_user", check)
    monkeypatch.setattr(boundary, "GRANT_AUTH_POLL_SECONDS", 0.001)
    scope = {"type": "http", "method": "POST", "path": "/turn", "state": {},
             "headers": [(b"content-length", b"1")]}
    await asyncio.wait_for(boundary.ChatBoundary(stream)(scope, None, send), 5)
    assert sent == [{"type": terminal}]


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["done", "error", "incomplete"])
async def test_auth_outage_during_blocked_terminal_send(monkeypatch, terminal):
    from threading import Event

    from general_chat import auth, boundary

    blocked = Event()
    sent = []

    def check(_request):
        if blocked.is_set():
            raise auth.AuthorizationUnavailable()
        return "alice"

    async def send(message):
        if message.get("body") == record:
            blocked.set()
            await asyncio.Event().wait()
        sent.append(message)

    record = (json.dumps({"type": terminal}) + "\n").encode()

    async def stream(scope, receive, send):
        scope["state"]["donsetch_url"] = ""
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/x-ndjson")]})
        await send({"type": "http.response.body", "body": record, "more_body": True})

    monkeypatch.setattr(boundary, "current_user", check)
    scope = {"type": "http", "method": "POST", "path": "/turn", "state": {},
             "headers": [(b"content-length", b"1")]}
    await asyncio.wait_for(boundary.ChatBoundary(stream)(scope, None, send), 5)
    assert blocked.is_set()
    assert len(sent) == 2 and not sent[-1].get("more_body")
    assert json.loads(sent[-1]["body"])["code"] == "authorization_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["access_revoked", "authorization_unavailable"])
async def test_boundary_ends_open_stream_on_failed_grant_check(monkeypatch, code):
    from fastapi import HTTPException

    from general_chat import auth, boundary

    sent = []
    stopped = asyncio.Event()

    async def send(message):
        sent.append(message)

    async def stream(scope, receive, send):
        scope["state"]["donsetch_url"] = ""
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/x-ndjson")]})
        await send({"type": "http.response.body", "body": b'{"type":"delta","text":"partial"}\n',
                    "more_body": True})
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    def denied(request):
        if len(sent) < 2:
            return "alice"
        if code == "authorization_unavailable":
            raise auth.AuthorizationUnavailable()
        raise HTTPException(401)

    monkeypatch.setattr(boundary, "current_user", denied)
    scope = {"type": "http", "method": "POST", "path": "/turn", "state": {},
             "headers": [(b"content-length", b"1")]}
    await asyncio.wait_for(boundary.ChatBoundary(stream)(scope, None, send), 5)
    assert stopped.is_set()
    assert len(sent) == 3 and not sent[-1].get("more_body")
    assert json.loads(sent[-1]["body"]) == {
        "type": "error", "code": code, "text": "Sign-in required.",
    }


@pytest.fixture
def service(monkeypatch, tmp_path):
    from general_chat import context
    from general_chat import files as general_files
    from general_chat import main as general_main
    from general_chat.auth import current_user
    from general_chat.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "models", ("test-model",))
    monkeypatch.setattr(settings, "model_url", "http://model.test")
    monkeypatch.setattr(settings, "donsetch_url", "http://donsetch.test")
    if hasattr(settings, "parser_url"):
        monkeypatch.setattr(settings, "parser_url", "http://parser.test")

    user = {"id": "alice"}
    monkeypatch.setattr(context, "current_user", lambda _request: user["id"])
    app = FastAPI()
    app.include_router(general_main.router)
    app.dependency_overrides[current_user] = lambda: user["id"]
    with TestClient(app) as client:
        yield client, user, general_main, general_files, tmp_path
    app.dependency_overrides.clear()


def test_thread_and_message_limits_are_owner_scoped(service, monkeypatch):
    from general_chat import store

    client, user, main, _, _ = service
    monkeypatch.setattr(store, "MAX_THREADS_PER_OWNER", 1)
    monkeypatch.setattr(store, "MAX_MESSAGES_PER_THREAD", 2)
    thread = client.post("/api/general/threads").json()["id"]
    assert client.post("/api/general/threads").status_code == 409
    db = main._store()
    with db._connection() as conn:
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    assert db.append_message("alice", thread, "user", "one")
    assert db.append_message("alice", thread, "assistant", "two")
    response = client.post(
        f"/api/general/threads/{thread}/turn",
        json={"message": "three", "model": "test-model", "mode": "off"},
    )
    assert response.status_code == 409
    assert "Message limit" in response.json()["detail"]
    assert len(db.get_thread("alice", thread)["messages"]) == 2
    assert ("alice", thread) not in main._active_turns
    user["id"] = "bob"
    assert client.post("/api/general/threads").status_code == 200


@pytest.mark.asyncio
async def test_unread_response_releases_turn(monkeypatch):
    from general_chat import main

    closed = asyncio.Event()

    async def events():
        try:
            for _ in range(40):
                yield b"data"
        finally:
            closed.set()

    key = ("alice", "unread")
    session = main._TurnSession()
    monkeypatch.setitem(main._active_turns, key, session)
    monkeypatch.setattr(main, "_turn_events", events)
    monkeypatch.setattr(main, "STREAM_BACKPRESSURE_SECONDS", 0.01)
    await asyncio.wait_for(main._produce_turn(key, session, asyncio.Queue(32), {}), 2)
    assert closed.is_set()
    assert key not in main._active_turns


def test_saved_research_feedback_survives_reopen_and_branch(service, monkeypatch):
    client, user, main, _, _ = service
    status = {
        "type": "research_status", "code": "unavailable", "text": "No useful page was available.",
        "since": "2026-01-01", "until": "2026-12-31", "changed": 1, "dropped": 2, "retryable": True,
    }

    async def answer(**kwargs):
        yield {"type": "progress", "text": "transient detail"}
        yield {"type": "warning", "text": "A public read failed."}
        yield {"type": "warning", "text": "A public read failed."}
        yield {**status, "debug": "private diagnostic"}
        yield {"type": "delta", "text": "I can still help with the rewrite."}

    monkeypatch.setattr(main, "run_turn", answer)
    thread = client.post("/api/general/threads").json()["id"]
    url = f"/api/general/threads/{thread}"
    response = client.post(url + "/turn", json={
        "message": "Check the latest wording and rewrite my text.", "model": "test-model", "mode": "auto",
    })
    assert json.loads(response.text.splitlines()[-1])["type"] == "done"
    assert "private diagnostic" not in response.text
    messages = client.get(url).json()["messages"]
    assert len(messages) == 2
    assert "research_status" not in messages[0] and "warnings" not in messages[0]
    assert messages[1]["research_status"] == status
    assert messages[1]["warnings"] == ["A public read failed."]
    assert "transient detail" not in str(messages)
    assert "private diagnostic" not in str(messages)
    branch = main._store().branch_thread("alice", thread)
    copy = client.get("/api/general/threads/" + branch["id"]).json()["messages"]
    assert copy[1]["research_status"] == status
    assert copy[1]["warnings"] == messages[1]["warnings"]
    user["id"] = "bob"
    assert client.get(url).status_code == 404
    assert client.get("/api/general/threads/" + branch["id"]).status_code == 404


def test_research_feedback_can_be_added_to_existing_history(service):
    client, _, main, _, _ = service
    thread = client.post("/api/general/threads").json()["id"]
    db = main._store()
    assert db.append_message("alice", thread, "user", "Explain orbits.")
    assert db.append_message("alice", thread, "assistant", "An orbit is a path.")
    with db._connection() as conn:
        conn.execute("ALTER TABLE messages DROP COLUMN research_feedback_json")
    old = db.get_thread("alice", thread)["messages"]
    assert old[1]["content"] == "An orbit is a path."
    assert "research_status" not in old[1] and "warnings" not in old[1]
    with db._connection() as conn:
        conn.execute("UPDATE messages SET research_feedback_json = ? WHERE role = 'assistant'", ("{bad",))
    assert db.get_thread("alice", thread)["messages"] == old


def test_interrupted_answer_is_not_saved_as_complete(service, monkeypatch):
    client, _, main, _, _ = service

    async def interrupted(**kwargs):
        yield {"type": "delta", "text": "unfinished"}
        yield {"type": "error", "text": "private provider details"}

    monkeypatch.setattr(main, "run_turn", interrupted)
    thread = client.post("/api/general/threads").json()["id"]
    url = f"/api/general/threads/{thread}"
    response = client.post(
        url + "/turn", json={"message": "hello", "model": "test-model", "mode": "off"}
    )
    assert [json.loads(line)["type"] for line in response.text.splitlines()] == ["delta", "error"]
    assert "private provider" not in response.text
    assert [row["role"] for row in client.get(url).json()["messages"]] == ["user"]


def test_retry_does_not_duplicate_the_question(service, monkeypatch):
    client, user, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]
    calls = 0

    async def fail_then_recover(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            yield {"type": "delta", "text": "partial"}
            yield {"type": "error", "text": "private provider details"}
            return
        yield {"type": "delta", "text": "Recovered answer."}

    monkeypatch.setattr(main, "run_turn", fail_then_recover)
    body = {
        "message": "Explain the result",
        "model": "test-model",
        "mode": "off",
        "request_key": "retry-test-key-1234567890",
    }
    path = f"/api/general/threads/{thread_id}/turn"
    failed = client.post(path, json=body)
    assert [json.loads(line)["type"] for line in failed.text.splitlines()] == ["delta", "error"]
    messages = client.get(f"/api/general/threads/{thread_id}").json()["messages"]
    assert [message["role"] for message in messages] == ["user"]
    detail_url = f"/api/general/threads/{thread_id}"
    headers = {"X-General-Reconcile": body["request_key"]}
    assert "reconciled_turn" not in client.get(detail_url).json()
    assert "reconciled_turn" not in client.get(detail_url, headers={"X-General-Reconcile": "other"}).json()
    pending = client.get(detail_url, headers=headers).json()
    assert pending["reconciled_turn"] == {"prompt": messages[0]["id"], "answer": None}
    assert body["request_key"] not in json.dumps(pending)
    assert client.post(path, json={**body, "mode": "auto"}).status_code == 409
    user["id"] = "bob"
    assert client.get(detail_url, headers=headers).status_code == 404
    assert client.post(path, json=body).status_code == 404
    user["id"] = "alice"

    retried = client.post(path, json=body)
    assert [json.loads(line)["type"] for line in retried.text.splitlines()] == ["delta", "done"]
    messages = client.get(f"/api/general/threads/{thread_id}").json()["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[0]["content"] == body["message"]
    assert messages[1]["content"] == "Recovered answer."
    assert client.get(detail_url, headers=headers).json()["reconciled_turn"] == {
        "prompt": messages[0]["id"], "answer": messages[1]["id"],
    }
    assert calls == 2


def test_length_limited_answer_is_persisted_as_incomplete(service, monkeypatch):
    client, _, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]

    async def length_limited(**kwargs):
        yield {"type": "delta", "text": "Verified answer. You can continue it in a new turn."}
        yield {"type": "incomplete", "reason": "length"}

    monkeypatch.setattr(main, "run_turn", length_limited)
    path = f"/api/general/threads/{thread_id}"
    response = client.post(
        path + "/turn",
        json={"message": "Explain the result", "model": "test-model", "mode": "off",
              "request_key": "incomplete-test-key-1234567890"},
    )
    events = [json.loads(line) for line in response.text.splitlines()]
    assert [event["type"] for event in events] == ["delta", "incomplete"]
    assert events[-1] == {"type": "incomplete", "reason": "length",
                          "turn_id": "incomplete-test-key-1234567890", "seq": 2}
    messages = client.get(path).json()["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[1]["incomplete"] is True
    assert messages[1]["continue_available"] is True
    assert messages[1]["content"] == "Verified answer. You can continue it in a new turn."
    assert "warnings" not in messages[1]
    # Before the incomplete column, saved history rendered only legacy
    # feedback. The fallback must be visible without changing the answer.
    with main._store()._connection() as conn:
        row = conn.execute(
            "SELECT research_feedback_json FROM messages WHERE thread_id=? AND role='assistant'",
            (thread_id,),
        ).fetchone()
    assert json.loads(row[0])["warnings"] == [
        "This answer is incomplete because it reached a response limit.",
    ]


def test_incomplete_auto_answer_keeps_its_research_feedback_on_replay_and_branch(service, monkeypatch):
    client, _, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]
    path = f"/api/general/threads/{thread_id}"
    calls = 0
    status = {
        "type": "research_status", "code": "unavailable",
        "text": "A public source was unavailable.", "retryable": True,
    }

    async def limited(**kwargs):
        nonlocal calls
        calls += 1
        yield status
        yield {"type": "warning", "text": "One source could not be read."}
        yield {"type": "delta", "text": "Here is the verified first part."}
        yield {"type": "incomplete", "reason": "length"}

    monkeypatch.setattr(main, "run_turn", limited)
    body = {
        "message": "Check the latest documentation and explain the steps.",
        "mode": "auto", "model": "test-model", "request_key": "resume-saved-auto-123456789",
    }
    first = client.post(path + "/turn", json=body)
    events = [json.loads(line) for line in first.text.splitlines()]
    assert [event["type"] for event in events] == ["research_status", "warning", "delta", "incomplete"]
    replay = client.post(path + "/turn", json={**body, "after_event": 1})
    assert [json.loads(line) for line in replay.text.splitlines()] == events[1:]
    assert calls == 1
    messages = client.get(path).json()["messages"]
    assert len(messages) == 2
    assert messages[1]["continue_available"] is True

    branch = main._store().branch_thread("alice", thread_id)
    copied = client.get("/api/general/threads/" + branch["id"]).json()["messages"]
    for answer in (messages[1], copied[1]):
        assert answer["incomplete"] is True
        assert answer["research_status"] == status
        assert answer["warnings"] == ["One source could not be read."]
    # A copy has no authority to resume the original request.
    assert copied[1]["continue_available"] is False

    # A branch made by a previous reader can retain the warnings without
    # knowing about the column. It must still identify the unfinished answer.
    with main._store()._connection() as conn:
        conn.execute("UPDATE messages SET incomplete=0 WHERE thread_id=?", (branch["id"],))
    legacy = client.get("/api/general/threads/" + branch["id"]).json()["messages"][1]
    assert legacy["warnings"] == [
        "This answer is incomplete because it reached a response limit.",
        "One source could not be read.",
    ]
    assert not legacy.get("continue_available")


def test_continue_rechecks_an_unsaved_project_selection_without_storing_it(service, monkeypatch):
    client, user, main, _, _ = service
    project = client.post("/api/general/projects", json={"name": "Workshop"}).json()
    thread = client.post("/api/general/threads", json={"project_id": project["id"]}).json()
    path = f"/api/general/threads/{thread['id']}"
    selection = {"path": "draft.rs", "startLine": 2, "endLine": 2, "text": "let draft_only_marker = 7;"}
    seen = []

    async def answer(**kwargs):
        seen.append(kwargs)
        yield {"type": "delta", "text": "Verified part."}
        if len(seen) == 1:
            yield {"type": "incomplete", "reason": "length"}

    monkeypatch.setattr(main, "run_turn", answer)
    first = client.post(path + "/turn", json={
        "mode": "off", "model": "test-model", "message": "Review my selection.",
        "project_revision": project["head"], "selection": selection, "request_key": "draft-initial-123456789",
    })
    assert [json.loads(line)["type"] for line in first.text.splitlines()] == ["delta", "incomplete"]
    detail = client.get(path).json()
    source = detail["messages"][-1]
    assert source["continue_available"] and source["continue_requires_selection"]
    assert "draft_only_marker" not in json.dumps(detail)
    with main._store()._connection() as conn:
        fields = conn.execute("SELECT scope_json FROM gc_turns WHERE thread_id = ?", (thread["id"],)).fetchone()
    assert json.loads(fields[0])["has_selection"] is True
    assert "draft_only_marker" not in fields[0] and "draft.rs" not in fields[0]

    resume = {
        "message": "Continue the interrupted answer.", "continue_from": source["id"],
        "request_key": "draft-resume-123456789",
    }
    # A live turn can hold the original key after a transport interruption.
    # This is the only conflict for which the client must preserve that retry.
    key = ("alice", thread["id"])
    with monkeypatch.context() as active:
        active.setattr(main, "_active_turns", {key: main._TurnSession(public=False, project_id=project["id"])})
        busy = client.post(path + "/turn", json={**resume, "selection": selection})
        assert busy.status_code == 409
        assert busy.json() == {"detail": {"code": "turn_active"}}
        active.setattr(main, "_deleting", {key})
        deleting = client.post(path + "/turn", json={**resume, "selection": selection})
        assert deleting.status_code == 409
        assert deleting.json() != busy.json()
    stale = client.post(path + "/turn", json=resume)
    assert stale.status_code == 409
    assert stale.json() != busy.json()
    for mismatch in ({"text": "other"}, {"path": "other.rs"}, {"startLine": 1}):
        changed = {**resume, "selection": {**selection, **mismatch}}
        assert client.post(path + "/turn", json=changed).status_code == 409
    user["id"] = "bob"
    assert client.post(path + "/turn", json={**resume, "selection": selection}).status_code == 404
    user["id"] = "alice"
    assert len(seen) == 1
    assert client.get(path).json()["messages"] == detail["messages"]

    continued = client.post(path + "/turn", json={**resume, "selection": selection})
    assert [json.loads(line)["type"] for line in continued.text.splitlines()] == ["delta", "done"]
    assert len(seen) == 2
    assert seen[1]["files"] == seen[0]["files"]
    assert seen[1]["files"][-1]["text"] == selection["text"]
    assert seen[1]["continuing"] is True and seen[1]["mode"] == "off"
    messages = client.get(path).json()["messages"]
    assert len(messages) == 4 and not messages[1]["continue_available"]
    assert "draft_only_marker" not in json.dumps(messages)


def test_manual_continue_uses_saved_incomplete_answer_scope(service, monkeypatch):
    client, _, main, _, _ = service
    thread_id = client.post("/api/general/threads").json()["id"]
    calls = 0

    async def first_then_continue(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            yield {"type": "delta", "text": "Verified first part. You can continue it in a new turn."}
            yield {"type": "incomplete", "reason": "length"}
            return
        assert kwargs["mode"] == "off"
        assert kwargs["continuing"] is True
        assert kwargs["message"] == "Continue the interrupted answer."
        assert kwargs["history"][-1]["incomplete"] is True
        yield {"type": "delta", "text": "Verified continuation."}

    monkeypatch.setattr(main, "run_turn", first_then_continue)
    path = f"/api/general/threads/{thread_id}"
    initial = client.post(
        path + "/turn",
        json={"message": "Explain the result", "model": "test-model", "mode": "off",
              "request_key": "continue-source-key-123456"},
    )
    assert initial.status_code == 200
    source = client.get(path).json()["messages"][1]
    assert source["continue_available"] is True

    injected = client.post(path + "/turn", json={
        "message": "Continue the interrupted answer.", "continue_from": source["id"],
        "request_key": "continue-injected-123456",
        "selection": {"path": "draft.rs", "startLine": 1, "endLine": 1, "text": "unrelated"},
    })
    assert injected.status_code == 409
    assert calls == 1
    continued = client.post(
        path + "/turn",
        json={"message": "Continue the interrupted answer.", "mode": "off",
              "continue_from": source["id"], "request_key": "continue-child-key-123456"},
    )
    assert continued.status_code == 200
    assert [json.loads(line)["type"] for line in continued.text.splitlines()] == ["delta", "done"]
    messages = client.get(path).json()["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[1]["continue_available"] is False
    assert messages[-1]["content"] == "Verified continuation."
    assert calls == 2


@pytest.mark.parametrize("name,content,status", [
    ("empty.txt", b"", 400), ("unsupported.exe", b"x", 415), ("large.md", b"x" * 128, 413),
])
def test_upload_limits_before_parsing(service, monkeypatch, name, content, status):
    client, _, _, files, _ = service
    monkeypatch.setattr(files, "MAX_FILE_BYTES", 127)
    thread = client.post("/api/general/threads").json()["id"]
    url = f"/api/general/threads/{thread}"
    response = client.post(url + "/files", files={"file": (name, content)})
    assert response.status_code == status
    assert client.get(url).json()["files"] == []


def test_config_and_thread_access_are_authenticated_and_owner_scoped(service):
    client, user, _main, _files, _data_dir = service

    config = client.get("/api/general/config")
    assert config.status_code == 200
    assert config.json() == {
        "models": ["test-model"], "web_available": True,
        "preference_key": config.json()["preference_key"],
        "limits": {
            "threads": 50, "messages": 100, "attachments": 8, "attachment_bytes": 5 * 1024**2,
            "projects": 20, "files_per_project": 100, "project_bytes": 20 * 1024**2,
            "revisions_per_project": 100,
        },
    }
    assert len(config.json()["preference_key"]) == 64

    created = client.post("/api/general/threads", json={})
    assert created.status_code == 200
    thread = created.json()
    assert {"id", "title", "mode", "updated_at"} <= set(thread)
    assert thread["saved"] and not thread["temporary"] and thread["project_id"] is None
    assert thread["mode"] == "auto"
    assert isinstance(thread["updated_at"], int)

    user["id"] = "bob"
    assert client.get(f"/api/general/threads/{thread['id']}").status_code == 404
    assert client.delete(f"/api/general/threads/{thread['id']}").status_code == 404


@pytest.mark.parametrize(("filename", "mime", "text"), [
    ("notes.txt", "text/plain", "private source text"),
    ("teams.csv", "text/csv", "team,hours\r\nprivate-team,5\r\n"),
])
def test_file_upload_keeps_original_in_owner_store_only(service, monkeypatch, filename, mime, text):
    client, _user, _main, general_files, data_dir = service

    async def extract(_parser_url, name, content):
        assert name == filename
        assert content == text.encode()
        return text

    monkeypatch.setattr(general_files, "_extract_with_parser", extract)
    thread_id = client.post("/api/general/threads", json={}).json()["id"]
    uploaded = client.post(
        f"/api/general/threads/{thread_id}/files",
        files={"file": (filename, text.encode(), mime)},
    )
    assert uploaded.status_code == 200
    file_record = uploaded.json()
    assert file_record["name"] == filename
    assert isinstance(file_record["id"], int)

    detail = client.get(f"/api/general/threads/{thread_id}").json()
    assert detail["files"] == [file_record]
    assert "private" not in json.dumps(detail)
    assert not list(data_dir.rglob(filename))
    download = f"/api/general/threads/{thread_id}/attachments/{file_record['id']}/download"
    assert client.get(download).content == text.encode()
    _user["id"] = "bob"
    assert client.get(download).status_code == 404
    _user["id"] = "alice"

    deleted = client.delete(
        f"/api/general/threads/{thread_id}/files/{file_record['id']}"
    )
    assert deleted.status_code == 200
    assert client.get(download).status_code == 404
    assert client.get(f"/api/general/threads/{thread_id}").json()["files"] == []


def test_plan_failure_is_safe_and_retryable(service, monkeypatch):
    client, _user, general_main, _files, _data_dir = service
    thread_id = client.post("/api/general/threads", json={}).json()["id"]
    path = f"/api/general/threads/{thread_id}/plan"
    body = {"message": "Compare suppliers", "model": "test-model", "mode": "deep"}

    async def unavailable(**kwargs):
        raise ValueError("private model response")

    async def recovered(**kwargs):
        return "Research: no"

    monkeypatch.setattr(general_main, "make_plan", unavailable)
    failed = client.post(path, json=body)
    assert failed.status_code == 502
    assert "private model response" not in failed.text
    monkeypatch.setattr(general_main, "make_plan", recovered)
    assert client.post(path, json=body).json() == {"plan": "Research: no"}


def test_plan_and_turn_persist_ndjson_events(service, monkeypatch):
    client, _user, general_main, _files, _data_dir = service
    thread_id = client.post("/api/general/threads", json={}).json()["id"]
    plan_args = {}

    async def make_plan(**kwargs):
        plan_args.update(kwargs)
        return "Compare the two suppliers and cite current prices."

    async def run_turn(**kwargs):
        assert kwargs["history"] == []
        assert kwargs["message"] == "Compare these suppliers"
        yield {"type": "progress", "text": "Searching"}
        yield {"type": "query", "text": "supplier prices"}
        yield {
            "type": "source",
            "id": 7,
            "title": "Supplier price list",
            "url": "https://example.test/prices",
        }
        yield {"type": "delta", "text": "Supplier A is less expensive."}

    monkeypatch.setattr(general_main, "make_plan", make_plan)
    monkeypatch.setattr(general_main, "run_turn", run_turn)
    planned = client.post(
        f"/api/general/threads/{thread_id}/plan",
        json={"message": "Compare suppliers", "model": "test-model", "mode": "deep"},
    )
    assert planned.status_code == 200
    assert planned.json() == {"plan": "Compare the two suppliers and cite current prices."}
    assert plan_args["files"] == []

    response = client.post(
        f"/api/general/threads/{thread_id}/turn",
        json={
            "message": "Compare these suppliers",
            "model": "test-model",
            "mode": "auto",
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in response.text.splitlines()]
    assert [event["type"] for event in events] == [
        "progress",
        "query",
        "source",
        "delta",
        "done",
    ]
    detail = client.get(f"/api/general/threads/{thread_id}").json()
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][1]["content"] == "Supplier A is less expensive."
    assert detail["messages"][1]["sources"] == [
        {
            "id": 7,
            "title": "Supplier price list",
            "url": "https://example.test/prices",
            "stable_id": "src_1e7d63bf3f07399903e7c714",
        }
    ]
    reloaded = client.get(f"/api/general/threads/{thread_id}").json()
    assert reloaded["messages"][1]["sources"] == detail["messages"][1]["sources"]
    assert detail["messages"][1]["queries"] == ["supplier prices"]


def test_revoked_inference_ends_partial_turn_without_persisting_answer(service, monkeypatch):
    client, _user, main, _files, _data_dir = service
    path = "/api/general/threads/" + client.post("/api/general/threads", json={}).json()["id"]

    async def revoked(**_kwargs):
        yield {"type": "delta", "text": "partial"}
        raise main.InferenceUnauthorized("private reason")

    monkeypatch.setattr(main, "run_turn", revoked)
    result = client.post(
        path + "/turn", json={"message": "Hello", "model": "test-model", "mode": "off"}
    )
    assert [json.loads(line) for line in result.iter_lines()] == [
        {"type": "delta", "text": "partial"},
        {"type": "error", "code": "access_revoked", "text": "Sign-in required."},
    ]
    assert [m["role"] for m in client.get(path).json()["messages"]] == ["user"]


def test_stream_error_is_bounded_and_does_not_log_provider_exception(
    service, monkeypatch, caplog
):
    client, _user, general_main, _files, _data_dir = service
    thread_id = client.post("/api/general/threads", json={}).json()["id"]

    async def broken_turn(**_kwargs):
        raise RuntimeError("provider returned private response payload")
        yield  # pragma: no cover

    monkeypatch.setattr(general_main, "run_turn", broken_turn)
    response = client.post(
        f"/api/general/threads/{thread_id}/turn",
        json={"message": "Hello", "model": "test-model", "mode": "off"},
    )
    events = [json.loads(line) for line in response.text.splitlines()]
    assert events == [{"type": "error", "text": "The response could not be completed."}]
    assert "private response payload" not in response.text
    assert "private response payload" not in caplog.text


def test_expired_threads_are_purged_without_a_user_request(tmp_path):
    import sqlite3
    import time

    from general_chat.store import THREAD_TTL_SECONDS, GeneralStore

    store = GeneralStore(tmp_path)
    thread = store.create_thread("alice")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE threads SET updated_at = ? WHERE id = ?",
            (int(time.time()) - THREAD_TTL_SECONDS - 1, thread["id"]),
        )

    assert store.purge_expired() == 1
    assert store.get_thread("alice", thread["id"]) is None


@pytest.mark.asyncio
async def test_deletion_cancels_planner_and_blocks_new_generation(monkeypatch, tmp_path):
    from fastapi import HTTPException

    from general_chat import main

    monkeypatch.setattr(main.settings, "data_dir", tmp_path)
    monkeypatch.setattr(main.settings, "models", ("local",))
    thread_id = main._store().create_thread("alice")["id"]
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def plan(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(main, "make_plan", plan)
    body = main.PlanRequest(message="Compare", model="local", mode="deep")
    request = Request({"type": "http", "headers": []})
    task = asyncio.create_task(main.plan_thread(thread_id, body, request, "alice"))
    await asyncio.wait_for(started.wait(), 3)
    async with main._deletion("alice", thread_id):
        assert stopped.is_set()
        with pytest.raises(HTTPException) as busy:
            await main.plan_thread(thread_id, body, request, "alice")
        assert busy.value.status_code == 409
    with pytest.raises(HTTPException) as cancelled:
        await task
    assert cancelled.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "assistant"])
async def test_delete_drains_sqlite_after_waiter_cancellation(role):
    import threading

    from general_chat import main

    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    events = []

    class Store:
        def append_message(self, owner, thread_id, message_role, content):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            events.append(message_role)

    async def delete():
        async with main._deletion("alice", "thread"):
            events.append("deleted")

    writer = asyncio.create_task(main._append(Store(), "alice", "thread", role, "text"))
    try:
        await asyncio.wait_for(started.wait(), 3)
        writer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writer
        deletion = asyncio.create_task(delete())
        await asyncio.sleep(0)
        assert not deletion.done()
    finally:
        release.set()
    await asyncio.wait_for(deletion, 3)
    assert events == [role, "deleted"]
    assert ("alice", "thread") not in main._pending_writes


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["turn", "write"])
async def test_cancelled_delete_keeps_exclusion_during_cleanup(monkeypatch, phase):
    from general_chat import main

    key = ("alice", "thread")
    entered = asyncio.Event()
    release = asyncio.Event()
    events = []

    async def cleanup(owner, thread_id):
        entered.set()
        if phase == "turn":
            await release.wait()

    monkeypatch.setattr(main, "_cancel_thread_turn", cleanup)
    if phase == "write":
        writer = asyncio.create_task(release.wait())
        monkeypatch.setitem(main._pending_writes, key, {writer})

    def remove(owner, thread_id):
        events.append((owner, thread_id))

    deletion = asyncio.create_task(main._delete_record(remove, *key))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        for _ in range(2):
            deletion.cancel()
            await asyncio.sleep(0)
            assert key in main._deleting
            assert not deletion.done()
            assert not events
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(deletion, 3)
    assert events == [key]
    assert key not in main._deleting


@pytest.mark.asyncio
async def test_cancelled_delete_blocks_planning_until_commit(monkeypatch):
    import threading

    from fastapi import HTTPException

    from general_chat import main

    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(main.settings, "models", ("local",))

    def remove(owner, thread_id, file_id):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return True

    deletion = asyncio.create_task(main._delete_record(remove, "alice", "thread", 1))
    try:
        await asyncio.wait_for(started.wait(), 3)
        deletion.cancel()
        await asyncio.sleep(0)
        assert not deletion.done()
        body = main.PlanRequest(message="Compare", model="local", mode="deep")
        with pytest.raises(HTTPException) as busy:
            await main.plan_thread("thread", body, Request({"type": "http", "headers": []}), "alice")
        assert busy.value.status_code == 409
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await deletion
    assert ("alice", "thread") not in main._deleting
