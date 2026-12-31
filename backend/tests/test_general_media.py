"""Owner-scoped General Chat media endpoints using in-memory boundaries."""

from __future__ import annotations

import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from general_chat import media_router
from general_chat.auth import current_user
from general_chat.files import MAX_FILE_BYTES
from general_chat.local_media import MAX_AUDIO


class _Store:
    def __init__(self) -> None:
        self.saved: list[dict] = []
        self.files = {7: {"name": "source.png", "original": b"synthetic-source-image", "extracted_text": ""}}

    def get_thread(self, owner: str, thread_id: str, *, include_ids: bool = False):
        if owner != "owner-a" or thread_id != "thread-a":
            return None
        return {"messages": []}

    def get_file(self, owner: str, thread_id: str, file_id: int):
        if owner != "owner-a" or thread_id != "thread-a":
            return None
        return self.files.get(file_id)

    def add_file(self, owner: str, thread_id: str, name: str, extracted_text: str, **kwargs):
        if owner != "owner-a" or thread_id != "thread-a":
            return None
        item = {"name": name, "extracted_text": extracted_text, **kwargs}
        self.saved.append(item)
        return {"id": 8, "name": name}


def _client(monkeypatch, *, revoked: bool = False):
    store = _Store()
    app = FastAPI()
    app.include_router(media_router.router)

    # Preserve current_user's Request annotation so FastAPI injects the object.
    async def authorized(request: Request) -> str:
        token = request.headers.get("authorization", "")
        if token != "Bearer temporary-owner-token":
            raise HTTPException(401, "Reopen General Chat from Meridian")
        request.state.general_session = "session-digest"
        return "owner-a"

    async def reauthorize(request: Request, owner: str) -> None:
        if revoked:
            raise HTTPException(401, "Reopen General Chat from Meridian")

    def selected_store(request: Request):
        if request.headers.get("x-general-temporary") == "1" and getattr(request.state, "general_session", None) != "session-digest":
            raise HTTPException(401, "Reopen General Chat from Meridian")
        return store

    app.dependency_overrides[current_user] = authorized
    monkeypatch.setattr(media_router, "request_store", selected_store)
    monkeypatch.setattr(media_router, "reauthorize", reauthorize)
    return TestClient(app), store


def test_transcription_and_speech_use_bounded_parser_results(monkeypatch) -> None:
    calls: list[tuple[str, bytes, int | None]] = []

    async def parser_call(url, operation, content, **kwargs):
        calls.append((operation, content, kwargs.get("limit")))
        return b'{"text":"spoken words"}' if operation == "transcribe" else b"RIFFaudio"

    monkeypatch.setattr(media_router, "parser_call", parser_call)
    client, _ = _client(monkeypatch)
    headers = {"Authorization": "Bearer temporary-owner-token", "X-General-Temporary": "1"}
    with client:
        transcript = client.post("/media/transcribe", headers=headers, files={"file": ("voice.wav", b"audio", "audio/wav")})
        assert transcript.status_code == 200
        assert transcript.json() == {"text": "spoken words"}
        speech = client.post("/media/speech", headers=headers, json={"text": "Read this aloud"})
        assert speech.status_code == 200
        assert speech.content == b"RIFFaudio"
        assert speech.headers["cache-control"] == "no-store"
        assert calls[0][0] == "transcribe" and calls[1] == ("speech", b"Read this aloud", MAX_AUDIO)
        assert client.post("/media/speech", headers=headers, json={"text": ""}).status_code == 422
        assert client.post("/media/speech", json={"text": "hello"}).status_code == 401


def test_transcription_rejects_empty_oversized_and_empty_transcript(monkeypatch) -> None:
    async def parser_call(url, operation, content, **kwargs):
        return b'{"text":"  "}'

    monkeypatch.setattr(media_router, "parser_call", parser_call)
    client, _ = _client(monkeypatch)
    headers = {"Authorization": "Bearer temporary-owner-token", "X-General-Temporary": "1"}
    with client:
        empty = client.post("/media/transcribe", headers=headers, files={"file": ("empty.wav", b"", "audio/wav")})
        large = client.post("/media/transcribe", headers=headers, files={"file": ("large.wav", b"x" * (MAX_FILE_BYTES + 1), "audio/wav")})
        blank = client.post("/media/transcribe", headers=headers, files={"file": ("blank.wav", b"audio", "audio/wav")})
    assert empty.status_code == 413
    assert large.status_code == 413
    assert blank.status_code == 422


def test_image_generation_preserves_selected_region_and_stores_no_provider_url(monkeypatch) -> None:
    seen: list[dict] = []
    async def parser_call(url, operation, content, **kwargs):
        assert operation == "image"
        seen.append(json.loads(content))
        return b"\x89PNG\r\n\x1a\nsynthetic-edited-image"

    monkeypatch.setattr(media_router, "parser_call", parser_call)
    client, store = _client(monkeypatch)
    headers = {"Authorization": "Bearer temporary-owner-token", "X-General-Temporary": "1"}
    with client:
        response = client.post(
            "/threads/thread-a/image", headers=headers,
            json={"prompt": "redesign this corner", "source_id": 7, "region": [0.25, 0.25, 0.75, 0.75]},
        )
    assert response.status_code == 200
    assert response.json() == {"id": 8, "name": store.saved[0]["name"]}
    assert seen[0]["region"] == [0.25, 0.25, 0.75, 0.75]
    assert seen[0]["source"]
    assert len(store.saved) == 1
    assert "url" not in store.saved[0] and "provider" not in store.saved[0]


def test_revocation_after_generation_prevents_saving(monkeypatch) -> None:
    async def parser_call(url, operation, content, **kwargs):
        return b"\x89PNG\r\n\x1a\nsynthetic-generated-image"

    monkeypatch.setattr(media_router, "parser_call", parser_call)
    client, store = _client(monkeypatch, revoked=True)
    headers = {"Authorization": "Bearer temporary-owner-token", "X-General-Temporary": "1"}
    with client:
        response = client.post("/threads/thread-a/image", headers=headers, json={"prompt": "make a chart"})
    assert response.status_code == 401
    assert store.saved == []


def test_owner_is_required_before_attachment_lookup(monkeypatch) -> None:
    client, _ = _client(monkeypatch)
    with client:
        assert client.get("/threads/thread-a/attachments/7/inspect").status_code == 401
        response = client.get(
            "/threads/thread-a/attachments/7/inspect",
            headers={"Authorization": "Bearer temporary-owner-token", "X-General-Temporary": "1"},
        )
        assert response.status_code == 200
        assert response.json()["name"] == "source.png"
