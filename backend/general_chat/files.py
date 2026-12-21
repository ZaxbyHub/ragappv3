"""Bounded attachment validation and calls to the isolated parser worker."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import PurePosixPath
from typing import Any

import httpx
from fastapi import HTTPException, UploadFile

from .parser import MAX_EXTRACTED_CHARS
from .store import GeneralStore

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES_PER_THREAD = 8
# A JSON-escaped control character occupies six bytes, plus the envelope.
MAX_PARSER_RESPONSE_BYTES = 6 * MAX_EXTRACTED_CHARS + 1024
ALLOWED_EXTENSIONS = {".txt", ".md", ".pdf"}
PARSER_TIMEOUT = httpx.Timeout(connect=3.0, read=20.0, write=3.0, pool=3.0)


def _safe_display_name(filename: str | None) -> str:
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    name = PurePosixPath(filename.replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if not name or len(name) > 255:
        raise HTTPException(status_code=400, detail="invalid filename")
    return name


async def _extract_with_parser(parser_url: str, name: str, content: bytes) -> str:
    if not parser_url:
        raise HTTPException(status_code=503, detail="file extraction is unavailable")
    socket = parser_url.removeprefix("unix://") if parser_url.startswith("unix://") else None
    url = "http://parser/extract" if socket else f"{parser_url.rstrip('/')}/extract"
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
                params={"name": name},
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
                            if response.status_code in {400, 413, 415}
                            else 503
                        ),
                        detail="file could not be extracted",
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_PARSER_RESPONSE_BYTES:
                        raise HTTPException(
                            status_code=502, detail="parser response exceeded its size limit"
                        )
                    body.extend(chunk)
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="file extraction is unavailable") from exc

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
) -> dict[str, int | str]:
    """Validate one attachment and persist only its bounded extracted text."""
    name = _safe_display_name(upload.filename)
    suffix = PurePosixPath(name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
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
    try:
        record = await asyncio.to_thread(
            store.add_file,
            owner,
            thread_id,
            name,
            extracted,
            max_files=MAX_FILES_PER_THREAD,
        )
    except ValueError as exc:
        raise HTTPException(status_code=413, detail="thread file limit exceeded") from exc
    if record is None:
        raise HTTPException(status_code=404, detail="thread not found")
    return record
