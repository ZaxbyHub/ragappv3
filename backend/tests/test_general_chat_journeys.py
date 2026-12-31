"""User journeys exercising the actual private API, grant checks and SQLite writes."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from general_chat import auth, main, protocol
from general_chat.config import settings
from general_chat.store import GeneralStore

CHAT = "/api/general"
KEY = "one-logical-request-101"
TEMPORARY = {"x-general-temporary": "1"}
BODY = {"message": "Explain this function", "mode": "auto", "model": "local", "request_key": KEY}


@pytest.fixture
def signed_in(monkeypatch, tmp_path):
    monkeypatch.delenv("GENERAL_CHAT_EMBEDDED", raising=False)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "deletion_ledger_path", tmp_path / "ledger" / "ledger.db")
    monkeypatch.setattr(settings, "grant_dir", tmp_path / "grants")
    monkeypatch.setattr(settings, "models", ("local",))
    monkeypatch.setattr(settings, "model_url", "http://127.0.0.1/v1")
    monkeypatch.setattr(settings, "endpoints", ("http://research.test/mcp",))
    monkeypatch.setattr(GeneralStore, "_temporary_sessions", {})
    monkeypatch.setattr(GeneralStore, "_revoked_sessions", set())
    grants = {
        hashlib.sha256((token * 43).encode()).digest(): [owner, "http://research.test/mcp"]
        for token, owner in (("a", "100"), ("b", "200"), ("c", "100"))
    }
    monkeypatch.setattr(auth, "read_grant", grants.get)
    monkeypatch.setattr(main, "read_grant", grants.get)
    calls = []

    async def respond(**kwargs):
        calls.append(kwargs)
        yield {"type": "progress", "text": "Working"}
        yield {"type": "query", "text": "public documentation"}
        yield {"type": "source", "title": "Documentation", "id": 1,
               "url": "https://example.org/docs", "published_at": "2026-02-04",
               "passage": "A supporting sentence.", "location": "Section 1"}
        yield {"type": "delta", "text": "Line A\r\n"}
        yield {"type": "delta", "text": "Line B [1]"}

    monkeypatch.setattr(main, "run_turn", respond)
    with TestClient(main.app, headers={"Authorization": "Bearer " + "a" * 43}) as client:
        yield client, calls, grants


def _events(response):
    assert response.status_code == 200, response.text[:300]
    return [json.loads(line) for line in response.text.splitlines()]


def test_keyed_replay_preserves_chunks_and_does_not_run_again(signed_in):
    client, calls, _ = signed_in
    thread = client.post(CHAT + "/threads", json={}).json()
    assert thread["saved"] is True and thread["temporary"] is False
    url = CHAT + "/threads/" + thread["id"]
    events = _events(client.post(url + "/turn", json=BODY))
    assert [event["seq"] for event in events] == list(range(1, 7))
    assert {event["turn_id"] for event in events} == {KEY}
    assert _events(client.post(url + "/turn", json=BODY)) == events
    assert _events(client.post(url + "/turn", json={**BODY, "after_event": 3})) == events[3:]
    assert client.post(url + "/turn", json={**BODY, "message": "Different"}).status_code == 409
    assert client.post(url + "/turn", json={**BODY, "after_event": 55}).status_code == 409
    messages = client.get(url).json()["messages"]
    assert len(calls) == 1 and len(messages) == 2
    assert messages[1]["content"] == "Line A\r\nLine B [1]"
    assert messages[1]["sources"][0]["passage"] == "A supporting sentence."
    assert messages[1]["sources"][0]["published_at"] == "2026-02-04"
    branch = client.post(url + "/branch", json={
        "through_message_id": messages[0]["id"], "request_key": KEY,
    }).json()
    assert client.get(CHAT + "/threads/" + branch["id"]).json()["messages"][0]["role"] == "user"
    assert len(client.get(CHAT + "/threads/" + branch["id"]).json()["messages"]) == 1
    client.headers["Authorization"] = "Bearer " + "b" * 43
    assert client.post(url + "/turn", json=BODY).status_code == 404
    assert client.get(url + "/export").status_code == 404
    assert len(calls) == 1


def test_retry_after_interruption_keeps_exact_code_in_saved_history(signed_in, monkeypatch):
    client, calls, _ = signed_in
    url = CHAT + "/threads/" + client.post(CHAT + "/threads", json={}).json()["id"]
    prompt = '  \n\trows[2] = "π"  \n\treturn rows[2]\n\n'
    body = {**BODY, "message": prompt}

    async def interrupted(**kwargs):
        calls.append(kwargs)
        yield {"type": "delta", "text": "Incomplete response."}
        yield {"type": "error", "text": "Interrupted."}

    with monkeypatch.context() as fault:
        fault.setattr(main, "run_turn", interrupted)
        events = _events(client.post(url + "/turn", json=body))
    assert [event["type"] for event in events] == ["delta", "error"]
    assert [m["content"] for m in client.get(url).json()["messages"]] == [prompt]

    retry = _events(client.post(url + "/turn", json={**body, "request_key": KEY + "-retry"}))
    assert retry[-1]["type"] == "done"
    assert [call["message"] for call in calls] == [prompt, prompt]
    saved = client.get(url).json()["messages"]
    assert [(m["role"], m["content"]) for m in saved] == [
        ("user", prompt), ("user", prompt), ("assistant", "Line A\r\nLine B [1]"),
    ]


def test_temporary_messages_never_enter_saved_history_or_a_second_grant(signed_in):
    client, calls, grants = signed_in
    thread = client.post(CHAT + "/threads", json={}, headers=TEMPORARY).json()
    assert thread["temporary"] and not thread["saved"]
    url = CHAT + "/threads/" + thread["id"]
    reply = client.post(url + "/turn", headers=TEMPORARY, json={**BODY, "mode": "off"})
    assert _events(reply)[-1]["type"] == "done"
    assert len(calls) == 1 and not calls[0]["donsetch_url"]
    assert len(client.get(url, headers=TEMPORARY).json()["messages"]) == 2
    assert client.get(url).status_code == 404
    assert client.get(CHAT + "/threads").json() == []
    assert client.post(url + "/save", headers=TEMPORARY, json={}).status_code in (400, 404, 409)
    with main._store()._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 0
    client.headers["Authorization"] = "Bearer " + "c" * 43
    assert client.get(url, headers=TEMPORARY).status_code == 404
    grants.clear()
    main._expire_temporary_sessions()
    assert GeneralStore.list_temporary_sessions() == []
    assert client.get(url, headers=TEMPORARY).status_code == 401


def test_web_off_applies_to_new_threads_and_other_sessions(signed_in):
    client, calls, _ = signed_in
    assert client.post(CHAT + "/preferences", json={"web_off": True}).json() == {"web_off": True}
    client.headers["Authorization"] = "Bearer " + "c" * 43
    assert client.get(CHAT + "/config").json()["web_off"]
    thread = client.post(CHAT + "/threads", json={}).json()
    url = CHAT + "/threads/" + thread["id"]
    assert client.post(url + "/turn", json=BODY).status_code == 409
    assert client.post(url + "/plan", json={
        "message": "Research this", "mode": "deep", "model": "local",
    }).status_code == 409
    assert not calls and not client.get(url).json()["messages"]
    assert _events(client.post(url + "/turn", json={**BODY, "mode": "off"}))[-1]["type"] == "done"
    assert calls[0]["donsetch_url"] == ""
    client.headers["Authorization"] = "Bearer " + "b" * 43
    assert not client.get(CHAT + "/config").json().get("web_off", False)


def test_linked_project_uses_only_selected_inputs_and_subset_export(signed_in):
    client, calls, _ = signed_in
    project = client.post(CHAT + "/projects", json={"name": "Workshop"}).json()
    url = CHAT + "/projects/" + project["id"]
    files = [
        {"path": path, "content_base64": base64.b64encode(data).decode()}
        for path, data in (("analysis.R", b"x <- sample[1]\r\n"), ("unselected.sql", b"SELECT 9"))
    ]
    changes = {
        "expected_head": project["head"], "request_key": KEY, "instructions": "Keep line breaks.",
        "files": files, "selected_paths": ["analysis.R"],
    }
    revision = client.post(url + "/revisions", json=changes).json()["revision_id"]
    assert revision == client.post(url + "/revisions", json=changes).json()["revision_id"]
    thread = client.post(CHAT + "/threads", json={"project_id": project["id"]}).json()
    turn = CHAT + "/threads/" + thread["id"] + "/turn"
    assert client.post(turn, json={**BODY, "project_revision": project["head"]}).status_code == 409
    assert not calls
    selected = {"path": "analysis.R", "startLine": 1, "endLine": 1, "text": "x <- draft[1]"}
    events = _events(client.post(turn, json={**BODY, "project_revision": revision, "selection": selected}))
    assert events[-1]["type"] == "done"
    assert [item["text"] for item in calls[0]["files"]] == [
        "Keep line breaks.", "x <- sample[1]\r\n", "x <- draft[1]",
    ]
    assert calls[0]["message"] == BODY["message"]
    assert calls[0]["project_name"] == "Workshop"
    assert "Workshop" not in str(calls[0]["files"])
    assert "_project_name" not in client.get(url).json()
    partial = client.post(url + "/export", json={"paths": ["analysis.R"]})
    assert partial.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(partial.content)) as archive:
        assert set(archive.namelist()) == {"analysis.R", "__meridian_manifest__.json"}
        assert archive.read("analysis.R") == b"x <- sample[1]\r\n"
        metadata = archive.read("__meridian_manifest__.json")
        assert b"unselected.sql" not in metadata and b"Keep line breaks." not in metadata
    client.headers["Authorization"] = "Bearer " + "b" * 43
    assert client.get(url).status_code == 404
    assert client.post(url + "/export", json={"paths": []}).status_code == 404
    assert client.get(url + "/revisions/" + revision).status_code == 404
    assert client.delete(url).status_code == 404


def test_explicit_bridge_contract_for_new_operations():
    thread = "threads/" + "a" * 32
    project = "projects/" + "b" * 32
    assert protocol.supported("POST", project + "/export")
    assert protocol.response_kind(project + "/export", 200) == "application/zip"
    assert protocol.supported("GET", thread + "/attachments/1/inspect")
    assert protocol.supported("POST", thread + "/attachments/1/calculate")
    assert protocol.response_kind(thread + "/deliver", 200) == "application/octet-stream"
    assert protocol.body_limit(project + "/revisions") > 20 * 1024**2
    for invalid in ("../app", "projects/a", thread + "/files/0", "tools?url=https://example.org",
                    thread + "/attachments/12/../../files", "runs/../admin", "media/forward"):
        assert not any(protocol.supported(method, invalid) for method in ("GET", "POST", "DELETE"))
