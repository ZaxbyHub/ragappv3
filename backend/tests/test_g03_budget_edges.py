"""Regression coverage for narrower fallback models and source anchors."""

import pytest
from test_g03_render_budget import CapturingLLM, _engine
from test_prompt_builder_wiki_dedup import _wiki_evidence

from app.config import settings
from app.services.document_retrieval import RAGSource
from app.services.llm_client import LLMError
from app.services.prompt_builder import PromptBuilderService
from app.services.rag_engine import ChatMode
from app.services.token_accounting import conservative_token_count


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_fallback_rebuilds_for_its_smaller_window(monkeypatch, stream):
    engine, primary = _engine(monkeypatch)
    primary.num_ctx = 32768
    fallback = CapturingLLM()
    fallback.context_length = 4096
    engine._instant_client_override = fallback
    monkeypatch.setattr("app.services.rag_engine.instant_endpoint_configured", lambda _: True)

    async def unavailable(*_args, **_kwargs):
        raise LLMError("primary unavailable")

    async def unavailable_stream(*args, **kwargs):
        yield await unavailable(*args, **kwargs)

    monkeypatch.setattr(primary, "chat_completion", unavailable)
    monkeypatch.setattr(primary, "chat_completion_stream", unavailable_stream)
    history = [
        {"role": "user", "content": "Outdated background. " * 1200},
        {"role": "assistant", "content": "I saved the latest record."},
        {"role": "user", "content": "Use the latest record."},
    ]
    result = [
        chunk async for chunk in engine.query(
            "What does the latest record say?", history, stream=stream, mode=ChatMode.THINKING
        )
    ]
    (_kind, messages, kwargs), = fallback.calls
    prompt = "\n".join(message["content"] for message in messages)
    assert "Outdated background." not in prompt
    assert "What does the latest record say?" in prompt
    assert conservative_token_count(prompt) + kwargs["max_tokens"] <= 4096
    assert any(chunk["type"] == "content" for chunk in result)


def test_parent_budget_anchor_repeats_only_surviving_evidence(monkeypatch):
    monkeypatch.setattr(settings, "parent_retrieval_enabled", True)
    monkeypatch.setattr(settings, "anchor_best_chunk", True)
    monkeypatch.setattr(settings, "context_max_tokens", 600)
    monkeypatch.setattr(settings, "prompt_budget_enabled", False)
    covered = "The deployment window for production systems closes at midnight sharp"
    redundant = covered + ", so schedule releases well before then."
    unique = "Emergency releases require a recorded approval."
    source = RAGSource(
        text=f"{redundant} {unique}",
        file_id="f1",
        score=0.9,
        metadata={"source_file": "runbook.md"},
        parent_window_text=f"{redundant} {unique}",
    )
    messages = PromptBuilderService(system_prompt="Test").build_messages(
        "What is the release rule?", [], [source], [], wiki_evidence=[_wiki_evidence(covered)]
    )
    content = messages[-1]["content"]
    assert content.count(unique) == 2
    assert "so schedule releases well before then" not in content
