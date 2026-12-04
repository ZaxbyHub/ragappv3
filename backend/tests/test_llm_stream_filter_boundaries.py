"""Chunk-boundary independence of the streamed think filter (issue #1247).

The answer text ``LLMClient.chat_completion_stream`` yields must be a pure
function of the concatenated content deltas, not of how the provider split
them into SSE chunks:

- AC1: ``Thinking Process: ... </think>`` + answer in the SAME chunk keeps
  the answer (the open path used to discard the rest of the buffer).
- AC2: an ``_rhs`` identifier inside a ``<think>`` block does not close it
  (``_rhs`` closes only an ``_lhs`` block).
- AC3: a held partial marker (``<``, ``Th``) is flushed at stream end, while
  an unterminated reasoning block still yields nothing.
- AC4: whitespace before, or an attribute split inside, a fragmented
  ``<think`` open no longer bypasses the filter.
- AC5: every corpus entry yields the same output under single-chunk, every
  two-chunk split, and one-character-per-chunk delivery.

The fake transport is the shape of ``tests/test_llm_thinking_suppression.py``:
``aiter_lines`` yields ``data: {"choices":[{"delta":{"content": ...}}]}``
events followed by ``data: [DONE]``.
"""

import json
from typing import Any, Dict, Iterable, List
from unittest.mock import patch

import pytest

from app.services import llm_client as llm_client_module
from app.services.llm_client import LLMClient, LLMError, ReasoningDelta


@pytest.fixture(autouse=True)
def _patch_ssrf():
    with patch("app.services.llm_client.assert_url_safe"):
        yield


class _FakeStreamResponse:
    def __init__(self, lines: Iterable[str]):
        self._lines = list(lines)
        self.headers = {"content-type": "text/event-stream"}

    def raise_for_status(self):
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamCM:
    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, *exc):
        return False


class _FakeHTTP:
    """Streams the content chunks currently set on ``self.chunks``."""

    def __init__(self):
        self.chunks: List[str] = []

    def stream(self, method, url, json=None):
        return _FakeStreamCM(_FakeStreamResponse(_sse_lines(self.chunks)))


def _sse_lines(chunks: List[str]) -> List[str]:
    out: List[str] = []
    for chunk in chunks:
        delta: Dict[str, Any] = {"choices": [{"delta": {"content": chunk}}]}
        out.append(f"data: {json.dumps(delta)}")
        out.append("")
    out.append("data: [DONE]")
    return out


def _client() -> "tuple[LLMClient, _FakeHTTP]":
    client = LLMClient(
        base_url="http://localhost:9999",
        model="stream-filter-boundary-model",
        cb_name="test_stream_filter_boundaries",
    )
    fake = _FakeHTTP()
    client._client = fake
    return client, fake


async def _run(client: LLMClient, fake: _FakeHTTP, chunks: List[str]) -> str:
    fake.chunks = list(chunks)
    out: List[str] = []
    async for piece in client.chat_completion_stream(
        [{"role": "user", "content": "q"}]
    ):
        if isinstance(piece, ReasoningDelta):
            continue
        out.append(piece)
    return "".join(out)


def _deliveries(text: str) -> List[List[str]]:
    """Single chunk, every two-chunk split point, one char per chunk."""
    plans = [[text]]
    plans.extend([text[:i], text[i:]] for i in range(1, len(text)))
    plans.append(list(text))
    return plans


async def test_thinking_process_close_in_same_chunk_keeps_answer():
    client, fake = _client()
    for chunks in (
        ["Thinking Process: reason</think>The answer is 42."],
        ["Thinking Process: reason</think>The ", "answer is 42."],
    ):
        out = await _run(client, fake, chunks)
        assert out == "The answer is 42.", (chunks, out)
        assert "reason" not in out
        assert client.last_metrics["status"] == "ok"


async def test_rhs_identifier_inside_think_block_does_not_close_it():
    client, fake = _client()
    for chunks in (
        [
            "<think>plan",
            " compare lhs and expr_rhs then",
            " SECRET reasoning tail",
            "</think>Answer.",
        ],
        ["<think>", "the var x_rhs holds", " SECRET", "</think>Answer."],
    ):
        out = await _run(client, fake, chunks)
        assert out == "Answer.", (chunks, out)
        assert "SECRET" not in out
        assert "</think>" not in out


async def test_held_partial_marker_is_flushed_at_stream_end():
    client, fake = _client()
    assert await _run(client, fake, ["<"]) == "<"
    assert await _run(client, fake, ["Th"]) == "Th"
    # A held whitespace-prefixed partial is flushed verbatim too.
    assert await _run(client, fake, ["\n<thi"]) == "\n<thi"
    # An unterminated reasoning block is still never leaked.
    assert await _run(client, fake, ["<think>secret never closed"]) == ""
    assert client.last_metrics["status"] == "ok"


async def test_whitespace_or_attribute_split_think_open_is_filtered():
    client, fake = _client()
    out = await _run(client, fake, ["\n<thi", "nk>secret</think>Answer"])
    assert out == "\nAnswer"
    out = await _run(client, fake, ["<think ", 'type="r">secret</think>Answer'])
    assert out == "Answer"


_CORPUS = [
    ("Thinking Process: reason</think>The answer is 42.", "The answer is 42."),
    (
        "<think>plan compare lhs and expr_rhs then SECRET reasoning tail</think>Answer.",
        "Answer.",
    ),
    ("<think>the var x_rhs holds SECRET</think>Answer.", "Answer."),
    ("\n<think>secret</think>Answer", "\nAnswer"),
    ('<think type="r">secret</think>Answer', "Answer"),
    # A second block after a closed one, before any answer text: its
    # ``<think`` must be held when split across chunks.
    ("<think>a</think><think>SECRET</think>Ans", "Ans"),
    ("_lhshidden_rhsvisible", "visible"),
    ("\n_lhshidden_rhsvisible", "\nvisible"),
    (
        "Here is the expr_lhs = 42; result follows.",
        "Here is the expr_lhs = 42; result follows.",
    ),
]


async def test_output_is_independent_of_chunk_boundaries():
    client, fake = _client()
    failures = []
    runs = 0
    for text, expected in _CORPUS:
        for chunks in _deliveries(text):
            runs += 1
            out = await _run(client, fake, chunks)
            if out != expected:
                failures.append((chunks, out, expected))
    # Every corpus entry contributes single + (len-1) splits + per-char runs.
    assert runs == sum(len(text) + 1 for text, _ in _CORPUS)
    assert not failures, failures[:5]


# --- _ThinkStreamFilter unit edges (each swept over every delivery) -------


def _filter_all_deliveries(text: str) -> "set[str]":
    from app.services.llm_client import _ThinkStreamFilter

    outputs = set()
    for chunks in _deliveries(text):
        flt = _ThinkStreamFilter()
        outputs.add("".join(flt.feed(c) for c in chunks) + flt.finish())
    return outputs


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Case variants of the open and close tags.
        ("<THINK>a</Think>X", "X"),
        ('<Think foo="bar">a</THINK>X', "X"),
        # Tags that merely look like <think> are ordinary text.
        ("<thinking>notes</thinking>", "<thinking>notes</thinking>"),
        ("<thinker>x", "<thinker>x"),
        # Bare legacy markers after answer text are content (#227).
        ("ok _lhshidden_rhsclean", "ok _lhshidden_rhsclean"),
        ("Ok. Thinking Process: steps.", "Ok. Thinking Process: steps."),
        # _rhs closes only _lhs; </think> closes only think/process.
        ("Thinking Process: a_rhs b</think>X", "X"),
        ("_lhsa</think>b_rhsX", "X"),
        # Leading whitespace before the prefix marker is kept, the block is not.
        ("\nThinking Process: r</think>A", "\nA"),
        # Unterminated blocks stay suppressed at finish().
        ("Thinking Process: never closed", ""),
        ("_lhsnever closed", ""),
        # Held text that never became a marker is flushed.
        ("  ", "  "),
        ('<think type="r', '<think type="r'),
    ],
)
def test_think_stream_filter_edges_are_chunking_independent(text, expected):
    assert _filter_all_deliveries(text) == {expected}


def test_think_stream_filter_handles_several_blocks_and_mid_content_tag_in_one_chunk():
    # Single-chunk only: once answer text has streamed the filter holds no
    # partial tag (issue #227 content rule, unchanged by #1247), so a
    # mid-content <think> is recognised only when it arrives complete.
    from app.services.llm_client import _ThinkStreamFilter

    flt = _ThinkStreamFilter()
    assert flt.feed("<think>a</think>X<think>b</think>Y") == "XY"
    assert flt.finish() == ""
    flt = _ThinkStreamFilter()
    assert flt.feed("Answer ") == "Answer "
    assert flt.feed("<think>x</think>tail") == "tail"
    assert flt.finish() == ""


def test_long_unclosed_prefix_hold_is_released_as_text():
    """A held prefix that never completes a marker is released once it
    exceeds ``_PREFIX_HOLD_LIMIT``, bounding the per-chunk rescan cost."""
    from app.services.llm_client import _PREFIX_HOLD_LIMIT, _ThinkStreamFilter

    f = _ThinkStreamFilter()
    out = f.feed("<think ")
    assert out == ""
    pieces = [f.feed("ab ") for _ in range(_PREFIX_HOLD_LIMIT)]
    released = "".join(pieces)
    assert released.startswith("<think ab ab")
    assert f.buffer == ""
    # Once released, the response is content: later text streams through.
    assert f.feed("more") == "more"


def test_reasoning_block_buffer_is_trimmed_so_long_blocks_still_close():
    """Reasoning longer than the 1 MB stream guard still closes cleanly:
    the filter trims the held block, so the guard never trips."""
    from app.services.llm_client import _MAX_THINKING_BUFFER, _ThinkStreamFilter

    f = _ThinkStreamFilter()
    assert f.feed("<think>") == ""
    chunk = "r" * 10_000
    for _ in range((_MAX_THINKING_BUFFER * 2) // len(chunk)):
        assert f.feed(chunk) == ""
        assert len(f.buffer) <= _MAX_THINKING_BUFFER // 2 + len(chunk)
    assert f.feed("</think>Answer") == "Answer"


async def test_oversized_reasoning_chunk_trips_buffer_guard():
    client, fake = _client()
    huge = "<think>" + "r" * (llm_client_module._MAX_THINKING_BUFFER + 1)
    with pytest.raises(LLMError, match="buffer overflow"):
        await _run(client, fake, [huge, "</think>Answer"])
