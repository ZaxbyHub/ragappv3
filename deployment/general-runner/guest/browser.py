#!/usr/bin/python3 -I
"""Pinned, unprivileged action installed only in a qualified offline guest."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

ORIGIN = "https://preview.invalid"
ROOT = Path("/run/meridian-input")
MIME = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".json": "application/json",
    ".png": "image/png", ".svg": "image/svg+xml", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm", ".glb": "model/gltf-binary", ".gltf": "model/gltf+json",
    ".bin": "application/octet-stream", ".csv": "text/csv",
}
KEYS = frozenset({"ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Enter", "Escape", " "})
CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; "
    "img-src 'self' data: blob:; font-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; connect-src 'self'; worker-src 'none'"
)


def asset(url: str) -> tuple[Path, str] | None:
    """Resolve only files in the validated, immutable input snapshot."""
    if len(url) > 2048 or not url.startswith(ORIGIN + "/"):
        return None
    try:
        name = unquote(urlsplit(url).path[1:], errors="strict") or "index.html"
        relative = PurePosixPath(name)
        if (not relative.parts or relative.is_absolute() or str(relative) != name or ".." in relative.parts
                or "\\" in name or any(ord(c) < 32 or c in ":\x7f" for c in name)):
            return None
        path = ROOT / relative
        mime = MIME.get(path.suffix.lower())
        if (mime and path.resolve(strict=True) == path and path.is_file()
                and path.stat().st_size <= 20 * 1024 * 1024):
            return path, mime
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def serve(route) -> None:
    hit = asset(route.request.url) if route.request.method == "GET" else None
    if hit is None:
        route.abort()
        return
    path, content_type = hit
    route.fulfill(status=200, path=str(path), content_type=content_type, headers={
        "Content-Security-Policy": CSP, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


def dispatch(page, event: dict) -> None:
    if not isinstance(event, dict):
        raise ValueError("invalid input")
    kind = event.get("kind")
    if (kind in ("keydown", "keyup") and set(event) == {"kind", "key"}
            and isinstance(event["key"], str) and event["key"] in KEYS):
        handler = page.keyboard.down if kind == "keydown" else page.keyboard.up
        handler("Space" if event["key"] == " " else event["key"])
    elif (kind == "click" and set(event) == {"kind", "x", "y"}
          and all(type(event[k]) is int and 0 <= event[k] <= 4096 for k in ("x", "y"))):
        page.mouse.click(min(639, event["x"] * 640 // 4096), min(359, event["y"] * 360 // 4096))
    else:
        raise ValueError("unavailable input")


def render(page, incoming, outgoing) -> None:
    for _ in range(150):
        if not page.url.startswith(ORIGIN + "/"):
            raise ValueError("preview left the project")
        image = page.screenshot(type="png", timeout=2500)
        if not 0 < len(image) <= 1024 * 1024:
            raise ValueError("frame size")
        outgoing.write(len(image).to_bytes(4, "big"))
        outgoing.write(image)
        outgoing.flush()
        line = incoming.readline(4097)
        if not line.endswith(b"\n") or len(line) > 4096:
            raise ValueError("input limit")
        if line == b"null\n":
            return
        events = json.loads(line)
        if not isinstance(events, list) or len(events) > 32:
            raise ValueError("input limit")
        for event in events:
            dispatch(page, event)
    raise ValueError("preview frame budget exhausted")


def main() -> None:
    from playwright.sync_api import sync_playwright

    if os.geteuid() == 0 or Path.cwd() != ROOT or not asset(ORIGIN + "/"):
        raise RuntimeError("missing isolated project")
    os.environ.update({"HOME": "/tmp", "XDG_CACHE_HOME": "/tmp/cache", "XDG_CONFIG_HOME": "/tmp/config"})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path="/opt/meridian/chromium/chrome", headless=True, chromium_sandbox=True, timeout=8000,
        )
        try:
            context = browser.new_context(
                viewport={"width": 640, "height": 360}, device_scale_factor=1,
                accept_downloads=False, service_workers="block", offline=True,
            )
            context.route("**/*", serve)
            page = context.new_page()
            page.set_default_timeout(2500)
            context.on("page", lambda popup: popup.close())
            page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=5000)
            render(page, sys.stdin.buffer, sys.stdout.buffer)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
