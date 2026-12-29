"""Bounded attachment validation and calls to the isolated parser worker."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath
from typing import Any

import httpx
from fastapi import HTTPException, UploadFile

from .parser import MAX_EXTRACTED_CHARS, supported_file
from .store import ChatLimitError, GeneralStore

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES_PER_THREAD = 8
# A JSON-escaped control character occupies six bytes, plus the envelope.
MAX_PARSER_RESPONSE_BYTES = 6 * MAX_EXTRACTED_CHARS + 1024
PARSER_TIMEOUT = httpx.Timeout(connect=3.0, read=100.0, write=6.0, pool=3.0)


def _safe_display_name(filename: str | None) -> str:
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    name = PurePosixPath(filename.replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", name).strip()
    if name in {"", ".", ".."} or len(name) > 255:
        raise HTTPException(status_code=400, detail="invalid filename")
    return name


async def parser_call(
    parser_url: str, operation: str, content: bytes, *, name: str | None = None,
    limit: int = MAX_PARSER_RESPONSE_BYTES,
) -> bytes:
    if not parser_url:
        raise HTTPException(status_code=503, detail="file extraction is unavailable")
    socket = parser_url.removeprefix("unix://") if parser_url.startswith("unix://") else None
    url = ("http://parser" if socket else parser_url.rstrip("/")) + "/" + operation
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket, trust_env=False) if socket else None,
            timeout=PARSER_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            async with client.stream(
                "POST",
                url,
                params={"name": name} if name else {},
                content=content,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Accept-Encoding": "identity",
                },
            ) as response:
                if response.status_code != 200:
                    raise HTTPException(
                        status_code=(
                            response.status_code
                            if response.status_code in {400, 408, 413, 415, 422, 429}
                            else 503
                        ),
                        detail=("This file could not be read. Check its format and size."
                                if operation == "extract" else "Local processing could not complete."),
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > limit:
                        raise HTTPException(
                            status_code=502, detail="parser response exceeded its size limit"
                        )
                    body.extend(chunk)
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="file extraction is unavailable") from exc
    return bytes(body)


async def _extract_with_parser(parser_url: str, name: str, content: bytes) -> str:
    body = await parser_call(parser_url, "extract", content, name=name)
    try:
        payload: Any = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=502, detail="invalid parser response") from exc
    extracted = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(extracted, str) or len(extracted) > MAX_EXTRACTED_CHARS:
        raise HTTPException(status_code=502, detail="invalid parser response")
    if not extracted.strip():
        raise HTTPException(status_code=415, detail="file contains no extractable text")
    return extracted


async def save_attachment(
    store: GeneralStore,
    owner: str,
    thread_id: str,
    upload: UploadFile,
    *,
    parser_url: str,
    check_access: Callable[[], Awaitable[None]],
) -> dict[str, int | str]:
    """Keep exact bytes and inert, bounded representations in this chat only."""
    name = _safe_display_name(upload.filename)
    if not supported_file(name):
        await upload.close()
        raise HTTPException(status_code=415, detail="unsupported file type")

    data = bytearray()
    try:
        while True:
            chunk = await upload.read(64 * 1024)
            if not chunk:
                break
            if len(data) + len(chunk) > MAX_FILE_BYTES:
                raise HTTPException(status_code=413, detail="file size limit exceeded")
            data.extend(chunk)
    finally:
        await upload.close()
    if not data:
        raise HTTPException(status_code=400, detail="file is empty")

    extracted = await _extract_with_parser(parser_url, name, bytes(data))
    await check_access()
    try:
        record = await asyncio.to_thread(
            store.add_file,
            owner,
            thread_id,
            name,
            extracted,
            max_files=MAX_FILES_PER_THREAD,
            original=bytes(data),
            media_type="application/octet-stream",
        )
    except ChatLimitError as exc:
        raise HTTPException(413, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=413, detail="thread file limit exceeded") from exc
    if record is None:
        raise HTTPException(status_code=404, detail="thread not found")
    return record
