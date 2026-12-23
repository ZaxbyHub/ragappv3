"""Enforce request limits before multipart parsing and recheck long-lived grants."""
import asyncio
import json

from fastapi import HTTPException, Request
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import AuthorizationUnavailable, current_user


class ChatBoundary:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        streaming = False
        access_error = None

        async def protected_send(message):
            nonlocal streaming
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                streaming = headers.get("content-type", "").split(";")[0] == "application/x-ndjson"
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Content-Security-Policy"] = (
                    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "connect-src 'self'; img-src 'self' data:; font-src 'self'; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                )
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                streaming = False
            await send(message)

        request = Request(scope)
        if request.method == "POST":
            limit = 6 * 1024 * 1024 if request.url.path.endswith("/files") else 512 * 1024
            length = request.headers.get("content-length", "")
            if not length.isdecimal() or len(length) > 9 or int(length) > limit:
                return await JSONResponse({"detail": "Invalid request size"}, 413)(
                    scope, receive, protected_send
                )

        async def monitor(task):
            nonlocal access_error
            # Start checking once the dependency has authenticated this request.
            while True:
                await asyncio.sleep(2)
                if hasattr(request.state, "donsetch_url"):
                    try:
                        await asyncio.to_thread(current_user, request)
                    except Exception as exc:
                        # A lost recheck must not leave an unmonitored request running.
                        if isinstance(exc, AuthorizationUnavailable):
                            access_error = "authorization_unavailable"
                        elif isinstance(exc, HTTPException) and exc.status_code in (401, 403):
                            access_error = "access_revoked"
                        task.cancel()
                        return

        if request.url.path.endswith(("/turn", "/plan")):
            task = asyncio.create_task(self.app(scope, receive, protected_send))
            watcher = asyncio.create_task(monitor(task))
            try:
                await task
            except asyncio.CancelledError:
                # A started response cannot change HTTP status. Wait for the
                # producer to stop before sending the terminal event ourselves.
                if not streaming or not access_error or asyncio.current_task().cancelling():
                    raise
                event = {"type": "error", "code": access_error, "text": "Sign-in required."}
                await send({"type": "http.response.body", "body": (json.dumps(event) + "\n").encode()})
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        else:
            await self.app(scope, receive, protected_send)
