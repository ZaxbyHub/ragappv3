"""Offline, single-input text extraction for the General Chat parser worker."""

from __future__ import annotations

import io
from pathlib import PurePosixPath

import anyio.to_process
from fastapi import FastAPI, HTTPException, Query, Request

MAX_EXTRACTED_CHARS = 120_000
MAX_PDF_PAGES = 40


def extract_text(filename: str, content: bytes) -> str:
    """Extract bounded UTF-8 text from one text, Markdown or text PDF input."""
    suffix = PurePosixPath(filename.replace("\\", "/")).suffix.lower()
    if suffix in {".txt", ".md"}:
        try:
            extracted = content.decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=415, detail="file must contain UTF-8 text"
            ) from exc
        if "\x00" in extracted:
            raise HTTPException(status_code=415, detail="binary text files are unsupported")
    elif suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            raise HTTPException(
                status_code=415, detail="PDF text extraction is unavailable"
            ) from exc
        try:
            reader = PdfReader(io.BytesIO(content), strict=True)
            if reader.is_encrypted:
                raise HTTPException(status_code=415, detail="encrypted PDFs are unsupported")
            if len(reader.pages) > MAX_PDF_PAGES:
                raise HTTPException(status_code=413, detail="PDF page limit exceeded")
            pieces: list[str] = []
            total = 0
            for page in reader.pages:
                piece = page.extract_text() or ""
                total += len(piece)
                if total > MAX_EXTRACTED_CHARS:
                    raise HTTPException(
                        status_code=413, detail="extracted text limit exceeded"
                    )
                pieces.append(piece)
            extracted = "\n".join(pieces)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=415, detail="PDF could not be read") from exc
    else:
        raise HTTPException(status_code=415, detail="unsupported file type")

    if len(extracted) > MAX_EXTRACTED_CHARS:
        raise HTTPException(status_code=413, detail="extracted text limit exceeded")
    if not extracted.strip():
        raise HTTPException(status_code=415, detail="file contains no extractable text")
    return extracted


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def _parse(name: str, data: bytes) -> tuple[int, str]:
    try:
        return 200, extract_text(name, data)
    except HTTPException as exc:
        return exc.status_code, str(exc.detail)


@app.post("/extract")
async def extract(request: Request, name: str = Query(min_length=1, max_length=255)):
    payload = bytearray()
    try:
        with anyio.fail_after(15):
            async for chunk in request.stream():
                if len(payload) + len(chunk) > 5 * 1024 * 1024:
                    raise HTTPException(413, "Attachment too large")
                payload.extend(chunk)
            if PurePosixPath(name).suffix.lower() == ".pdf":
                status, text = await anyio.to_process.run_sync(
                    _parse, name, bytes(payload), cancellable=True
                )
            else:
                status, text = _parse(name, bytes(payload))
    except TimeoutError as exc:
        raise HTTPException(408, "Attachment processing timed out") from exc
    if status != 200:
        raise HTTPException(status, text)
    return {"text": text}
