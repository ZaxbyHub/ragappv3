"""API projections for model probes while a half-open trial is held."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.api.routes.health import _collect_deep_state, _redact_deep_detail_for_non_admin
from app.services import model_checker as model_checker_module
from app.services.circuit_breaker import ModelCheckerBreakerRegistry
from app.services.model_checker import ModelChecker


@pytest.mark.asyncio
async def test_deferred_model_probe_preserves_service_health_and_redaction():
    deferred = {"status": "deferred", "available": False, "error": None}
    llm_checker = SimpleNamespace(
        check_all=AsyncMock(return_value={"embeddings": {"ok": True}, "chat": {"ok": True}}),
        check_chat_modes=AsyncMock(return_value={"thinking": True, "instant": True}),
    )
    model_checker = SimpleNamespace(
        check_models=AsyncMock(return_value={"embedding_model": deferred}),
    )

    state = await _collect_deep_state(SimpleNamespace(), llm_checker, model_checker)
    viewer_state = _redact_deep_detail_for_non_admin(state, "viewer")

    assert viewer_state["models"]["embedding_model"] == deferred
    assert viewer_state["services"]["embeddings"] is True
    assert viewer_state["services"]["chat"] is True


@pytest.mark.asyncio
async def test_setup_probe_keeps_its_legacy_status_during_a_busy_trial(monkeypatch):
    host = "http://localhost:11434"
    registry = ModelCheckerBreakerRegistry()
    monkeypatch.setattr(model_checker_module, "model_checker_cb", registry)
    breaker = registry.breaker_for(host)
    breaker._transition_to_half_open()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold():
        entered.set()
        await release.wait()

    def unexpected_request(request):
        pytest.fail(f"Busy breaker should stop probe traffic: {request.url.path}")

    trial = asyncio.create_task(breaker.call(hold))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
            result = await ModelChecker().check_endpoint(client, host, "any-model")
        assert result.keys() == {"status", "detail"}
        assert result["status"] == "model_mismatch"
        assert "trial in flight" in result["detail"]
    finally:
        release.set()
        await asyncio.wait_for(trial, timeout=2)
