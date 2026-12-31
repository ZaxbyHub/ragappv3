"""Bounded client for an operator-provisioned, isolated guest supervisor.

This module never executes project content and does not provision guests.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import stat
import struct
from pathlib import Path
from typing import Any

SOCKET = "/app/general-runner/runner.sock"
PEER_FILE = Path("/etc/meridian/general-runner-peer.json")
MAX_REQUEST = 29 * 1024 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
IDENTIFIER = re.compile(r"^[a-zA-Z0-9_.-]{1,100}$")


class RunnerUnavailable(Exception):
    """The supervisor is missing, unavailable, or returned an invalid message."""


class RunnerNotStarted(RunnerUnavailable):
    """The supervisor explicitly refused a start before creating a job."""


class RunnerBusy(RunnerNotStarted):
    """Another run holds the execution slot."""


def _response_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate supervisor response key")
        result[key] = value
    return result


def _trusted_socket(info: os.stat_result) -> bool:
    if not stat.S_ISSOCK(info.st_mode) or info.st_mode & 0o002:
        return False
    try:
        identity = PEER_FILE.lstat()
    except FileNotFoundError:
        return info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o020
    # A separate, non-root supervisor can grant the controller's dedicated
    # group access. Only the operator may configure the peer, and the socket
    # directory itself must not be writable by that group.
    if (not stat.S_ISREG(identity.st_mode) or identity.st_uid != 0
            or identity.st_mode & 0o022 or not 0 < identity.st_size <= 256):
        return False
    with PEER_FILE.open("rb") as file:
        binding = json.loads(file.read(257))
    if not isinstance(binding, dict) or set(binding) != {"uid", "gid"}:
        return False
    if any(type(value) is not int or not 0 < value < 2**32 - 1 for value in binding.values()):
        return False
    parent = os.lstat(Path(SOCKET).parent)
    return (
        (info.st_uid, info.st_gid) == (binding["uid"], binding["gid"])
        and stat.S_ISDIR(parent.st_mode) and parent.st_uid in (0, info.st_uid)
        and not parent.st_mode & 0o022
    )


async def call(operation: str, **fields: Any) -> Any:
    try:
        info = os.lstat(SOCKET)
        if not _trusted_socket(info):
            raise RunnerUnavailable("untrusted supervisor socket")
        payload = json.dumps({"version": 1, "operation": operation, **fields},
                             separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
        if len(payload) > MAX_REQUEST:
            raise RunnerUnavailable("snapshot exceeds runner limit")

        async def exchange() -> Any:
            reader, writer = await asyncio.open_unix_connection(SOCKET, limit=MAX_RESPONSE + 1)
            try:
                peer = writer.get_extra_info("socket")
                if peer is None or not hasattr(socket, "SO_PEERCRED"):
                    raise RunnerUnavailable("supervisor peer cannot be verified")
                _pid, uid, _gid = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != info.st_uid:
                    raise RunnerUnavailable("untrusted supervisor peer")
                writer.write(payload)
                await writer.drain()
                raw = await reader.readline()
                if not raw.endswith(b"\n") or len(raw) > MAX_RESPONSE:
                    raise RunnerUnavailable("invalid supervisor response")
                response = json.loads(raw, object_pairs_hook=_response_object)
                if (not isinstance(response, dict) or type(response.get("version")) is not int
                        or response["version"] != 1):
                    raise RunnerUnavailable("invalid supervisor protocol")
                if (operation == "start" and response.get("ok") is False
                        and response.get("no_launch") is True
                        and set(response) == {"version", "ok", "error", "no_launch"}):
                    if response["error"] == "busy":
                        raise RunnerBusy("supervisor busy")
                    if response["error"] == "not_admitted":
                        raise RunnerNotStarted("supervisor refused start before launch")
                if response.get("ok") is not True or set(response) != {"version", "ok", "result"}:
                    raise RunnerUnavailable("supervisor rejected request")
                return response.get("result")
            finally:
                writer.close()
                await writer.wait_closed()

        return await asyncio.wait_for(exchange(), timeout=5)
    except (OSError, ValueError, TypeError, RecursionError, asyncio.TimeoutError, asyncio.LimitOverrunError) as exc:
        raise RunnerUnavailable("supervisor unavailable") from exc


async def profiles() -> list[dict[str, Any]]:
    result = await call("profiles")
    if not isinstance(result, list) or len(result) > 32:
        raise RunnerUnavailable("invalid profiles")
    profiles = []
    seen: set[str] = set()
    for item in result:
        if not isinstance(item, dict) or item.get("qualified") is not True:
            continue
        name = item.get("id")
        checks = item.get("required_checks")
        if (not isinstance(name, str) or not IDENTIFIER.fullmatch(name) or name in seen
                or not isinstance(checks, list) or not checks or len(checks) > 500
                or any(not isinstance(check, str) or not IDENTIFIER.fullmatch(check) for check in checks)
                or len(set(checks)) != len(checks)):
            raise RunnerUnavailable("invalid profile")
        for field in ("label", "platform", "image", "fixture", "dependencies"):
            if not isinstance(item.get(field), str) or not 0 < len(item[field]) <= 200:
                raise RunnerUnavailable("invalid profile metadata")
        seen.add(name)
        profiles.append({key: item[key] for key in ("id", "label", "platform", "image", "fixture", "dependencies", "required_checks")})
    return profiles
