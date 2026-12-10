"""The response may cite only evidence rendered in the provider request."""

import pytest
from test_g03_render_budget import _engine

from app.config import settings
from app.services.llm_client import LLMError
from app.services.rag_engine import ChatMode


@pytest.mark.asyncio
@pytest.mark.parametrize(("stream", "partial"), [(True, False), (False, False), (True, True)])
async def test_pruned_source_cannot_satisfy_required_citations(monkeypatch, stream, partial):
    parents = [f"SMALL-CHUNK-MATCH-{index} " + "parent context " * 390 for index in range(4)]
    engine, client = _engine(monkeypatch, parent_windows=parents)
    monkeypatch.setattr(settings, "context_max_tokens", 100)
    client.num_ctx = 4096

    async def answer(messages, **kwargs):
        client.calls.append(("completion", messages, kwargs))
        return "The evidence provides the answer. [S4]"

    async def stream_answer(*args, **kwargs):
        yield await answer(*args, **kwargs)
        if partial:
            raise LLMError("provider disconnected")

    monkeypatch.setattr(client, "chat_completion", answer)
    monkeypatch.setattr(client, "chat_completion_stream", stream_answer)
    response = [chunk async for chunk in engine.query(
        "What is the answer?", [], stream=stream, mode=ChatMode.THINKING,
        citation_mode="required",
    )]
    candidates = next(chunk["candidates"] for chunk in response if chunk["type"] == "evidence_candidates")
    assert "S4" in {source["source_label"] for source in candidates}
    (_kind, messages, _options), = client.calls
    assert "[S4]" not in messages[-1]["content"]
    assert any(chunk["type"] == "error" for chunk in response) is partial
    done = response[-1]
    assert done["type"] == "done"
    assert "S1" in {source["source_label"] for source in done["sources"]}
    assert "S4" not in {source["source_label"] for source in done["sources"]}
    assert done["citation_enforcement"]["status"] == "missing_citations"
    assert "S4" in done["citation_enforcement"]["detail"]
