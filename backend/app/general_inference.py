"""Narrow local inference service for the embedded General Chat process."""

import asyncio
import errno
import json
import logging
import os
import re
import socket
import stat
import struct
from contextlib import aclosing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import settings
from app.general_access import resolve_grant
from app.services.admission import AdmissionClass, get_admission_controller
from app.services.llm_client import (
    TRUNCATION_FINISH_REASONS,
    create_instant_client,
    create_thinking_client,
    instant_endpoint_configured,
    no_think_call_kwargs,
    thinking_endpoint_configured,
)
from general_chat.claims import CLAIMS_FORMAT, PUBLIC_CLAIMS_FORMAT

logger = logging.getLogger(__name__)
MAX_REQUEST = 2 * 1024 * 1024
_handlers: set[asyncio.Task] = set()
_active: dict[bytes, int] = {}


@dataclass(frozen=True)
class PrivateSocket:
    server: asyncio.AbstractServer
    socket_identity: tuple[int, int]


def _models() -> list[str]:
    available = []
    if thinking_endpoint_configured():
        available.append("Thinking")
    if instant_endpoint_configured():
        available.append("Instant")
    preferred = settings.default_chat_mode.capitalize()
    return sorted(available, key=lambda name: name != preferred)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _parse(line: bytes) -> dict:
    if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
        raise ValueError("invalid request")
    request = json.loads(line, object_pairs_hook=_object)
    if not isinstance(request, dict):
        raise ValueError("invalid request")
    if request == {"op": "models"}:
        return request
    if set(request) != {"op", "digest", "model", "messages"}:
        raise ValueError("invalid fields")
    if request["op"] not in (
        "plan",
        "auto_plan",
        "verify",
        "answer",
        "claims",
        "public_claims",
    ) or request["model"] not in ("Thinking", "Instant"):
        raise ValueError("invalid operation")
    digest = request["digest"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid digest")
    messages = request["messages"]
    if not isinstance(messages, list) or not 1 <= len(messages) <= 128:
        raise ValueError("invalid messages")
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {"role", "content"}
                or message["role"] not in ("system", "user", "assistant")
                or not isinstance(message["content"], str)):
            raise ValueError("invalid message")
    return request


async def _send(writer, value):
    frame = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
    if len(frame) > 65536:
        raise ValueError("frame too large")
    writer.write(frame)
    async with asyncio.timeout(5):
        await writer.drain()


async def _text(writer, text, digest):
    # 4,000 Unicode characters remain below 64 KiB even when JSON-escaped.
    for offset in range(0, len(text), 4000):
        if resolve_grant(digest) is None:
            raise PermissionError
        await _send(writer, {"text": text[offset:offset + 4000]})


def _peer_allowed(writer) -> bool:
    sock = writer.get_extra_info("socket")
    if hasattr(socket, "SO_PEERCRED") and hasattr(os, "getuid"):
        if sock is None:
            return False
        try:
            _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            return uid == os.getuid()
        except OSError:
            return False
    return True


async def _watch(reader, digest):
    async def disconnected():
        await reader.read(1)

    peer = asyncio.create_task(disconnected())
    try:
        while True:
            if resolve_grant(digest) is None:
                return "unauthorized"
            done, _ = await asyncio.wait({peer}, timeout=0.25)
            if done:
                return "disconnected"
    finally:
        peer.cancel()
        with suppress(asyncio.CancelledError):
            await peer


def _planner_options(client):
    options = no_think_call_kwargs(client)
    enabled = os.getenv("GENERAL_CHAT_PLANNER_ENABLE_THINKING")
    if enabled is not None and enabled.strip():
        value = enabled.strip().lower()
        if value not in ("true", "false", "1", "0"):
            raise ValueError("invalid planner policy")
        if value in ("true", "1"):
            options = {}
        else:
            options.setdefault("chat_template_kwargs", {"enable_thinking": False})
    effort = os.getenv("GENERAL_CHAT_PLANNER_REASONING_EFFORT")
    if effort is not None and effort.strip():
        effort = effort.strip().lower()
        if effort not in ("none", "minimal", "low", "medium", "high"):
            raise ValueError("invalid planner policy")
        options["reasoning_effort"] = effort
    return options


def _report_completion(op, limit, metrics, visible):
    # A provider can put arbitrary text in any field. Never forward raw values.
    reason = metrics.get("finish_reason")
    if not isinstance(reason, str) or reason not in (*TRUNCATION_FINISH_REASONS, "stop", "content_filter", "tool_calls"):
        reason = "unknown"
    log = logger.warning if not visible or reason in TRUNCATION_FINISH_REASONS else logger.info
    status = metrics.get("status")
    if status not in ("ok", "timeout", "invalid_response", "request_error", "http_error",
                      "url_blocked", "provider_policy_denied", "circuit_open", "cancelled"):
        status = "unknown"
    log("General Chat op=%s max_tokens=%d finish_reason=%s visible=%s status=%s",
        op, limit, reason, visible, status)
    return reason


async def _generate(request, writer, digest):
    factory = create_thinking_client if request["model"] == "Thinking" else create_instant_client
    client = factory()
    client.log_provider_error_bodies = False
    client.local_inference_only = True
    try:
        await client.start()
        configured = getattr(client, "max_tokens", None)
        # Reasoning tokens share the answer budget. Leave room for a visible
        # cited answer while respecting smaller limits set in Models.
        op = request["op"]
        limit = 2048 if op in ("plan", "auto_plan", "verify") else 8192
        if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
            limit = min(limit, configured)
        if op in ("plan", "auto_plan", "verify"):
            # Auto owns the one recheck across the entire turn. Start with its
            # complete planning budget so a broker retry cannot multiply calls.
            # Only a standalone Deep preview may retry an invisible completion.
            budget = limit if op == "auto_plan" else min(limit, 600)
            while True:
                metrics = {}
                try:
                    text = await client.chat_completion(
                        request["messages"], temperature=0.2, max_tokens=budget,
                        metrics_sink=metrics, **_planner_options(client),
                    )
                except (Exception, asyncio.CancelledError):
                    _report_completion(op, budget, getattr(client, "last_metrics", None) or {}, False)
                    raise
                visible = bool(text.strip())
                reason = _report_completion(op, budget, metrics, visible)
                if resolve_grant(digest) is None:
                    raise PermissionError
                if op == "verify" or visible or budget == limit or reason not in TRUNCATION_FINISH_REASONS:
                    break
                budget = limit
            if reason in TRUNCATION_FINISH_REASONS:
                if op in ("plan", "auto_plan"):
                    raise _PlanLimitReached("truncated plan")
                raise ValueError(f"truncated {op}")
            await _text(writer, text, digest)
        else:
            visible = False
            stream_kwargs: dict[str, Any] = {"temperature": 0.2, "max_tokens": limit}
            if op == "claims":
                stream_kwargs["response_format"] = CLAIMS_FORMAT
            elif op == "public_claims":
                stream_kwargs["response_format"] = PUBLIC_CLAIMS_FORMAT
            try:
                async with aclosing(client.chat_completion_stream(
                    request["messages"], **stream_kwargs
                )) as stream:
                    async for chunk in stream:
                        if resolve_grant(digest) is None:
                            raise PermissionError
                        if isinstance(chunk, str):
                            visible = visible or bool(chunk.strip())
                            await _text(writer, chunk, digest)
            finally:
                reason = _report_completion(op, limit, getattr(client, "last_metrics", None) or {}, visible)
            if reason == "length":
                if not visible:
                    raise ValueError(f"empty truncated {op}")
                if resolve_grant(digest) is None:
                    raise PermissionError
                await _send(writer, {"finish_reason": "length"})
                return
            if reason in TRUNCATION_FINISH_REASONS or reason in ("content_filter", "tool_calls"):
                raise ValueError(f"truncated {op}")
        if resolve_grant(digest) is None:
            raise PermissionError
        await _send(writer, {"done": True})
    finally:
        await asyncio.wait_for(client.close(), 5)


class _PlanLimitReached(ValueError):
    """Local planning exhausted the configured model's completion budget."""


async def _admitted_generation(request, writer, digest):
    # Share capacity with ordinary chat. A queued request can outlive its
    # grant or its selected mode, so check both again before calling the model.
    lane = AdmissionClass.INSTANT if request["model"] == "Instant" else AdmissionClass.CHAT
    async with get_admission_controller().admit(lane):
        if resolve_grant(digest) is None:
            raise PermissionError
        if request["model"] not in _models():
            raise ValueError("mode unavailable")
        await _generate(request, writer, digest)


async def handle_inference(reader, writer):
    task = asyncio.current_task()
    if len(_handlers) >= 32:
        writer.close()
        return
    _handlers.add(task)
    digest = None
    reserved = False
    try:
        if not _peer_allowed(writer):
            return
        line = await asyncio.wait_for(reader.readline(), 5)
        request = _parse(line)
        if request["op"] == "models":
            await _send(writer, {"models": _models()})
            return
        digest = bytes.fromhex(request["digest"])
        if resolve_grant(digest) is None:
            await _send(writer, {"error": "unauthorized"})
            return
        if request["model"] not in _models() or sum(_active.values()) >= 16 or _active.get(digest, 0) >= 2:
            await _send(writer, {"error": "unavailable"})
            return
        _active[digest] = _active.get(digest, 0) + 1
        reserved = True
        generation = asyncio.create_task(_admitted_generation(request, writer, digest))
        watch = asyncio.create_task(_watch(reader, digest))
        try:
            done, _ = await asyncio.wait({generation, watch}, timeout=300, return_when=asyncio.FIRST_COMPLETED)
            if watch in done:
                generation.cancel()
                await asyncio.gather(generation, return_exceptions=True)
                if watch.result() == "unauthorized":
                    await _send(writer, {"error": "unauthorized"})
            elif generation in done:
                await generation
            else:
                await _send(writer, {"error": "unavailable"})
        finally:
            for child in (generation, watch):
                child.cancel()
            await asyncio.gather(generation, watch, return_exceptions=True)
    except Exception as exc:
        with suppress(Exception):
            # Provider PermissionError is not proof of revocation. Conversely,
            # provider cleanup can mask an earlier failed grant check.
            revoked = digest is not None and resolve_grant(digest) is None
            failure = "plan_limit" if isinstance(exc, _PlanLimitReached) else "unavailable"
            await _send(writer, {"error": "unauthorized" if revoked else failure})
    finally:
        if reserved:
            _active[digest] -= 1
            if not _active[digest]:
                del _active[digest]
        _handlers.discard(task)
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


async def start_inference(path: Path):
    return await start_private_socket(path, handle_inference, MAX_REQUEST + 1)


async def start_private_socket(path: Path, handler, limit: int):
    # Recover an owned, demonstrably dead socket after an unclean stop. A live
    # listener or any non-socket pathname is never replaced.
    if os.path.lexists(path):
        previous = path.lstat()
        if (not stat.S_ISSOCK(previous.st_mode) or not hasattr(os, "getuid")
                or previous.st_uid != os.getuid()):
            raise FileExistsError(path)
        try:
            _, probe = await asyncio.wait_for(asyncio.open_unix_connection(path), 1)
        except OSError as exc:
            if exc.errno != errno.ECONNREFUSED:
                raise
            current = path.lstat()
            if (current.st_dev, current.st_ino) != (previous.st_dev, previous.st_ino):
                raise FileExistsError(path)
            path.unlink()
        else:
            probe.close()
            await probe.wait_closed()
            raise FileExistsError(path)
    server = await asyncio.start_unix_server(handler, path=path, limit=limit)
    identity = path.stat()
    private_socket = PrivateSocket(server, (identity.st_dev, identity.st_ino))
    try:
        os.chmod(path, 0o600)
    except OSError:
        server.close()
        await server.wait_closed()
        try:
            current = path.lstat()
            if (current.st_dev, current.st_ino) == private_socket.socket_identity:
                path.unlink()
        except FileNotFoundError:
            pass
        raise
    return private_socket


async def stop_inference(private_socket: PrivateSocket, path: Path):
    private_socket.server.close()
    tasks = list(_handlers)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await stop_private_socket(private_socket, path)


async def stop_private_socket(private_socket: PrivateSocket, path: Path):
    private_socket.server.close()
    await private_socket.server.wait_closed()
    try:
        identity = path.lstat()
        if (identity.st_dev, identity.st_ino) == private_socket.socket_identity:
            path.unlink()
    except FileNotFoundError:
        pass
