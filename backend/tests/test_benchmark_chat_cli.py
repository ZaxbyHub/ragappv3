"""CLI failure propagation checks for the benchmark script."""

import asyncio
import json
import runpy
import sys
from pathlib import Path

import httpx
import pytest
from test_p06_benchmark_honesty import benchmark_chat_queries as benchmark_chat_queries

SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "benchmark_chat_queries.py"


async def test_non_2xx_chat_response_is_not_a_sample(benchmark_chat_queries):
    def rejected(request):
        body = json.loads(request.content)
        assert body["mode"] == "thinking"
        assert body["stream"] is False
        return httpx.Response(503)

    transport = httpx.MockTransport(rejected)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await benchmark_chat_queries._send_chat_request(client, "mock-token", "query")
    assert error.value.response.status_code == 503


def _configure_no_model_run(benchmark_chat_queries, monkeypatch, *, warmup, concurrency):
    monkeypatch.setattr(benchmark_chat_queries.settings, "ollama_chat_url", "")
    monkeypatch.setattr(benchmark_chat_queries.settings, "chat_model", "")
    monkeypatch.setattr(benchmark_chat_queries.settings, "instant_chat_url", "")
    monkeypatch.setattr(benchmark_chat_queries.settings, "instant_chat_model", "")
    monkeypatch.setattr(
        benchmark_chat_queries.settings, "default_chat_mode", "thinking"
    )
    monkeypatch.setattr(
        benchmark_chat_queries, "DEFAULT_CONCURRENCY_LEVELS", [concurrency]
    )
    monkeypatch.setattr(benchmark_chat_queries, "DEFAULT_ITERATIONS", 1)
    monkeypatch.setattr(benchmark_chat_queries, "DEFAULT_WARMUP", warmup)


async def test_mixed_invalid_run_retains_successful_percentiles(
    benchmark_chat_queries, capsys, monkeypatch
):
    from app.services import admission, telemetry

    original_telemetry = telemetry.Telemetry()
    original_tracer = object()
    monkeypatch.setattr(telemetry, "_singleton", original_telemetry)
    monkeypatch.setattr(telemetry, "_tracer", original_tracer)
    monkeypatch.setattr(telemetry, "_tracer_resolved", True)
    original_controller = object()
    monkeypatch.setattr(admission, "_controller", original_controller)
    _configure_no_model_run(benchmark_chat_queries, monkeypatch, warmup=0, concurrency=2)
    original_send = benchmark_chat_queries._send_chat_request
    attempts = 0
    responses = []

    async def record_response(response):
        await response.aread()
        responses.append(response.json()["content"])

    async def fail_first_measurement(client, token, message):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            request = httpx.Request("POST", "http://testserver/api/chat")
            response = httpx.Response(503, request=request)
            raise httpx.HTTPStatusError("injected measurement failure", request=request, response=response)
        assert not telemetry.get_telemetry().enabled
        assert isinstance(telemetry.get_tracer(), telemetry._NoOpTracer)
        assert isinstance(admission.get_admission_controller().store, admission.MemoryAdmissionStore)
        client.event_hooks["response"].append(record_response)
        await original_send(client, token, message)
        return 0.125

    monkeypatch.setattr(
        benchmark_chat_queries, "_send_chat_request", fail_first_measurement
    )

    exit_code = await benchmark_chat_queries._run_benchmark()
    output = capsys.readouterr().out

    assert exit_code == 1
    assert attempts == 2
    assert responses == ["ok"]
    assert "INVALID" in output
    assert "p50: 0.125s" in output
    assert "HTTP 503" in output
    assert "injected measurement failure" not in output
    assert telemetry.get_telemetry() is original_telemetry
    assert telemetry.get_tracer() is original_tracer
    assert admission.get_admission_controller() is original_controller


async def test_warmup_failure_stops_measurement_with_clear_invalid_message(
    benchmark_chat_queries, capsys, monkeypatch
):
    _configure_no_model_run(benchmark_chat_queries, monkeypatch, warmup=1, concurrency=4)

    async def fail_warmup(client, token, message):
        raise RuntimeError("injected warmup failure")

    async def measurements_must_not_start(*args, **kwargs):
        raise AssertionError("measurements started after warmup failed")

    monkeypatch.setattr(benchmark_chat_queries, "_send_chat_request", fail_warmup)
    monkeypatch.setattr(
        benchmark_chat_queries, "_run_concurrent", measurements_must_not_start
    )

    exit_code = await benchmark_chat_queries._run_benchmark()
    output = capsys.readouterr().out.lower()

    assert exit_code == 1
    assert "warmup" in output
    assert "invalid" in output
    assert "runtimeerror" in output


def test_main_raises_system_exit_with_benchmark_result(monkeypatch):
    def close_without_running(coroutine):
        assert asyncio.iscoroutine(coroutine)
        coroutine.close()
        return 1

    monkeypatch.setattr(asyncio, "run", close_without_running)
    monkeypatch.setattr(sys, "path", sys.path.copy())

    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(SCRIPT_PATH), run_name="__main__")
    assert error.value.code == 1


def test_setup_failure_restores_benchmark_state(benchmark_chat_queries, monkeypatch):
    from app.models import database

    original_url = benchmark_chat_queries.settings.ollama_chat_url
    original_dir = benchmark_chat_queries.settings.data_dir
    original_overrides = dict(benchmark_chat_queries.app.dependency_overrides)
    original_pools = dict(database._pool_cache)
    closed_pools = []
    closed_cached_pools = []
    original_close = benchmark_chat_queries.SimpleConnectionPool.close_all
    benchmark_dir = None

    def record_close(pool):
        original_close(pool)
        closed_pools.append(pool)

    def fail_token_creation(*args):
        nonlocal benchmark_dir
        benchmark_dir = benchmark_chat_queries.settings.data_dir
        assert benchmark_chat_queries.app.dependency_overrides != original_overrides
        cached_pool = database.get_pool(str(benchmark_chat_queries.settings.sqlite_path))
        close_cached_pool = cached_pool.close_all

        def record_cached_close():
            close_cached_pool()
            closed_cached_pools.append(cached_pool)

        monkeypatch.setattr(cached_pool, "close_all", record_cached_close)
        raise RuntimeError("injected setup failure")

    monkeypatch.setattr(benchmark_chat_queries.SimpleConnectionPool, "close_all", record_close)

    monkeypatch.setattr(benchmark_chat_queries, "create_access_token", fail_token_creation)
    with pytest.raises(RuntimeError, match="injected setup failure"):
        benchmark_chat_queries._setup_app()

    assert benchmark_chat_queries.settings.ollama_chat_url == original_url
    assert benchmark_chat_queries.settings.data_dir == original_dir
    assert benchmark_chat_queries.app.dependency_overrides == original_overrides
    assert database._pool_cache == original_pools
    assert len(closed_pools) == 1
    assert len(closed_cached_pools) == 1
    assert benchmark_dir is not None
    assert not benchmark_dir.exists()
