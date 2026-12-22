"""Authenticated discovery and scoped grants for both General Chat modes."""
import os

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.deps import get_current_active_user, get_db
from app.api.routes.general_bridge import embedded, readiness
from app.config import settings, settings_publication_lock
from app.general_access import (
    approved_endpoint,
    broker_available,
    generation,
    grant_file,
    issue,
    launch_origin,
)
from app.security import csrf_protect
from app.services.security_audit import safe_record_security_event
from app.services.task_drain import drain_audit, drained_unit

router = APIRouter(prefix="/general-chat")


def _available() -> bool:
    if embedded():
        return bool(settings.users_enabled and settings.general_chat_enabled)
    return bool(settings.users_enabled and settings.general_chat_enabled
                and launch_origin() and grant_file()
                and (not settings.donsetch_url or approved_endpoint(settings.donsetch_url)))


def _endpoint() -> str:
    endpoint = settings.donsetch_url
    if embedded() and (not approved_endpoint(endpoint)
                       or endpoint != os.getenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT")):
        return ""
    return endpoint


@router.get("/capabilities")
def capabilities(user: dict = Depends(get_current_active_user), discovery: bool = False):
    if embedded():
        enabled = _available()
        if discovery:
            return {"enabled": enabled, "embedded": True}
        ready, web = readiness() if enabled else (False, False)
        return {"enabled": enabled, "embedded": True, "ready": ready,
                "web_ready": ready and web and bool(_endpoint())}
    return {"enabled": _available()}


@router.post("/launch")
async def launch(
    response: Response,
    request: Request,
    # Sample before authentication. Revocation during either dependency
    # invalidates this launch, even if it completed in another thread.
    epoch: int = Depends(generation),
    user: dict = Depends(get_current_active_user),
    _csrf_token: str = Depends(csrf_protect),
    db=Depends(get_db),
):
    with settings_publication_lock:
        path = grant_file()
        if not _available() or path is None:
            raise HTTPException(404, "General Chat unavailable")
        if not broker_available():
            raise HTTPException(503, "General Chat grant broker unavailable")
        response.headers["Cache-Control"] = "no-store"
        token = issue(user["id"], _endpoint(), epoch)
        if token is None:
            raise HTTPException(409, "Sign-in state changed. Reopen General Chat.")
        origin = "" if embedded() else launch_origin()
    await drained_unit(drain_audit(safe_record_security_event(
        db, event_type="general_chat.launch", actor=user, request=request,
    )))
    return {"origin": origin, "token": token}
