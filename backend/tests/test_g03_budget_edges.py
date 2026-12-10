"""Regression coverage for narrower fallback models and source anchors."""

import pytest
from test_g03_render_budget import CapturingLLM, _engine, _run
from test_prompt_builder_wiki_dedup import _wiki_evidence

from app.config import settings
from app.services.document_retrieval import RAGSource
from app.services.llm_client import (
    LLMError,
    create_instant_client,
    create_thinking_client,
)
from app.services.prompt_builder import PromptBuilderService
from app.services.rag_engine import ChatMode, RAGEngineError
from app.services.token_accounting import chat_prompt_token_count


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fallback_window", [4096, 8192])
async def test_fallback_rebuilds_for_its_smaller_window(monkeypatch, stream, fallback_window):
    engine, primary = _engine(monkeypatch)
    primary.num_ctx = 32768
    fallback = CapturingLLM()
    fallback.context_length = fallback_window
    engine._instant_client_override = fallback
    monkeypatch.setattr("app.services.rag_engine.instant_endpoint_configured", lambda _: True)

    primary_prompt_cost = []

    async def unavailable(messages, **_kwargs):
        primary_prompt_cost.append(chat_prompt_token_count(messages))
        raise LLMError("primary unavailable")

    async def unavailable_stream(*args, **kwargs):
        yield await unavailable(*args, **kwargs)

    monkeypatch.setattr(primary, "chat_completion", unavailable)
    monkeypatch.setattr(primary, "chat_completion_stream", unavailable_stream)
    history = [
        {"role": "user", "content": "舊" * 6900},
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
    assert "舊" not in prompt
    assert "What does the latest record say?" in prompt
    (original_cost,) = primary_prompt_cost
    if fallback_window == 8192:
        assert 0 < fallback_window - original_cost < 2048
    else:
        assert original_cost >= fallback_window
    assert kwargs["max_tokens"] >= 2048
    assert chat_prompt_token_count(messages) + kwargs["max_tokens"] <= fallback_window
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


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [128, 32768])
async def test_pinned_window_preserves_answer_headroom_with_optional_budget_off(
    monkeypatch, requested
):
    engine, llm = _engine(monkeypatch)
    monkeypatch.setattr(settings, "ollama_num_ctx", 4096)
    monkeypatch.setattr(settings, "thinking_max_tokens", requested)
    llm.num_ctx = settings.ollama_num_ctx
    history = [
        {"role": "user", "content": "Old context. " * 680},
        {"role": "assistant", "content": "Recent answer."},
        {"role": "user", "content": "Recent question."},
    ]

    _ = [chunk async for chunk in engine.query("Current question?", history, mode=ChatMode.THINKING)]

    (_kind, messages, kwargs), = llm.calls
    assert kwargs["max_tokens"] >= min(requested, 2048)
    assert chat_prompt_token_count(messages) + kwargs["max_tokens"] <= 4096
    assert any("Recent question." in message["content"] for message in messages)


@pytest.mark.asyncio
async def test_unified_instant_honors_the_shared_thinking_context_pin(monkeypatch):
    engine, capture = _engine(monkeypatch)
    monkeypatch.setattr(settings, "llm_topology", "unified")
    monkeypatch.setattr(settings, "ollama_chat_url", "http://provider.example:8015")
    monkeypatch.setattr(settings, "chat_model", "hybrid-model")
    monkeypatch.setattr(settings, "ollama_num_ctx", 4096)
    monkeypatch.setattr("app.services.llm_client.assert_url_safe", lambda _url: None)
    engine.llm_client = create_thinking_client()
    instant = create_instant_client()
    engine._instant_client_override = instant
    monkeypatch.setattr(instant, "chat_completion", capture.chat_completion)
    history = [
        {"role": "user", "content": "Outdated detail. " * 1000},
        {"role": "assistant", "content": "Recent answer."},
        {"role": "user", "content": "Recent question."},
    ]

    _ = [chunk async for chunk in engine.query("Current question?", history, mode=ChatMode.INSTANT)]

    assert instant.num_ctx is None
    assert instant.context_length is None
    (_kind, messages, kwargs), = capture.calls
    assert kwargs["max_tokens"] >= 2048
    assert chat_prompt_token_count(messages) + kwargs["max_tokens"] <= 4096
    assert "Outdated detail." not in str(messages)


@pytest.mark.asyncio
async def test_irreducible_prompt_with_no_output_space_skips_provider(monkeypatch):
    engine, llm = _engine(monkeypatch)
    llm.num_ctx = 4096
    history = [{"role": "user", "content": "Protected history. " * 1000}]

    with pytest.raises(RAGEngineError, match="Chat prompt exceeds the available model context"):
        _ = [chunk async for chunk in engine.query("Current question?", history, mode=ChatMode.THINKING)]

    assert not llm.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [ChatMode.THINKING, ChatMode.INSTANT])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("opt_in", [False, True])
async def test_provider_request_fits_the_estimated_window(monkeypatch, mode, stream, opt_in):
    engine, llm = _engine(monkeypatch)
    monkeypatch.setattr(settings, "ollama_num_ctx", 4096)
    monkeypatch.setattr(settings, "lm_studio_context_length", 4096)
    monkeypatch.setattr(settings, "prompt_budget_enabled", opt_in)
    monkeypatch.setattr(settings, "model_context_tokens", 3072)

    result = await _run(engine, mode=mode, stream=stream)

    (kind, messages, kwargs), = llm.calls
    assert kind == ("stream" if stream else "nonstream")
    limit = 3072 if opt_in else 4096
    assert 0 < kwargs["max_tokens"] <= limit - chat_prompt_token_count(messages)
    assert any(chunk["type"] == "content" for chunk in result)
