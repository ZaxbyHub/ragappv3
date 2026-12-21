"""Research process. Its only listener is a Unix socket, with no chat data mount."""
import asyncio
import json
import os
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .research import run_public_research

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


class Job(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    endpoint: str = Field(min_length=1, max_length=512)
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


@app.post("/research")
async def research(job: Job):
    if job.endpoint not in os.getenv("GENERAL_CHAT_MCP_ENDPOINTS", "").split(","):
        raise HTTPException(403, "Unapproved research destination")
    return StreamingResponse(_events(job), media_type="application/x-ndjson")
