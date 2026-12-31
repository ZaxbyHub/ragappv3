"""The explicit, same-site protocol shared by the relay and isolated app."""

from __future__ import annotations

import re

_ID = r"[0-9a-f]{32}"
_FILE = r"[1-9][0-9]{0,18}"
_THREAD = rf"threads/{_ID}"
_PROJECT = rf"projects/{_ID}"
_RUN = rf"runs/{_ID}"
_DOWNLOAD = re.compile(rf"{_THREAD}/attachments/{_FILE}/download")
_UPLOAD = re.compile(rf"{_THREAD}/files|media/transcribe")
_REVISION = re.compile(rf"{_PROJECT}/revisions")
_OPERATIONS = {
    "GET": re.compile(
        rf"config|threads|{_THREAD}(?:/export)?|{_DOWNLOAD.pattern}|tools|projects|"
        rf"{_THREAD}/attachments/{_FILE}/inspect|"
        rf"{_PROJECT}(?:/export|/revisions(?:/{_ID})?|/runs)?|{_RUN}(?:/frame)?"
    ),
    "POST": re.compile(
        rf"preferences|threads|{_THREAD}/(?:files|mode|plan|turn|save|details|branch|project|deliver)|"
        rf"projects|{_PROJECT}/(?:revisions|restore|import-attachment|export)|"
        rf"media/(?:transcribe|speech)|{_THREAD}/image|{_THREAD}/attachments/{_FILE}/calculate|"
        rf"runs|{_RUN}/(?:cancel|input|repair)"
    ),
    "DELETE": re.compile(rf"{_THREAD}(?:/files/{_FILE})?|{_PROJECT}"),
}


def supported(method: str, path: str) -> bool:
    return bool(len(path) <= 120 and method in _OPERATIONS and _OPERATIONS[method].fullmatch(path))


def multipart(path: str) -> bool:
    return bool(_UPLOAD.fullmatch(path))


def body_limit(path: str) -> int:
    if multipart(path):
        return 6 * 1024 * 1024
    if _REVISION.fullmatch(path):
        return 28 * 1024 * 1024
    if path.endswith(("/deliver", "/image")):
        return 2 * 1024 * 1024
    return 512 * 1024


def response_kind(path: str, status: int) -> str:
    if status == 200:
        if path.endswith("/turn"):
            return "application/x-ndjson"
        if path.startswith("projects/") and path.endswith("/export"):
            return "application/zip"
        if _DOWNLOAD.fullmatch(path) or path.endswith(("/deliver", "/frame", "/speech")):
            return "application/octet-stream"
    return "application/json"
