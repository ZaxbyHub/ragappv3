"""Issue #735: enforce budgets on the request sent to the chat provider."""

import pytest
from test_rag_engine import FakeEmbeddingService, FakeMemoryStore, FakeVectorStore

from app.config import settings
from app.services.rag_engine import ChatMode, RAGEngine


class CapturingLLM:
    def __init__(self):
        self.calls = []
        self.last_metrics = {"status": "ok", "finish_reason": "stop"}
        self.num_ctx = None
        self.context_length = None

    async def chat_completion(self, messages, **kwargs):
        self.calls.append(("nonstream", messages, kwargs))
        return "The source confirms the answer. [S1]"

    async def chat_completion_stream(self, messages, **kwargs):
        self.calls.append(("stream", messages, kwargs))
        yield "The source confirms the answer. [S1]"


def _engine(monkeypatch, *, parent_windows=()):
    monkeypatch.setattr(settings, "parent_retrieval_enabled", bool(parent_windows))
    monkeypatch.setattr(settings, "parent_window_chars", 6000)
    monkeypatch.setattr(settings, "context_max_tokens", 6000)
    monkeypatch.setattr(settings, "prompt_budget_enabled", False)
    monkeypatch.setattr(settings, "model_context_tokens", 8192)
    monkeypatch.setattr(settings, "prompt_reserve_output_tokens", 2048)
    monkeypatch.setattr(settings, "ollama_num_ctx", 32768)
    monkeypatch.setattr(settings, "lm_studio_context_length", 32768)
    monkeypatch.setattr(settings, "thinking_max_tokens", 32768)
    monkeypatch.setattr(settings, "instant_max_tokens", 4096)
    monkeypatch.setattr(settings, "primary_evidence_count", 0)
    monkeypatch.setattr(settings, "anchor_best_chunk", False)
    monkeypatch.setattr(settings, "max_context_chunks", 20)
    monkeypatch.setattr(settings, "retrieval_window", 0)
    monkeypatch.setattr(settings, "retrieval_top_k", 20)
    monkeypatch.setattr(settings, "initial_retrieval_top_k", 20)
    monkeypatch.setattr(settings, "context_distillation_enabled", False)
    monkeypatch.setattr(settings, "query_transformation_enabled", False)
    monkeypatch.setattr(settings, "retrieval_evaluation_enabled", False)
    monkeypatch.setattr(settings, "wiki_enabled", False)
    monkeypatch.setattr(settings, "kms_enabled", False)
    # Distillation dedups near-identical sentences; the fake embedding service
    # returns ONE vector for every text, so it would collapse the deliberately
    # repetitive parent windows into a single source and the budget assertions
    # would measure nothing. This test is about render budgets, not dedup.
    monkeypatch.setattr(settings, "context_distillation_enabled", False)

    results = []
    for index, parent in enumerate(parent_windows):
        results.append({
            "text": f"SMALL-CHUNK-MATCH-{index}",
            "file_id": f"f{index}",
            "metadata": {
                "source_file": f"source-{index}.txt",
                "parent_window_text": parent,
                "parent_window_start": 0,
                "parent_window_end": len(parent),
            },
            "_distance": 0.1 + index * 0.001,
        })
    llm = CapturingLLM()
    engine = RAGEngine(
        embedding_service=FakeEmbeddingService([0.1, 0.2]),
        vector_store=FakeVectorStore(results),
        memory_store=FakeMemoryStore(),
        llm_client=llm,
        prompt_builder_service=None,
    )
    return engine, llm


async def _run(engine, *, mode=ChatMode.THINKING, stream=False):
    if mode == ChatMode.THINKING:
        engine.llm_client.num_ctx = settings.ollama_num_ctx
    else:
        engine.llm_client.context_length = settings.lm_studio_context_length
    return [
        item async for item in engine.query(
            "What do the retrieved sources say?", [], stream=stream, mode=mode
        )
    ]


def _prompt_tokens(messages):
    return sum(len(message["content"]) for message in messages) / 3.5


def _source_tokens(messages, empty_messages):
    return (
        sum(len(message["content"]) for message in messages)
        - sum(len(message["content"]) for message in empty_messages)
    ) / 3.5


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_parent_windows_are_counted_in_the_actual_context_budget(
    monkeypatch, stream
):
    parents = [
        f"PARENT-WINDOW-{index:02d} SMALL-CHUNK-MATCH-{index} "
        + (f"parent-{index:02d} " * 590)
        for index in range(12)
    ]
    engine, llm = _engine(monkeypatch, parent_windows=parents)
    results = await _run(engine, stream=stream)
    assert len(llm.calls) == 1
    call_kind, messages, kwargs = llm.calls[0]
    assert call_kind == ("stream" if stream else "nonstream")
    assert "PARENT-WINDOW-00" in str(messages)
    assert any(item.get("type") == "content" for item in results)

    empty_engine, empty_llm = _engine(monkeypatch)
    await _run(empty_engine, stream=stream)
    assert len(empty_llm.calls) == 1
    _empty_kind, empty_messages, _empty_kwargs = empty_llm.calls[0]
    assert _source_tokens(messages, empty_messages) <= settings.context_max_tokens
    assert kwargs["max_tokens"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "window", "max_output", "stream"),
    [
        (ChatMode.THINKING, "ollama_num_ctx", "thinking_max_tokens", False),
        (ChatMode.THINKING, "ollama_num_ctx", "thinking_max_tokens", True),
        (ChatMode.INSTANT, "lm_studio_context_length", "instant_max_tokens", False),
        (ChatMode.INSTANT, "lm_studio_context_length", "instant_max_tokens", True),
    ],
)
async def test_default_request_fits_the_pinned_model_window(
    monkeypatch, mode, window, max_output, stream
):
    engine, llm = _engine(monkeypatch)
    monkeypatch.setattr(settings, window, 4096)
    results = await _run(engine, mode=mode, stream=stream)
    assert len(llm.calls) == 1
    call_kind, messages, kwargs = llm.calls[0]
    assert call_kind == ("stream" if stream else "nonstream")
    assert kwargs["max_tokens"] <= getattr(settings, max_output)
    assert _prompt_tokens(messages) + kwargs["max_tokens"] <= getattr(settings, window)
    assert any(item.get("type") == "content" for item in results)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_opt_in_budget_reserves_output_tokens_for_actual_request(
    monkeypatch, stream
):
    engine, llm = _engine(monkeypatch)
    monkeypatch.setattr(settings, "prompt_budget_enabled", True)
    monkeypatch.setattr(settings, "model_context_tokens", 7000)
    monkeypatch.setattr(settings, "prompt_reserve_output_tokens", 1000)
    results = await _run(engine, stream=stream)
    assert len(llm.calls) == 1
    call_kind, messages, kwargs = llm.calls[0]
    assert call_kind == ("stream" if stream else "nonstream")
    assert kwargs["max_tokens"] <= 6000
    assert _prompt_tokens(messages) + kwargs["max_tokens"] <= settings.model_context_tokens
    assert any(item.get("type") == "content" for item in results)


@pytest.fixture(autouse=True)
def _no_visibility_filter(monkeypatch):
    """Isolate fake-store unit tests from the issue #13 visibility filter.

    _get_indexed_file_ids returns an empty set when the files table exists
    but holds no indexed rows — which full-suite runs produce because an
    earlier test migrates the schema first. An empty set hides every
    injected chunk, so these DB-free unit tests disable the filter.
    """
    from app.services.rag_engine import RAGEngine

    monkeypatch.setattr(
        RAGEngine, "_get_indexed_file_ids", lambda self, vault_id: None
    )
