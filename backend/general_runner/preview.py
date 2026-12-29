"""Bounded host side of the offline guest's preview protocol.

Only the latest complete image is retained. The browser and project run in
the guest, with no partition, filesystem, network or debugging port shared
with this process.
"""
from __future__ import annotations

import json
import os
import select
import struct
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable
from typing import BinaryIO
from zlib import crc32

PROFILE = "browser-preview-v1"
MAX_FRAME = 1024 * 1024
MAX_INPUTS = 32
MAX_FRAMES = 150
MAX_BYTES = 96 * MAX_FRAME
KEYS = frozenset({"ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Enter", "Escape", " "})


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc32(kind + data))


def _canonical_png(image: bytes) -> bytes:
    # A budget on compressed bytes alone is insufficient. The pinned browser
    # always emits an opaque or RGBA 640 x 360, 8-bit, single-frame PNG.
    if not 50 <= len(image) <= MAX_FRAME or image[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("invalid preview image")
    offset = 8
    content = bytearray()
    header = b""
    stride = 0
    for index in range(256):
        if offset + 12 > len(image):
            break
        length, kind = struct.unpack_from(">I4s", image, offset)
        end = offset + 8 + length
        if end + 4 > len(image) or crc32(image[offset + 4:end]) != struct.unpack_from(">I", image, end)[0]:
            break
        if index == 0:
            if kind != b"IHDR" or length != 13:
                break
            width, height, bits, color, compression, encoding, interlace = struct.unpack_from(">IIBBBBB", image, offset + 8)
            if ((width, height, bits) != (640, 360, 8) or color not in (2, 6)
                    or compression or encoding or interlace):
                break
            header = image[offset + 8:end]
            stride = 1 + width * (3 if color == 2 else 4)
        elif kind == b"IDAT":
            content.extend(image[offset + 8:end])
        elif kind == b"IEND" and length == 0 and content and end + 4 == len(image):
            # Rebuild only the validated scanlines. Never relay ancillary
            # metadata, a second image or the guest's compressed stream.
            decoder = zlib.decompressobj()
            try:
                pixels = decoder.decompress(content, stride * 360 + 1)
            except zlib.error as exc:
                raise ValueError("invalid preview stream") from exc
            if (len(pixels) != stride * 360 or not decoder.eof or decoder.unused_data
                    or decoder.unconsumed_tail or max(pixels[::stride]) > 4):
                break
            return (image[:8] + _chunk(b"IHDR", header)
                    + _chunk(b"IDAT", zlib.compress(pixels, 1)) + _chunk(b"IEND", b""))
        elif kind not in {b"sRGB", b"gAMA", b"cHRM", b"pHYs"} or length > 64:
            break
        offset = end + 4
    raise ValueError("invalid preview image")


def _event(value: dict) -> dict:
    kind = value.get("kind")
    if (kind in ("keydown", "keyup") and set(value) == {"kind", "key"}
            and isinstance(value["key"], str) and value["key"] in KEYS):
        return {"kind": kind, "key": value["key"]}
    if (kind == "click" and set(value) == {"kind", "x", "y"}
            and all(type(value[k]) is int and 0 <= value[k] <= 4096 for k in ("x", "y"))):
        return {"kind": kind, "x": value["x"], "y": value["y"]}
    raise ValueError("invalid input")


class Preview:
    def __init__(self, run_id: str, cancelled: threading.Event):
        self.run_id = run_id
        self.cancelled = cancelled
        self._lock = threading.Lock()
        self._current: bytes | None = None
        self._queue: deque[dict] = deque()

    def frame(self) -> bytes:
        with self._lock:
            if self.cancelled.is_set() or self._current is None:
                raise ValueError("preview unavailable")
            return self._current

    def input(self, value: dict) -> None:
        with self._lock:
            if self.cancelled.is_set() or self._current is None or len(self._queue) >= MAX_INPUTS:
                raise ValueError("preview busy")
            self._queue.append(_event(value))

    def _publish(self, image: bytes) -> None:
        canonical = _canonical_png(image)
        with self._lock:
            self._current = canonical

    def _take(self) -> bytes:
        with self._lock:
            events = list(self._queue)
            self._queue.clear()
        return json.dumps(events, separators=(",", ":")).encode("ascii") + b"\n"

    def _check_time(self, deadline: float) -> None:
        if self.cancelled.is_set() or time.monotonic() >= deadline:
            raise TimeoutError("preview interrupted")

    def _read(self, stream: BinaryIO, length: int, deadline: float) -> bytes:
        result = bytearray()
        while len(result) < length:
            self._check_time(deadline)
            if select.select([stream], [], [], 0.08)[0]:
                data = os.read(stream.fileno(), min(65536, length - len(result)))
                if not data:
                    raise ValueError("incomplete preview frame")
                result.extend(data)
        return bytes(result)

    def _write(self, stream: BinaryIO, data: bytes, deadline: float) -> None:
        offset = 0
        while offset < len(data):
            self._check_time(deadline)
            if select.select([], [stream], [], 0.08)[1]:
                written = os.write(stream.fileno(), data[offset:offset + 65536])
                if written <= 0:
                    raise ValueError("preview write failed")
                offset += written

    def exchange(
        self, reader: BinaryIO, writer: BinaryIO, payload: bytes, deadline: float, ready: Callable[[], None],
    ) -> bool:
        os.set_blocking(reader.fileno(), False)
        os.set_blocking(writer.fileno(), False)
        if self._read(reader, 6, deadline) != b"READY\n":
            raise ValueError("invalid guest preamble")
        self._write(writer, payload, deadline)
        start = time.monotonic()
        # Boot, browser startup and cleanup all consume the same host budget.
        lease_end = min(deadline - 4, start + 40)
        remaining = MAX_BYTES
        for index in range(MAX_FRAMES):
            size = int.from_bytes(self._read(reader, 4, deadline), "big")
            if not 0 < size <= min(MAX_FRAME, remaining):
                raise ValueError("preview output exceeds budget")
            image = self._read(reader, size, deadline)
            remaining -= size
            self._publish(image)
            if index == 0:
                ready()
            self._check_time(deadline)
            if time.monotonic() >= lease_end:
                self._write(writer, b"null\n", deadline)
                return self._read(reader, 4, deadline) == bytes(4) and not self.cancelled.is_set()
            # Exactly one outstanding frame. A slow consumer cannot build a
            # backlog of bitmaps or trigger unbounded writes into the guest.
            self.cancelled.wait(0.28)
            self._write(writer, self._take(), deadline)
        return False
