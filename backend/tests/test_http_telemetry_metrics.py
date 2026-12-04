"""Request metrics are measured through the production ASGI stack."""

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import anyio
import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect, Request
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route

from app.main import app
from app.middleware import http_telemetry as middleware_module
from app.middleware.http_telemetry import HttpTelemetryMiddleware
from app.services import telemetry


def _samples(exposition: str) -> dict[str, float]:
    samples = {}
    for line in exposition.splitlines():
        if line and not line.startswith("#"):
            series, value = line.rsplit(" ", 1)
            samples[series] = float(value)
    return samples


@pytest.mark.parametrize("duration", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_http_durations_are_ignored(duration):
    recorder = telemetry.Telemetry(enabled=True)

    recorder.record_http_request(200, duration)

    samples = _samples(recorder.metrics_text())
    assert "ragapp_http_requests_total{status=\"200\"}" not in samples
    assert samples["ragapp_http_request_duration_seconds_count"] == 0


def test_negative_http_duration_is_clamped_to_zero():
    recorder = telemetry.Telemetry(enabled=True)

    recorder.record_http_request(200, -0.5)

    samples = _samples(recorder.metrics_text())
    assert samples['ragapp_http_requests_total{status="200"}'] == 1
    assert samples["ragapp_http_request_duration_seconds_count"] == 1
    assert samples["ragapp_http_request_duration_seconds_sum"] == 0


def test_http_recorder_failure_log_omits_exception_message(monkeypatch, caplog, tmp_path):
    class FailingRecorder:
        enabled = True
        registry_dir = tmp_path

        def record_http_request(self, _status, _duration):
            raise RuntimeError("private registry contents")

    monkeypatch.setattr(middleware_module, "get_telemetry", lambda: FailingRecorder())

    async def app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    async def run_request():
        await HttpTelemetryMiddleware(app)(
            {
                "type": "http",
                "method": "GET",
                "path": "/metrics-test",
                "headers": [],
                "query_string": b"",
                "server": ("test", 80),
                "client": ("test", 1),
                "scheme": "http",
                "http_version": "1.1",
                "asgi": {"version": "3.0"},
            },
            receive,
            send,
        )

    anyio.run(run_request)

    warning = caplog.text
    assert "HTTP status 204" in warning
    assert "RuntimeError" in warning
    assert "private registry contents" not in warning


def _release_guide() -> str:
    return (Path(__file__).resolve().parents[2] / "docs/release.md").read_text(
        encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_slow_registry_does_not_hold_request_cleanup(tmp_path, monkeypatch):
    recorder = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    monkeypatch.setattr(telemetry, "_singleton", recorder)
    monkeypatch.setattr(middleware_module, "_REGISTRY_RECORDING_TIMEOUT", 0.25)
    entered = Event()
    release = Event()
    finished = Event()

    def slow_record(_status, _duration):
        entered.set()
        try:
            assert release.wait(5)
        finally:
            finished.set()

    monkeypatch.setattr(recorder, "record_http_request", slow_record)

    async def send_response(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def unused_receive():
        pytest.fail("unexpected receive")

    async def send(_message):
        pass

    middleware = HttpTelemetryMiddleware(send_response)
    try:
        await middleware({"type": "http"}, unused_receive, send)
        assert entered.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(5)


def test_production_request_metrics_include_success_and_unhandled_failure(monkeypatch):
    recorder = telemetry.Telemetry(enabled=True)
    monkeypatch.setattr(telemetry, "_singleton", recorder)

    async def success(_request):
        return PlainTextResponse("measured response")

    async def failure(_request):
        raise RuntimeError("test route failed")

    monkeypatch.setattr(
        app.router,
        "routes",
        [
            Route("/_telemetry-test/success", success),
            Route("/_telemetry-test/failure", failure),
            *app.router.routes,
        ],
    )
    client = TestClient(app, raise_server_exceptions=False)
    ok = client.get("/_telemetry-test/success")
    failed = client.get("/_telemetry-test/failure")
    assert (ok.status_code, ok.text) == (200, "measured response")
    assert failed.status_code == 500

    scrape = client.get("/metrics")
    assert scrape.status_code == 200
    samples = _samples(scrape.text)
    assert samples['ragapp_http_requests_total{status="200"}'] == 1
    assert samples['ragapp_http_requests_total{status="500"}'] == 1
    assert samples["ragapp_http_request_duration_seconds_count"] == 2
    assert samples['ragapp_http_request_duration_seconds_bucket{le="+Inf"}'] == 2
    assert samples["ragapp_http_request_duration_seconds_sum"] > 0
    assert _samples(recorder.metrics_text())['ragapp_http_requests_total{status="200"}'] == 2

    alert = _release_guide().split("- alert: HighErrorRate", 1)[1]
    expression = alert.split("- alert:", 1)[0].split("expr:", 1)[1]
    selector = re.search(r'rate\((\w+)\{(\w+)=~"([^"]+)"\}', expression)
    assert selector is not None
    metric, label, pattern = selector.groups()
    series = {}
    for key, value in samples.items():
        status = re.fullmatch(rf'{metric}\{{{label}="(\d{{3}})"\}}', key)
        if status:
            series[status.group(1)] = value
    assert sum(value for status, value in series.items() if re.fullmatch(pattern, status)) == 1
    assert sum(series.values()) == 2


def test_aborted_stream_is_counted_once_with_the_status_already_sent(monkeypatch):
    recorder = telemetry.Telemetry(enabled=True)
    monkeypatch.setattr(telemetry, "_singleton", recorder)

    async def interrupted_body():
        yield b"stream started"
        raise RuntimeError("test stream interrupted")

    async def stream(_request):
        return StreamingResponse(interrupted_body(), status_code=202)

    monkeypatch.setattr(
        app.router, "routes", [Route("/_telemetry-test/stream", stream), *app.router.routes]
    )
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/_telemetry-test/stream").status_code == 202

    samples = _samples(recorder.metrics_text())
    assert samples['ragapp_http_requests_total{status="202"}'] == 1
    assert 'ragapp_http_requests_total{status="500"}' not in samples
    assert samples["ragapp_http_request_duration_seconds_count"] == 1


@pytest.mark.asyncio
async def test_disconnect_while_reading_request_body_does_not_count_500(monkeypatch):
    recorder = telemetry.Telemetry(enabled=True)
    monkeypatch.setattr(telemetry, "_singleton", recorder)

    async def read_body(scope, receive, _send):
        await Request(scope, receive).body()

    async def receive_disconnect():
        return {"type": "http.disconnect"}

    async def unexpected_send(message):
        pytest.fail(f"unexpected response message: {message['type']}")

    middleware = HttpTelemetryMiddleware(read_body)
    with pytest.raises(ClientDisconnect):
        await middleware({"type": "http"}, receive_disconnect, unexpected_send)

    samples = _samples(recorder.metrics_text())
    assert 'ragapp_http_requests_total{status="500"}' not in samples
    assert samples["ragapp_http_request_duration_seconds_count"] == 0


@pytest.mark.asyncio
async def test_send_disconnect_before_status_does_not_count_500(monkeypatch):
    recorder = telemetry.Telemetry(enabled=True)
    monkeypatch.setattr(telemetry, "_singleton", recorder)

    async def send_response(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def disconnected_send(_message):
        raise OSError("connection closed")

    with pytest.raises(OSError, match="connection closed"):
        await HttpTelemetryMiddleware(send_response)(
            {"type": "http"}, receive, disconnected_send
        )
    samples = _samples(recorder.metrics_text())
    assert 'ragapp_http_requests_total{status="500"}' not in samples
    assert samples["ragapp_http_request_duration_seconds_count"] == 0


@pytest.mark.asyncio
async def test_registry_request_recording_runs_off_event_loop(tmp_path, monkeypatch):
    recorder = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    monkeypatch.setattr(telemetry, "_singleton", recorder)
    event_loop_thread = threading.get_ident()
    record_threads = []
    original_record = recorder.record_http_request

    def track_thread(status, duration):
        record_threads.append(threading.get_ident())
        original_record(status, duration)

    monkeypatch.setattr(recorder, "record_http_request", track_thread)

    async def send_response(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 201, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    messages = []

    async def collect(message):
        messages.append(message)

    await HttpTelemetryMiddleware(send_response)({"type": "http"}, receive, collect)
    assert messages[-1]["body"] == b"ok"
    assert len(record_threads) == 1
    assert record_threads[0] != event_loop_thread
    peer = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    assert _samples(peer.metrics_text())['ragapp_http_requests_total{status="201"}'] == 1


@pytest.mark.asyncio
async def test_cancelled_scope_records_status_already_sent(tmp_path, monkeypatch):
    recorder = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    monkeypatch.setattr(telemetry, "_singleton", recorder)
    cancellation_reached = False

    async def send_response(_scope, _receive, send):
        nonlocal cancellation_reached
        await send({"type": "http.response.start", "status": 202, "headers": []})
        cancel_scope.cancel()
        try:
            await anyio.sleep(0)
        finally:
            cancellation_reached = True

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        pass

    with anyio.CancelScope() as cancel_scope:
        await HttpTelemetryMiddleware(send_response)({"type": "http"}, receive, send)

    assert cancel_scope.cancel_called
    assert cancellation_reached
    peer = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    samples = _samples(peer.metrics_text())
    assert samples['ragapp_http_requests_total{status="202"}'] == 1
    assert samples["ragapp_http_request_duration_seconds_count"] == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"http_requests": {"099": 1}},
        {"http_requests": {"600": 1}},
        {"http_requests": {"200": True}},
        {"http_requests": {"200": 2**53 + 1}},
        {"http_duration": {"buckets": [1], "count": 1, "sum": 0.1}},
        {"http_duration": {"buckets": [2] + [1] * (len(telemetry.HTTP_DURATION_BUCKETS) - 1), "count": 2, "sum": 0.1}},
        {"http_duration": {"buckets": [2] * len(telemetry.HTTP_DURATION_BUCKETS), "count": 1, "sum": 0.1}},
        {"http_duration": {"buckets": [True] * len(telemetry.HTTP_DURATION_BUCKETS), "count": 1, "sum": 0.1}},
        {"http_duration": {"buckets": [0] * len(telemetry.HTTP_DURATION_BUCKETS), "count": 0, "sum": float("inf")}},
    ],
)
def test_malformed_http_shard_is_skipped(tmp_path, caplog, payload):
    reader = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    payload["chat_turns"] = 99
    (tmp_path / "telemetry-invalid.json").write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "telemetry-valid.json").write_text(
        json.dumps({"chat_turns": 2}), encoding="utf-8"
    )

    samples = _samples(reader.metrics_text())
    assert samples["ragapp_chat_turns_total"] == 2
    assert "failed validation" in caplog.text


def test_registry_aggregates_request_histograms_without_double_counting(tmp_path):
    first = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    second = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    first.record_http_request(200, 0.01)
    second.record_http_request(500, 0.5)

    for reader in (first, second):
        samples = _samples(reader.metrics_text())
        assert samples['ragapp_http_requests_total{status="200"}'] == 1
        assert samples['ragapp_http_requests_total{status="500"}'] == 1
        assert samples["ragapp_http_request_duration_seconds_count"] == 2
        assert samples["ragapp_http_request_duration_seconds_sum"] == 0.51
        assert samples['ragapp_http_request_duration_seconds_bucket{le="+Inf"}'] == 2


def test_busy_worker_does_not_lose_all_shard_counters(tmp_path):
    reader = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    count = 1_500_000_000
    peer = {
        "chat_turns": 7,
        "http_requests": {"200": count},
        "http_duration": {
            "buckets": [0] * (len(telemetry.HTTP_DURATION_BUCKETS) - 1) + [count],
            "count": count,
            "sum": 1_200_000_000.0,
        },
    }
    (tmp_path / "telemetry-peer.json").write_text(json.dumps(peer), encoding="utf-8")

    samples = _samples(reader.metrics_text())
    assert samples["ragapp_chat_turns_total"] == 7
    assert samples['ragapp_http_requests_total{status="200"}'] == count
    assert samples["ragapp_http_request_duration_seconds_count"] == count
    assert samples["ragapp_http_request_duration_seconds_sum"] == 1_200_000_000


def test_http_registry_write_does_not_block_stage_recording(tmp_path, monkeypatch):
    recorder = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    writer_entered = Event()
    release_writer = Event()
    replace = telemetry.os.replace
    registry_target = tmp_path / recorder._shard_name

    def pause_registry_write(source, target):
        if Path(target) == registry_target:
            writer_entered.set()
            if not release_writer.wait(timeout=10):
                raise TimeoutError("test did not release the registry writer")
        return replace(source, target)

    monkeypatch.setattr(telemetry.os, "replace", pause_registry_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(recorder.record_http_request, 200, 0.1)
        try:
            assert writer_entered.wait(timeout=5)
            stage = pool.submit(recorder.record_stage, "turn", "generation", 0.25)
            stage.result(timeout=2)
            concurrent = pool.submit(recorder.record_http_request, 500, 0.2)
            concurrent.result(timeout=2)
        finally:
            release_writer.set()
        writer.result(timeout=5)

    assert recorder.snapshot()["stage_durations"]["turn"]["generation"] == 0.25
    peer = telemetry.Telemetry(enabled=True, registry_dir=tmp_path)
    samples = _samples(peer.metrics_text())
    assert samples['ragapp_http_requests_total{status="200"}'] == 1
    assert samples['ragapp_http_requests_total{status="500"}'] == 1


def test_release_monitoring_table_names_are_exposed():
    recorder = telemetry.Telemetry(enabled=True)
    recorder.record_chat_turn("observed-turn")
    recorder.record_queue_wait("chat", 0.1, depth=1)
    recorder.record_provider_call("test-provider", "ok")
    recorder.record_embedding_cache(True)
    recorder.record_evaluator_fail_open(next(iter(telemetry.EVALUATOR_FAIL_OPEN_REASONS)))
    recorder.record_http_request(200, 0.02)
    recorder.record_http_request(500, 0.3)

    section = _release_guide().split("### Key Metrics to Monitor", 1)[1]
    section = re.split(r"^#{1,3} ", section, maxsplit=1, flags=re.MULTILINE)[0]
    documented = set(re.findall(r"^\| `(\w+)`", section, re.MULTILINE))
    assert {"ragapp_http_requests_total", "ragapp_http_request_duration_seconds"} <= documented
    exposition = recorder.metrics_text()
    exposed = {name.split("{", 1)[0] for name in _samples(exposition)}
    exposed.update(re.findall(r"^# TYPE (\w+) ", exposition, re.MULTILINE))
    assert documented <= exposed
