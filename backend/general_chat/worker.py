"""Research process. Its only listener is a Unix socket, with no chat data mount."""
import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .research import run_public_research

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    endpoint: str = Field(min_length=1, max_length=512)


class Job(Destination):
    queries: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        min_length=1, max_length=8
    )
    deep: bool


async def _events(job: Job) -> AsyncIterator[bytes]:
    try:
        async with asyncio.timeout(300 if job.deep else 90):
            async for event in run_public_research(
                donsetch_url=job.endpoint, queries=job.queries, deep=job.deep
            ):
                passage = event.get("passage")
                if isinstance(passage, str):
                    event["passage"] = passage[:8_000]
                yield (json.dumps(event, ensure_ascii=False) + "\n").encode()
    except TimeoutError:
        yield b'{"type":"warning","text":"Research timed out. Evidence may be incomplete."}\n'


_POLICY = Path("/app/general-policy/ready.json")


def _permitted(endpoint: str) -> bool:
    """A trusted site monitor supplies fresh evidence from the dedicated lane."""
    if endpoint not in os.getenv("GENERAL_CHAT_MCP_ENDPOINTS", "").split(","):
        return False
    if os.getenv("GENERAL_CHAT_EMBEDDED") != "1":
        return True
    if endpoint != os.getenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT"):
        return False
    try:
        with _POLICY.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return False
        proof = json.loads(raw)
        return bool(
            isinstance(proof, dict) and proof.get("endpoint") == endpoint
            and type(proof.get("checked_at")) is int
            and 0 <= time.time() - proof["checked_at"] <= 300
            and all(proof.get(k) is True for k in (
                "dns_public_only", "connections_public_only", "redirects_public_only",
                "search_ready", "fetch_ready",
            ))
            and (proof.get("renderer") == "disabled" or (
                proof.get("renderer") == "enabled" and proof.get("subrequests_public_only") is True
            ))
        )
    except (OSError, ValueError, RecursionError):
        return False


@app.post("/ready")
def ready(target: Destination):
    if not _permitted(target.endpoint):
        raise HTTPException(503, "Research unavailable")
    return Response(status_code=204)


@app.post("/research")
async def research(job: Job):
    if not await asyncio.to_thread(_permitted, job.endpoint):
        raise HTTPException(403, "Unapproved research destination")
    return StreamingResponse(_events(job), media_type="application/x-ndjson")
