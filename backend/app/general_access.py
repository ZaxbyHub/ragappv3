"""Live, single-worker grant directory for the isolated chat frontend."""
import asyncio
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class ChatIdentity:
    owner: str
    legacy_since: int | None = None


@dataclass(frozen=True)
class _Grant:
    user_id: int
    expiry: float
    endpoint: str
    identity: ChatIdentity


def chat_identity(db: sqlite3.Connection, user_id: int) -> ChatIdentity | None:
    """Read only the account binding. The isolated service never sees the account row."""
    row = db.execute(
        "SELECT i.namespace, a.generation, a.legacy, CAST(strftime('%s', u.created_at) AS INTEGER), i.installed_at "
        "FROM general_chat_identities AS a JOIN users AS u ON u.id = a.user_id "
        "JOIN general_chat_installation AS i ON i.singleton = 1 "
        "WHERE a.user_id = ? AND u.is_active = 1", (user_id,),
    ).fetchone()
    if not row:
        return None
    # Pre-upgrade conversations last at most 24 hours. Never extend this
    # migration window, even if someone restores an old isolated data volume.
    since = None
    if row[2] and row[3] is not None and 0 < row[3] <= row[4] and time.time() < row[4] + 86_400:
        since = int(row[3])
    return ChatIdentity(f"{row[0]}.{row[1]}", since)


_grants: dict[bytes, _Grant] = {}
_lock = threading.Lock()
_generation = 0
_last_global_revoke = 0
_research_revision = secrets.token_hex(16)
_user_generations: dict[int, int] = {}
_paused_users: dict[int, int] = {}
_server: asyncio.AbstractServer | None = None
logger = logging.getLogger(__name__)
DONSETCH_SOCKET = Path("/app/general-donsetch/config.sock")


def broker_available() -> bool:
    return _server is not None and _server.is_serving()


def generation() -> int:
    with _lock:
        return _generation


def research_revision() -> str:
    """Opaque per-configuration handle. General Chat never needs the MCP URL."""
    with _lock:
        return _research_revision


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
        and not parts.netloc.endswith(":")
        and (os.getenv("GENERAL_CHAT_EMBEDDED") == "1"
             or url in os.getenv("GENERAL_CHAT_MCP_ENDPOINTS", "").split(","))
    )


async def _donsetch_config(_reader, writer):
    """One-way configuration for the dedicated worker. No grant or chat data."""
    from app.config import settings, settings_publication_lock
    from app.general_inference import _peer_allowed

    try:
        if not _peer_allowed(writer):
            return
        with settings_publication_lock:
            endpoint = settings.donsetch_url
            config = None
            if (os.getenv("GENERAL_CHAT_EMBEDDED") == "1" and settings.users_enabled
                    and settings.general_chat_enabled and approved_endpoint(endpoint)):
                config = {
                    "endpoint": endpoint, "api_key": settings.donsetch_api_key,
                    "revision": research_revision(),
                }
        frame = json.dumps(config).encode() + b"\n"
        writer.write(frame if len(frame) <= 8192 else b"null\n")
        await asyncio.wait_for(writer.drain(), 2)
    except (OSError, TimeoutError):
        pass
    finally:
        writer.close()


def grant_file() -> Path | None:
    folder = Path(os.getenv("GENERAL_CHAT_GRANTS", ""))
    if folder.is_absolute() and folder.is_dir():
        return folder / "grants.sock"
    return None


def launch_origin() -> str:
    origin = os.getenv("GENERAL_CHAT_ORIGIN", "")
    if not origin.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in origin):
        return ""
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return ""
    if (parts.scheme != "https" or not parts.hostname or port == 0 or origin.endswith(":")
            or origin != f"https://{parts.netloc}" or any(c in origin for c in "@%\\")):
        return ""
    return origin


def issue(
    user_id: int, endpoint: str, expected_generation: int, *, identity: ChatIdentity | None = None,
) -> str | None:
    token = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _lock:
        # The subject is known only after authentication. Compare its most
        # recent revocation with the pre-auth snapshot in constant time.
        if user_id in _paused_users or expected_generation < max(
            _last_global_revoke, _user_generations.get(user_id, 0),
        ):
            return None
        for key, grant in list(_grants.items()):
            if grant.expiry <= now:
                del _grants[key]
        owned = [k for k, v in _grants.items() if v.user_id == user_id]
        for key in owned[:-7]:
            del _grants[key]
        _grants[hashlib.sha256(token.encode()).digest()] = _Grant(
            user_id, now + 1800, endpoint, identity or ChatIdentity(str(user_id)),
        )
    return token


@contextmanager
def pause_owner(user_id: int):
    """Fence this owner's grants while a security change is committed."""
    global _generation
    with _lock:
        _generation += 1
        _user_generations[user_id] = _generation
        _paused_users[user_id] = _paused_users.get(user_id, 0) + 1
    try:
        yield
    finally:
        with _lock:
            remaining = _paused_users[user_id] - 1
            if remaining:
                _paused_users[user_id] = remaining
            else:
                del _paused_users[user_id]
                # A launch sampled while paused must not issue after release.
                _generation += 1
                _user_generations[user_id] = _generation


def revoke(user_id: int | None = None) -> None:
    global _generation, _last_global_revoke, _research_revision
    with _lock:
        _generation += 1
        if user_id is None:
            _last_global_revoke = _generation
            _research_revision = secrets.token_hex(16)
            _user_generations.clear()
        else:
            _user_generations[user_id] = _generation
        for key, grant in list(_grants.items()):
            if user_id is None or grant.user_id == user_id:
                del _grants[key]


def resolve_grant(digest: bytes) -> tuple[str, str] | tuple[str, str, str, int] | None:
    return _grant_snapshot(digest)[0]


def _grant_snapshot(
    digest: bytes,
) -> tuple[tuple[str, str] | tuple[str, str, str, int] | None, int]:
    """Read identity and remaining lifetime together, without renewing the grant."""
    with _lock:
        grant = _grants.get(digest)
        now = time.monotonic()
        if grant and grant.user_id not in _paused_users and grant.expiry > now:
            identity = grant.identity
            remaining = int(grant.expiry - now)
            if identity.legacy_since is not None:
                return (identity.owner, grant.endpoint, str(grant.user_id), identity.legacy_since), remaining
            return (identity.owner, grant.endpoint), remaining
        return None, 0


async def _lookup(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    """One fixed-size challenge. Never accept paths, methods, user IDs or content."""
    try:
        async with asyncio.timeout(2):
            digest = await reader.readexactly(32)
            # Older clients read exactly one line. The optional second line is
            # informational and cannot extend or authorize a session.
            row, remaining = _grant_snapshot(digest)
            writer.write(json.dumps(row).encode() + b"\n" + str(remaining).encode("ascii") + b"\n")
            await writer.drain()
    except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
        return
    finally:
        writer.close()


@asynccontextmanager
async def serve_grants():
    from app.config import settings

    global _server
    if not os.getenv("GENERAL_CHAT_GRANTS") or not hasattr(asyncio, "start_unix_server"):
        yield
        return
    path = None
    inference_server = None
    inference_path = None
    donsetch_server = None

    async def sync_broker():
        nonlocal path, inference_server, inference_path, donsetch_server
        global _server
        enabled = settings.users_enabled and settings.general_chat_enabled
        embedded = os.getenv("GENERAL_CHAT_EMBEDDED") == "1"
        if donsetch_server is not None and not embedded:
            from app.general_inference import stop_private_socket

            await stop_private_socket(donsetch_server, DONSETCH_SOCKET)
            donsetch_server = None
        if inference_server is not None and (not enabled or not embedded):
            from app.general_inference import stop_inference

            await stop_inference(inference_server, inference_path)
            inference_server = None
            inference_path = None
        if not enabled and _server is not None:
            _server.close()
            await _server.wait_closed()
            _server = None
            if path is not None:
                path.unlink(missing_ok=True)
            path = None
        if enabled and _server is None:
            candidate = grant_file()
            if candidate is not None:
                try:
                    if candidate.is_socket():
                        candidate.unlink()
                    _server = await asyncio.start_unix_server(_lookup, path=candidate, limit=128)
                    path = candidate
                except (OSError, NotImplementedError):
                    logger.warning("General Chat grant broker unavailable", exc_info=True)
        if enabled and embedded and _server is not None and inference_server is None:
            from app.general_inference import start_inference

            candidate = path.parent / "inference.sock"
            try:
                inference_server = await start_inference(candidate)
                inference_path = candidate
            except (OSError, NotImplementedError):
                logger.warning("General Chat inference broker unavailable")
        # Answer with null while disabled. A connection test immediately
        # after the first save need not wait for the next broker sync.
        if embedded and donsetch_server is None and DONSETCH_SOCKET.parent.is_dir():
            from app.general_inference import start_private_socket

            try:
                donsetch_server = await start_private_socket(DONSETCH_SOCKET, _donsetch_config, 128)
            except (OSError, NotImplementedError):
                logger.warning("General Chat research settings socket unavailable")

    async def monitor():
        while True:
            await asyncio.sleep(1)
            await sync_broker()

    await sync_broker()
    task = asyncio.create_task(monitor())

    async def close_grant_listener():
        global _server
        if _server is not None:
            server, _server = _server, None
            server.close()
            await server.wait_closed()

    try:
        yield
    finally:
        task.cancel()
        async with AsyncExitStack() as cleanup:
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                # A failed monitor or socket close must not strand the other
                # listeners or leave chat grants valid after shutdown begins.
                if path is not None:
                    cleanup.callback(path.unlink, missing_ok=True)
                cleanup.push_async_callback(close_grant_listener)
                if inference_server is not None:
                    from app.general_inference import stop_inference

                    cleanup.push_async_callback(stop_inference, inference_server, inference_path)
                if donsetch_server is not None:
                    from app.general_inference import stop_private_socket

                    cleanup.push_async_callback(stop_private_socket, donsetch_server, DONSETCH_SOCKET)
                revoke()
