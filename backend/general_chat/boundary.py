"""Enforce request limits before multipart parsing and recheck long-lived grants."""
import asyncio
import json

from fastapi import HTTPException, Request
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import current_user
from .protocol import body_limit

GRANT_AUTH_POLL_SECONDS = 0.05
GRANT_RECHECK_SECONDS = 0.5


class ChatBoundary:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        started = streaming = False
        access_error = None
        grant_check_lock = asyncio.Lock()

        async def protected_send(message):
            nonlocal started, streaming
            terminal = False
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                is_stream = headers.get("content-type", "").split(";")[0] == "application/x-ndjson"
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Content-Security-Policy"] = (
                    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self'; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                )
            elif message["type"] == "http.response.body" and streaming:
                # Check before forwarding each event so a grant lost between
                # monitor ticks cannot leak another chunk or a successful done.
                body = message.get("body", b"")
                if access_error or (body and not await recheck_access()):
                    raise asyncio.CancelledError
                # The turn producer sends one complete NDJSON record per body.
                terminal = not message.get("more_body") or (
                    body and json.loads(body)["type"] in ("done", "error", "incomplete")
                )
            await send(message)
            # A blocked send can be interrupted by the grant watcher. Commit
            # the transition only after the transport accepts the frame.
            if message["type"] == "http.response.start":
                started, streaming = True, is_stream
            elif terminal:
                streaming = False

        request = Request(scope)
        if request.method == "POST":
            path = request.url.path.removeprefix("/api/general/")
            limit = body_limit(path)
            length = request.headers.get("content-length", "")
            if not length.isdecimal() or len(length) > 9 or int(length) > limit:
                return await JSONResponse({"detail": "Invalid request size"}, 413)(
                    scope, receive, protected_send
                )

        async def monitor(task):
            while not started or streaming:
                if hasattr(request.state, "donsetch_url"):
                    if not await recheck_access():
                        # A lost recheck must not leave an unmonitored request running.
                        if not started or streaming:
                            task.cancel()
                        return
                    await asyncio.sleep(GRANT_RECHECK_SECONDS)
                else:
                    # Do not begin grant checks until the auth dependency has set
                    # request state. This also keeps pre-stream and plan requests
                    # covered while avoiding a fixed initial two second delay.
                    await asyncio.sleep(GRANT_AUTH_POLL_SECONDS)

        async def recheck_access():
            nonlocal access_error
            async with grant_check_lock:
                if access_error:
                    return False
                try:
                    await asyncio.to_thread(current_user, request)
                except Exception as exc:
                    if isinstance(exc, HTTPException) and exc.status_code in (401, 403):
                        access_error = "access_revoked"
                    else:
                        access_error = "authorization_unavailable"
                    return False
                return True

        if (request.url.path.endswith(("/turn", "/plan"))
                or request.url.path.startswith("/api/general/")):
            task = asyncio.create_task(self.app(scope, receive, protected_send))
            watcher = asyncio.create_task(monitor(task))
            try:
                # Shield the inner ASGI task so its monitor cancellation does
                # not look like cancellation of this outer request task.
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not access_error or asyncio.current_task().cancelling():
                    raise
            finally:
                watcher.cancel()
                if not task.done():
                    task.cancel()
                await asyncio.gather(watcher, task, return_exceptions=True)
            if not started and access_error:
                status = 401 if access_error == "access_revoked" else 503
                await JSONResponse({"detail": "Sign-in required.", "code": access_error}, status)(
                    scope, receive, protected_send
                )
            elif streaming and access_error:
                # The app may swallow cancellation inside StreamingResponse's
                # task group. Append the terminal auth event once either way.
                streaming = False
                event = {"type": "error", "code": access_error, "text": "Sign-in required."}
                await send({"type": "http.response.body", "body": (json.dumps(event) + "\n").encode()})
        else:
            await self.app(scope, receive, protected_send)
