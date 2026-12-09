"""Engine regressions for issue #1252 AC1, AC2, and AC8."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from test_rag_engine_hybrid_status import _make_engine

from app.models.chat_mode import ChatMode
from app.services.rag_engine import RAGEngine


class _EmptyStreamClient:
    def __init__(self, model):
        self.base_url = "http://localhost:9"
        self.model = model
        self.last_metrics = {"status": "ok", "finish_reason": "stop"}

    async def chat_completion_stream(self, messages, **kwargs):
        if False:
            yield ""


def _bare_engine(primary, fallback=None):
    engine = RAGEngine.__new__(RAGEngine)
    engine._instant_client_override = fallback
    engine._thinking_client_override = None
    engine.llm_client = primary
    return engine


async def _stepwise(generator):
    """Mirror chat.py's separate task for each generator advancement."""
    chunks = []
    while True:
        task = asyncio.create_task(generator.__anext__())
        try:
            chunks.append(await task)
        except StopAsyncIteration:
            return chunks


@pytest.mark.asyncio
async def test_stream_path_provenance_survives_per_step_tasks():
    engine = _make_engine([])
    engine.llm_client = type("StreamLLM", (), {
        "chat_completion_stream": lambda self, messages, **kwargs: _answer_stream(),
        "last_metrics": {"status": "ok", "finish_reason": "stop"},
        "base_url": "http://localhost:9",
        "model": "test",
    })()
    source = MagicMock(text="relevant source", file_id="f1", metadata={}, score=0.9, description=None, vision_observation=None)
    provenance = [MagicMock(sentence_text="relevant sentence")]
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=[])
    engine._get_query_planner = MagicMock(return_value=planner)
    engine.document_retrieval.filter_relevant = AsyncMock(return_value=[source])
    scored = {}

    def capture_score(*args, **kwargs):
        scored["provenance"] = kwargs.get("sentence_provenance")
        return SimpleNamespace(citation_confidence={}, unverifiable_claims=[])

    async def controlled_retrieval(*args, **kwargs):
        return ([], None, "CONFIDENT", True, "distance", "disabled", 0, "ok", [], False, {
            "token_pack_included": 0,
            "token_pack_skipped": 0,
            "token_pack_truncated": 0,
        })

    async def distill(self, *args, **kwargs):
        return SimpleNamespace(sources=[source], sentence_provenance=provenance)

    async def run():
        with (
            patch("app.services.rag_engine.settings.context_distillation_enabled", True),
            patch("app.services.rag_engine.settings.context_distillation_synthesis_enabled", False),
            patch("app.services.rag_engine.settings.retrieval_evaluation_enabled", False),
            patch("app.services.rag_engine.settings.query_transformation_enabled", False),
            patch("app.services.rag_engine.settings.memory_retrieval_enabled", False),
            patch("app.services.rag_engine.settings.retrieval_recency_weight", 0.0),
            patch("app.services.rag_engine.settings.context_max_tokens", 0),
            patch("app.services.rag_engine.ContextDistiller.distill", distill),
            patch("app.services.rag_engine.score_citations", capture_score),
            patch.object(engine, "_execute_retrieval", controlled_retrieval),
            patch.object(engine.prompt_builder, "build_messages", return_value=[]),
        ):
            await _stepwise(engine.query("question", [], stream=True, mode=ChatMode.THINKING))

    await run()
    assert scored["provenance"] == provenance


async def _answer_stream():
    yield "answer"


@pytest.mark.asyncio
async def test_all_candidates_empty_records_error_status():
    primary = _EmptyStreamClient("primary")
    fallback = _EmptyStreamClient("fallback")
    engine = _bare_engine(primary, fallback)
    from app.services import rag_engine as module

    token = module._request_llm_metrics.set({})
    try:
        # Keep consumption in this same task so the ContextVar set by the engine
        # is inspected in its actual consumer context.
        chunks = [chunk async for chunk in engine._stream_llm_response(
            [], client=primary, max_tokens=32
        )]
        metrics = module._request_llm_metrics.get()
    finally:
        module._request_llm_metrics.reset(token)

    errors = [chunk for chunk in chunks if chunk.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0].get("code") == "LLM_ERROR"
    assert metrics["status"] == "error"


@pytest.mark.asyncio
async def test_instant_mode_skips_query_planner():
    engine = _make_engine([])
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=[])
    engine._get_query_planner = MagicMock(return_value=planner)

    async def answer(*args, **kwargs):
        yield "answer"

    engine.llm_client.chat_completion_stream = answer

    async def consume(mode):
        with (
            patch("app.services.rag_engine.settings.context_distillation_enabled", False),
            patch("app.services.rag_engine.settings.retrieval_evaluation_enabled", False),
            patch("app.services.rag_engine.settings.query_transformation_enabled", False),
            patch("app.services.rag_engine.settings.memory_retrieval_enabled", False),
            patch("app.services.rag_engine.settings.retrieval_recency_weight", 0.0),
            patch("app.services.rag_engine.settings.context_max_tokens", 0),
            patch("app.services.rag_engine.settings.instant_skip_query_transformation", True),
        ):
            async for _ in engine.query("compare A and B", [], stream=True, mode=mode):
                pass

    await consume(ChatMode.INSTANT)
    assert planner.plan.await_count == 0

    await consume(ChatMode.THINKING)
    assert planner.plan.await_count == 1
