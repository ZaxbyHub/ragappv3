"""Acceptance tests for bounded auxiliary LLM work (issue #1156).

These exercise the existing callers so the timeout contract cannot be satisfied
by a helper that production paths do not use.
"""

import asyncio
import logging

import pytest
from test_g03_render_budget import CapturingLLM, _engine, _run
from test_unified_topology import _FakeHTTP

import app.services.rag_engine as rag_engine
from app import lifespan
from app.config import settings
from app.services.agentic_planner import AgenticPlanner, AgenticResult
from app.services.agentic_tools import ToolRegistry
from app.services.context_distiller import ContextDistiller, DistillResult
from app.services.document_retrieval import RAGSource
from app.services.llm_client import (
    LLMClient,
    LLMError,
    ModelNotConfiguredError,
    auxiliary_chat_completion,
)
from app.services.query_transformer import QueryPlanner, QueryTransformer
from app.services.retrieval_evaluator import RetrievalEvaluator


class HangingClient:
    """Minimal async provider double that records cancellation at its boundary."""

    supports_no_think = True

    def __init__(self, *responses: str) -> None:
        self.responses = iter(responses)
        self.calls = 0
        self.cancelled = asyncio.Event()

    async def chat_completion(self, *_args: object, **_kwargs: object) -> str:
        self.calls += 1
        try:
            response = next(self.responses, None)
            if response is not None:
                return response
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        raise AssertionError("unreachable")


@pytest.fixture
def short_auxiliary_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(settings.__dict__, "auxiliary_request_timeout_seconds", 0.01)


async def assert_provider_cancelled(
    client: HangingClient, tasks_before_call: set[asyncio.Task[object]]
) -> None:
    await asyncio.wait_for(client.cancelled.wait(), timeout=0.2)
    # The timeout owns and awaits cancellation; it must not leave detached
    # provider tasks behind after the caller has returned.
    current = asyncio.current_task()
    assert not [
        task
        for task in asyncio.all_tasks()
        if task not in tasks_before_call and task is not current and not task.done()
    ]


@pytest.mark.asyncio
async def test_hyde_timeout_keeps_the_optional_transform_absent(
    short_auxiliary_budget: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = HangingClient()
    transformer = QueryTransformer(client)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "hyde_enabled", True)
    tasks_before_call = asyncio.all_tasks()
    assert await asyncio.wait_for(
        transformer.generate_hyde("What changed in the deployment?"), timeout=0.5
    ) is None
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_follow_up_timeout_uses_the_existing_none_fallback(
    short_auxiliary_budget: None,
) -> None:
    client = HangingClient()
    transformer = QueryTransformer(client)  # type: ignore[arg-type]
    history = [
        {"role": "user", "content": "How does the import work?"},
        {"role": "assistant", "content": "It loads the archive."},
    ]
    tasks_before_call = asyncio.all_tasks()
    assert await asyncio.wait_for(
        transformer.rewrite_followup("And the CSV variant?", history), timeout=0.5
    ) is None
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_query_plan_timeout_returns_no_generated_variants(
    short_auxiliary_budget: None,
) -> None:
    client = HangingClient()
    planner = QueryPlanner(client)  # type: ignore[arg-type]
    tasks_before_call = asyncio.all_tasks()
    result = await asyncio.wait_for(
        planner.plan("Compare the deployment failures and summarize their independent causes"),
        timeout=0.5,
    )
    assert result == ["Compare the deployment failures and summarize their independent causes"]
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_evaluator_timeout_preserves_fail_open_verdict(
    short_auxiliary_budget: None,
) -> None:
    client = HangingClient()
    evaluator = RetrievalEvaluator(client)  # type: ignore[arg-type]

    tasks_before_call = asyncio.all_tasks()
    verdict = await asyncio.wait_for(
        evaluator.evaluate("what changed?", [{"text": "deployment notes"}]), timeout=0.5
    )
    assert verdict == "CONFIDENT"
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_evaluator_retry_shares_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(settings.__dict__, "auxiliary_request_timeout_seconds", 0.5)
    deadlines = []

    async def traced_completion(*args, deadline=None, **kwargs):
        deadlines.append(deadline)
        return await auxiliary_chat_completion(*args, deadline=deadline, **kwargs)

    monkeypatch.setattr(
        "app.services.retrieval_evaluator.auxiliary_chat_completion", traced_completion,
    )
    client = HangingClient("")
    evaluator = RetrievalEvaluator(client)  # type: ignore[arg-type]
    tasks_before_call = asyncio.all_tasks()
    verdict = await asyncio.wait_for(
        evaluator.evaluate("what changed?", [{"text": "deployment notes"}]), timeout=2
    )
    assert verdict == "CONFIDENT"
    assert client.calls == 2
    assert deadlines[0] is not None
    assert deadlines == [deadlines[0], deadlines[0]]
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_evaluator_unparseable_verdict_keeps_issue_735_confident_fallback() -> None:
    client = HangingClient("unparseable verdict")
    evaluator = RetrievalEvaluator(client)  # type: ignore[arg-type]

    assert await evaluator.evaluate("what changed?", [{"text": "deployment notes"}]) == "CONFIDENT"
    assert client.calls == 1


@pytest.mark.asyncio
async def test_context_synthesis_timeout_keeps_original_sources(
    short_auxiliary_budget: None,
) -> None:
    client = HangingClient()
    source = RAGSource(
        text="Deployment completed on Tuesday.",
        file_id="file-1",
        score=0.9,
        metadata={},
    )
    distiller = ContextDistiller(object(), llm_client=client)  # type: ignore[arg-type]

    tasks_before_call = asyncio.all_tasks()
    result = await asyncio.wait_for(
        distiller._synthesize("When did deployment finish?", [source]), timeout=0.5
    )
    assert result == [source]
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_context_synthesis_empty_content_keeps_original_sources() -> None:
    client = HangingClient("")
    sources = [RAGSource(text="Deployment completed.", file_id="file-1", score=0.9, metadata={})]
    distiller = ContextDistiller(object(), llm_client=client)  # type: ignore[arg-type]

    assert await distiller._synthesize("What completed?", sources) is sources
    assert client.calls == 1


@pytest.mark.asyncio
async def test_empty_provider_content_logs_safe_site_diagnostic(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Use the real completion decoder and a network-free provider response."""
    monkeypatch.setattr("app.services.llm_client.assert_url_safe", lambda _url: None)
    client = LLMClient(base_url="http://provider.example", model="aux")
    client._client = _FakeHTTP(
        {"role": "assistant", "content": "", "reasoning_content": "private reasoning"},
        finish_reason="length",
    )
    with caplog.at_level(logging.WARNING):
        result = await QueryTransformer(client).generate_hyde("private query")

    assert result is None
    warnings = [
        record.message
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == "app.services.llm_client"
    ]
    assert warnings == [
        "Auxiliary model call hyde returned empty content (finish_reason=length, reasoning_present=True)"
    ]
    assert all("private" not in message for message in warnings)


def test_startup_reports_safe_thinking_fallback_when_instant_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    thinking_client = object()
    monkeypatch.setattr(lifespan, "create_thinking_client", lambda: thinking_client)
    monkeypatch.setattr(
        lifespan,
        "create_instant_client",
        lambda: (_ for _ in ()).throw(
            ModelNotConfiguredError("provider endpoint https://private.invalid/api")
        ),
    )

    with caplog.at_level(logging.INFO):
        thinking, instant = lifespan._create_llm_clients()

    assert thinking is thinking_client
    assert instant is None
    messages = [record.message for record in caplog.records]
    assert any(
        "Auxiliary model calls fall back to the Thinking client" in message
        for message in messages
    )
    assert all("private.invalid" not in message for message in messages)



@pytest.mark.asyncio
async def test_step_back_timeout_keeps_original_query(
    short_auxiliary_budget: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "hyde_enabled", False)
    monkeypatch.setattr(settings, "stepback_enabled", True)
    client = HangingClient()
    transformer = QueryTransformer(client)  # type: ignore[arg-type]
    tasks_before_call = asyncio.all_tasks()
    question = "What caused the release pauses described in the deployment notes?"
    assert await asyncio.wait_for(transformer.transform(question), timeout=0.5) == [
        ("original", question),
    ]
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_agentic_decision_timeout_uses_synthesize_fallback(short_auxiliary_budget: None) -> None:
    client = HangingClient()
    planner = AgenticPlanner(ToolRegistry(), llm_client=client)  # type: ignore[arg-type]
    tasks_before_call = asyncio.all_tasks()
    decision = await asyncio.wait_for(
        planner._decide_next_action("What changed?", []), timeout=0.5
    )
    assert decision == {"action": "synthesize", "sub_query": ""}
    await assert_provider_cancelled(client, tasks_before_call)


@pytest.mark.asyncio
async def test_agentic_planner_uses_auxiliary_lane_but_answer_keeps_thinking(monkeypatch) -> None:
    engine, thinking = _engine(monkeypatch)
    instant = CapturingLLM()
    engine._instant_client_override = instant
    monkeypatch.setattr(rag_engine, "instant_endpoint_configured", lambda _cfg: True)
    monkeypatch.setattr(settings, "agentic_rag_enabled", True)
    lanes = []

    async def record_plan(self, _query, vault_id=None):
        lanes.append((self._llm, self._registry.get("synthesis")._llm))
        return AgenticResult(output="The answer.")

    monkeypatch.setattr(AgenticPlanner, "plan_and_execute", record_plan)
    result = await _run(engine)
    assert any(chunk["type"] == "content" for chunk in result)
    assert lanes == [(instant, thinking)]


@pytest.mark.asyncio
async def test_context_distiller_uses_auxiliary_lane_in_thinking_mode(monkeypatch) -> None:
    engine, _thinking = _engine(monkeypatch, parent_windows=["A deployment record."])
    instant = CapturingLLM()
    engine._instant_client_override = instant
    monkeypatch.setattr(rag_engine, "instant_endpoint_configured", lambda _cfg: True)
    monkeypatch.setattr(settings, "agentic_rag_enabled", False)
    monkeypatch.setattr(settings, "context_distillation_enabled", True)
    monkeypatch.setattr(settings, "context_distillation_synthesis_enabled", True)
    lanes = []

    async def record_distill(self, _query, sources, eval_result):
        lanes.append(self._llm_client)
        return DistillResult(sources)

    monkeypatch.setattr(ContextDistiller, "distill", record_distill)
    result = await _run(engine)
    assert any(chunk["type"] == "content" for chunk in result)
    assert lanes == [instant]


@pytest.mark.asyncio
async def test_caller_cancellation_still_propagates() -> None:
    started = asyncio.Event()

    class CancellationClient(HangingClient):
        async def chat_completion(self, *_args: object, **_kwargs: object) -> str:
            started.set()
            return await super().chat_completion()

    client = CancellationClient()
    task = asyncio.create_task(QueryTransformer(client).generate_hyde("What changed?"))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert client.cancelled.is_set()


@pytest.mark.asyncio
async def test_expired_auxiliary_deadline_does_not_start_provider_call() -> None:
    client = HangingClient()
    deadline = asyncio.get_running_loop().time() - 1

    with pytest.raises(LLMError, match="exceeded its time budget"):
        await auxiliary_chat_completion(
            client, "expired_deadline_test", messages=[], deadline=deadline
        )

    assert client.calls == 0


@pytest.mark.asyncio
async def test_auxiliary_timeout_is_neutral_to_llm_circuit_breaker(
    short_auxiliary_budget: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.llm_client.assert_url_safe", lambda _url: None)
    client = LLMClient(base_url="http://provider.example", model="aux")
    cancelled = asyncio.Event()

    class HangingHTTP(_FakeHTTP):
        async def post(self, *_args: object, **_kwargs: object) -> object:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    client._client = HangingHTTP()

    with pytest.raises(LLMError, match="exceeded its time budget"):
        await auxiliary_chat_completion(
            client, "breaker_neutrality_test", messages=[]
        )

    assert cancelled.is_set()
    assert client._circuit_breaker.fail_counter == 0
    assert client._circuit_breaker.current_state.value == "closed"


@pytest.mark.asyncio
async def test_query_planner_empty_auxiliary_response_falls_back_to_original() -> None:
    client = HangingClient("")
    planner = QueryPlanner(client)
    query = "Compare the deployment failures and summarize their independent causes"

    assert await planner.plan(query) == [query]
    assert client.calls == 1


@pytest.mark.asyncio
async def test_step_back_empty_auxiliary_response_keeps_original_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "hyde_enabled", False)
    client = HangingClient("")
    transformer = QueryTransformer(client)
    query = "how distributed ranking changes affect retrieval quality"

    assert await transformer.transform(query) == [("original", query)]
    assert client.calls == 1


@pytest.mark.asyncio
async def test_agentic_planner_empty_auxiliary_response_selects_synthesis() -> None:
    client = HangingClient("")
    planner = AgenticPlanner(ToolRegistry(), llm_client=client)

    decision = await planner._decide_next_action("question", [])

    assert decision == {"action": "synthesize", "sub_query": ""}
    assert client.calls == 1


def test_ssrf_rejection_logs_the_auxiliary_startup_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    thinking_client = object()
    monkeypatch.setattr(lifespan, "create_thinking_client", lambda: thinking_client)
    monkeypatch.setattr(
        lifespan,
        "create_instant_client",
        lambda: (_ for _ in ()).throw(
            lifespan.URLBlocked("URL host private.invalid is blocked")
        ),
    )

    with caplog.at_level(logging.INFO):
        thinking, instant = lifespan._create_llm_clients()

    assert thinking is thinking_client
    assert instant is None
    messages = [record.message for record in caplog.records]
    assert any(
        message.startswith(
            "Instant chat endpoint rejected by the SSRF guard; instant mode is disabled"
        )
        for message in messages
    )
    assert any(
        "Auxiliary model calls fall back to the Thinking client" in message
        for message in messages
    )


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
