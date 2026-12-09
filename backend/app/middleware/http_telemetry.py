"""Bounded request measurements for the Prometheus telemetry surface."""

import logging
from time import perf_counter

import anyio
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.services.telemetry import get_telemetry

logger = logging.getLogger(__name__)
_REGISTRY_RECORDING_TIMEOUT = 1.0


class HttpTelemetryMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        telemetry = get_telemetry()
        if not telemetry.enabled:
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        status: int | None = None
        disconnected = False

        async def observe_receive() -> Message:
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def observe_send(message: Message) -> None:
            nonlocal status, disconnected
            try:
                await send(message)
            except OSError:
                disconnected = True
                raise
            if message["type"] == "http.response.start":
                status = message["status"]

        try:
            await self.app(scope, observe_receive, observe_send)
        except Exception:
            # Starlette's outer error middleware emits an unhandled 500.
            # A stream that has already started keeps its original status.
            if status is None and not disconnected:
                status = 500
            raise
        finally:
            if status is not None:
                elapsed = perf_counter() - started
                try:
                    if telemetry.registry_dir is None:
                        telemetry.record_http_request(status, elapsed)
                    else:
                        # A cancelled request can still have sent a status.
                        # Finish the bounded observation without suppressing
                        # the cancellation already propagating from the app.
                        with anyio.move_on_after(_REGISTRY_RECORDING_TIMEOUT, shield=True):
                            await anyio.to_thread.run_sync(
                                telemetry.record_http_request, status, elapsed,
                                abandon_on_cancel=True,
                            )
                except Exception as error:  # noqa: BLE001 — best-effort telemetry
                    logger.warning(
                        "Request telemetry failed for HTTP status %s (%s)",
                        status,
                        type(error).__name__,
                    )
