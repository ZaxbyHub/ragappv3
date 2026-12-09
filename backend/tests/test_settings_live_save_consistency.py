"""Issue #1246: a live settings save takes effect the way a restart would.

* A chat lane whose endpoint pair a save cleared is no longer used for the
  auxiliary retrieval calls or tried in the answer fallback chain (AC1, AC2).
* Re-applying unchanged settings to a running LLMClient keeps its pool and
  circuit breaker; a real key change still rebuilds the pool (AC3, AC4).
* A pool retired from the sync (threadpool) settings handler is closed on
  the app's event loop (AC5), but never under a request still in flight on
  it: the close waits for the last one to end.
* Turning ``kms_enabled`` on live starts the KMS compile worker exactly once
  (AC6, AC7), restarts a worker whose start failed, and never fails the
  save.
* Lowering ``orphan_rescan_interval_seconds`` applies mid-sleep (AC8).
"""

import ast
import asyncio
import gc
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.api.deps import get_current_active_user, get_db
from app.api.routes import settings as settings_routes
from app.config import settings
from app.main import app
from app.models.chat_mode import ChatMode
from app.models.database import get_pool, init_db, run_migrations
from app.services import rag_engine as rag_engine_module
from app.services.background_tasks import BackgroundProcessor
from app.services.circuit_breaker import CircuitBreakerState
from app.services.llm_client import (
    LLMClient,
    LLMError,
    create_instant_client,
    create_thinking_client,
    instant_client_settings,
    thinking_client_settings,
)

# The settings routes' double-submit validator is not under test here.
CSRF_TEST_POLICY = "naive"

_MISSING = object()


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def restore_settings():
    """Snapshot the settings singleton; restore every field afterwards."""
    snapshot = {name: getattr(settings, name) for name in type(settings).model_fields}
    yield settings
    for name, value in snapshot.items():
        setattr(settings, name, value)


@pytest.fixture
def local_services(monkeypatch):
    """Allow the localhost test endpoints past the SSRF guard."""
    monkeypatch.setenv("ALLOW_LOCAL_SERVICES", "1")


@pytest.fixture
def isolated_app_state():
    """Blank the app.state slots a PUT /settings reads or writes."""
    attrs = (
        "thinking_llm_client",
        "instant_llm_client",
        "llm_client",
        "rag_engine",
        "llm_health_checker",
        "background_processor",
        "multimodal_client",
        "file_watcher",
        "kms_compile_processor",
        "db_pool",
        # Written by the embedding-degrade clear and the #695 readiness flip.
        "embedding_config_ok",
        "vector_store",
    )
    saved = {attr: getattr(app.state, attr, _MISSING) for attr in attrs}
    for attr in attrs:
        setattr(app.state, attr, None)
    yield app.state
    for attr, value in saved.items():
        if value is _MISSING:
            try:
                delattr(app.state, attr)
            except (AttributeError, KeyError):  # a test already removed it
                pass
        else:
            setattr(app.state, attr, value)


@pytest.fixture
def settings_api(tmp_path, restore_settings, local_services, isolated_app_state):
    """An admin, DB-backed ``PUT /api/settings`` driven on the TEST's loop.

    ``httpx.ASGITransport`` runs the app in the calling event loop, so the
    sync ``put_settings`` handler runs in an anyio worker thread (no running
    loop there) while this loop plays the app's event loop — the production
    shape the issue describes. Call it for a PUT; ``.post`` sends a POST.
    """
    db_path = str(tmp_path / "live_save.db")
    init_db(db_path)
    run_migrations(db_path)
    pool = get_pool(db_path)

    def override_get_db():
        conn = pool.get_connection()
        try:
            yield conn
        finally:
            pool.release_connection(conn)

    saved_overrides = {
        dep: app.dependency_overrides.get(dep, _MISSING)
        for dep in (get_db, get_current_active_user)
    }
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_active_user] = lambda: {
        "id": 1,
        "username": "test-admin",
        "role": "admin",
        "is_active": 1,
        "must_change_password": 0,
    }

    async def send(method, payload):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.request(method, "/api/settings", json=payload)

    async def put(payload):
        return await send("PUT", payload)

    async def post(payload):
        return await send("POST", payload)

    put.post = post
    yield put
    for dep, prior in saved_overrides.items():
        if prior is _MISSING:
            app.dependency_overrides.pop(dep, None)
        else:
            app.dependency_overrides[dep] = prior
    pool.close_all()


class _StubClient:
    """Named LLM client double with the attributes the engine reads."""

    def __init__(self, name: str, base_url: str):
        self.name = name
        self.model = name
        self.base_url = base_url

    def __repr__(self):
        return f"_StubClient({self.name})"


class _StubService:
    """Stand-in for the default-constructed services the engine would build."""


def _engine(*, llm_client, thinking_client, instant_client):
    return rag_engine_module.RAGEngine(
        embedding_service=_StubService(),
        memory_store=_StubService(),
        llm_client=llm_client,
        thinking_client=thinking_client,
        instant_client=instant_client,
    )


def _save(update_kwargs, engine):
    """Run a settings save's apply + hot-rebind steps against ``engine``.

    A save clears a lane by emptying its URL (``""`` is the URL's
    "unconfigured" state; an empty model name is rejected).
    """
    update = settings_routes.SettingsUpdate(**update_kwargs)
    settings_routes._apply_validated_settings(
        settings_routes._validate_settings_update(update)
    )
    fake_app = SimpleNamespace(
        state=SimpleNamespace(
            thinking_llm_client=engine._thinking_client_override,
            instant_llm_client=engine._instant_client_override,
            llm_client=engine.llm_client,
            rag_engine=engine,
        )
    )
    settings_routes._hot_rebind_llm_clients(fake_app, update)


def _split_settings(monkeypatch):
    monkeypatch.setattr(settings, "llm_topology", "split")
    monkeypatch.setattr(settings, "ollama_chat_url", "http://think:8000/v1")
    monkeypatch.setattr(settings, "chat_model", "think-model")
    monkeypatch.setattr(settings, "instant_chat_url", "http://old-instant:8001/v1")
    monkeypatch.setattr(settings, "instant_chat_model", "instant-model")


# ---------------------------------------------------------------------------
# AC1 / AC2 — a cleared lane's parked client is not used
# ---------------------------------------------------------------------------


def test_cleared_instant_lane_not_used_for_aux(restore_settings, monkeypatch):
    _split_settings(monkeypatch)
    thinking = _StubClient("thinking", "http://think:8000/v1")
    instant = _StubClient("instant", "http://old-instant:8001/v1")
    engine = _engine(llm_client=thinking, thinking_client=thinking, instant_client=instant)
    assert engine.aux_llm_client is instant  # configured lane: routed as before

    _save({"instant_chat_url": ""}, engine)

    # The save parks the client: the engine still holds it as the override.
    assert engine._instant_client_override is instant
    aux = engine.aux_llm_client
    assert aux is not instant, f"aux calls still go to the parked {aux!r}"
    assert aux is thinking
    assert engine.instant_client is thinking


@pytest.mark.parametrize(
    "case", ["split-instant-cleared", "split-thinking-cleared", "unified-thinking-cleared"]
)
def test_cleared_lane_excluded_from_fallback_chain(restore_settings, monkeypatch, case):
    _split_settings(monkeypatch)
    thinking = _StubClient("thinking", "http://old-think:8000/v1")
    instant = _StubClient("instant", "http://old-instant:8001/v1")
    monkeypatch.setattr(settings, "ollama_chat_url", thinking.base_url)
    if case == "unified-thinking-cleared":
        monkeypatch.setattr(settings, "llm_topology", "unified")
        # Unified: the Instant client talks to the Thinking pair.
        instant = _StubClient("instant", thinking.base_url)
        instant.model = thinking.model
    engine = _engine(llm_client=thinking, thinking_client=thinking, instant_client=instant)

    if case == "split-instant-cleared":
        _save({"instant_chat_url": ""}, engine)
        chain = engine._fallback_clients(thinking)
        assert all(c is not instant for c in chain), chain
        assert chain == [thinking]
    elif case == "split-thinking-cleared":
        _save({"ollama_chat_url": ""}, engine)
        chain = engine._fallback_clients(instant)
        assert all(c is not thinking for c in chain), chain
        assert chain == [instant]
        # The configured instant lane keeps serving the aux calls.
        assert engine.aux_llm_client is instant
    else:
        _save({"ollama_chat_url": ""}, engine)
        caller = _StubClient("caller", "http://caller:9000/v1")
        chain = engine._fallback_clients(caller)
        assert all(c is not engine.llm_client for c in chain), chain
        assert all(c is not instant for c in chain), chain
        assert chain == [caller]
        with pytest.raises(LLMError, match="no configured chat lane"):
            engine.aux_llm_client


class _AnsweringStub(_StubClient):
    """A stub lane client that can answer (stream and non-stream)."""

    def __init__(self, name: str, base_url: str):
        super().__init__(name, base_url)
        self.calls = 0
        self.last_metrics = {}

    async def chat_completion(self, messages, **kwargs):
        self.calls += 1
        return f"answer from {self.name}"

    async def chat_completion_stream(self, messages, **kwargs):
        self.calls += 1
        yield f"answer from {self.name}"


async def _stream_events(engine, client):
    return [
        event
        async for event in engine._stream_llm_response(
            [{"role": "user", "content": "q"}], client=client
        )
    ]


async def test_unified_cleared_primary_yields_no_lane_error(
    restore_settings, monkeypatch
):
    """AC2 literally: with the unified Thinking pair cleared, ``llm_client``
    is excluded even as the primary; nothing configured remains, so both
    consumers fail with the no-lane error instead of calling a parked lane."""
    _split_settings(monkeypatch)
    monkeypatch.setattr(settings, "llm_topology", "unified")
    thinking = _AnsweringStub("thinking", "http://think:8000/v1")
    instant = _AnsweringStub("instant", thinking.base_url)
    instant.model = thinking.model
    engine = _engine(llm_client=thinking, thinking_client=thinking, instant_client=instant)

    _save({"ollama_chat_url": ""}, engine)

    assert engine._fallback_clients(engine.llm_client) == []
    events = await _stream_events(engine, engine.llm_client)
    assert events == [
        {"type": "error", "message": "no configured chat lane", "code": "LLM_ERROR"}
    ]
    with pytest.raises(
        rag_engine_module.RAGEngineError, match="LLM chat failed: no configured chat lane"
    ):
        async for _ in engine._get_llm_response(
            [{"role": "user", "content": "q"}], client=engine.llm_client
        ):
            pass
    assert thinking.calls == 0 and instant.calls == 0


@pytest.mark.parametrize("thinking_override", ["distinct", "none"])
async def test_split_cleared_primary_replaced_by_configured_lane(
    restore_settings, monkeypatch, thinking_override
):
    """A cleared Thinking primary is dropped, and the configured Instant lane
    answers in its place (with and without a Thinking override)."""
    _split_settings(monkeypatch)
    thinking = _AnsweringStub("thinking", "http://think:8000/v1")
    instant = _AnsweringStub("instant", "http://old-instant:8001/v1")
    engine = _engine(
        llm_client=thinking,
        thinking_client=thinking if thinking_override == "distinct" else None,
        instant_client=instant,
    )
    # Both lanes configured: the chain order is unchanged.
    assert engine._fallback_clients(thinking) == [thinking, instant]
    assert engine._fallback_clients(instant) == [instant, thinking]

    _save({"ollama_chat_url": ""}, engine)

    assert engine._fallback_clients(thinking) == [instant]
    assert engine._fallback_clients(instant) == [instant]
    events = await _stream_events(engine, thinking)
    assert {"type": "content", "content": "answer from instant"} in events
    assert not any(e["type"] == "error" for e in events), events
    chunks = [
        chunk
        async for chunk in engine._get_llm_response(
            [{"role": "user", "content": "q"}], client=thinking
        )
    ]
    assert chunks == [{"type": "content", "content": "answer from instant"}]
    assert thinking.calls == 0


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "non-stream"])
@pytest.mark.parametrize("agentic", [False, True], ids=["standard", "agentic"])
async def test_instant_query_with_both_lanes_cleared_fails_cleanly(
    restore_settings, monkeypatch, stream, agentic
):
    """Both lanes cleared after the route's 409 guard: an Instant ``query()``
    ends with the engine's LLM error (an error event when streaming, a
    ``RAGEngineError`` otherwise), never a raw ``LLMError``. The agentic
    branch never builds a planner on a parked client and falls through."""
    _split_settings(monkeypatch)
    monkeypatch.setattr(settings, "agentic_rag_enabled", agentic)
    monkeypatch.setattr(settings, "maintenance_mode", False)
    planner = MagicMock()
    monkeypatch.setattr(rag_engine_module, "AgenticPlanner", planner)
    thinking = _AnsweringStub("thinking", "http://think:8000/v1")
    instant = _AnsweringStub("instant", "http://old-instant:8001/v1")
    engine = _engine(llm_client=thinking, thinking_client=thinking, instant_client=instant)
    _save({"ollama_chat_url": "", "instant_chat_url": ""}, engine)

    run = engine.query("q", [], stream=stream, mode=ChatMode.INSTANT)
    if stream:
        events = [event async for event in run]
        assert events[-1] == {
            "type": "error",
            "message": "no configured chat lane",
            "code": "LLM_ERROR",
        }
    else:
        with pytest.raises(
            rag_engine_module.RAGEngineError,
            match="LLM chat failed: no configured chat lane",
        ):
            async for _ in run:
                pass
    planner.assert_not_called()
    assert thinking.calls == 0 and instant.calls == 0


class _FlippingAuxEngine(rag_engine_module.RAGEngine):
    """``aux_llm_client`` returns the other lane's client on every read, as
    if a save flipped the Instant lane between two adjacent reads."""

    @property
    def aux_llm_client(self):
        self._aux_reads += 1
        return self._aux_pair[self._aux_reads % 2]


async def test_retrieval_evaluator_cached_under_the_client_it_wraps(monkeypatch):
    engine = _FlippingAuxEngine.__new__(_FlippingAuxEngine)
    engine._aux_reads = 0
    engine._aux_pair = (_StubClient("thinking", "http://t"), _StubClient("instant", "http://i"))
    engine.vector_store = MagicMock()
    engine.vector_store.search = AsyncMock(
        return_value=[
            {"id": "c1", "file_id": "f1", "text": "t", "_distance": 0.1, "metadata": {}}
        ]
    )
    engine.vector_store.get_fts_exceptions.return_value = 0
    engine.reranking_service = None
    engine.llm_client = MagicMock()
    engine._thinking_client_override = None
    engine._instant_client_override = None
    engine._retrieval_evaluators = {}
    fake_settings = MagicMock(
        retrieval_evaluation_enabled=True,
        context_max_tokens=0,
        retrieval_recency_weight=0.0,
        rrf_legacy_mode=False,
        exact_match_promote=False,
        reranking_enabled=False,
        hybrid_search_enabled=False,
        maintenance_mode=False,
        retrieval_top_k=10,
    )
    monkeypatch.setattr(rag_engine_module, "settings", fake_settings)

    def make_evaluator(client):
        return SimpleNamespace(client=client, evaluate=AsyncMock(return_value="CONFIDENT"))

    monkeypatch.setattr(rag_engine_module, "RetrievalEvaluator", make_evaluator)
    await engine._execute_retrieval(
        [("original", [0.1, 0.2, 0.3])],
        "question",
        vault_id=1,
        active_client=MagicMock(),
        mode=ChatMode.THINKING,
    )

    assert engine._retrieval_evaluators, "evaluator not built"
    for key, evaluator in engine._retrieval_evaluators.items():
        assert key == id(evaluator.client), "evaluator cached under another client's id"


# ---------------------------------------------------------------------------
# AC3 / AC4 — rebind diff semantics
# ---------------------------------------------------------------------------


def _no_key_no_template_settings(monkeypatch):
    monkeypatch.setattr(settings, "llm_topology", "split")
    monkeypatch.setattr(settings, "ollama_chat_url", "http://localhost:11434")
    monkeypatch.setattr(settings, "chat_model", "plain-think-model")
    monkeypatch.setattr(settings, "instant_chat_url", "http://localhost:1234")
    monkeypatch.setattr(settings, "instant_chat_model", "plain-instant-model")
    monkeypatch.setattr(settings, "chat_api_key", "")
    monkeypatch.setattr(settings, "instant_api_key", "")
    monkeypatch.setattr(settings, "instant_enable_thinking", False)
    monkeypatch.setattr(settings, "instant_reasoning_control", "auto")
    monkeypatch.setattr(settings, "thinking_reasoning_control", "auto")


@pytest.mark.parametrize(
    "factory,client_settings",
    [
        (create_thinking_client, thinking_client_settings),
        (create_instant_client, instant_client_settings),
    ],
    ids=["thinking", "instant"],
)
async def test_identical_rebind_keeps_pool_and_breaker(
    restore_settings, local_services, monkeypatch, factory, client_settings
):
    _no_key_no_template_settings(monkeypatch)
    client = factory()
    try:
        pool = await client._ensure_started()
        client._circuit_breaker._transition_to_open()
        reset_spy = MagicMock(wraps=client._circuit_breaker.reset)
        client._circuit_breaker.reset = reset_spy

        client.reconfigure(
            **settings_routes._reconfigure_kwargs(client_settings(settings))
        )

        assert client._client is pool, "unchanged rebind dropped the pooled client"
        assert reset_spy.call_count == 0
        assert client._circuit_breaker.current_state == CircuitBreakerState.OPEN
    finally:
        await client.close()


async def test_real_key_change_still_rebuilds_pool(
    restore_settings, local_services, monkeypatch
):
    _no_key_no_template_settings(monkeypatch)
    client = LLMClient(
        base_url="http://localhost:11434", model="plain-think-model", api_key=""
    )
    try:
        pool = await client._ensure_started()
        close_spy = AsyncMock(wraps=pool.aclose)
        pool.aclose = close_spy
        reset_spy = MagicMock(wraps=client._circuit_breaker.reset)
        client._circuit_breaker.reset = reset_spy

        client.reconfigure(api_key="k2")

        assert client._client is None
        assert client.api_key == "k2"
        assert reset_spy.call_count == 1
        await asyncio.sleep(0)
        close_spy.assert_awaited_once()
    finally:
        await client.close()


async def test_clearing_a_key_still_rebuilds_pool(
    restore_settings, local_services, monkeypatch
):
    """``"k"`` -> ``""`` is a real change: the None/"" normalisation must not
    swallow a cleared key."""
    _no_key_no_template_settings(monkeypatch)
    client = LLMClient(
        base_url="http://localhost:11434", model="plain-think-model", api_key="k"
    )
    try:
        pool = await client._ensure_started()
        close_spy = AsyncMock(wraps=pool.aclose)
        pool.aclose = close_spy
        reset_spy = MagicMock(wraps=client._circuit_breaker.reset)
        client._circuit_breaker.reset = reset_spy

        client.reconfigure(api_key="")

        assert client._client is None
        assert client.api_key == ""
        assert reset_spy.call_count == 1
        await asyncio.sleep(0)
        close_spy.assert_awaited_once()
    finally:
        await client.close()


async def test_template_change_counts_as_change(restore_settings, local_services):
    """``{}`` <-> a real template control is a change in both directions."""
    client = LLMClient(base_url="http://localhost:1234", model="m", api_key="")
    try:
        assert client.chat_template_kwargs == {}
        reset_spy = MagicMock(wraps=client._circuit_breaker.reset)
        client._circuit_breaker.reset = reset_spy

        client.reconfigure(chat_template_kwargs={"enable_thinking": False})
        assert client.chat_template_kwargs == {"enable_thinking": False}
        assert reset_spy.call_count == 1

        client.reconfigure(chat_template_kwargs={})
        assert not client.chat_template_kwargs
        assert reset_spy.call_count == 2
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# AC5 — retired pool closed after a threadpool key change
# ---------------------------------------------------------------------------


class _FakeLLMServer:
    """A real-socket OpenAI-compatible endpoint (keep-alive HTTP/1.1).

    Non-stream requests get one JSON completion; ``"stream": true`` requests
    get a chunked SSE body of ``chunks`` events, one every ``interval``
    seconds, then ``[DONE]``. Every request's Authorization header is kept.
    """

    def __init__(self, chunks: int = 8, interval: float = 0.1):
        self.chunks = chunks
        self.interval = interval
        self.auth_headers: list = []
        self._server = None

    @property
    def url(self) -> str:
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"http://{host}:{port}"

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                headers = {}
                for line in head.decode().split("\r\n")[1:]:
                    if ":" in line:
                        name, value = line.split(":", 1)
                        headers[name.strip().lower()] = value.strip()
                body = json.loads(
                    await reader.readexactly(int(headers.get("content-length", "0")))
                    or b"{}"
                )
                self.auth_headers.append(headers.get("authorization"))
                if body.get("stream"):
                    await self._stream(writer)
                else:
                    payload = json.dumps(
                        {
                            "choices": [
                                {
                                    "message": {"role": "assistant", "content": "pong"},
                                    "finish_reason": "stop",
                                }
                            ]
                        }
                    ).encode()
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def _stream(self, writer):
        def chunk(data: bytes) -> bytes:
            return f"{len(data):x}\r\n".encode() + data + b"\r\n"

        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
        )
        for i in range(self.chunks):
            event = {"choices": [{"index": 0, "delta": {"content": f"c{i} "}}]}
            writer.write(chunk(f"data: {json.dumps(event)}\n\n".encode()))
            await writer.drain()
            await asyncio.sleep(self.interval)
        writer.write(chunk(b"data: [DONE]\n\n") + b"0\r\n\r\n")
        await writer.drain()


def _record_closes(pool):
    """Wrap ``pool.aclose`` to record each call's time."""
    calls: list = []
    original = pool.aclose

    async def aclose():
        calls.append(time.monotonic())
        await original()

    pool.aclose = aclose
    return calls


async def test_retired_client_closed_after_threadpool_key_change(
    settings_api, restore_settings, monkeypatch
):
    async with _FakeLLMServer() as server:
        monkeypatch.setattr(settings, "ollama_chat_url", server.url)
        monkeypatch.setattr(settings, "chat_api_key", "")
        client = create_thinking_client()
        try:
            old_pool = await client._ensure_started()
            close_spy = AsyncMock(wraps=old_pool.aclose)
            old_pool.aclose = close_spy
            send_spy = AsyncMock(wraps=old_pool.send)
            old_pool.send = send_spy
            app.state.thinking_llm_client = client
            app.state.llm_client = client
            # AC5's scenario: no request is in flight on the retired pool, so
            # the close is not deferred. (With one in flight the close waits
            # for it to end; see test_key_change_mid_stream_keeps_stream.)
            assert client._inflight == {}

            response = await settings_api({"chat_api_key": "k2-1246"})
            assert response.status_code == 200, response.text
            assert client._client is None, "key change must retire the pool"

            deadline = time.monotonic() + 1.0
            while close_spy.await_count == 0 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert close_spy.await_count == 1

            # The next request goes through a NEW pool carrying the new key.
            assert await client.chat_completion([{"role": "user", "content": "ping"}]) == "pong"
            assert client._client is not None and client._client is not old_pool
            send_spy.assert_not_awaited()
            assert server.auth_headers == ["Bearer k2-1246"]

            await client.close()
            assert close_spy.await_count == 1, "retired pool closed more than once"
        finally:
            await client.close()


# ---------------------------------------------------------------------------
# A key change never aborts a request in flight on the retired pool
# ---------------------------------------------------------------------------


async def _consume_stream(client, received: list, closes: list, closes_seen: list):
    """Read one stream to its end; note the retired-pool close count at each chunk."""
    try:
        async for chunk in client.chat_completion_stream(
            [{"role": "user", "content": "hi"}]
        ):
            if isinstance(chunk, str):
                received.append(chunk)
                closes_seen.append(len(closes))
    except LLMError as exc:
        return exc
    closes_seen.append(len(closes))
    return None


async def test_key_change_mid_stream_keeps_stream(local_services, restore_settings):
    """A threadpool key change mid-stream defers the retired pool's close
    until the stream has ended: every chunk arrives, the close runs exactly
    once afterwards, and the breaker records no failure."""
    async with _FakeLLMServer(chunks=8, interval=0.1) as server:
        client = LLMClient(base_url=server.url, model="m", api_key="k1")
        try:
            old_pool = await client._ensure_started()
            closes = _record_closes(old_pool)
            received: list = []
            closes_seen: list = []
            task = asyncio.create_task(
                _consume_stream(client, received, closes, closes_seen)
            )
            while len(received) < 2 and not task.done():
                await asyncio.sleep(0.01)
            assert not task.done(), "stream ended before the key change"

            await asyncio.to_thread(client.reconfigure, api_key="k2")
            assert client._client is None

            error = await task
            assert error is None, f"in-flight stream aborted: {error!r} ({error.__cause__!r})"
            assert received == [f"c{i} " for i in range(8)]
            assert set(closes_seen) == {0}, "retired pool closed while streaming"
            deadline = time.monotonic() + 1.0
            while not closes and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(closes) == 1
            assert client._circuit_breaker.fail_counter == 0
            assert client._circuit_breaker.current_state == CircuitBreakerState.CLOSED
            assert client._inflight == {} and client._pending_close == set()
        finally:
            await client.close()
        assert len(closes) == 1, "retired pool closed more than once"


async def test_key_change_during_concurrent_streams_keeps_breaker_closed(
    local_services, restore_settings
):
    """One key change under five concurrent streams: all complete, the
    breaker stays CLOSED, and the retired pool closes once, after the last."""
    async with _FakeLLMServer(chunks=6, interval=0.1) as server:
        client = LLMClient(base_url=server.url, model="m", api_key="k1")
        try:
            old_pool = await client._ensure_started()
            closes = _record_closes(old_pool)
            runs = [([], []) for _ in range(5)]
            tasks = [
                asyncio.create_task(_consume_stream(client, received, closes, seen))
                for received, seen in runs
            ]
            deadline = time.monotonic() + 3.0
            while any(not received for received, _ in runs):
                assert time.monotonic() < deadline, "streams never started"
                assert not any(t.done() for t in tasks), [
                    t.result() for t in tasks if t.done()
                ]
                await asyncio.sleep(0.01)

            await asyncio.to_thread(client.reconfigure, api_key="k2")

            errors = await asyncio.gather(*tasks)
            assert errors == [None] * 5, errors
            for received, seen in runs:
                assert received == [f"c{i} " for i in range(6)]
                assert set(seen) == {0}, "retired pool closed while streaming"
            assert client._circuit_breaker.current_state == CircuitBreakerState.CLOSED
            assert client._circuit_breaker.fail_counter == 0
            deadline = time.monotonic() + 1.0
            while not closes and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(closes) == 1
        finally:
            await client.close()


async def test_retired_pool_close_task_is_strongly_referenced(
    local_services, restore_settings
):
    """The scheduled close task is held until it finishes, so it cannot be
    garbage-collected mid-close."""
    client = LLMClient(base_url="http://localhost:1234", model="m", api_key="k1")
    try:
        old_pool = await client._ensure_started()
        closes = _record_closes(old_pool)
        client.reconfigure(api_key="k2")
        (task,) = client._close_tasks
        assert not task.done()
        await task
        assert len(closes) == 1
        assert client._close_tasks == set()
    finally:
        await client.close()


@pytest.mark.filterwarnings("error::RuntimeWarning")
@pytest.mark.parametrize("owner", ["none", "stopped", "closed"])
async def test_retired_pool_without_live_owner_loop_closed_once(
    local_services, restore_settings, owner
):
    """With no live owner loop to hand the close to, the pool is stashed and
    closed exactly once by the next ``_ensure_started`` / ``close``, with no
    un-awaited coroutine left behind."""
    client = LLMClient(base_url="http://localhost:1234", model="m", api_key="k1")
    old_pool = await client._ensure_started()
    closes = _record_closes(old_pool)
    stopped_loop = None
    if owner == "none":
        client._owner_loop = None
    elif owner == "stopped":
        stopped_loop = asyncio.new_event_loop()
        client._owner_loop = stopped_loop
    else:
        # Reports running, but the handoff raises (closed between the check
        # and the call).
        client._owner_loop = MagicMock(
            is_running=MagicMock(return_value=True),
            call_soon_threadsafe=MagicMock(side_effect=RuntimeError("loop closed")),
        )
    try:
        await asyncio.to_thread(client.reconfigure, api_key="k2")
        assert client._retired_clients == [old_pool]
        assert closes == []

        await client._ensure_started()
        assert len(closes) == 1
        await client.close()
        assert len(closes) == 1, "stashed pool closed more than once"
        gc.collect()
    finally:
        if stopped_loop is not None:
            stopped_loop.close()
        await client.close()


# ---------------------------------------------------------------------------
# AC6 / AC7 — live kms_enabled starts the compile worker once
# ---------------------------------------------------------------------------


class _FakeKMSProcessor:
    instances: list = []
    # Behaviour of the next start() calls (set per test).
    fail_starts = 0
    hang_starts = 0
    cancel_starts = 0

    def __init__(self, pool):
        self.pool = pool
        self.start_awaits = 0
        self.start_loop = None
        self._running = False
        self._stopped = False
        type(self).instances.append(self)

    @property
    def is_running(self):
        return self._running

    @property
    def is_stopped(self):
        return self._stopped

    async def start(self):
        self.start_awaits += 1
        self.start_loop = asyncio.get_running_loop()
        cls = type(self)
        if cls.hang_starts:
            cls.hang_starts -= 1
            await asyncio.sleep(30)  # cancelled by the route's timeout
        if cls.fail_starts:
            cls.fail_starts -= 1
            raise RuntimeError("orphan reset failed")
        if cls.cancel_starts:
            cls.cancel_starts -= 1
            raise asyncio.CancelledError()  # the loop cancelled the start
        # A real await, so two concurrent saves overlap inside start() and the
        # idempotency check actually needs the start lock.
        await asyncio.sleep(0.1)
        self._running = True


@pytest.fixture
def fake_kms(monkeypatch):
    _FakeKMSProcessor.instances = []
    _FakeKMSProcessor.fail_starts = 0
    _FakeKMSProcessor.hang_starts = 0
    _FakeKMSProcessor.cancel_starts = 0
    monkeypatch.setattr(settings_routes, "KMSCompileProcessor", _FakeKMSProcessor)
    assert settings_routes.KMSCompileProcessor is _FakeKMSProcessor
    yield _FakeKMSProcessor
    _FakeKMSProcessor.instances = []
    _FakeKMSProcessor.fail_starts = 0
    _FakeKMSProcessor.hang_starts = 0
    _FakeKMSProcessor.cancel_starts = 0


async def test_live_kms_enable_starts_worker(
    settings_api, fake_kms, restore_settings, monkeypatch
):
    monkeypatch.setattr(settings, "kms_enabled", False)
    pool_sentinel = object()
    app.state.db_pool = pool_sentinel
    assert app.state.kms_compile_processor is None

    response = await settings_api({"kms_enabled": True})
    assert response.status_code == 200, response.text

    processor = app.state.kms_compile_processor
    assert isinstance(processor, _FakeKMSProcessor)
    assert processor.pool is pool_sentinel
    assert processor.start_awaits == 1
    # Started on the app's event loop, not a throwaway loop in the worker.
    assert processor.start_loop is asyncio.get_running_loop()


async def test_live_kms_enable_is_idempotent(
    settings_api, fake_kms, restore_settings, monkeypatch
):
    monkeypatch.setattr(settings, "kms_enabled", False)
    app.state.db_pool = object()

    # Two racing saves from a stopped state start exactly one worker.
    first, second = await asyncio.gather(
        settings_api({"kms_enabled": True}), settings_api({"kms_enabled": True})
    )
    assert first.status_code == 200 and second.status_code == 200
    assert len(fake_kms.instances) == 1
    running = app.state.kms_compile_processor
    assert running is fake_kms.instances[0]
    assert running.start_awaits == 1

    # A further save while it runs constructs and starts nothing.
    response = await settings_api({"kms_enabled": True})
    assert response.status_code == 200, response.text
    assert len(fake_kms.instances) == 1
    assert app.state.kms_compile_processor is running
    assert running.start_awaits == 1


async def test_live_kms_enable_via_post_starts_worker(
    settings_api, fake_kms, restore_settings, monkeypatch
):
    monkeypatch.setattr(settings, "kms_enabled", False)
    app.state.db_pool = object()

    response = await settings_api.post({"kms_enabled": True})
    assert response.status_code == 200, response.text

    assert len(fake_kms.instances) == 1
    processor = app.state.kms_compile_processor
    assert processor is fake_kms.instances[0]
    assert processor.start_awaits == 1 and processor.is_running


@pytest.mark.parametrize("payload", [{"kms_enabled": False}, {"kms_compile_on_ingest": False}])
async def test_save_without_kms_enable_starts_nothing(
    settings_api, fake_kms, restore_settings, monkeypatch, payload
):
    monkeypatch.setattr(settings, "kms_enabled", False)
    app.state.db_pool = object()

    response = await settings_api(payload)
    assert response.status_code == 200, response.text
    assert fake_kms.instances == []
    assert app.state.kms_compile_processor is None


async def test_live_kms_enable_restarts_failed_boot_processor(
    settings_api, fake_kms, restore_settings, monkeypatch
):
    """Lifespan keeps a processor whose boot start failed in the slot; a live
    enable starts that same object instead of treating it as running."""
    monkeypatch.setattr(settings, "kms_enabled", True)
    app.state.db_pool = object()
    boot = fake_kms(app.state.db_pool)
    assert not boot.is_running
    app.state.kms_compile_processor = boot

    response = await settings_api({"kms_enabled": True})
    assert response.status_code == 200, response.text

    assert fake_kms.instances == [boot]
    assert app.state.kms_compile_processor is boot
    assert boot.start_awaits == 1 and boot.is_running


async def test_live_kms_enable_does_not_restart_stopped_processor(
    settings_api, fake_kms, restore_settings, monkeypatch
):
    """A processor stopped by lifespan shutdown stays stopped when a save
    enabling KMS races the shutdown."""
    monkeypatch.setattr(settings, "kms_enabled", False)
    app.state.db_pool = object()
    stopped = fake_kms(app.state.db_pool)
    stopped._stopped = True
    app.state.kms_compile_processor = stopped

    response = await settings_api({"kms_enabled": True})
    assert response.status_code == 200, response.text

    assert fake_kms.instances == [stopped]
    assert app.state.kms_compile_processor is stopped
    assert stopped.start_awaits == 0 and not stopped.is_running


def test_kms_processor_stop_marks_it_stopped():
    from app.services.kms_compile_processor import KMSCompileProcessor

    processor = KMSCompileProcessor(pool=None)
    assert not processor.is_stopped
    asyncio.run(processor.stop())
    assert processor.is_stopped and not processor.is_running


@pytest.mark.parametrize("failure", ["raises", "times-out", "cancelled"])
async def test_failed_live_kms_start_keeps_processor_and_next_save_retries(
    settings_api, fake_kms, restore_settings, monkeypatch, caplog, failure
):
    monkeypatch.setattr(settings, "kms_enabled", False)
    monkeypatch.setattr(settings_routes, "_KMS_WORKER_START_TIMEOUT", 0.2)
    app.state.db_pool = object()
    if failure == "raises":
        fake_kms.fail_starts = 1
    elif failure == "cancelled":
        fake_kms.cancel_starts = 1
    else:
        fake_kms.hang_starts = 1

    with caplog.at_level(logging.WARNING, logger=settings_routes.logger.name):
        response = await settings_api({"kms_enabled": True})
    assert response.status_code == 200, response.text
    assert "KMSCompileProcessor live start failed" in caplog.text
    assert len(fake_kms.instances) == 1
    processor = fake_kms.instances[0]
    assert app.state.kms_compile_processor is processor
    assert processor.start_awaits == 1 and not processor.is_running
    assert not settings_routes._KMS_WORKER_START_LOCK.locked()

    response = await settings_api({"kms_enabled": True})
    assert response.status_code == 200, response.text
    assert fake_kms.instances == [processor]
    assert app.state.kms_compile_processor is processor
    assert processor.start_awaits == 2 and processor.is_running


@pytest.mark.parametrize("db_pool", ["none", "absent"])
async def test_live_kms_enable_without_db_pool_warns_and_saves(
    settings_api, fake_kms, restore_settings, monkeypatch, caplog, db_pool
):
    monkeypatch.setattr(settings, "kms_enabled", False)
    if db_pool == "absent":
        delattr(app.state, "db_pool")

    with caplog.at_level(logging.WARNING, logger=settings_routes.logger.name):
        response = await settings_api({"kms_enabled": True})
    assert response.status_code == 200, response.text
    assert "KMSCompileProcessor" in caplog.text
    assert fake_kms.instances == []
    assert app.state.kms_compile_processor is None


async def test_live_kms_start_runs_before_the_llm_rebind(
    settings_api, fake_kms, restore_settings, monkeypatch
):
    """The LLM rebind is not exception-tolerant; a failure there after the
    persist must not leave KMS enabled with no worker (#695 precedent)."""
    monkeypatch.setattr(settings, "kms_enabled", False)
    app.state.db_pool = object()

    def failing_rebind(app_, update):
        raise RuntimeError("rebind failed")

    monkeypatch.setattr(settings_routes, "_hot_rebind_llm_clients", failing_rebind)
    with pytest.raises(RuntimeError, match="rebind failed"):
        await settings_api({"kms_enabled": True})

    processor = app.state.kms_compile_processor
    assert processor is not None and processor.is_running


# ---------------------------------------------------------------------------
# AC8 — orphan-rescan interval change applies mid-sleep
# ---------------------------------------------------------------------------


async def test_orphan_rescan_interval_change_applies_mid_sleep(monkeypatch):
    monkeypatch.setattr(settings, "orphan_rescan_interval_seconds", 3600.0)
    processor = BackgroundProcessor.__new__(BackgroundProcessor)
    processor.shutdown_event = asyncio.Event()
    recover = AsyncMock()
    processor._recover_stranded_pending_rows = recover

    task = asyncio.create_task(processor._orphan_rescan_loop())
    try:
        await asyncio.sleep(0.1)  # parked on the 3600 s interval
        assert recover.await_count == 0
        monkeypatch.setattr(settings, "orphan_rescan_interval_seconds", 0.2)
        # Far below the 3600 s sleep it interrupts; wide enough for CI load.
        deadline = time.monotonic() + 3.0
        while recover.await_count == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert recover.await_count >= 1, "interval change waited out the old sleep"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_settings_commit_and_live_publication_agree(settings_api, tmp_path, monkeypatch):
    first_commit = threading.Event()
    second_at_save = threading.Event()
    second_apply = threading.Event()
    validate_urls = settings_routes._validate_updated_urls
    apply = settings_routes._apply_validated_settings
    monkeypatch.setattr(settings, "retrieval_top_k", 10)

    def before_save(update):
        validate_urls(update)
        if update.retrieval_top_k == 12:
            second_at_save.set()

    def publish(values):
        value = values.get("retrieval_top_k")
        if value == 11:
            first_commit.set()
            # Wait for the second handler itself, then let it take the
            # publication path if the routes are not serialized.
            assert second_at_save.wait(timeout=5)
            second_apply.wait(timeout=2)
        result = apply(values)
        if value == 12:
            second_apply.set()
        return result

    monkeypatch.setattr(settings_routes, "_validate_updated_urls", before_save)
    monkeypatch.setattr(settings_routes, "_apply_validated_settings", publish)
    assert (await settings_api({"retrieval_top_k": 10})).status_code == 200
    first = asyncio.create_task(settings_api.post({"retrieval_top_k": 11}))
    second = None
    try:
        assert await asyncio.to_thread(first_commit.wait, 4)
        second = asyncio.create_task(settings_api({"retrieval_top_k": 12}))
        responses = await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
        assert [response.status_code for response in responses] == [200, 200]
    finally:
        second_at_save.set()
        second_apply.set()
        pending = [task for task in (first, second) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)

    with closing(sqlite3.connect(tmp_path / "live_save.db")) as conn:
        row = conn.execute(
            "SELECT value FROM settings_kv WHERE key = ?", ("retrieval_top_k",)
        ).fetchone()
    assert row is not None
    assert json.loads(row[0]) == settings.retrieval_top_k == 12


@pytest.mark.asyncio
async def test_chunk_overlap_rejections_share_error_shape(settings_api, tmp_path):
    valid = {"chunk_size_chars": 2000, "chunk_overlap_chars": 1999}
    assert (await settings_api(valid)).status_code == 200
    modern = await settings_api({"chunk_size_chars": 2000, "chunk_overlap_chars": 2000})
    legacy = await settings_api({"chunk_size": 500, "chunk_overlap": 500})
    for response, field in ((modern, "chunk_overlap_chars"), (legacy, "chunk_overlap")):
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert isinstance(detail, list) and detail
        assert any(
            e["loc"][0] == "body"
            and e["type"]
            and field in e["msg"]
            for e in detail
        )

    with closing(sqlite3.connect(tmp_path / "live_save.db")) as conn:
        stored = {
            key: json.loads(value)
            for key, value in conn.execute(
                "SELECT key, value FROM settings_kv WHERE key IN (?, ?)",
                tuple(valid),
            )
        }
    assert stored == valid
    assert {key: getattr(settings, key) for key in valid} == valid


@pytest.mark.asyncio
async def test_declared_operating_modes_save_live_and_persist(settings_api, tmp_path):
    modes = {"maintenance_mode": not settings.maintenance_mode,
             "enable_model_validation": not settings.enable_model_validation}
    response = await settings_api(modes)
    assert response.status_code == 200, response.text
    assert {key: response.json()[key] for key in modes} == modes
    assert {key: getattr(settings, key) for key in modes} == modes
    assert not hasattr(app.state, "model_validation")

    with closing(sqlite3.connect(tmp_path / "live_save.db")) as conn:
        stored = {
            key: json.loads(value)
            for key, value in conn.execute(
                "SELECT key, value FROM settings_kv WHERE key IN (?, ?)",
                tuple(modes),
            )
        }
    assert stored == modes


def test_obsolete_model_validation_app_state_is_absent():
    app_dir = Path(settings_routes.__file__).resolve().parents[2]
    for path in (app_dir / "lifespan.py", Path(settings_routes.__file__)):
        module = ast.parse(path.read_text(encoding="utf-8"))
        assert not any(
            isinstance(node, ast.Attribute)
            and node.attr == "model_validation"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "state"
            for node in ast.walk(module)
        ), path
