"""Offline parsing and authoring. No database, grant or research worker access."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any

import anyio.to_process
from fastapi import FastAPI, HTTPException, Query, Request, Response

from . import local_media, media_decode
from .office_models import OfficeDocumentLimitError, OfficeLimits
from .worksheet import Calculation, calculate

MAX_EXTRACTED_CHARS = 120_000
MAX_PDF_PAGES = 40
MAX_UPLOAD = 5 * 1024 * 1024
MAX_DOCUMENT = 12 * 1024 * 1024
OFFICE = {".docx", ".xlsx", ".pptx"}
UNSUPPORTED = {
    ".exe", ".dll", ".msi", ".so", ".dylib", ".bin", ".com", ".zip", ".rar",
    ".gz", ".7z", ".doc", ".xls", ".ppt", ".docm", ".xlsm", ".pptm", ".wasm",
}
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_work = asyncio.Lock()


def supported_file(filename: str) -> bool:
    return PurePosixPath(filename).suffix.lower() not in UNSUPPORTED


def _bounded(text: str) -> str:
    if len(text) > MAX_EXTRACTED_CHARS:
        raise HTTPException(413, "extracted text limit exceeded")
    if not text.strip():
        raise HTTPException(415, "file contains no extractable text")
    return text


def extract_text(filename: str, content: bytes) -> str:
    """Any UTF-8 source language is inert input, including HTML and scripts."""
    if not supported_file(filename):
        raise HTTPException(415, "unsupported file type")
    try:
        text = content.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise HTTPException(415, "file must contain UTF-8 text") from exc
    if "\x00" in text or any(ord(c) < 9 or 13 < ord(c) < 32 for c in text):
        raise HTTPException(415, "binary text files are unsupported")
    return _bounded(text)


def _office(name: str, data: bytes) -> str:
    from .office_extract import extract_office_document

    document = extract_office_document(data, name, limits=OfficeLimits(
        max_text_chars=MAX_EXTRACTED_CHARS, max_cells=12_000, max_blocks=4000
    ))
    parts: list[str] = []
    for block in document.blocks:
        source = block.source.model_dump(exclude_none=True, exclude={"part"})
        where = ", ".join(f"{k} {v}" for k, v in source.items())
        body = block.text or ""
        if block.rows:
            body += "\n" + "\n".join(json.dumps(row, ensure_ascii=False) for row in block.rows)
        if block.url:
            body += " " + block.url
        parts.append(f"[{block.kind} {where}] {body}")
    for sheet in document.sheets:
        if sheet.state != "visible":
            parts.append("[Hidden sheet excluded]")
            continue
        parts.append(f"[Sheet {sheet.name}]")
        for cell in sheet.cells:
            value = (f"{cell.formula} (cached value: {cell.cached_value!r}, not recalculated)"
                     if cell.formula else repr(cell.value))
            parts.append(f"{cell.coordinate} {value}")
    if document.truncated:
        parts.append("[Some input was omitted to fit the processing limits.]")
    parts.extend(f"[Parser note: {w}]" for w in document.warnings)
    return "\n".join(parts)


def _pdf(data: bytes) -> list[str]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted:
        raise ValueError("encrypted PDF")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise OfficeDocumentLimitError("page count")
    pages, size = [], 0
    for page in reader.pages:
        text = page.extract_text() or ""
        size += len(text)
        if size > MAX_EXTRACTED_CHARS:
            raise OfficeDocumentLimitError("page length")
        pages.append(text)
    return pages


async def _process(function, *args):
    try:
        return await anyio.to_process.run_sync(function, *args, cancellable=True)
    except OfficeDocumentLimitError as exc:
        raise HTTPException(413, "Document processing limit exceeded") from exc
    except Exception as exc:
        # Decoder errors include private text, filenames and internals.
        raise HTTPException(415, "This format could not be processed") from exc


async def _pdf_text(data: bytes) -> str:
    pages = await _process(_pdf, data)
    parts: list[str] = []
    scans = 0
    for index, page in enumerate(pages):
        if not page.strip():
            scans += 1
            if scans <= 6:
                try:
                    png = await _process(media_decode.render_page, data, index)
                    page = await media_decode.observe(png, vision=False)
                except HTTPException:
                    page = "OCR unavailable for this scanned page."
            else:
                page = "OCR skipped. Select six scanned pages at a time."
        parts.append(f"[Page {index + 1}]\n{page}")
    return _bounded("\n".join(parts))


async def _payload(request: Request, maximum: int = MAX_UPLOAD) -> bytes:
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > maximum:
            raise HTTPException(413, "Input too large")
        payload.extend(chunk)
    if not payload:
        raise HTTPException(400, "Empty input")
    return bytes(payload)


@asynccontextmanager
async def _job() -> AsyncIterator[None]:
    if _work.locked():
        raise HTTPException(429, "A local file is being processed. Retry shortly.")
    try:
        async with _work, asyncio.timeout(90):
            yield
    except TimeoutError as exc:
        raise HTTPException(408, "Local processing timed out") from exc


@app.post("/extract")
async def extract(request: Request, name: str = Query(min_length=1, max_length=255)):
    async with _job():
        data = await _payload(request)
        suffix = PurePosixPath(name).suffix.lower()
        if suffix == ".pdf":
            text = await _pdf_text(data)
        elif suffix in OFFICE:
            text = await _process(_office, name, data)
        elif suffix in media_decode.IMAGE:
            preview = await _process(media_decode.image_preview, data)
            text = await media_decode.observe(preview)
        elif suffix in media_decode.AUDIO:
            text = await media_decode.audio_text(data)
        elif suffix in media_decode.VIDEO:
            text = await media_decode.video_text(data)
        else:
            text = extract_text(name, data)
        return {"text": _bounded(text)}


@app.post("/capabilities")
async def capabilities():
    models = await local_media.capabilities()
    ffmpeg = Path(media_decode.FFMPEG).is_file()
    return {
        **models, "transcription": models["transcription"] and ffmpeg,
        "ocr": Path(media_decode.OCR).is_file(), "video": ffmpeg,
        "documents": ["docx", "xlsx", "pptx", "pdf", "csv"],
    }


def _document(payload: bytes) -> bytes:
    from .office_authoring import author_office, normalize_authoring_input
    from .office_models import OfficeAuthoringSpec

    request = json.loads(payload)
    if "spec" in request:
        spec = OfficeAuthoringSpec.model_validate(request["spec"])
    else:
        spec = normalize_authoring_input(
            request["text"], format=request["format"], title=request["title"]
        )
    result = author_office(spec, pdf_font_dir="/usr/share/fonts/truetype/dejavu")
    if not 0 < len(result.data) <= MAX_DOCUMENT:
        raise OfficeDocumentLimitError("output length")
    return result.data


@app.post("/deliver")
async def deliver(request: Request):
    async with _job():
        data = await _payload(request, 2 * 1024 * 1024)
        return Response(await _process(_document, data), media_type="application/octet-stream")


@app.post("/calculate")
async def calculate_range(request: Request, name: str = Query(min_length=1, max_length=255)):
    async with _job():
        raw = await _payload(request, 8 * 1024 * 1024)
        try:
            payload = json.loads(raw)
            content = base64.b64decode(payload["data"], validate=True)
            selected = Calculation.model_validate(payload["range"])
        except (ValueError, TypeError, KeyError, RecursionError):
            raise HTTPException(422, "Invalid calculation request") from None
        return await _process(calculate, name, content, selected)


@app.post("/transcribe")
async def transcribe(request: Request):
    async with _job():
        return {"text": _bounded(await media_decode.audio_text(await _payload(request)))}


@app.post("/speech")
async def speech(request: Request):
    async with _job():
        text = (await _payload(request, 32_000)).decode("utf-8")
        if not 0 < len(text.strip()) <= 4000:
            raise HTTPException(422, "Narration requires 1–4,000 characters")
        audio = media_decode.checked_wav(await local_media.narrate(text))
        return Response(audio, media_type="application/octet-stream")


@app.post("/image")
async def image(request: Request):
    async with _job():
        data: dict[str, Any] = json.loads(await _payload(request, 8 * 1024 * 1024))
        source = mask = None
        if data.get("source"):
            source, mask = await _process(
                media_decode.editing_inputs,
                base64.b64decode(data["source"], validate=True), data["region"],
            )
        raw = await local_media.create_image(data["prompt"], source, mask)
        checked = await _process(media_decode.checked_image, raw, source, mask)
        return Response(checked, media_type="application/octet-stream")
