"""Issue #687 AC7 checks observed queue depth on the non-durable chat stream.

The stream samples depth before entering admission. Queue the first
request before starting the second so the second samples a real waiter.
"""

import asyncio
from typing import Any, Dict, List
from unittest.mock import MagicMock

from app.api.routes import chat as chat_module
from app.services.admission import (
    AdmissionClass,
    AdmissionController,
    MemoryAdmissionStore,
)

CHAT = AdmissionClass.CHAT


class _RecordingTelemetry:
    """Stands in for get_telemetry(): captures record_queue_wait kwargs."""

    def __init__(self) -> None:
        self.queue_waits: List[Dict[str, Any]] = []

    def record_queue_wait(self, admission_class, wait_seconds, depth=0):
        self.queue_waits.append(
            {
                "admission_class": str(admission_class),
                "wait_seconds": float(wait_seconds),
                "depth": int(depth),
            }
        )

    # Other telemetry surfaces the stream path touches.
    def record_chat_turn(self, turn_id: str) -> None:
        return None

    def record_first_useful_content(self, turn_id: str, seconds: float) -> None:
        return None


def _stub_engine():
    engine = MagicMock()

    def _query(*args, **kwargs):
        async def _gen():
            yield {"type": "content", "content": "ok"}
            yield {"type": "done", "sources": [], "memories_used": []}

        return _gen()

    engine.query = _query
    engine.llm_client = None
    return engine


async def test_chat_admission_records_real_queue_depth(monkeypatch):
    """AC7: a chat stream admitted after queueing behind another waiter must
    record the observed queue depth with the chat queue-wait metric, not a
    constant 0.

    Both requests queue while a lease holds the sole chat slot. Once the
    lease releases, each request records the depth sampled on arrival.
    """
    ctrl = AdmissionController(
        budgets={"chat": 1},
        class_budgets={CHAT: "chat"},
        store=MemoryAdmissionStore(),
        queue_max_size=8,
    )
    recorder = _RecordingTelemetry()
    monkeypatch.setattr(chat_module, "get_admission_controller", lambda: ctrl)
    monkeypatch.setattr(chat_module, "get_telemetry", lambda: recorder)

    engine = _stub_engine()

    async def consume(tag: str) -> List[str]:
        response = chat_module.stream_chat_response(f"question-{tag}", [], engine)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return chunks

    async def wait_until_queued(depth: int) -> None:
        async with asyncio.timeout(10):
            while await ctrl.queue_depth(CHAT) < depth:
                await asyncio.sleep(0)

    requests = []
    try:
        async with ctrl.admit(CHAT):
            requests.append(asyncio.create_task(consume("one")))
            await wait_until_queued(1)
            requests.append(asyncio.create_task(consume("two")))
            await wait_until_queued(2)
            assert recorder.queue_waits == [], "harness: nobody admitted while held"
        await asyncio.wait_for(asyncio.gather(*requests), timeout=10.0)
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)

    depths = [call["depth"] for call in recorder.queue_waits]
    assert depths, "harness: no chat queue-wait records captured"
    assert max(depths) >= 1
