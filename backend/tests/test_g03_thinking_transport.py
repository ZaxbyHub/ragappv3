"""Issue #735: thinking mode uses provider streaming even for a JSON reply."""

import pytest
from test_g03_render_budget import _engine

from app.api.routes.chat import non_stream_chat_response
from app.services.rag_engine import ChatMode


@pytest.mark.asyncio
async def test_thinking_json_reply_collects_one_provider_stream(monkeypatch):
    engine, client = _engine(monkeypatch)

    async def stream(messages, **kwargs):
        client.calls.append(("stream", messages, kwargs))
        yield "First part. "
        yield "Second part."

    monkeypatch.setattr(client, "chat_completion_stream", stream)
    response = await non_stream_chat_response(
        "Give me two short sentences.", [], engine, mode=ChatMode.THINKING
    )

    assert [kind for kind, _, _ in client.calls] == ["stream"]
    assert response.content == "First part. Second part."
