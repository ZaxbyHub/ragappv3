"""Read only General Chat grants. No Meridian cookies, secrets or database access."""
import hashlib
import json
import socket

from fastapi import HTTPException, Request

from .config import settings
from .readiness import embedded


class AuthorizationUnavailable(HTTPException):
    def __init__(self):
        super().__init__(503, "Sign-in unavailable")


def read_grant(digest: bytes):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect(str(settings.grant_dir / "grants.sock"))
        client.sendall(digest)
        with client.makefile("rb") as reader:
            return json.loads(reader.readline(1024))


def current_user(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or len(token) != 43 or not token.isascii():
        raise HTTPException(401, "Open General Chat from Meridian")
    if not settings.configured():
        raise HTTPException(503, "General Chat is not configured")
    digest = hashlib.sha256(token.encode("ascii")).digest()
    try:
        row = read_grant(digest)
    except (OSError, ValueError) as exc:
        raise AuthorizationUnavailable() from exc
    if row is None:
        raise HTTPException(401, "Reopen General Chat from Meridian")
    if (not isinstance(row, list) or len(row) != 2
            or not all(isinstance(value, str) for value in row) or not row[0].strip()):
        raise AuthorizationUnavailable()
    subject, endpoint = row
    # Embedded grants carry only an opaque settings revision. The worker
    # matches it against live settings before accepting each research job.
    if endpoint and not embedded() and endpoint not in settings.endpoints:
        raise HTTPException(503, "Research endpoint unavailable")
    request.state.donsetch_url = endpoint
    request.state.grant_digest = digest.hex()
    return subject
