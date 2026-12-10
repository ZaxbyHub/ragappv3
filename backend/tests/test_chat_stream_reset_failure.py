"""Reset-failure isolation for resumable chat stream generations."""
import asyncio
import os
import shutil
import sqlite3
import sys
import tempfile
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.deps import (  # noqa: E402
    get_current_active_user,
    get_db,
    get_evaluate_policy,
    get_rag_engine,
)
from app.api.routes import chat as chat_routes  # noqa: E402
from app.api.routes.chat import get_stream_auth  # noqa: E402
from app.main import app  # noqa: E402
from app.models.database import get_pool, init_db, run_migrations  # noqa: E402
from app.services import rag_engine as rag_engine_module  # noqa: E402
from app.services.llm_client import LLMClient, LLMError  # noqa: E402
from app.services.rag_engine import RAGEngine, RAGEngineError  # noqa: E402


def _query_with(content):
    async def query(*args, **kwargs):
        yield {"type": "content", "content": content}
        yield {"type": "done", "sources": [], "memories_used": []}
    return query


async def _collect(response):
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8", "replace"))
    return "".join(chunks)


_MISSING = object()


class _Env:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="stream-reset-failure-")
        self.db_path = os.path.join(self.tmp, "stream.db")
        init_db(self.db_path)
        run_migrations(self.db_path)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.session_id = self.conn.execute(
            "INSERT INTO chat_sessions (vault_id, user_id, title) VALUES (1, 1, NULL)"
        ).lastrowid
        self.conn.commit()
        self.pool = get_pool(self.db_path)
        self.saved_state = {
            name: getattr(app.state, name, _MISSING)
            for name in ("db_pool", "vector_store", "embedding_service", "memory_store", "llm_client")
        }
        self.saved_overrides = {
            dependency: app.dependency_overrides.get(dependency, _MISSING)
            for dependency in (
                get_rag_engine, get_stream_auth, get_db,
                get_current_active_user, get_evaluate_policy,
            )
        }
        app.state.db_pool = self.pool
        app.state.vector_store = MagicMock()
        app.state.embedding_service = MagicMock()
        app.state.memory_store = MagicMock()
        app.state.llm_client = MagicMock()
        self.engine = MagicMock()
        self.engine.query = _query_with("initial")
        self.engine.llm_client = None
        app.dependency_overrides[get_rag_engine] = lambda: self.engine
        app.dependency_overrides[get_stream_auth] = lambda: {"id": 1, "username": "reset-test", "role": "admin"}

        async def db_override():
            yield self.conn

        async def allow(*args, **kwargs):
            return True

        app.dependency_overrides[get_db] = db_override
        app.dependency_overrides[get_current_active_user] = lambda: {"id": 1, "role": "admin"}
        app.dependency_overrides[get_evaluate_policy] = lambda: allow

    def stream(self, turn_id, last_event_id=None):
        return chat_routes.stream_chat_response(
            "question", [], self.engine, vault_id=1,
            durable_session_id=self.session_id, durable_turn_id=turn_id,
            db_pool=self.pool, last_event_id=last_event_id,
        )

    def event_rows(self, turn_id):
        return self.conn.execute(
            "SELECT seq, payload FROM chat_stream_events WHERE session_id = ? AND turn_id = ? ORDER BY seq",
            (self.session_id, turn_id),
        ).fetchall()

    def close(self):
        for dependency, value in self.saved_overrides.items():
            if value is _MISSING:
                app.dependency_overrides.pop(dependency, None)
            else:
                app.dependency_overrides[dependency] = value
        for name, value in self.saved_state.items():
            if value is _MISSING:
                if hasattr(app.state, name):
                    delattr(app.state, name)
            else:
                setattr(app.state, name, value)
        self.conn.close()
        self.pool.close_all()
        shutil.rmtree(self.tmp, ignore_errors=True)


@pytest.fixture
def env():
    instance = _Env()
    try:
        yield instance
    finally:
        instance.close()


_purge_stream_events_sync_real = chat_routes._purge_stream_events_sync


async def _wait_for(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


async def test_failed_reset_tombstones_old_frames_until_a_successful_reset(env, monkeypatch):
    turn_id = "reset-failure-turn"
    old_response = await _collect(env.stream(turn_id))
    assert "initial" in old_response
    assert await _wait_for(lambda: len(env.event_rows(turn_id)) == 3)
    assert await _wait_for(lambda: chat_routes._turn_registry().get((env.session_id, turn_id)) is None)

    # Force the reset operation to fail before the next generation can reuse
    # this turn's persisted sequence numbers.
    def fail_reset(*args, **kwargs):
        raise sqlite3.OperationalError("reset failed")

    monkeypatch.setattr(chat_routes, "_purge_stream_events_sync", fail_reset)
    env.engine.query = _query_with("after failed reset")
    failed_response = await _collect(env.stream(turn_id))
    assert "initial" not in failed_response
    assert await _wait_for(lambda: chat_routes._turn_registry().get((env.session_id, turn_id)) is None)

    # A reconnect to a tombstoned log must close without probing or fetching
    # persisted rows: both operations could otherwise surface the old turn.
    max_seq = chat_routes._max_stream_event_seq_sync
    fetch_events = chat_routes._fetch_stream_events_sync
    max_spy = MagicMock(wraps=max_seq)
    fetch_spy = MagicMock(wraps=fetch_events)
    monkeypatch.setattr(chat_routes, "_max_stream_event_seq_sync", max_spy)
    monkeypatch.setattr(chat_routes, "_fetch_stream_events_sync", fetch_spy)
    reconnect_response = await _collect(env.stream(turn_id, last_event_id=1))
    assert "initial" not in reconnect_response
    max_spy.assert_not_called()
    fetch_spy.assert_not_called()

    # Once storage is healthy, a fresh generation resets the tombstone and
    # reconnectable rows contain only the recovered generation.
    monkeypatch.setattr(chat_routes, "_purge_stream_events_sync", _purge_stream_events_sync_real)
    env.engine.query = _query_with("recovered generation")
    recovered_response = await _collect(env.stream(turn_id))
    assert "recovered generation" in recovered_response
    rows = env.event_rows(turn_id)
    assert [seq for seq, _ in rows] == [1, 2, 3]
    assert all("initial" not in payload for _, payload in rows)
    assert any("recovered generation" in payload for _, payload in rows)


class _ResponseClient(LLMClient):
    def __init__(self, *, model, result, metrics):
        super().__init__(base_url="http://localhost:9", model=model, cb_name="empty-metrics-test")
        self.result = result
        self.last_metrics = dict(metrics)

    async def chat_completion(self, messages, **kwargs):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _bare_engine(primary, fallback):
    engine = RAGEngine.__new__(RAGEngine)
    engine._instant_client_override = fallback
    engine._thinking_client_override = None
    engine.llm_client = fallback
    return engine


async def test_empty_completions_cannot_report_success_metrics(monkeypatch):
    monkeypatch.setattr("app.services.llm_client.assert_url_safe", lambda *_: None)
    primary = _ResponseClient(model="primary", result="", metrics={"status": "ok"})
    fallback = _ResponseClient(model="fallback", result="   ", metrics={"status": "ok"})
    engine = _bare_engine(primary, fallback)
    token = rag_engine_module._request_llm_metrics.set({})
    try:
        with pytest.raises(RAGEngineError):
            async for _ in engine._get_llm_response(
                [{"role": "user", "content": "q"}], client=primary
            ):
                pass
        assert rag_engine_module._request_llm_metrics.get()["status"] == "error"
    finally:
        rag_engine_module._request_llm_metrics.reset(token)


async def test_provider_failure_metrics_keep_non_success_status(monkeypatch):
    monkeypatch.setattr("app.services.llm_client.assert_url_safe", lambda *_: None)
    provider_metrics = {"status": "http_error", "http_status": 503}
    primary = _ResponseClient(
        model="primary", result=LLMError("provider unavailable"), metrics=provider_metrics
    )
    fallback = _ResponseClient(
        model="fallback", result=LLMError("provider unavailable"), metrics=provider_metrics
    )
    engine = _bare_engine(primary, fallback)
    token = rag_engine_module._request_llm_metrics.set({})
    try:
        with pytest.raises(RAGEngineError):
            async for _ in engine._get_llm_response(
                [{"role": "user", "content": "q"}], client=primary
            ):
                pass
        assert rag_engine_module._request_llm_metrics.get() == provider_metrics
    finally:
        rag_engine_module._request_llm_metrics.reset(token)


async def test_terminal_unfinished_sibling_keeps_durable_done_frame(env):
    """A terminal frame stays replayable while its producer finalizes."""
    sibling_id = "terminal-unfinished-sibling"
    sibling = chat_routes._TurnStream(env.session_id, sibling_id, runner_id=1)
    release = asyncio.Event()
    sibling.task = asyncio.create_task(release.wait())
    chat_routes._turn_registry()[(env.session_id, sibling_id)] = sibling
    done_payload = '{"type": "done", "content": "sibling-answer"}'
    chat_routes._log_stream_event_sync(
        env.pool, env.session_id, sibling_id, 1, done_payload,
    )
    try:
        assert env.event_rows(sibling_id) == [(1, done_payload)]
        await _collect(env.stream("new-turn-after-terminal"))
        assert env.event_rows(sibling_id) == [(1, done_payload)]
    finally:
        release.set()
        await sibling.task
        chat_routes._turn_registry().pop((env.session_id, sibling_id), None)


def test_env_restores_preexisting_dependency_override():
    prior = dict(app.dependency_overrides)
    def sentinel():
        return "existing engine override"
    app.dependency_overrides[get_rag_engine] = sentinel
    instance = None
    closed = False
    try:
        instance = _Env()
        assert app.dependency_overrides[get_rag_engine] is not sentinel
        instance.close()
        closed = True
        assert app.dependency_overrides[get_rag_engine] is sentinel
    finally:
        if instance is not None and not closed:
            instance.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prior)


async def test_retention_failure_does_not_abort_committed_turn_reset(env, monkeypatch):
    turn_id = "retention-failure"
    chat_routes._log_stream_event_sync(
        env.pool, env.session_id, turn_id, 1,
        '{"type": "content", "content": "old-generation"}',
    )

    def fail_prune(*args):
        raise sqlite3.OperationalError("retention unavailable")

    monkeypatch.setattr(chat_routes, "_prune_completed_stream_events_sync", fail_prune)
    frames = await _collect(env.stream(turn_id))
    assert "initial" in frames
    assert "old-generation" not in frames
    assert any('"type": "done"' in payload for _, payload in env.event_rows(turn_id))
    assert not any("old-generation" in payload for _, payload in env.event_rows(turn_id))


async def test_cancelled_before_reset_commit_tombstones_old_log(env, monkeypatch):
    turn_id = "cancel-before-reset-lock"
    assert "initial" in await _collect(env.stream(turn_id))
    assert await _wait_for(
        lambda: chat_routes._turn_registry().get((env.session_id, turn_id)) is None
    )
    lock = chat_routes._turn_reset_lock()
    await lock.acquire()
    reader = None
    try:
        reader = asyncio.create_task(_collect(env.stream(turn_id)))
        assert await _wait_for(
            lambda: chat_routes._turn_registry().get((env.session_id, turn_id)) is not None
        )
        entry = chat_routes._turn_registry()[(env.session_id, turn_id)]
        entry.task.cancel()
    finally:
        lock.release()
    assert reader is not None
    cancelled_frames = await asyncio.wait_for(reader, timeout=5)
    assert "initial" not in cancelled_frames
    assert (env.session_id, turn_id) in chat_routes._failed_turn_resets()
    fetch_spy = MagicMock(wraps=chat_routes._fetch_stream_events_sync)
    monkeypatch.setattr(chat_routes, "_fetch_stream_events_sync", fetch_spy)
    assert "initial" not in await _collect(env.stream(turn_id, last_event_id=1))
    fetch_spy.assert_not_called()
