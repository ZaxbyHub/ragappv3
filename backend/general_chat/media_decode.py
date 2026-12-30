"""Bounded media decoding and local observations, inside the networkless parser."""

from __future__ import annotations

import asyncio
import io
import math
import wave
from contextlib import suppress
from pathlib import Path
from typing import Any

import anyio.to_process
from fastapi import HTTPException

from . import local_media

IMAGE = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO = {".mp3", ".m4a", ".ogg", ".wav", ".flac", ".weba"}
VIDEO = {".mp4", ".webm", ".mov", ".mkv"}
WIDTH, HEIGHT, FRAMES = 640, 360, 6
FRAME_BYTES = WIDTH * HEIGHT * 3
OCR = "/usr/bin/tesseract"
FFMPEG = "/usr/bin/ffmpeg"
MAX_PIXELS = 12_000_000
MAX_DECODED_IMAGE = 16 * 1024 * 1024


def _png(image: Any, *, media_limit: int = MAX_DECODED_IMAGE) -> bytes:
    # Never return EXIF data, profiles, comments or provider-defined metadata.
    image.info.clear()
    stream = io.BytesIO()
    image.save(stream, "PNG")
    if stream.tell() > media_limit:
        raise ValueError("Image exceeds limit")
    return stream.getvalue()


def _read_image(content: bytes):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as source:
        if (source.width * source.height > MAX_PIXELS
                or max(source.size) > 10_000 or getattr(source, "is_animated", False)):
            raise ValueError("Image dimensions unsupported")
        return ImageOps.exif_transpose(source).convert("RGBA")


def image_preview(data: bytes, *, frame: bool = False) -> bytes:
    from PIL import Image

    image = Image.frombytes("RGB", (WIDTH, HEIGHT), data) if frame else _read_image(data)
    image.thumbnail((2048, 2048))
    return _png(image)


def editing_inputs(data: bytes, region: list[float]) -> tuple[bytes, bytes]:
    from PIL import Image

    source = _read_image(data)
    if len(region) != 4 or not all(math.isfinite(v) and 0 <= v <= 1 for v in region):
        raise ValueError("Invalid edit area")
    x0, y0, x1, y1 = region
    box = (int(x0 * source.width), int(y0 * source.height),
           math.ceil(x1 * source.width), math.ceil(y1 * source.height))
    if x0 >= x1 or y0 >= y1:
        raise ValueError("Select a nonempty edit area")
    mask = Image.new("RGBA", source.size, (0, 0, 0, 255))
    mask.paste((0, 0, 0, 0), box=box)
    return _png(source), _png(mask)


def checked_image(raw: bytes, original: bytes | None, mask: bytes | None) -> bytes:
    from PIL import Image

    result = _read_image(raw)
    if original is not None:
        assert mask is not None
        before, stencil = _read_image(original), _read_image(mask)
        if before.size != result.size or stencil.size != result.size:
            raise ValueError("Dimensions changed during edit")
        result = Image.composite(before, result, stencil.getchannel("A"))
        if before.tobytes() == result.tobytes():
            raise ValueError("Image was unchanged")
    return _png(result, media_limit=local_media.MAX_IMAGE)


def render_page(data: bytes, index: int) -> bytes:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(data)
    try:
        page = doc[index]
        try:
            width, height = page.get_size()
            if not (0 < width <= 20_000 and 0 < height <= 20_000):
                raise ValueError("Invalid page dimensions")
            bitmap = page.render(scale=min(2.0, 2048 / max(width, height)), may_draw_forms=False)
            try:
                return _png(bitmap.to_pil())
            finally:
                bitmap.close()
        finally:
            page.close()
    finally:
        doc.close()


async def _decode(command: tuple[str, ...], content: bytes, limit: int, seconds: int) -> bytes:
    """No shell, filenames, network, inherited credentials or unbounded pipes."""
    if command[0] not in {OCR, FFMPEG} or not Path(command[0]).is_file():
        raise HTTPException(503, "Local decoder unavailable")
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=64 * 1024,
        cwd="/", env={"LANG": "C.UTF-8", "OMP_THREAD_LIMIT": "1"},
    )

    async def feed() -> None:
        assert process.stdin is not None
        try:
            for pos in range(0, len(content), 65_536):
                process.stdin.write(content[pos:pos + 65_536])
                await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            process.stdin.close()

    feeder = asyncio.create_task(feed())
    output = bytearray()
    try:
        assert process.stdout is not None
        async with asyncio.timeout(seconds):
            while chunk := await process.stdout.read(65_536):
                if len(output) + len(chunk) > limit:
                    raise HTTPException(413, "Decoder output exceeded limit")
                output.extend(chunk)
            if await process.wait() != 0:
                raise HTTPException(415, "Unsupported or unreadable media")
            return bytes(output)
    finally:
        feeder.cancel()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        # A full, paused pipe can keep asyncio's child-wait callback pending.
        # Drain the remaining kernel buffers after termination.
        if process.stdout is not None:
            while await process.stdout.read(65_536):
                pass
        await process.wait()
        await asyncio.gather(feeder, return_exceptions=True)


def read_tsv(content: bytes) -> str:
    lines: list[str] = []
    line: tuple[str, ...] = ()
    words: list[str] = []
    low = False
    bounds = [0, 0, 0, 0]

    def flush() -> None:
        if words:
            label = ",".join(map(str, bounds))
            lines.append(f"[{label}{', low confidence' if low else ''}] " + " ".join(words))

    for row in content.decode("utf-8", "replace").splitlines():
        fields = row.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5" or not fields[-1].strip():
            continue
        try:
            x, y, w, h = map(int, fields[6:10])
            score = float(fields[10])
        except ValueError:
            continue
        if not (0 <= score <= 100 and min(x, y, w, h) >= 0):
            continue
        key = tuple(fields[1:5])
        if line != key:
            flush()
            line, words, low, bounds = key, [], False, [x, y, x + w, y + h]
        low = low or score < 70
        bounds = [min(bounds[0], x), min(bounds[1], y),
                  max(bounds[2], x + w), max(bounds[3], y + h)]
        words.append(fields[11])
    flush()
    return "\n".join(lines)


async def observe(png: bytes, *, vision: bool = True) -> str:
    parts: list[str] = []
    try:
        raw = await _decode((OCR, "stdin", "stdout", "tsv"), png, 1_048_576, 8)
        text = read_tsv(raw)
        parts.append("OCR [left,top,right,bottom in preview pixels]\n" + text
                     if text else "OCR found no readable words.")
    except (HTTPException, OSError, TimeoutError):
        parts.append("OCR unavailable for this page or image.")
    if vision:
        try:
            parts.append("Local visual description (may be inaccurate)\n" + await local_media.describe(png))
        except (HTTPException, OSError, TimeoutError):
            parts.append("No local visual description. Do not infer unseen details.")
    return "\n".join(parts)


# Force a small set of stream demuxers. Never follow playlists, nested files,
# device paths or URLs provided by an attachment.
_DEMUX = (
    FFMPEG, "-nostdin", "-v", "error", "-threads", "1", "-filter_threads", "1",
    "-max_alloc", "67108864", "-protocol_whitelist", "pipe",
    "-format_whitelist", "mov,matroska,webm,mp3,ogg,wav,flac",
    "-i", "pipe:0", "-threads", "1", "-map_metadata", "-1", "-sn", "-dn",
)


def _wav(samples: bytes, channels: int, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as stream:
        stream.setnchannels(channels)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(samples)
    return buf.getvalue()


def checked_wav(data: bytes) -> bytes:
    try:
        with wave.open(io.BytesIO(data), "rb") as stream:
            channels, rate = stream.getnchannels(), stream.getframerate()
            count = stream.getnframes()
            if (stream.getsampwidth() != 2 or channels not in (1, 2)
                    or not 8000 <= rate <= 48_000 or not 0 < count <= rate * 180):
                raise ValueError
            samples = stream.readframes(count)
            if len(samples) != count * channels * 2:
                raise ValueError
            return _wav(samples, channels, rate)
    except (EOFError, ValueError, wave.Error) as exc:
        raise HTTPException(502, "Unsupported narration audio") from exc


async def audio_text(content: bytes, *, seconds: int = 120) -> str:
    raw = await _decode(
        (*_DEMUX, "-vn", "-t", str(seconds + 1), "-ac", "1", "-ar", "16000",
         "-f", "s16le", "pipe:1"),
        content, 32_000 * (seconds + 1), 12,
    )
    if not raw or len(raw) % 2:
        raise HTTPException(415, "Unreadable audio")
    if len(raw) > 32_000 * seconds:
        raise HTTPException(413, "Audio exceeds duration limit")
    return await local_media.transcribe(_wav(raw, 1, 16_000))


async def video_text(content: bytes) -> str:
    command = (*_DEMUX, "-an", "-t", "30", "-frames:v", str(FRAMES),
               "-vf", "fps=fps=1/5:round=up,scale=640:360:force_original_aspect_ratio=decrease,"
               "pad=640:360:(ow-iw)/2:(oh-ih)/2", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")
    try:
        raw = await _decode(command, content, FRAME_BYTES * FRAMES, 15)
    except HTTPException as exc:
        # MediaRecorder often produces an audio-only WebM for dictation.
        if exc.status_code != 415:
            raise
        return await audio_text(content)
    if not raw or len(raw) % FRAME_BYTES:
        raise HTTPException(415, "No usable video frames")
    observations = [
        "Video samples cover at most the first 30 seconds, about every five seconds. "
        "Events between samples or beyond this interval may be missed."
    ]
    for i in range(len(raw) // FRAME_BYTES):
        png = await anyio.to_process.run_sync(
            _frame, raw[i * FRAME_BYTES:(i + 1) * FRAME_BYTES], cancellable=True
        )
        observations.append(f"[Sample near {5 * i} s]\n" + await observe(png))
    try:
        observations.append("Audio transcript\n" + await audio_text(content, seconds=30))
    except (HTTPException, OSError, TimeoutError):
        observations.append("Audio unavailable or longer than 30 seconds. No transcript used.")
    return "\n".join(observations)


def _frame(raw: bytes) -> bytes:
    return image_preview(raw, frame=True)
