"""Private readiness probes. Never start an MCP session on a UI read."""
import asyncio
import json
import os

import httpx

from . import inference_client
from .config import settings
from .inference_client import (
    InferenceUnauthorized,
    InferenceUnavailable,
)


def embedded() -> bool:
    return os.getenv("GENERAL_CHAT_EMBEDDED") == "1"


async def list_embedded_models() -> list[str]:
    """Read the built-in inference service's configured logical aliases."""
    return await inference_client.list_embedded_models()


async def chat_ready() -> bool:
    if embedded():
        try:
            return settings.configured() and bool(await list_embedded_models())
        except (InferenceUnauthorized, InferenceUnavailable, OSError, ValueError, TimeoutError):
            return False
    try:
        if not settings.configured():
            return False
        async with asyncio.timeout(2), httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=2,
        ) as client:
            async with client.stream(
                "GET", settings.model_url.rstrip("/") + "/models",
                headers={"Accept-Encoding": "identity"},
            ) as response:
                if response.status_code != 200:
                    return False
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > 256 * 1024:
                        return False
                    data.extend(chunk)
                models = json.loads(data)["data"]
                available = {item["id"] for item in models}
                return all(name in available for name in settings.models)
    except (ValueError, TypeError, KeyError, RecursionError, httpx.HTTPError, TimeoutError):
        return False


async def web_ready(endpoint: str | None = None) -> bool:
    approved = os.getenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT", "")
    if not approved or approved not in settings.endpoints or (
        endpoint is not None and endpoint != approved
    ):
        return False
    socket = os.getenv("GENERAL_CHAT_RESEARCH_SOCKET", "/app/research/worker.sock")
    try:
        async with asyncio.timeout(1), httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket, trust_env=False),
            trust_env=False, follow_redirects=False, timeout=1,
        ) as client:
            async with client.stream("POST", "http://worker/ready", json={"endpoint": approved}) as result:
                return result.status_code == 204
    except (TimeoutError, httpx.HTTPError):
        return False
