"""Handler SQL dispatch must not queue behind sanitizer passes (issue #1215 AC3).

Route handlers run their blocking SQLite work through ``asyncio.to_thread``
(docs/engineering/conventions.md), i.e. on the event loop's DEFAULT executor.
Before #1215 ``LLMClient`` dispatched the sanitizer with ``asyncio.to_thread``
too, so concurrent completions could occupy every default-executor worker
and a handler's SQL dispatch waited in that executor's queue until a pass
finished.

Both probes pin the loop's default executor to ``DEFAULT_WORKERS`` workers
(restored in teardown, the ``test_a05_redis_io_executor_isolation.py``
harness) and start more concurrent ``chat_completion`` calls than that, so a
sanitizer dispatch that used the default executor would hold every worker:

- ``test_sql_dispatch_not_starved_by_held_sanitizer_passes``: every
  sanitizer pass is held open (the patched sanitizer waits on an event). A
  SQL dispatch through ``asyncio.to_thread`` must still complete within
  ``SQL_DISPATCH_BOUND_S``. This is independent of how fast a pass is: it
  holds only when sanitizer passes never occupy the default executor.
- ``test_sql_dispatch_prompt_during_real_adversarial_passes``: real
  sanitizer passes on an unclosed-prefix shape at the client cap (about
  6 s per pass before #1215) with the same saturating concurrency; every SQL
  dispatch sampled while passes are outstanding must meet the same bound.
"""

import asyncio
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import lancedb  # noqa: F401
except ImportError:
    import types

    sys.modules["lancedb"] = types.ModuleType("lancedb")

try:
    import pyarrow  # noqa: F401
except ImportError:
    import types

    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

os.environ.setdefault("ADMIN_SECRET_TOKEN", "test-admin-key")
os.environ.setdefault("USERS_ENABLED", "false")

from app.services.llm_client import LLMClient  # noqa: E402
from app.utils.assistant_sanitizer import sanitize_assistant_content  # noqa: E402

BASE_URL = "http://llm.invalid"
# A SQL dispatch that is not queued finishes in a few ms; 250 ms is the
# issue's documented bound and leaves wide headroom for a slow CI runner
# (GIL contention with running passes costs a few 5 ms switch intervals).
SQL_DISPATCH_BOUND_S = 0.250
DEFAULT_WORKERS = 2
CONCURRENCY = DEFAULT_WORKERS + 2
CLIENT_CAP = 262_144


def _client(content: str) -> LLMClient:
    with patch("app.services.llm_client.assert_url_safe"):
        client = LLMClient(base_url=BASE_URL, model="test-model")
    request = httpx.Request("POST", f"{BASE_URL}/v1/chat/completions")
    response = httpx.Response(
        200,
        request=request,
        json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
    )
    stub = AsyncMock()
    stub.post = AsyncMock(return_value=response)
    client._ensure_started = AsyncMock(return_value=stub)  # noqa: SLF001
    return client


def _completion(content: str) -> "asyncio.Task[str]":
    return asyncio.create_task(
        _client(content).chat_completion([{"role": "user", "content": "q"}])
    )


def _sql_roundtrip() -> int:
    conn = sqlite3.connect(":memory:")
    try:
        return conn.execute("SELECT 1").fetchone()[0]
    finally:
        conn.close()


async def _timed_sql_dispatch(timeout: float) -> float:
    """Seconds a handler-style ``asyncio.to_thread`` SQL call took (inf when
    it did not finish within ``timeout``)."""
    started = time.perf_counter()
    try:
        got = await asyncio.wait_for(asyncio.to_thread(_sql_roundtrip), timeout)
    except asyncio.TimeoutError:
        return float("inf")
    assert got == 1
    return time.perf_counter() - started


class _PinnedDefaultExecutor:
    """Pin the running loop's default executor to a small pool; restore it."""

    async def __aenter__(self):
        self.loop = asyncio.get_running_loop()
        self.previous = getattr(self.loop, "_default_executor", None)
        self.executor = ThreadPoolExecutor(max_workers=DEFAULT_WORKERS)
        self.loop.set_default_executor(self.executor)
        return self

    async def __aexit__(self, *exc):
        self.loop.set_default_executor(self.previous or ThreadPoolExecutor())
        self.executor.shutdown(wait=True)
        return False


async def test_sql_dispatch_not_starved_by_held_sanitizer_passes():
    release = threading.Event()
    entered = []
    entered_lock = threading.Lock()

    def _held_pass(content: str) -> str:
        with entered_lock:
            entered.append(threading.get_ident())
        # Bounded so a regression fails the test instead of hanging it.
        release.wait(timeout=10)
        return sanitize_assistant_content(content)

    raw = "<think>hidden</think>visible"
    async with _PinnedDefaultExecutor():
        with patch(
            "app.services.llm_client.sanitize_assistant_content",
            side_effect=_held_pass,
        ):
            completions = [_completion(raw) for _ in range(CONCURRENCY)]
            try:
                # Let the dispatch take every worker it can: at least one
                # pass is running and the count has stopped changing.
                deadline = time.perf_counter() + 5
                last = -1
                while time.perf_counter() < deadline:
                    await asyncio.sleep(0.05)
                    if entered and len(entered) == last:
                        break
                    last = len(entered)
                held = len(entered)
                assert held, "no sanitizer pass started"
                sql_s = await _timed_sql_dispatch(timeout=5)
            finally:
                release.set()
                results = await asyncio.gather(*completions)

    assert results == ["visible"] * CONCURRENCY
    assert sql_s < SQL_DISPATCH_BOUND_S, (
        f"SQL dispatch waited {sql_s * 1000:.1f} ms behind {held} held "
        f"sanitizer passes (bound {SQL_DISPATCH_BOUND_S * 1000:.0f} ms)"
    )


async def test_sql_dispatch_prompt_during_real_adversarial_passes():
    raw = "<think " * (CLIENT_CAP // len("<think "))
    in_flight = threading.Event()

    def _real_pass(content: str) -> str:
        in_flight.set()
        return sanitize_assistant_content(content)

    async with _PinnedDefaultExecutor():
        with patch(
            "app.services.llm_client.sanitize_assistant_content",
            side_effect=_real_pass,
        ):
            completions = [_completion(raw) for _ in range(CONCURRENCY)]
            samples = []
            try:
                while not in_flight.is_set():
                    await asyncio.sleep(0.001)
                # Sample handler-style SQL dispatches, starting once a pass
                # has begun, for as long as any completion is outstanding.
                while True:
                    samples.append(await _timed_sql_dispatch(timeout=30))
                    if all(task.done() for task in completions):
                        break
                    await asyncio.sleep(0.01)
            finally:
                results = await asyncio.wait_for(
                    asyncio.gather(*completions), timeout=300
                )

    assert results == [raw.strip()] * CONCURRENCY
    sql_s = max(samples)
    assert sql_s < SQL_DISPATCH_BOUND_S, (
        f"SQL dispatch waited {sql_s * 1000:.1f} ms while {CONCURRENCY} "
        f"adversarial sanitizer passes ran (bound {SQL_DISPATCH_BOUND_S * 1000:.0f} ms)"
    )
