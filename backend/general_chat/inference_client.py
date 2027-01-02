"""Bounded client for Meridian's private embedded inference socket."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from .config import settings

_MAX_REQUEST_BYTES = 2 * 1024 * 1024
_MAX_FRAME_BYTES = 64 * 1024
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_RESPONSE_TEXT_CHARS = 200_000
_MODEL_TIMEOUT = 2
_PLAN_TIMEOUT = 90
# Match the parent generation deadline, including admission and reasoning.
# Keep a small margin for the parent's terminal frame and socket cleanup.
_ANSWER_TIMEOUT = 305
_MODELS = {"Thinking", "Instant"}
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_ROLES = {"system", "user", "assistant"}


class InferenceUnavailable(ValueError):
    """The private inference service could not complete the request."""


class PlanLimitReached(InferenceUnavailable):
    """The planner used its completion budget without producing a complete plan."""


class InferenceUnauthorized(ValueError):
    """The private inference service rejected the grant digest."""


class InferenceLength(ValueError):
    """An answer segment reached its output limit."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


def _encode_request(payload: dict[str, Any]) -> bytes:
    try:
        line = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8") + b"\n"
    except (TypeError, ValueError, UnicodeError) as exc:
        raise InferenceUnavailable from exc
    if len(line) > _MAX_REQUEST_BYTES:
        raise InferenceUnavailable
    return line


def _validate_model_request(
    *, op: str, digest: str, model: str, messages: list[dict[str, str]]
) -> dict[str, Any]:
    if (
        op not in {"plan", "auto_plan", "verify", "answer", "claims", "public_claims"}
        or not isinstance(model, str)
        or model not in _MODELS
    ):
        raise InferenceUnavailable
    if not isinstance(digest, str) or _DIGEST_RE.fullmatch(digest) is None:
        raise InferenceUnavailable
    if not isinstance(messages, list) or not 1 <= len(messages) <= 128:
        raise InferenceUnavailable
    for message in messages:
        if (
            not isinstance(message, dict)
            or set(message) != {"role", "content"}
            or not isinstance(message["role"], str)
            or message["role"] not in _ROLES
            or not isinstance(message["content"], str)
        ):
            raise InferenceUnavailable
    return {"op": op, "digest": digest, "model": model, "messages": messages}


async def _open() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_unix_connection(
        str(settings.grant_dir / "inference.sock"), limit=_MAX_FRAME_BYTES
    )


async def _read_line(reader: asyncio.StreamReader) -> bytes:
    try:
        line = await reader.readline()
    except (ValueError, asyncio.LimitOverrunError) as exc:
        raise InferenceUnavailable from exc
    if not line or len(line) > _MAX_FRAME_BYTES or not line.endswith(b"\n"):
        raise InferenceUnavailable
    return line


def _decode_frame(line: bytes) -> dict[str, Any]:
    try:
        value = json.loads(line, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError, TypeError) as exc:
        raise InferenceUnavailable from exc
    if not isinstance(value, dict):
        raise InferenceUnavailable
    if set(value) == {"error"}:
        if value["error"] == "unauthorized":
            raise InferenceUnauthorized
        if value["error"] == "plan_limit":
            raise PlanLimitReached
        if value["error"] == "unavailable":
            raise InferenceUnavailable
        raise InferenceUnavailable
    return value


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        async with asyncio.timeout(1):
            await writer.wait_closed()
    except (ConnectionError, OSError, RuntimeError, TimeoutError):
        pass


async def list_embedded_models() -> list[str]:
    """Return the provider-configured logical aliases in server priority order."""
    try:
        async with asyncio.timeout(_MODEL_TIMEOUT):
            reader, writer = await _open()
            try:
                writer.write(_encode_request({"op": "models"}))
                await writer.drain()
                frame = _decode_frame(await _read_line(reader))
                if set(frame) != {"models"}:
                    raise InferenceUnavailable
                models = frame["models"]
                if (
                    not isinstance(models, list)
                    or len(models) > len(_MODELS)
                    or any(not isinstance(item, str) or item not in _MODELS for item in models)
                    or len(set(models)) != len(models)
                ):
                    raise InferenceUnavailable
                return models
            finally:
                await _close(writer)
    except InferenceUnauthorized:
        raise
    except InferenceUnavailable:
        raise
    except (OSError, TimeoutError, ValueError, TypeError, UnicodeError) as exc:
        raise InferenceUnavailable from exc


async def _text_frames(
    payload: dict[str, Any], *, timeout: int
) -> AsyncIterator[str]:
    timer: asyncio.TimerHandle | None = None
    writer: asyncio.StreamWriter | None = None
    try:
        deadline = asyncio.get_running_loop().time() + timeout
        # Await I/O in the consumer task. A child task completing at the
        # same instant as cancellation can lose that cancellation on 3.11.
        async with asyncio.timeout_at(deadline):
            reader, writer = await _open()
            timer = asyncio.get_running_loop().call_at(deadline, writer.close)
            writer.write(_encode_request(payload))
            await writer.drain()
        response_bytes = 0
        response_chars = 0
        while True:
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                line = await _read_line(reader)
            response_bytes += len(line)
            if response_bytes > _MAX_RESPONSE_BYTES:
                raise InferenceUnavailable
            frame = _decode_frame(line)
            if set(frame) == {"text"} and isinstance(frame["text"], str):
                text = frame["text"]
                try:
                    text.encode("utf-8")
                except UnicodeError as exc:
                    raise InferenceUnavailable from exc
                response_chars += len(text)
                if response_chars > _MAX_RESPONSE_TEXT_CHARS:
                    raise InferenceUnavailable
                if text:
                    yield text
                continue
            if (
                set(frame) == {"done"}
                and type(frame["done"]) is bool
                and frame["done"] is True
            ):
                return
            if frame == {"finish_reason": "length"} and payload["op"] in {
                "answer", "claims", "public_claims"
            }:
                raise InferenceLength
            raise InferenceUnavailable
    except (OSError, TimeoutError, ValueError, TypeError, UnicodeError) as exc:
        if isinstance(exc, (InferenceUnavailable, InferenceUnauthorized, InferenceLength)):
            raise
        raise InferenceUnavailable from exc
    finally:
        if timer is not None:
            timer.cancel()
        if writer is not None:
            await _close(writer)


async def embedded_plan(
    *, digest: str, model: str, messages: list[dict[str, str]], verify: bool = False,
    automatic: bool = False,
) -> str:
    payload = _validate_model_request(
        op="verify" if verify else ("auto_plan" if automatic else "plan"),
        digest=digest, model=model, messages=messages,
    )
    pieces: list[str] = []
    async with aclosing(_text_frames(payload, timeout=_PLAN_TIMEOUT)) as frames:
        async for text in frames:
            pieces.append(text)
    result = "".join(pieces)
    if not result.strip():
        raise InferenceUnavailable
    return result


async def stream_embedded_answer(
    *,
    digest: str,
    model: str,
    messages: list[dict[str, str]],
    structured: bool = False,
    allow_local: bool = False,
) -> AsyncIterator[str]:
    if type(structured) is not bool or type(allow_local) is not bool:
        raise InferenceUnavailable
    payload = _validate_model_request(
        op=("claims" if allow_local else "public_claims") if structured else "answer",
        digest=digest,
        model=model,
        messages=messages,
    )
    async with aclosing(_text_frames(payload, timeout=_ANSWER_TIMEOUT)) as frames:
        async for text in frames:
            yield text
