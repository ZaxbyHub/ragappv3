"""Stream-end completion accounting and total deadline (issue #1247).

- AC6: a stream that ends with neither ``[DONE]`` nor a ``finish_reason`` is
  a truncated generation: the received content is still yielded, then
  ``LLMError`` is raised, ``last_metrics["status"] == "incomplete"`` and no
  breaker success is recorded.
- AC7: a stream without ``[DONE]`` whose chunk carried a ``finish_reason``
  is complete (providers that omit ``[DONE]`` keep working).
- AC8: a stream still trickling chunks when the total deadline expires
  raises ``LLMError`` promptly with ``status == "deadline_exceeded"``, no
  breaker charge, and the HALF_OPEN trial slot released.
"""

import asyncio
import json
import time
from typing import Any, AsyncIterator, List
from unittest.mock import patch

import pytest

from app.services import llm_client as llm_client_module
from app.services.circuit_breaker import (
    CircuitBreakerState,
    CircuitBreakerTrialInFlight,
)
from app.services.llm_client import LLMClient, LLMError, ReasoningDelta


@pytest.fixture(autouse=True)
def _patch_ssrf():
    with patch("app.services.llm_client.assert_url_safe"):
        yield


class _FakeStreamResponse:
    def __init__(self, line_source):
        self._line_source = line_source
        self.headers = {"content-type": "text/event-stream"}

    def raise_for_status(self):
        return None

    async def aiter_lines(self):
        async for line in self._line_source():
            yield line


class _FakeStreamCM:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


class _FakeHTTP:
    def __init__(self, line_source):
        self._line_source = line_source

    def stream(self, method, url, json=None):
        return _FakeStreamCM(_FakeStreamResponse(self._line_source))


def _event(payload: Any) -> List[str]:
    return [f"data: {json.dumps(payload)}", ""]


def _static_lines(lines: List[str]):
    async def _source() -> AsyncIterator[str]:
        for line in lines:
            yield line

    return _source


def _client(line_source) -> LLMClient:
    client = LLMClient(
        base_url="http://localhost:9999",
        model="stream-completion-contract-model",
        cb_name="test_stream_completion_contract",
    )
    client._client = _FakeHTTP(line_source)
    return client


async def _drain(client: LLMClient, received: List[str]) -> None:
    async for piece in client.chat_completion_stream(
        [{"role": "user", "content": "q"}]
    ):
        if not isinstance(piece, ReasoningDelta):
            received.append(piece)


async def test_stream_without_done_or_finish_reason_is_incomplete():
    lines = _event({"choices": [{"delta": {"content": "partial answ"}}]})
    client = _client(_static_lines(lines))
    client._circuit_breaker._fail_counter = 2

    received: List[str] = []
    with pytest.raises(LLMError, match="ended before completion"):
        await _drain(client, received)

    assert received == ["partial answ"]
    assert client.last_metrics["status"] == "incomplete"
    # No breaker success (CLOSED success would reset the counter to 0) and
    # no breaker failure either.
    assert client._circuit_breaker.fail_counter == 2


async def test_stream_with_finish_reason_but_no_done_is_complete():
    lines = _event({"choices": [{"delta": {"content": "full answer"}}]})
    lines += _event({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    client = _client(_static_lines(lines))

    received: List[str] = []
    await _drain(client, received)

    assert "".join(received) == "full answer"
    assert client.last_metrics["status"] == "ok"
    assert client.last_metrics["finish_reason"] == "stop"


async def test_trickling_stream_is_bounded_by_total_deadline(monkeypatch):
    monkeypatch.setattr(llm_client_module.settings, "stream_total_deadline_seconds", 0.3)

    async def _trickle() -> AsyncIterator[str]:
        # One content chunk every 0.05 s for 10 s: every read is fast, so a
        # per-read timeout never fires; only a total deadline bounds it.
        for _ in range(200):
            await asyncio.sleep(0.05)
            for line in _event({"choices": [{"delta": {"content": "x"}}]}):
                yield line
        yield "data: [DONE]"

    client = _client(_trickle)
    breaker = client._circuit_breaker
    breaker._transition_to_half_open()

    received: List[str] = []
    started = time.monotonic()
    with pytest.raises(LLMError, match="total deadline"):
        await asyncio.wait_for(_drain(client, received), timeout=5.0)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, elapsed
    assert received, "content streamed before the deadline is still delivered"
    assert client.last_metrics["status"] == "deadline_exceeded"
    assert breaker.fail_counter == 0
    # Neither charged nor credited: still HALF_OPEN, and the trial slot this
    # stream held is released so the next caller can probe.
    assert breaker.current_state is CircuitBreakerState.HALF_OPEN
    admission = breaker.acquire()
    breaker.finish(admission)


async def test_keepalive_only_stall_is_bounded_by_total_deadline(monkeypatch):
    """A provider that sends only SSE keep-alive comments never yields an
    event, so only the per-read ``asyncio.timeout_at`` (not the between-event
    check) can end the stream at the deadline."""
    monkeypatch.setattr(llm_client_module.settings, "stream_total_deadline_seconds", 0.3)

    async def source() -> AsyncIterator[str]:
        for line in _event({"choices": [{"delta": {"content": "a"}}]}):
            yield line
        for _ in range(400):
            await asyncio.sleep(0.025)
            yield ": keep-alive"
        yield "data: [DONE]"

    client = _client(source)
    received: List[str] = []
    started = time.monotonic()
    with pytest.raises(LLMError, match="total deadline"):
        await asyncio.wait_for(_drain(client, received), 8)
    assert time.monotonic() - started < 2.0
    assert received == ["a"]
    assert client.last_metrics["status"] == "deadline_exceeded"
    assert client._circuit_breaker.fail_counter == 0


async def test_slow_consumer_is_not_cancelled_by_deadline(monkeypatch):
    """The deadline only bounds provider reads: a consumer busy past it
    between chunks is not cancelled and sees ``LLMError`` on its next pull."""
    monkeypatch.setattr(llm_client_module.settings, "stream_total_deadline_seconds", 0.3)

    async def source() -> AsyncIterator[str]:
        for i in range(3):
            for line in _event({"choices": [{"delta": {"content": str(i)}}]}):
                yield line
        yield "data: [DONE]"

    client = _client(source)
    stream = client.chat_completion_stream([{"role": "user", "content": "q"}])
    received = [await stream.__anext__()]
    await asyncio.sleep(0.5)  # consumer work outlasting the deadline
    with pytest.raises(LLMError, match="total deadline"):
        async for piece in stream:
            received.append(piece)
    assert received == ["0"]
    assert client.last_metrics["status"] == "deadline_exceeded"


async def test_aclose_mid_stream_releases_trial_and_lease():
    async def source() -> AsyncIterator[str]:
        for i in range(5):
            for line in _event({"choices": [{"delta": {"content": str(i)}}]}):
                yield line
        yield "data: [DONE]"

    client = _client(source)
    breaker = client._circuit_breaker
    breaker._transition_to_half_open()
    stream = client.chat_completion_stream([{"role": "user", "content": "q"}])
    assert await stream.__anext__() == "0"
    await stream.aclose()
    admission = breaker.acquire()
    breaker.finish(admission)
    assert client._inflight == {}


async def test_rebind_preserves_an_active_half_open_stream_until_close():
    async def source() -> AsyncIterator[str]:
        for line in _event({"choices": [{"delta": {"content": "first"}}]}):
            yield line
        yield "data: [DONE]"

    client = _client(source)
    breaker = client._circuit_breaker
    breaker._transition_to_half_open()
    stream = client.chat_completion_stream([{"role": "user", "content": "q"}])
    try:
        assert await anext(stream) == "first"
        await asyncio.to_thread(client.reconfigure, model="new-model")
        assert client.model == "new-model"
        with pytest.raises(CircuitBreakerTrialInFlight):
            breaker.acquire()
    finally:
        await stream.aclose()

    assert breaker.current_state is CircuitBreakerState.CLOSED
    assert breaker.fail_counter == 0
    assert client._inflight == {}


async def test_incomplete_stream_yields_held_text_before_raising():
    """Text held as a possible marker prefix is still delivered before the
    incomplete-stream error (AC3 + AC6 ordering)."""
    lines = _event({"choices": [{"delta": {"content": "Th"}}]})
    client = _client(_static_lines(lines))

    received: List[str] = []
    with pytest.raises(LLMError, match="ended before completion"):
        await _drain(client, received)

    assert received == ["Th"]
    assert client.last_metrics["status"] == "incomplete"


async def test_held_text_flushed_at_done_counts_toward_completion_estimate():
    lines = _event({"choices": [{"delta": {"content": "Th"}}]})
    lines += ["data: [DONE]"]
    client = _client(_static_lines(lines))

    received: List[str] = []
    await _drain(client, received)

    assert received == ["Th"]
    assert client.last_metrics["status"] == "ok"
    assert client.last_metrics["completion_tokens_estimate"] == 1


def _done_then_open_tail(content: str):
    async def source() -> AsyncIterator[str]:
        for line in _event({"choices": [{"delta": {"content": content}}]}):
            yield line
        yield "data: [DONE]"
        yield ""  # end of the [DONE] event
        await asyncio.sleep(30)  # provider holds the connection open

    return source


async def test_held_text_is_delivered_before_the_tail_drain(monkeypatch):
    monkeypatch.setattr(llm_client_module, "_STREAM_TAIL_DRAIN_TIMEOUT", 1.0)
    client = _client(_done_then_open_tail("Th"))
    stream = client.chat_completion_stream([{"role": "user", "content": "q"}])

    started = time.monotonic()
    first = await asyncio.wait_for(stream.__anext__(), 5)
    assert first == "Th"
    assert time.monotonic() - started < 0.5
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(stream.__anext__(), 5)
    assert client.last_metrics["status"] == "ok"


async def test_tail_drain_after_done_is_outside_total_deadline(monkeypatch):
    """A delivered answer stays a success even when the post-[DONE] tail
    drain outlasts the total deadline (the drain has its own bound)."""
    monkeypatch.setattr(llm_client_module.settings, "stream_total_deadline_seconds", 0.3)
    monkeypatch.setattr(llm_client_module, "_STREAM_TAIL_DRAIN_TIMEOUT", 1.0)
    client = _client(_done_then_open_tail("answer"))

    received: List[str] = []
    await asyncio.wait_for(_drain(client, received), 5)

    assert received == ["answer"]
    assert client.last_metrics["status"] == "ok"


async def test_non_deadline_timeout_error_is_not_reported_as_deadline():
    """Only the total deadline maps to ``deadline_exceeded``; any other
    ``TimeoutError`` from the event source propagates unchanged."""

    async def source() -> AsyncIterator[str]:
        for line in _event({"choices": [{"delta": {"content": "a"}}]}):
            yield line
        raise TimeoutError("socket stalled")

    client = _client(source)
    received: List[str] = []
    with pytest.raises(TimeoutError, match="socket stalled"):
        await _drain(client, received)

    assert received == ["a"]
    assert client.last_metrics.get("status") != "deadline_exceeded"


def test_stream_total_deadline_is_an_env_configurable_setting(monkeypatch):
    from pydantic import ValidationError

    from app.config import Settings

    assert Settings(_env_file=None).stream_total_deadline_seconds == 3600.0
    monkeypatch.setenv("STREAM_TOTAL_DEADLINE_SECONDS", "7200")
    assert Settings(_env_file=None).stream_total_deadline_seconds == 7200.0
    monkeypatch.delenv("STREAM_TOTAL_DEADLINE_SECONDS")
    for bad in (0, -1, 86401):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, stream_total_deadline_seconds=bad)
