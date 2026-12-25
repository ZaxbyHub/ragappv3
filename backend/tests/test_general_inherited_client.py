"""The embedded General Chat client speaks only the private socket protocol."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from general_chat import inference_client


class _Writer:
    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.closed = False
        self.sent = asyncio.Event()

    def write(self, value: bytes) -> None:
        self.frames.append(value)
        self.sent.set()

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def _reader(*values: dict) -> asyncio.StreamReader:
    result = asyncio.StreamReader(limit=64 * 1024)
    for value in values:
        result.feed_data(
            json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
        )
    result.feed_eof()
    return result


def _payload(writer: _Writer) -> dict:
    line = b"".join(writer.frames)
    assert line.endswith(b"\n")
    assert line.count(b"\n") == 1
    return json.loads(line)


class TestEmbeddedInferenceClient(unittest.IsolatedAsyncioTestCase):
    async def test_models_use_the_inference_socket_and_keep_server_priority(self):
        writer = _Writer()
        connector = AsyncMock(return_value=(_reader({"models": ["Instant", "Thinking"]}), writer))

        with patch.object(inference_client.asyncio, "open_unix_connection", connector, create=True):
            models = await inference_client.list_embedded_models()

        self.assertEqual(models, ["Instant", "Thinking"])
        self.assertEqual(_payload(writer), {"op": "models"})
        self.assertEqual(
            connector.await_args.args[0],
            str(inference_client.settings.grant_dir / "inference.sock"),
        )
        self.assertTrue(writer.closed)

    async def test_plan_collects_text_frames_with_only_protocol_fields(self):
        writer = _Writer()
        connector = AsyncMock(
            return_value=(
                _reader(
                    {"text": "Research: yes\n"},
                    {"text": "- public query\n"},
                    {"done": True},
                ),
                writer,
            )
        )
        messages = [{"role": "system", "content": "plan"}, {"role": "user", "content": "question"}]

        with patch.object(inference_client.asyncio, "open_unix_connection", connector, create=True):
            plan = await inference_client.embedded_plan(
                digest="a" * 64, model="Thinking", messages=messages
            )

        self.assertEqual(plan, "Research: yes\n- public query\n")
        self.assertEqual(
            _payload(writer),
            {
                "op": "plan",
                "digest": "a" * 64,
                "model": "Thinking",
                "messages": messages,
            },
        )
        self.assertTrue(writer.closed)

    async def test_answer_yields_frames_and_closes_after_done(self):
        writer = _Writer()
        connector = AsyncMock(
            return_value=(_reader({"text": "visible "}, {"text": "answer"}, {"done": True}), writer)
        )

        with patch.object(inference_client.asyncio, "open_unix_connection", connector, create=True):
            answer = [
                text
                async for text in inference_client.stream_embedded_answer(
                    digest="b" * 64,
                    model="Instant",
                    messages=[{"role": "user", "content": "question"}],
                )
            ]

        self.assertEqual(answer, ["visible ", "answer"])
        self.assertEqual(_payload(writer)["op"], "answer")
        self.assertEqual(_payload(writer)["digest"], "b" * 64)
        self.assertTrue(writer.closed)

    async def test_structured_answer_uses_public_claims_without_extra_fields(self):
        writer = _Writer()
        connector = AsyncMock(
            return_value=(_reader({"text": '{"claims":[]}'}, {"done": True}), writer)
        )
        messages = [{"role": "user", "content": "question"}]

        with patch.object(inference_client.asyncio, "open_unix_connection", connector, create=True):
            claims = [
                text
                async for text in inference_client.stream_embedded_answer(
                    digest="d" * 64,
                    model="Instant",
                    messages=messages,
                    structured=True,
                )
            ]

        self.assertEqual(claims, ['{"claims":[]}'])
        self.assertEqual(
            _payload(writer),
            {
                "op": "public_claims",
                "digest": "d" * 64,
                "model": "Instant",
                "messages": messages,
            },
        )
        self.assertTrue(writer.closed)

    async def test_structured_answer_allows_local_claims_when_requested(self):
        writer = _Writer()
        connector = AsyncMock(
            return_value=(_reader({"text": '{"claims":[]}'}, {"done": True}), writer)
        )
        messages = [{"role": "user", "content": "question"}]

        with patch.object(inference_client.asyncio, "open_unix_connection", connector, create=True):
            claims = [
                text
                async for text in inference_client.stream_embedded_answer(
                    digest="d" * 64,
                    model="Instant",
                    messages=messages,
                    structured=True,
                    allow_local=True,
                )
            ]

        self.assertEqual(claims, ['{"claims":[]}'])
        self.assertEqual(_payload(writer)["op"], "claims")
        self.assertTrue(writer.closed)

    async def test_rejects_unauthorized_and_incomplete_responses(self):
        unauthorized_writer = _Writer()
        unauthorized = AsyncMock(
            return_value=(_reader({"error": "unauthorized"}), unauthorized_writer)
        )
        with patch.object(inference_client.asyncio, "open_unix_connection", unauthorized, create=True):
            with self.assertRaises(inference_client.InferenceUnauthorized):
                await inference_client.embedded_plan(
                    digest="c" * 64,
                    model="Thinking",
                    messages=[{"role": "user", "content": "question"}],
                )
        self.assertTrue(unauthorized_writer.closed)

        incomplete_writer = _Writer()
        incomplete = AsyncMock(return_value=(_reader({"text": "partial"}), incomplete_writer))
        with patch.object(inference_client.asyncio, "open_unix_connection", incomplete, create=True):
            with self.assertRaises(inference_client.InferenceUnavailable):
                await inference_client.embedded_plan(
                    digest="c" * 64,
                    model="Thinking",
                    messages=[{"role": "user", "content": "question"}],
                )
        self.assertTrue(incomplete_writer.closed)

    async def test_rejects_invalid_requests_before_connecting(self):
        connector = AsyncMock()
        with patch.object(inference_client.asyncio, "open_unix_connection", connector, create=True):
            with self.assertRaises(inference_client.InferenceUnavailable):
                await inference_client.embedded_plan(
                    digest="not-a-digest",
                    model="Thinking",
                    messages=[{"role": "user", "content": "question"}],
                )
            with self.assertRaises(inference_client.InferenceUnavailable):
                await inference_client.embedded_plan(
                    digest="d" * 64,
                    model="Thinking",
                    messages=[{"role": "tool", "content": "not allowed"}],
                )
        connector.assert_not_awaited()

    async def test_cancellation_closes_the_socket(self):
        writer = _Writer()
        connector = AsyncMock(return_value=(asyncio.StreamReader(), writer))

        with patch.object(inference_client.asyncio, "open_unix_connection", connector, create=True):
            stream = inference_client.stream_embedded_answer(
                digest="e" * 64,
                model="Instant",
                messages=[{"role": "user", "content": "question"}],
            )
            waiting = asyncio.create_task(anext(stream))
            await asyncio.wait_for(writer.sent.wait(), timeout=2)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, timeout=2)
            await stream.aclose()

        self.assertTrue(writer.closed)


if __name__ == "__main__":
    unittest.main()
