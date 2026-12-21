"""Live, single-worker grant directory for the isolated chat frontend."""
import asyncio
import hashlib
import json
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

_grants: dict[bytes, tuple[str, float, str]] = {}
_lock = threading.Lock()
_generation = 0


def generation() -> int:
    with _lock:
        return _generation


def approved_endpoint(url: str) -> bool:
    if not url or len(url) > 512 or not url.isascii() or any(
        ch in url for ch in ("@", "?", "#", "\\", "%")
    ) or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return bool(
        parts.scheme in {"https", "http"} and parts.hostname and port != 0
        and url in os.getenv("GENERAL_CHAT_MCP_ENDPOINTS", "").split(",")
    )


def grant_file() -> Path | None:
    folder = Path(os.getenv("GENERAL_CHAT_GRANTS", ""))
    if folder.is_absolute() and folder.is_dir():
        return folder / "grants.sock"
    return None


def launch_origin() -> str:
    origin = os.getenv("GENERAL_CHAT_ORIGIN", "")
    parts = urlsplit(origin)
    if (parts.scheme != "https" or not parts.hostname or "@" in origin
            or origin != f"https://{parts.netloc}" or "\\" in origin):
        return ""
    return origin


def issue(user_id: int, endpoint: str, expected_generation: int) -> str | None:
    token = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _lock:
        if _generation != expected_generation:
            return None
        for key, (_, expiry, _) in list(_grants.items()):
            if expiry <= now:
                del _grants[key]
        owned = [k for k, v in _grants.items() if v[0] == str(user_id)]
        for key in owned[:-7]:
            del _grants[key]
        _grants[hashlib.sha256(token.encode()).digest()] = (str(user_id), now + 1800, endpoint)
    return token


def revoke(user_id: int | None = None) -> None:
    global _generation
    with _lock:
        _generation += 1
        for key, (subject, _, _) in list(_grants.items()):
            if user_id is None or subject == str(user_id):
                del _grants[key]


def resolve_grant(digest: bytes) -> tuple[str, str] | None:
    with _lock:
        grant = _grants.get(digest)
        if grant and grant[1] > time.monotonic():
            return grant[0], grant[2]
        return None


async def _lookup(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    """One fixed-size challenge. Never accept paths, methods, user IDs or content."""
    try:
        async with asyncio.timeout(2):
            digest = await reader.readexactly(32)
            writer.write(json.dumps(resolve_grant(digest)).encode() + b"\n")
            await writer.drain()
    except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
        return
    finally:
        writer.close()


@asynccontextmanager
async def serve_grants():
    path = grant_file()
    if path is None:
        yield
        return
    if path.is_socket():
        path.unlink()
    server = await asyncio.start_unix_server(_lookup, path=path, limit=128)
    try:
        async with server:
            yield
    finally:
        revoke()
        path.unlink(missing_ok=True)
