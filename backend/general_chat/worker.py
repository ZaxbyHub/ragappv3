"""Research process. Its only listener is a Unix socket, with no chat data mount."""

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .query_safety import is_screened_query
from .research import (
    DonsetchConfigurationChanged,
    DonsetchError,
    DonsetchMCPClient,
    _mcp_endpoint,
    _validate_bearer_token,
    run_public_research,
)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request, _exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": "Invalid research request"})

PRIVATE_CONFIG_SOCKET = Path("/app/general-donsetch/config.sock")
MAX_PRIVATE_CONFIG_BYTES = 8192
_MAX_PRIVATE_API_KEY_BYTES = 2048
_PRIVATE_CONFIG_TIMEOUT_SECONDS = 1
_PRIVATE_CONFIG_REVISION_RE = re.compile(r"[0-9a-f]{32}\Z")
_MCP_PROBE_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class PrivateConfig:
    endpoint: str
    api_key: str = field(repr=False)
    revision: str


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    endpoint: str = Field(max_length=512)


class TestTarget(Destination):
    endpoint: str = Field(min_length=1, max_length=512)


class Job(Destination):
    queries: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        min_length=1, max_length=16
    )
    deep: bool
    freshness_required: bool = False
    as_of: str | None = Field(default=None, max_length=80)
    since: str | None = Field(default=None, max_length=80)
    allow_scheduled: bool = False

    @field_validator("as_of")
    @classmethod
    def validate_cutoff(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, OverflowError):
            raise ValueError("as_of must be an ISO date or datetime") from None
        return value

    @field_validator("since")
    @classmethod
    def validate_since(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        try:
            parsed = datetime.fromisoformat(normalized)
        except (TypeError, ValueError):
            raise ValueError("since must be an ISO datetime") from None
        if "T" not in value and "t" not in value:
            raise ValueError("since must be an ISO datetime")
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc).isoformat()
        return parsed.isoformat()


async def _read_private_config() -> PrivateConfig | None:
    """Read one bounded config line from the private, read-only socket mount."""
    writer: asyncio.StreamWriter | None = None
    try:
        async with asyncio.timeout(_PRIVATE_CONFIG_TIMEOUT_SECONDS):
            reader, writer = await asyncio.open_unix_connection(
                str(PRIVATE_CONFIG_SOCKET), limit=MAX_PRIVATE_CONFIG_BYTES + 1
            )
            raw = await reader.readline()
            if (
                len(raw) > MAX_PRIVATE_CONFIG_BYTES
                or not raw.endswith(b"\n")
                or await reader.read(1)
            ):
                return None
            payload = json.loads(raw.decode("utf-8"))
        if type(payload) is not dict or set(payload) != {"endpoint", "api_key", "revision"}:
            return None
        endpoint, api_key, revision = (
            payload.get("endpoint"),
            payload.get("api_key"),
            payload.get("revision"),
        )
        if type(endpoint) is not str or type(api_key) is not str or type(revision) is not str:
            return None
        try:
            clean_endpoint = _mcp_endpoint(endpoint)
            clean_api_key = _validate_bearer_token(api_key, max_bytes=_MAX_PRIVATE_API_KEY_BYTES)
        except DonsetchError:
            return None
        if _PRIVATE_CONFIG_REVISION_RE.fullmatch(revision) is None:
            return None
        return PrivateConfig(clean_endpoint, clean_api_key, revision)
    except (OSError, NotImplementedError, TimeoutError, ValueError, UnicodeError, RecursionError):
        return None
    finally:
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(0.25):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                pass


def _standalone_config(endpoint: str, *, discover: bool) -> PrivateConfig | None:
    """Keep the standalone worker's explicit endpoint allowlist, without keys."""
    configured: list[str] = []
    for raw_endpoint in os.getenv("GENERAL_CHAT_MCP_ENDPOINTS", "").split(","):
        if not raw_endpoint:
            continue
        try:
            candidate = _mcp_endpoint(raw_endpoint)
        except DonsetchError:
            continue
        if candidate not in configured:
            configured.append(candidate)
    if not endpoint:
        if not discover or len(configured) != 1:
            return None
        endpoint = configured[0]
    if endpoint not in configured:
        return None
    return PrivateConfig(endpoint=endpoint, api_key="", revision="")


async def _configuration_for(endpoint: str, *, discover: bool = False) -> PrivateConfig | None:
    if os.getenv("GENERAL_CHAT_EMBEDDED") != "1":
        return _standalone_config(endpoint, discover=discover)
    config = await _read_private_config()
    if config is None:
        return None
    if (discover and not endpoint) or endpoint == config.revision:
        return config
    return None


async def _probe_public_research(config: PrivateConfig, *, embedded: bool) -> bool:
    """Confirm that public search and one useful public fetch both work.

    The query is a fixed, harmless public probe. User content is never accepted
    by this endpoint, and the probe remains separate from initialize/tools/list.
    """
    guard = _make_revision_guard(config) if embedded else None
    async with asyncio.timeout(45):
        async with DonsetchMCPClient(
            config.endpoint, api_key=config.api_key, config_guard=guard
        ) as client:
            if not await client.check_tools():
                return False
            candidates = await client.search("example.org Example Domain public page")
            for candidate in candidates[:2]:
                if not candidate.title.strip():
                    continue
                page = await client.fetch(candidate.url)
                if page is not None and page.title.strip() and len(page.text.strip()) >= 80:
                    return True
    return False


def _make_revision_guard(expected: PrivateConfig) -> Callable[[], Awaitable[None]]:
    async def check() -> None:
        current = await _read_private_config()
        if (
            current is None
            or current.revision != expected.revision
            or current.endpoint != expected.endpoint
            or current.api_key != expected.api_key
        ):
            raise DonsetchConfigurationChanged("Research configuration changed")

    return check


async def _probe_tools(config: PrivateConfig, *, embedded: bool) -> bool:
    guard = _make_revision_guard(config) if embedded else None
    async with asyncio.timeout(_MCP_PROBE_TIMEOUT_SECONDS):
        async with DonsetchMCPClient(
            config.endpoint,
            api_key=config.api_key,
            config_guard=guard,
            call_timeout_seconds=4,
        ) as client:
            return await client.check_tools()


async def _events(job: Job, config: PrivateConfig, *, embedded: bool) -> AsyncIterator[bytes]:
    try:
        async with asyncio.timeout(300 if job.deep else 75):
            guard = _make_revision_guard(config) if embedded else None
            async for event in run_public_research(
                donsetch_url=config.endpoint,
                api_key=config.api_key,
                config_guard=guard,
                queries=job.queries,
                deep=job.deep,
                freshness_required=job.freshness_required,
                as_of=job.as_of,
                since=job.since,
                **({"allow_scheduled": True} if job.allow_scheduled else {}),
            ):
                passage = event.get("passage")
                if isinstance(passage, str):
                    event["passage"] = passage[:8_000]
                public_event = {
                    key: value for key, value in event.items() if not key.startswith("_")
                }
                if config.api_key:
                    for key, value in public_event.items():
                        if isinstance(value, str):
                            public_event[key] = value.replace(config.api_key, "[redacted]")
                yield (json.dumps(public_event, ensure_ascii=False) + "\n").encode()
    except DonsetchConfigurationChanged:
        yield b'{"type":"warning","code":"unavailable","text":"Research configuration changed; research stopped."}\n'
    except TimeoutError:
        yield b'{"type":"warning","code":"unavailable","text":"Research timed out. Evidence may be incomplete."}\n'
    except DonsetchError:
        yield b'{"type":"warning","code":"unavailable","text":"Research window is invalid or unavailable."}\n'


@app.post("/ready")
async def ready(target: Destination):
    if await _configuration_for(target.endpoint, discover=not target.endpoint) is None:
        raise HTTPException(503, "Research unavailable")
    return Response(status_code=204)


@app.post("/test")
async def test(target: TestTarget):
    config = await _configuration_for(target.endpoint)
    if config is None:
        raise HTTPException(503, "Research unavailable")
    try:
        if not await _probe_tools(config, embedded=os.getenv("GENERAL_CHAT_EMBEDDED") == "1"):
            raise HTTPException(503, "Research unavailable")
    except (DonsetchError, TimeoutError):
        raise HTTPException(503, "Research unavailable") from None
    return Response(status_code=204)


@app.post("/probe")
async def probe(target: TestTarget):
    """Run a bounded, harmless public search and fetch through the worker."""
    embedded = os.getenv("GENERAL_CHAT_EMBEDDED") == "1"
    config = await _configuration_for(target.endpoint)
    if config is None:
        raise HTTPException(503, "Research unavailable")
    try:
        if not await _probe_public_research(config, embedded=embedded):
            raise HTTPException(503, "Research unavailable")
    except (DonsetchError, TimeoutError):
        raise HTTPException(503, "Research unavailable") from None
    return Response(status_code=204)


@app.post("/research")
async def research(job: Job):
    if (not job.deep and len(job.queries) > 6) or not all(map(is_screened_query, job.queries)):
        raise HTTPException(422, "Invalid research request")
    embedded = os.getenv("GENERAL_CHAT_EMBEDDED") == "1"
    config = await _configuration_for(job.endpoint)
    if config is None:
        raise HTTPException(403, "Unapproved research destination")
    return StreamingResponse(
        _events(job, config, embedded=embedded), media_type="application/x-ndjson"
    )
