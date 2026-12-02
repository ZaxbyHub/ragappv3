"""Issue #1246: a live settings save takes effect the way a restart would.

* A chat lane whose endpoint pair a save cleared is no longer used for the
  auxiliary retrieval calls or tried in the answer fallback chain (AC1, AC2).
* Re-applying unchanged settings to a running LLMClient keeps its pool and
  circuit breaker; a real key change still rebuilds the pool (AC3, AC4).
* A pool retired from the sync (threadpool) settings handler is closed on
  the app's event loop (AC5).
* Turning ``kms_enabled`` on live starts the KMS compile worker exactly once
  (AC6, AC7).
* Lowering ``orphan_rescan_interval_seconds`` applies mid-sleep (AC8).
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.api.deps import get_current_active_user, get_db
from app.api.routes import settings as settings_routes
from app.config import settings
from app.main import app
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
    )
    saved = {attr: getattr(app.state, attr, _MISSING) for attr in attrs}
    for attr in attrs:
        setattr(app.state, attr, None)
    yield app.state
    for attr, value in saved.items():
        if value is _MISSING:
            try:
                delattr(app.state, attr)
            except AttributeError:
                pass
        else:
            setattr(app.state, attr, value)


@pytest.fixture
def settings_api(tmp_path, restore_settings, local_services, isolated_app_state):
    """An admin, DB-backed ``PUT /api/settings`` driven on the TEST's loop.

    ``httpx.ASGITransport`` runs the app in the calling event loop, so the
    sync ``put_settings`` handler runs in an anyio worker thread (no running
    loop there) while this loop plays the app's event loop — the production
    shape the issue describes.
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

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_active_user] = lambda: {
        "id": 1,
        "username": "test-admin",
        "role": "admin",
        "is_active": 1,
        "must_change_password": 0,
    }

    async def put(payload):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.put("/api/settings", json=payload)

    yield put
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_active_user, None)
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


# ---------------------------------------------------------------------------
# AC5 — retired pool closed after a threadpool key change
# ---------------------------------------------------------------------------


async def test_retired_client_closed_after_threadpool_key_change(
    settings_api, restore_settings, monkeypatch
):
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

        response = await settings_api({"chat_api_key": "k2-1246"})
        assert response.status_code == 200, response.text
        assert client._client is None, "key change must retire the pool"

        deadline = time.monotonic() + 1.0
        while close_spy.await_count == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert close_spy.await_count == 1
        send_spy.assert_not_awaited()

        await client.close()
        assert close_spy.await_count == 1, "retired pool closed more than once"
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# AC6 / AC7 — live kms_enabled starts the compile worker once
# ---------------------------------------------------------------------------


class _FakeKMSProcessor:
    instances: list = []

    def __init__(self, pool):
        self.pool = pool
        self.start_awaits = 0
        self.start_loop = None
        type(self).instances.append(self)

    async def start(self):
        self.start_awaits += 1
        self.start_loop = asyncio.get_running_loop()
        # A real await, so two concurrent saves overlap inside start() and the
        # idempotency check actually needs the start lock.
        await asyncio.sleep(0.1)


@pytest.fixture
def fake_kms(monkeypatch):
    _FakeKMSProcessor.instances = []
    # raising=False: at a base without the live-start hook the patch is inert
    # and the behavioural assertions (not a missing attribute) fail.
    monkeypatch.setattr(
        settings_routes, "KMSCompileProcessor", _FakeKMSProcessor, raising=False
    )
    return _FakeKMSProcessor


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
        deadline = time.monotonic() + 2.0
        while recover.await_count == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert recover.await_count >= 1, "interval change waited out the old sleep"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
