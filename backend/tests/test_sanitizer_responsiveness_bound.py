"""Event-loop responsiveness bound for the off-loop sanitizer (issue #1215 AC1).

``LLMClient.chat_completion`` sanitizes the provider content on a worker
thread (#1209), but CPython's ``re`` engine holds the GIL for a whole
``finditer`` step or ``sub`` pass. A pattern that is quadratic on some input
therefore freezes the event loop for the entire pass even though it runs
off-loop. Before #1215 the ``<think\\b[^>]*>`` / ``<answer\\b[^>]*>`` scans
rescanned to the end of the text from every unclosed ``<think`` / ``<answer``
prefix (``'<think ' * N`` took about 6 s at 262,144 characters on Python
3.11, all of it in one GIL-held call).

LLMClient does not cap the provider body, so no input size makes the bound
hold by itself; it holds because every pass is now linear in the input. The
cases use 262,144 characters (chat.py's assistant write-route cap at default
settings) as a representative large size, plus one 2 MB case. A reviewer's
off-loop probe on PR #1290 at 20 MB kept heartbeat gaps at 108-178 ms.

Each case below runs the PRODUCTION dispatch (``chat_completion`` with a
stubbed provider response) on one adversarial input while a 5 ms heartbeat
coroutine runs on the loop, and asserts:

- the loop's longest silence while the sanitizer is in flight stays under
  ``MAX_HEARTBEAT_GAP_S`` (250 ms). Measured after the fix on a 4-core
  Python 3.11 container: at most about 20 ms (the 2 MB shape; the
  262,144-character shapes stay near the 5 ms tick), and at most about 35 ms with
  four CPU-burning processes and coverage tracing running alongside, so the
  bound leaves wide headroom for a loaded CI runner. Before the fix the
  unclosed-prefix shapes froze the loop for 5-6 s each;
- the sanitizer pass itself finishes within ``MAX_PASS_WALL_S`` (3 s;
  measured after the fix: about 0.1 s or less per shape, about 0.3 s under
  the same load and coverage);
- the sanitizer ran on a worker thread and its output matches the expected
  pre-change output for the shape (content is unchanged by the hardening).
"""

import asyncio
import os
import sys
import threading
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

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
HEARTBEAT_S = 0.005
MAX_HEARTBEAT_GAP_S = 0.250
MAX_PASS_WALL_S = 3.0
# A representative large answer size, not a limit: LLMClient imposes no cap
# on provider bodies. 262,144 is chat.py's ``_effective_assistant_cap()`` at
# default settings (``thinking_max_tokens`` 32768 x 8 chars per token), the
# bound the durable chat write routes apply to assistant content.
REPRESENTATIVE_SIZE = 262_144


def _repeat_to_size(unit: str) -> str:
    return unit * (REPRESENTATIVE_SIZE // len(unit))


# (id, raw content, expected sanitized output)
CASES = [
    (
        # The shape named in the issue: many unmatched openers, a 2M tail.
        "think_openers_2m_tail",
        "<think>" * 20000 + "x" * 2_000_000,
        "",
    ),
    # Unclosed tag prefixes with no ``>`` anywhere: quadratic before #1215.
    ("think_space_prefixes", _repeat_to_size("<think "), None),
    ("think_lt_prefixes", _repeat_to_size("<think<"), None),
    ("answer_space_prefixes", _repeat_to_size("<answer "), None),
    ("answer_lt_prefixes", _repeat_to_size("<answer<"), None),
    # Blank lines: a long Python-level line walk, never one long GIL hold.
    ("blank_lines", "\n\n" * (REPRESENTATIVE_SIZE // 2), ""),
    # Linear-but-heavy block shapes from the #1268 review measurements.
    ("unclosed_think_openers", _repeat_to_size("<think>x "), ""),
    ("think_list_markers", "<think>\n" + "- " * (REPRESENTATIVE_SIZE // 2), ""),
]


def _client() -> LLMClient:
    with patch("app.services.llm_client.assert_url_safe"):
        return LLMClient(base_url=BASE_URL, model="test-model")


def _response(content: str) -> httpx.Response:
    request = httpx.Request("POST", f"{BASE_URL}/v1/chat/completions")
    return httpx.Response(
        200,
        request=request,
        json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
    )


async def _heartbeat(beats, stop: asyncio.Event) -> None:
    while not stop.is_set():
        beats.append(time.perf_counter())
        await asyncio.sleep(HEARTBEAT_S)
    beats.append(time.perf_counter())


def _gap_during(beats, start: float, end: float) -> float:
    """Longest interval between consecutive beats that overlaps [start, end].

    That interval is exactly how long the loop could not run a callback
    while the sanitizer was in flight.
    """
    worst = 0.0
    for prev, nxt in zip(beats, beats[1:]):
        if nxt >= start and prev <= end:
            worst = max(worst, nxt - prev)
    return worst


@pytest.mark.parametrize(
    "raw,expected",
    [pytest.param(raw, expected, id=name) for name, raw, expected in CASES],
)
async def test_heartbeat_stays_live_during_adversarial_sanitize(raw, expected):
    if expected is None:
        # Unclosed prefixes carry no complete marker: the text is returned
        # as-is (trimmed). Pinned on small inputs by the corpus in
        # test_sanitizer_characterization.py; restated here at full size.
        expected = raw.strip()
    client = _client()
    stub = AsyncMock()
    stub.post = AsyncMock(return_value=_response(raw))
    client._ensure_started = AsyncMock(return_value=stub)  # noqa: SLF001

    loop_tid = threading.get_ident()
    spans = []

    def _timed(content: str) -> str:
        started = time.perf_counter()
        try:
            return sanitize_assistant_content(content)
        finally:
            spans.append((threading.get_ident(), started, time.perf_counter()))

    beats = []
    stop = asyncio.Event()
    beat_task = asyncio.create_task(_heartbeat(beats, stop))
    await asyncio.sleep(HEARTBEAT_S * 4)  # the heartbeat is running first
    try:
        with patch(
            "app.services.llm_client.sanitize_assistant_content", side_effect=_timed
        ):
            result = await client.chat_completion([{"role": "user", "content": "q"}])
        await asyncio.sleep(HEARTBEAT_S * 4)  # a beat after the pass ends
    finally:
        stop.set()
        await beat_task

    assert len(spans) == 1, spans
    tid, started, finished = spans[0]
    assert tid != loop_tid, "the sanitizer ran on the event-loop thread"
    assert beats[0] < started and beats[-1] > finished, "heartbeat did not span the pass"
    wall = finished - started
    gap = _gap_during(beats, started, finished)
    assert gap < MAX_HEARTBEAT_GAP_S, (
        f"event loop silent for {gap * 1000:.1f} ms during a {wall * 1000:.1f} ms "
        f"sanitizer pass (bound {MAX_HEARTBEAT_GAP_S * 1000:.0f} ms)"
    )
    assert wall < MAX_PASS_WALL_S, (
        f"sanitizer pass took {wall:.2f} s (cap {MAX_PASS_WALL_S:.1f} s)"
    )
    assert result == expected
