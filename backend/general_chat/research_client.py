"""Narrow transport for the public worker. No direct network fallback."""
import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .research import DonsetchError, FetchedPage


async def run_public_research(
    *,
    donsetch_url: str,
    queries: list[str],
    deep: bool,
    freshness_required: bool = False,
    as_of: str | None = None,
    since: str | None = None,
    allow_scheduled: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    socket = os.getenv("GENERAL_CHAT_RESEARCH_SOCKET", "/app/research/worker.sock")
    transport = httpx.AsyncHTTPTransport(uds=socket, trust_env=False)
    payload = {
        "endpoint": donsetch_url,
        "queries": queries[: (16 if deep else 6)],
        "deep": deep,
        "freshness_required": freshness_required,
        "as_of": as_of,
    }
    if since is not None:
        payload["since"] = since
    if allow_scheduled:
        payload["allow_scheduled"] = True
    try:
        async with httpx.AsyncClient(
            transport=transport, trust_env=False, timeout=310, follow_redirects=False
        ) as client:
            async with client.stream("POST", "http://worker/research", json=payload) as result:
                result.raise_for_status()
                total = 0
                buffer = bytearray()
                async for chunk in result.aiter_bytes():
                    total += len(chunk)
                    if total > 1024 * 1024:
                        raise DonsetchError("Research exceeded its size limit")
                    buffer.extend(chunk)
                    while b"\n" in buffer:
                        line, _, buffer = buffer.partition(b"\n")
                        event = json.loads(line)
                        if event["type"] == "source":
                            event["_page"] = FetchedPage(
                                title=event["title"], url=event["url"],
                                text=event["passage"],
                                published_at=event.get("published_at", ""),
                                updated_at=event.get("updated_at", ""),
                                event_date=event.get("event_date", ""),
                                publisher=event.get("publisher", ""),
                                location=event.get("location", ""),
                                retrieved_at=event.get("retrieved_at", ""),
                                content_digest=event.get("content_digest", ""),
                                source_group=event.get("source_group", ""),
                            )
                        yield event
                if buffer:
                    raise DonsetchError("Incomplete research response")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise DonsetchError("Research worker unavailable") from exc
