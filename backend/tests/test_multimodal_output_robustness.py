"""Multimodal output robustness (issue #1249).

Covers: a leading ``<think>`` block before enrichment JSON (AC1), reasoning
stripped from query-time vision observations (AC2), a persist failure after
the atom claim settling to ``failed_retryable`` (AC3), live settings saves
reaching the multimodal client's timeout/concurrency/mode (AC4), and the
lifespan shutdown closing the multimodal client (AC5).
"""

import asyncio
import atexit
import logging
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import settings
from app.services import multimodal_enrichment as me
from app.services.model_provider_policy import model_provider_snapshot
from app.services.multimodal_enrichment import (
    ERR_NETWORK,
    ArtifactEnrichmentService,
    MultimodalProviderClient,
)
from app.services.multimodal_prompts import DerivedError, parse_derived_response
from app.services.vision_evidence import _validate_observation
from tests.multimodal_enrichment_fixture import (
    FakeEnrichClient,
    MultimodalEnrichmentFixture,
)

_ORIGIN = "http://127.0.0.1:11434"


# ── AC1: leading <think> before enrichment JSON ─────────────────────────────


def test_parse_derived_response_ignores_leading_think_block():
    raw = (
        '<think>The image shows a bar chart.\nI will answer in JSON.</think>\n'
        '{"description": "a chart", "retrieval_aids": ["bar", "revenue"]}'
    )
    out = parse_derived_response(raw, "1")
    assert out["description"] == "a chart"
    assert out["retrieval_aids"] == ["bar", "revenue"]

    # Any casing / attributes on the opener, leading whitespace, and a fenced
    # JSON body after the block (the fence strip still applies).
    fenced = (
        '  <THINK mode="x">reasoning</Think>\n```json\n'
        '{"description": "fenced", "retrieval_aids": []}\n```'
    )
    assert parse_derived_response(fenced, "1")["description"] == "fenced"

    # A <think> quoted inside a JSON string value is data and is kept.
    in_string = '{"description": "uses <think> tags", "retrieval_aids": ["<think>x</think>"]}'
    out = parse_derived_response(in_string, "1")
    assert out["description"] == "uses <think> tags"
    assert out["retrieval_aids"] == ["<think>x</think>"]

    # Leading block removed, in-string tag after it still kept.
    both = '<think>r</think>{"description": "uses <think> tags", "retrieval_aids": []}'
    assert parse_derived_response(both, "1")["description"] == "uses <think> tags"


@pytest.mark.parametrize(
    "raw",
    [
        "<think>only reasoning</think>",
        "<think>unterminated reasoning {\"description\": \"x\"}",
        '{"description": "x"} <think>trailing is not stripped</think>',
    ],
)
def test_parse_derived_response_reasoning_only_or_trailing_still_raises(raw):
    with pytest.raises(DerivedError):
        parse_derived_response(raw, "1")


# ── AC2: vision observation reasoning ───────────────────────────────────────


def test_vision_observation_strips_reasoning():
    out = _validate_observation("<think>I should guess</think>The chart shows 42%")
    assert out == "The chart shows 42%"
    assert "think" not in out.lower()

    assert _validate_observation("<think>only reasoning</think>") is None
    assert _validate_observation("  <think>\nunterminated reasoning") is None
    # Plain observations are unchanged apart from whitespace collapse.
    assert _validate_observation("Revenue\n rose  to 42%") == "Revenue rose to 42%"


# ── AC3: persist failure after the claim ────────────────────────────────────


def _run_with_fixture(body):
    """Run ``body(fx)`` against the shared real-SQLite enrichment fixture."""
    fx = MultimodalEnrichmentFixture()
    fx.setUp()
    try:
        body(fx)
    finally:
        try:
            fx.tearDown()
        finally:
            fx.doCleanups()


def test_enrich_atoms_settles_stage_when_persist_raises():
    def body(fx):
        real_complete = fx._st.complete_atom_stage

        def complete(conn, **kwargs):
            if kwargs.get("status") == fx._st.SUCCEEDED:
                raise sqlite3.OperationalError("database is locked")
            return real_complete(conn, **kwargs)

        with patch.dict(os.environ, {"ALLOW_LOCAL_SERVICES": "1"}):
            client = FakeEnrichClient(
                base_url=_ORIGIN,
                response='{"description": "a chart", "retrieval_aids": []}',
            )
            service = ArtifactEnrichmentService(pool=fx._pool(), client=client)
            with patch.object(fx._st, "complete_atom_stage", side_effect=complete):
                result = asyncio.run(
                    service.enrich_atoms(
                        vault_id=fx.vault_id,
                        file_id=fx.file_id,
                        generation_hash=fx.generation_hash,
                        document_title="doc",
                    )
                )

        assert client.calls == 1, "the provider call must have happened"
        assert result == {"proxy_records": [], "retryable": 1, "in_progress": 0}
        row = fx.conn.execute(
            "SELECT status, error_code FROM ingestion_stage_states "
            "WHERE file_id = ? AND atom_id = ? AND stage = ?",
            (fx.file_id, fx.atom_pk, fx._st.ENRICH_STAGE),
        ).fetchone()
        assert row["status"] == fx._st.FAILED_RETRYABLE
        assert row["error_code"] == ERR_NETWORK
        derived = fx.conn.execute(
            "SELECT 1 FROM document_atom_enrichments WHERE file_id = ? AND atom_id = ?",
            (fx.file_id, fx.atom_id),
        ).fetchone()
        assert derived is None

    _run_with_fixture(body)


def test_enrich_atoms_logs_and_counts_escaped_task_exception(caplog):
    """A task exception that escapes _enrich_atom is logged and counted
    retryable; a cancelled task keeps the old behaviour (not counted)."""
    service = ArtifactEnrichmentService(pool=MagicMock(), client=MagicMock())
    atoms = [{"atom_pk": 1, "kind": "image"}, {"atom_pk": 2, "kind": "chart"}]
    service._load_ordered_atoms = MagicMock(return_value=atoms)
    service._actionable_atom_pks = MagicMock(return_value={1, 2})
    service._enrich_atom = AsyncMock(
        side_effect=[RuntimeError("boom secret"), asyncio.CancelledError()]
    )

    with caplog.at_level(logging.WARNING, logger=me.logger.name):
        result = asyncio.run(
            service.enrich_atoms(
                vault_id=1, file_id=2, generation_hash="gen", document_title="doc"
            )
        )

    assert result == {"proxy_records": [], "retryable": 1, "in_progress": 0}
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("RuntimeError" in m for m in messages), messages
    assert not any("boom secret" in m for m in messages), "only the type is logged"


# ── AC4: live settings save reaches the multimodal client ───────────────────


def _ok_response():
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


def _patch_transport(handler):
    """Replace only the network leg of the client's transport stack."""
    return patch.object(me, "SSRFSafeTransport", lambda transport: httpx.MockTransport(handler))


def _policy_patches():
    return [
        patch.object(settings, "multimodal_enrichment_enabled", True),
        patch.object(settings, "multimodal_allowed_model_origins", [_ORIGIN]),
        patch("app.services.multimodal_enrichment.assert_model_provider_allowed"),
    ]


def test_hot_rebind_applies_multimodal_timeout_concurrency_and_mode():
    from app.api.routes.settings import SettingsUpdate, _hot_rebind_llm_clients_locked

    seen_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions["timeout"]["read"])
        return _ok_response()

    patches = _policy_patches() + [
        patch.object(settings, "multimodal_chat_url", _ORIGIN),
        patch.object(settings, "multimodal_model", "m"),
        patch.object(settings, "multimodal_timeout_seconds", 5.0),
        patch.object(settings, "multimodal_concurrency", 2),
        patch.object(settings, "multimodal_mode", "thinking"),
        _patch_transport(handler),
    ]
    for p in patches:
        p.start()
    try:

        async def scenario():
            client = MultimodalProviderClient()
            app = SimpleNamespace(state=SimpleNamespace(multimodal_client=client))
            assert model_provider_snapshot(client)["logical_mode"] == "thinking"
            await client.chat_multimodal([{"role": "user", "content": "q"}])
            first_pool = client._client
            old_semaphore = client._semaphore

            # The settings singleton is mutated before the rebind runs
            # (_apply_settings_update), and the sync handlers call it from
            # the threadpool, not the event loop.
            settings.multimodal_timeout_seconds = 42.0
            settings.multimodal_concurrency = 5
            settings.multimodal_mode = "instant"
            update = SettingsUpdate(
                multimodal_timeout_seconds=42.0,
                multimodal_concurrency=5,
                multimodal_mode="instant",
            )
            await asyncio.to_thread(_hot_rebind_llm_clients_locked, app, update)

            assert client._semaphore is not old_semaphore
            assert client._semaphore._value == 5
            assert model_provider_snapshot(client)["logical_mode"] == "instant"

            await client.chat_multimodal([{"role": "user", "content": "q"}])
            assert client._client is not first_pool
            rebuilt_pool = client._client
            for _ in range(3):
                await asyncio.sleep(0)
            assert first_pool.is_closed, "the stale pool must be closed, not dropped"

            # The rebuilt pool is current: later requests reuse it.
            await client.chat_multimodal([{"role": "user", "content": "q"}])
            assert client._client is rebuilt_pool
            await client.close()

        asyncio.run(scenario())
    finally:
        for p in reversed(patches):
            p.stop()

    assert seen_timeouts == [5.0, 42.0, 42.0]


def test_reconfigure_defers_close_of_pool_with_request_in_flight():
    """A pool retired under an in-flight request is closed only once that
    request ends; an unchanged timeout/concurrency keeps the pool."""
    release = None
    started = None

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.extensions["timeout"]["read"] == 5.0:
            started.set()
            await release.wait()
        return _ok_response()

    patches = _policy_patches() + [_patch_transport(handler)]
    for p in patches:
        p.start()
    try:

        async def scenario():
            nonlocal release, started
            release, started = asyncio.Event(), asyncio.Event()
            client = MultimodalProviderClient(
                base_url=_ORIGIN, model="m", timeout=5.0, concurrency=2
            )
            await client.start()
            pool = client._client
            client.reconfigure(timeout=5.0, concurrency=2, model="m2")
            assert client._client is pool and client._config_gen == 0

            slow = asyncio.create_task(
                client.chat_multimodal([{"role": "user", "content": "q"}])
            )
            await started.wait()
            await asyncio.to_thread(client.reconfigure, timeout=9.0)
            # The next request swaps pools while the first is still running.
            assert await client.chat_multimodal([{"role": "user", "content": "q"}]) == "ok"
            assert client._client is not pool
            await asyncio.sleep(0)
            assert not pool.is_closed, "closed under an in-flight request"

            release.set()
            assert await slow == "ok"
            for _ in range(3):
                await asyncio.sleep(0)
            assert pool.is_closed
            await client.close()
            assert client._client is None

        asyncio.run(scenario())
    finally:
        for p in reversed(patches):
            p.stop()


def test_close_closes_retired_pool_still_in_use():
    """Shutdown closes a retired pool even while its request is still open."""
    release = None
    started = None

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.extensions["timeout"]["read"] == 5.0:
            started.set()
            await release.wait()
        return _ok_response()

    patches = _policy_patches() + [_patch_transport(handler)]
    for p in patches:
        p.start()
    try:

        async def scenario():
            nonlocal release, started
            release, started = asyncio.Event(), asyncio.Event()
            client = MultimodalProviderClient(
                base_url=_ORIGIN, model="m", timeout=5.0, concurrency=2
            )
            slow = asyncio.create_task(
                client.chat_multimodal([{"role": "user", "content": "q"}])
            )
            await started.wait()
            pool = client._client
            client.reconfigure(timeout=9.0, concurrency=3)
            await client.chat_multimodal([{"role": "user", "content": "q"}])
            current = client._client
            await client.close()
            assert pool.is_closed and current.is_closed
            release.set()
            await asyncio.gather(slow, return_exceptions=True)

        asyncio.run(scenario())
    finally:
        for p in reversed(patches):
            p.stop()


# ── AC5: lifespan shutdown closes the multimodal client ─────────────────────


def test_lifespan_shutdown_closes_multimodal_client():
    from fastapi import FastAPI

    from app.lifespan import lifespan
    from tests.test_health_readiness_lifespan import _pin_lifespan_settings

    root = logging.getLogger()
    saved_handlers = [(h, list(h.filters)) for h in root.handlers]
    tmp_dir = Path(tempfile.mkdtemp(prefix="lifespan-mm-"))
    atexit.register(shutil.rmtree, tmp_dir, True)
    restore = _pin_lifespan_settings(tmp_dir)
    app = FastAPI()
    captured: dict = {}
    try:

        async def scenario():
            async with lifespan(app):
                mm = app.state.multimodal_client
                assert mm is not None, "startup must construct the multimodal client"
                await mm.start()
                captured["client"] = mm
                captured["pool"] = mm._client

        asyncio.run(scenario())
    finally:
        restore()
        root.handlers = [h for h, _ in saved_handlers]
        for handler, filters in saved_handlers:
            handler.filters = list(filters)

    assert captured["pool"] is not None
    assert captured["pool"].is_closed, "shutdown must close the multimodal httpx pool"
    assert captured["client"]._client is None


# ── Review follow-ups ───────────────────────────────────────────────────────


def test_persist_failure_is_audited_and_logs_type_only(caplog):
    """The provider call really happened, so a persist failure is audited as
    ``failed``; the warning names the exception type, never its message."""

    def body(fx):
        real_complete = fx._st.complete_atom_stage

        def complete(conn, **kwargs):
            if kwargs.get("status") == fx._st.SUCCEEDED:
                raise sqlite3.OperationalError("database is locked")
            return real_complete(conn, **kwargs)

        with patch.dict(os.environ, {"ALLOW_LOCAL_SERVICES": "1"}):
            client = FakeEnrichClient(
                base_url=_ORIGIN,
                response='{"description": "a chart", "retrieval_aids": []}',
            )
            service = ArtifactEnrichmentService(pool=fx._pool(), client=client)
            audit = MagicMock()
            with (
                patch.object(fx._st, "complete_atom_stage", side_effect=complete),
                patch.object(service, "_audit", audit),
                caplog.at_level(logging.WARNING, logger=me.logger.name),
            ):
                result = asyncio.run(
                    service._enrich_atom(
                        atom=fx._atom_dict(),
                        vault_id=fx.vault_id,
                        file_id=fx.file_id,
                        generation_hash=fx.generation_hash,
                        neighbors=([], []),
                        document_title="doc",
                    )
                )

        assert result == {"atom_id": fx.atom_id, "outcome": "retryable", "code": ERR_NETWORK}
        assert audit.call_count == 1
        args = audit.call_args.args
        assert args[:5] == (
            fx.vault_id, fx.file_id, fx.atom_id, fx.asset_id, "attempted_external_transmission",
        )
        assert isinstance(args[5], dict) and args[5].get("model") == "m"
        assert args[6] == "failed"
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("OperationalError" in m for m in messages), messages
        assert not any("database is locked" in m for m in messages), messages

    _run_with_fixture(body)


def test_request_racing_close_cannot_leak_pool():
    """A request arriving while close() awaits the pool's aclose() must not
    build a new pool that close() then drops unclosed."""
    patches = _policy_patches() + [_patch_transport(lambda request: _ok_response())]
    for p in patches:
        p.start()
    try:

        async def scenario():
            client = MultimodalProviderClient(
                base_url=_ORIGIN, model="m", timeout=5.0, concurrency=2
            )
            await client.start()
            pool = client._client
            entered, release = asyncio.Event(), asyncio.Event()
            real_aclose = pool.aclose

            async def slow_aclose():
                entered.set()
                await release.wait()
                await real_aclose()

            pool.aclose = slow_aclose
            closing = asyncio.create_task(client.close())
            await entered.wait()
            client.reconfigure(timeout=9.0)
            with pytest.raises(me.MultimodalProviderError):
                await client.chat_multimodal([{"role": "user", "content": "q"}])
            assert client._client is None, "no pool may be built while closing"
            release.set()
            await closing
            assert pool.is_closed and client._client is None

            # A closed client stays closed until its owner starts it again.
            with pytest.raises(me.MultimodalProviderError):
                await client.chat_multimodal([{"role": "user", "content": "q"}])
            await client.start()
            assert await client.chat_multimodal([{"role": "user", "content": "q"}]) == "ok"
            await client.close()

        asyncio.run(scenario())
    finally:
        for p in reversed(patches):
            p.stop()


def test_failed_background_pool_close_is_retrieved():
    """A spawned close whose aclose() raises must not surface as asyncio's
    'Task exception was never retrieved'."""
    import gc

    reported: list[dict] = []

    class _BadPool:
        async def aclose(self):
            raise RuntimeError("close failed")

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, ctx: reported.append(ctx)
        )
        client = MultimodalProviderClient(base_url=_ORIGIN, model="m")
        client._retire_client(_BadPool())
        for _ in range(3):
            await asyncio.sleep(0)
        assert not client._close_tasks
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(scenario())
    gc.collect()
    assert not reported, reported


def test_vision_observation_caps_raw_input_before_sanitizing():
    import app.services.vision_evidence as ve

    seen: list[int] = []
    real = ve.sanitize_assistant_content

    def recording(text):
        seen.append(len(text))
        return real(text)

    huge = "x" * (ve.MAX_OBSERVATION_CHARS * 1000)
    with patch.object(ve, "sanitize_assistant_content", side_effect=recording):
        out = _validate_observation(huge)
    assert out == "x" * ve.MAX_OBSERVATION_CHARS
    assert seen == [ve.MAX_OBSERVATION_INPUT_CHARS]
    assert ve.MAX_OBSERVATION_INPUT_CHARS == ve.MAX_OBSERVATION_CHARS * 64
