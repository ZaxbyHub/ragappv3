"""Owner-checked file views, local media and private document exports."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import current_user
from .config import settings
from .context import reauthorize, request_store
from .files import MAX_FILE_BYTES, MAX_FILES_PER_THREAD, parser_call
from .local_media import MAX_AUDIO
from .office_models import OfficeAuthoringSpec, OfficeFormat
from .parser import MAX_DOCUMENT
from .store import GeneralStore
from .worksheet import Calculation

router = APIRouter()


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Document(_Input):
    format: OfficeFormat
    title: str = Field(default="General Chat", min_length=1, max_length=200)
    message_id: int | None = Field(default=None, gt=0)
    text: str | None = Field(default=None, min_length=1, max_length=200_000)
    spec: OfficeAuthoringSpec | None = None

    @model_validator(mode="after")
    def single_input(self):
        if sum(item is not None for item in (self.message_id, self.text, self.spec)) != 1:
            raise ValueError("Select exactly one source for this export")
        if self.spec and self.spec.format != self.format:
            raise ValueError("Format does not match")
        return self


class _Speech(_Input):
    text: str = Field(min_length=1, max_length=4000)


class _Image(_Input):
    prompt: str = Field(min_length=1, max_length=2000)
    source_id: int | None = Field(default=None, gt=0)
    region: list[float] | None = Field(default=None, min_length=4, max_length=4)

    @model_validator(mode="after")
    def validate_edit(self):
        if (self.source_id is None) != (self.region is None):
            raise ValueError("Select a region on the source image")
        if self.region is not None:
            x0, y0, x1, y1 = self.region
            if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
                raise ValueError("Select a region inside the image")
        return self


def _json(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise HTTPException(502, "Invalid local response")


def _download(content: bytes) -> Response:
    if not content:
        raise HTTPException(502, "Empty file")
    return Response(content, media_type="application/octet-stream", headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "attachment",
    })


async def _thread(store: GeneralStore, owner: str, thread_id: str):
    result = await asyncio.to_thread(store.get_thread, owner, thread_id, include_ids=True)
    if result is None:
        raise HTTPException(404, "Conversation unavailable")
    return result


async def _file(store: GeneralStore, owner: str, thread_id: str, file_id: int):
    result = await asyncio.to_thread(store.get_file, owner, thread_id, file_id)
    if result is None:
        raise HTTPException(404, "Attachment unavailable")
    return result


@router.get("/tools")
async def tools(request: Request, owner: str = Depends(current_user)):
    from .run_router import run_profiles

    result: dict[str, Any] = {
        "documents": [], "vision": False, "ocr": False, "image": False,
        "transcription": False, "speech": False, "video": False,
    }
    try:
        async with asyncio.timeout(3):
            value = _json(await parser_call(settings.parser_url, "capabilities", b"", limit=8192))
        for key in ("vision", "ocr", "image", "transcription", "speech", "video"):
            result[key] = value.get(key) is True
        if isinstance(value.get("documents"), list):
            result["documents"] = [
                fmt for fmt in ("docx", "xlsx", "pptx", "pdf", "csv") if fmt in value["documents"]
            ]
    except (HTTPException, TimeoutError):
        pass
    result["execution"] = await run_profiles()
    await reauthorize(request, owner)
    return result


@router.get("/threads/{thread_id}/attachments/{file_id}/inspect")
async def inspect_file(
    thread_id: str, file_id: int, request: Request, owner: str = Depends(current_user),
):
    result = await _file(request_store(request), owner, thread_id, file_id)
    await reauthorize(request, owner)
    return {"name": result["name"], "text": result["extracted_text"],
            "has_original": result["original"] is not None,
            "size": len(result["original"] or b"")}


@router.post("/threads/{thread_id}/attachments/{file_id}/calculate")
async def calculate_file(
    thread_id: str, file_id: int, body: Calculation, request: Request,
    owner: str = Depends(current_user),
):
    store = request_store(request)
    file = await _file(store, owner, thread_id, file_id)
    if not file["original"]:
        raise HTTPException(409, "Original file unavailable")
    content = json.dumps({
        "data": base64.b64encode(file["original"]).decode("ascii"), "range": body.model_dump(),
    }).encode()
    data = await parser_call(settings.parser_url, "calculate", content, name=file["name"], limit=4096)
    await _file(store, owner, thread_id, file_id)
    await reauthorize(request, owner)
    return _json(data)


@router.post("/threads/{thread_id}/deliver")
async def deliver(
    thread_id: str, body: _Document, request: Request, owner: str = Depends(current_user),
):
    store = request_store(request)
    thread = await _thread(store, owner, thread_id)
    if body.spec:
        payload: dict[str, Any] = {"spec": body.spec.model_dump(mode="json")}
    else:
        text = body.text
        if body.message_id:
            text = next((row["content"] for row in thread["messages"]
                         if row["id"] == body.message_id and row["role"] == "assistant"), None)
        if not text:
            raise HTTPException(404, "Message unavailable")
        payload = {"title": body.title, "text": text, "format": body.format}
    content = await parser_call(
        settings.parser_url, "deliver", json.dumps(payload, ensure_ascii=False).encode(),
        limit=MAX_DOCUMENT,
    )
    await _thread(store, owner, thread_id)
    await reauthorize(request, owner)
    return _download(content)


@router.post("/media/transcribe")
async def transcribe(file: UploadFile, request: Request, owner: str = Depends(current_user)):
    try:
        data = await file.read(MAX_FILE_BYTES + 1)
    finally:
        await file.close()
    if not 0 < len(data) <= MAX_FILE_BYTES:
        raise HTTPException(413, "Dictation is empty or too large")
    text = _json(await parser_call(settings.parser_url, "transcribe", data)).get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 50_000:
        raise HTTPException(422, "Transcript unavailable")
    await reauthorize(request, owner)
    return {"text": text}


@router.post("/media/speech")
async def speech(body: _Speech, request: Request, owner: str = Depends(current_user)):
    content = await parser_call(
        settings.parser_url, "speech", body.text.encode("utf-8"), limit=MAX_AUDIO
    )
    await reauthorize(request, owner)
    return _download(content)


@router.post("/threads/{thread_id}/image")
async def generate(
    thread_id: str, body: _Image, request: Request, owner: str = Depends(current_user),
):
    store = request_store(request)
    await _thread(store, owner, thread_id)
    payload: dict[str, Any] = {"prompt": body.prompt, "region": body.region}
    if body.source_id:
        original = await _file(store, owner, thread_id, body.source_id)
        if not original["original"]:
            raise HTTPException(409, "Original image unavailable")
        payload["source"] = base64.b64encode(original["original"]).decode("ascii")
    image = await parser_call(
        settings.parser_url, "image", json.dumps(payload).encode(), limit=MAX_FILE_BYTES,
    )
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(502, "Invalid generated image")
    if body.source_id:
        await _file(store, owner, thread_id, body.source_id)
    await reauthorize(request, owner)
    name = ("edit-" if body.source_id else "image-") + uuid.uuid4().hex[:12] + ".png"
    try:
        result = await asyncio.to_thread(
            store.add_file, owner, thread_id, name,
            "Generated locally. Requested description (not a verified observation): " + body.prompt,
            max_files=MAX_FILES_PER_THREAD, original=image, media_type="image/png",
        )
    except ValueError as exc:
        raise HTTPException(413, "Attachment limit reached") from exc
    if not result:
        raise HTTPException(404, "Conversation unavailable")
    return result
