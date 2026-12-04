"""Acceptance tests for honest benchmark samples and empty reports."""

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def benchmark_chat_queries(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_chat_queries.py"
    spec = importlib.util.spec_from_file_location("benchmark_chat_queries_802", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as scoped:
        scoped.setattr(sys, "path", sys.path.copy())
        spec.loader.exec_module(module)
    return module


async def test_chat_request_with_blank_models_uses_real_asgi_setup_and_teardown(
    benchmark_chat_queries, monkeypatch,
):
    """A request counted as a sample must succeed through the app itself."""
    monkeypatch.setattr(benchmark_chat_queries.settings, "ollama_chat_url", "")
    monkeypatch.setattr(benchmark_chat_queries.settings, "chat_model", "")
    monkeypatch.setattr(benchmark_chat_queries.settings, "instant_chat_url", "")
    monkeypatch.setattr(benchmark_chat_queries.settings, "instant_chat_model", "")

    token, _pool, temp_dir, teardown = benchmark_chat_queries._setup_app()
    temp_path = Path(temp_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=benchmark_chat_queries.app),
            base_url="http://testserver",
        ) as client:
            elapsed = await benchmark_chat_queries._send_chat_request(
                client, token, "blank-model-acceptance"
            )

        assert elapsed >= 0
    finally:
        teardown()

    assert not temp_path.exists()


def test_empty_benchmark_report_does_not_print_zero_latency(benchmark_chat_queries, capsys):
    benchmark_chat_queries._report("4", [])

    report = capsys.readouterr().out
    assert "Concurrent users: 4" in report
    assert "0.000s" not in report


async def _run_with_injected_failures(
    benchmark_chat_queries, failing_attempts, capsys, monkeypatch
):
    monkeypatch.setattr(
        benchmark_chat_queries.settings, "ollama_chat_url", "http://benchmark.invalid"
    )
    monkeypatch.setattr(benchmark_chat_queries.settings, "chat_model", "benchmark")
    monkeypatch.setattr(benchmark_chat_queries.settings, "instant_chat_url", "")
    monkeypatch.setattr(benchmark_chat_queries.settings, "instant_chat_model", "")
    monkeypatch.setattr(
        benchmark_chat_queries.settings, "default_chat_mode", "thinking"
    )
    monkeypatch.setattr(benchmark_chat_queries, "DEFAULT_CONCURRENCY_LEVELS", [4])
    monkeypatch.setattr(benchmark_chat_queries, "DEFAULT_ITERATIONS", 1)
    monkeypatch.setattr(benchmark_chat_queries, "DEFAULT_WARMUP", 0)

    original_send = benchmark_chat_queries._send_chat_request
    attempt_count = 0
    success_count = 0

    async def send_with_injected_failures(client, token, message):
        nonlocal attempt_count, success_count
        attempt_count += 1
        if attempt_count in failing_attempts:
            raise RuntimeError("injected benchmark measurement failure")
        latency = await original_send(client, token, message)
        success_count += 1
        return latency

    monkeypatch.setattr(
        benchmark_chat_queries,
        "_send_chat_request",
        send_with_injected_failures,
    )

    exit_code = await benchmark_chat_queries._run_benchmark()
    report = capsys.readouterr().out
    assert attempt_count == 4
    assert success_count == 4 - len(failing_attempts)
    return exit_code, report


@pytest.mark.asyncio
async def test_mixed_benchmark_failures_report_counts_and_nonzero_result(
    benchmark_chat_queries, capsys, monkeypatch
):
    exit_code, report = await _run_with_injected_failures(
        benchmark_chat_queries, {1, 3}, capsys, monkeypatch
    )

    assert exit_code == 1
    assert "Attempted: 4, successful: 2, failed: 2" in report


@pytest.mark.asyncio
async def test_all_failed_benchmark_is_invalid_without_numeric_latency(
    benchmark_chat_queries, capsys, monkeypatch
):
    exit_code, report = await _run_with_injected_failures(
        benchmark_chat_queries, {1, 2, 3, 4}, capsys, monkeypatch
    )

    assert exit_code == 1
    assert "Attempted: 4, successful: 0, failed: 4" in report
    assert "INVALID" in report
    assert "0.000s" not in report
