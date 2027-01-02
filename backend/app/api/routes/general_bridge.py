"""Same-site data plane. Forward a fixed chat protocol, never a browser session."""
import asyncio
import hashlib
import logging
import os
import re

import httpx
from fastapi import APIRouter, HTTPException, Request
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response, StreamingResponse

from app.config import settings
from app.general_access import broker_available, resolve_grant
from general_chat.protocol import body_limit, multipart, response_kind, supported

router = APIRouter(prefix="/general", include_in_schema=False)
logger = logging.getLogger(__name__)
_SOCKET = "/app/general-api/chat.sock"
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_SAFE = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; sandbox",
    "Referrer-Policy": "no-referrer",
    "X-Accel-Buffering": "no",
}


def embedded() -> bool:
    return os.getenv("GENERAL_CHAT_EMBEDDED") == "1"


def _client():
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=_SOCKET, trust_env=False),
        base_url="http://chat", trust_env=False, follow_redirects=False,
        timeout=httpx.Timeout(360, connect=2, write=15),
    )


def readiness() -> tuple[bool, bool]:
    """Called in the sync capabilities dependency's worker thread."""
    if not broker_available():
        return False, False
    try:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=_SOCKET, trust_env=False),
            timeout=4, trust_env=False, follow_redirects=False,
        ) as client:
            with client.stream("GET", "http://chat/ready") as result:
                if result.status_code != 200 or result.headers.get("content-length") != "1":
                    logger.warning("General Chat readiness probe returned an invalid response")
                    return False, False
                value = b""
                for chunk in result.iter_raw():
                    if len(value) + len(chunk) > 1:
                        logger.warning("General Chat readiness probe returned an invalid response")
                        return False, False
                    value += chunk
                if value not in {b"0", b"1"}:
                    logger.warning("General Chat readiness probe returned an invalid response")
                return value in {b"0", b"1"}, value == b"1"
    except httpx.HTTPError:
        logger.warning("General Chat readiness probe failed")
        return False, False


class _Relay(Response):
    """Own upstream resources through the last byte, including on disconnect."""

    def __init__(self, path: str, headers: dict[str, str], body: bytes):
        super().__init__()
        self.path = path
        self.upstream_headers = headers
        self.body = body

    async def __call__(self, scope, receive, send):
        started = False
        try:
            async with asyncio.timeout(660), _client() as client:
                async with client.stream(
                    scope["method"], "/api/general/" + self.path,
                    headers=self.upstream_headers, content=self.body,
                ) as result:
                    # No upstream cookies, redirects, HTML, or response header passthrough.
                    kind = response_kind(self.path, result.status_code)
                    if (result.status_code not in {200, 400, 401, 403, 404, 408, 409, 413, 415, 422, 429, 503}
                            or result.headers.get("content-type", "").split(";")[0] != kind
                            or result.headers.get("content-encoding", "identity") != "identity"):
                        raise ValueError("Unexpected chat response")

                    async def bounded():
                        remaining = _MAX_RESPONSE_BYTES
                        try:
                            async for chunk in result.aiter_bytes():
                                remaining -= len(chunk)
                                if remaining < 0:
                                    raise ValueError("Chat response too large")
                                yield chunk
                        except (httpx.HTTPError, TimeoutError, ValueError):
                            logger.warning("General Chat relay stream failed")
                            raise RuntimeError("General Chat relay stream failed") from None

                    headers = dict(_SAFE)
                    if kind in ("application/zip", "application/octet-stream"):
                        headers["Content-Disposition"] = "attachment"
                    response = StreamingResponse(
                        bounded(), status_code=result.status_code, headers=headers, media_type=kind,
                    )
                    started = True
                    await response(scope, receive, send)
        except (httpx.HTTPError, TimeoutError, ValueError):
            logger.warning("General Chat relay failed%s", " after response started" if started else "")
            if started:
                raise RuntimeError("General Chat relay failed") from None
            await JSONResponse(
                {"detail": "General Chat unavailable"}, 503, headers=_SAFE,
            )(scope, receive, send)


@router.api_route("/{path:path}", methods=["GET", "POST", "DELETE"])
async def relay(path: str, request: Request):
    if (not embedded() or not settings.users_enabled or not settings.general_chat_enabled
            or not supported(request.method, path)
            or request.url.query):
        raise HTTPException(404, "Unknown chat operation")
    if not broker_available():
        return JSONResponse(
            {"detail": "General Chat authorization unavailable", "code": "authorization_unavailable"},
            503, headers=_SAFE,
        )
    auth = request.headers.get("authorization", "")
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", auth) or resolve_grant(
        hashlib.sha256(auth[7:].encode()).digest()
    ) is None:
        raise HTTPException(401, "Reopen General Chat")
    headers = {"authorization": auth, "accept-encoding": "identity"}
    if request.headers.get("x-general-temporary") == "1":
        headers["x-general-temporary"] = "1"
    if request.method == "GET" and re.fullmatch(r"threads/[0-9a-f]{32}", path):
        key = request.headers.get("x-general-reconcile")
        if key is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", key):
                raise HTTPException(400, "Invalid retry identifier")
            headers["x-general-reconcile"] = key
    body = bytearray()
    if request.method == "POST":
        upload = multipart(path)
        limit = body_limit(path)
        length = request.headers.get("content-length", "")
        if not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > limit:
            raise HTTPException(413, "Invalid request size")
        content_type = request.headers.get("content-type", "")
        expected = "multipart/form-data" if upload else "application/json"
        if len(content_type) > 256 or content_type.split(";")[0].lower() != expected:
            raise HTTPException(415, "Invalid chat payload")
        headers["content-type"] = content_type
        try:
            async with asyncio.timeout(30):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > int(length):
                        raise HTTPException(413, "Invalid request size")
                    body.extend(chunk)
        except TimeoutError as exc:
            raise HTTPException(408, "Chat payload timed out") from exc
        except ClientDisconnect as exc:
            raise HTTPException(400, "Incomplete chat payload") from exc
        if len(body) != int(length):
            raise HTTPException(400, "Incomplete chat payload")
    return _Relay(path, headers, bytes(body))
