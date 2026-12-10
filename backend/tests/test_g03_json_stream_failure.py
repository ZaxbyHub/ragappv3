"""Provider streaming behind the JSON route keeps whole-answer fallback."""

import pytest
from fastapi import HTTPException
from test_g03_render_budget import CapturingLLM, _engine

from app.api.routes.chat import non_stream_chat_response
from app.services.llm_client import LLMError
from app.services.rag_engine import ChatMode


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_available", [True, False])
async def test_json_thinking_does_not_return_partial_provider_text(monkeypatch, fallback_available):
    engine, primary = _engine(monkeypatch)
    fallback = CapturingLLM()

    async def partial(messages, **kwargs):
        primary.calls.append(("stream", messages, kwargs))
        yield "Incomplete primary reply."
        raise LLMError("provider disconnected")

    monkeypatch.setattr(primary, "chat_completion_stream", partial)
    if fallback_available:
        engine._instant_client_override = fallback
        monkeypatch.setattr("app.services.rag_engine.instant_endpoint_configured", lambda _: True)
        response = await non_stream_chat_response("Answer plainly.", [], engine, mode=ChatMode.THINKING)
        assert "Incomplete primary" not in response.content
        assert response.content.startswith("The source confirms the answer.")
        assert [kind for kind, _, _ in fallback.calls] == ["stream"]
    else:
        with pytest.raises(HTTPException) as error:
            await non_stream_chat_response("Answer plainly.", [], engine, mode=ChatMode.THINKING)
        assert error.value.status_code == 503
        assert error.value.detail == "Chat processing failed"
    assert [kind for kind, _, _ in primary.calls] == ["stream"]
