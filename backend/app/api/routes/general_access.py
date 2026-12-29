"""Authenticated discovery and scoped grants for both General Chat modes."""
import asyncio

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.deps import get_current_active_user, get_db, require_admin_role
from app.api.routes.general_bridge import embedded, readiness
from app.config import settings, settings_publication_lock
from app.general_access import (
    approved_endpoint,
    broker_available,
    chat_identity,
    generation,
    grant_file,
    issue,
    launch_origin,
    research_revision,
)
from app.limiter import limiter
from app.models.db_lease import to_thread_on_connection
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


def _research_target() -> str:
    endpoint = settings.donsetch_url
    if embedded():
        return research_revision() if approved_endpoint(endpoint) else ""
    return endpoint


@router.post("/test-donsetch")
@limiter.limit(settings.admin_rate_limit)
async def check_donsetch(
    request: Request,
    _admin: dict = Depends(require_admin_role),
    _csrf_token: str = Depends(csrf_protect),
):
    """Verify the saved endpoint without performing public research."""
    return await _probe_donsetch(public=False)


@router.post("/probe-donsetch")
@limiter.limit(settings.admin_rate_limit)
async def probe_donsetch(
    request: Request,
    _admin: dict = Depends(require_admin_role),
    _csrf_token: str = Depends(csrf_protect),
):
    """Run one fixed public lookup and read only after an explicit admin action."""
    return await _probe_donsetch(public=True)


async def _probe_donsetch(*, public: bool):
    with settings_publication_lock:
        if not embedded() or not _available() or not (revision := _research_target()):
            raise HTTPException(409, "Enable General Chat and save a Donsetch endpoint first.")
    try:
        operation = "probe" if public else "test"
        async with asyncio.timeout(55 if public else 25), httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds="/app/research/worker.sock", trust_env=False),
            trust_env=False, follow_redirects=False, timeout=54 if public else 24,
        ) as client:
            async with client.stream("POST", f"http://worker/{operation}", json={"endpoint": revision}) as result:
                if result.status_code == 204 and research_revision() == revision:
                    return {"ok": True}
    except (httpx.HTTPError, TimeoutError, OSError):
        pass
    raise HTTPException(503, "Could not verify Donsetch. Check the saved settings and research worker.")


@router.get("/capabilities")
def capabilities(user: dict = Depends(get_current_active_user), discovery: bool = False):
    if embedded():
        enabled = _available()
        if discovery:
            return {"enabled": enabled, "embedded": True}
        ready, web = readiness() if enabled else (False, False)
        return {"enabled": enabled, "embedded": True, "ready": ready,
                "web_ready": ready and web and bool(_research_target())}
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
    if not _available():
        raise HTTPException(404, "General Chat unavailable")
    identity = await to_thread_on_connection(db, chat_identity, db, user["id"])
    if identity is None:
        raise HTTPException(409, "Sign-in state changed. Reopen General Chat.")
    with settings_publication_lock:
        path = grant_file()
        if not _available() or path is None:
            raise HTTPException(404, "General Chat unavailable")
        if not broker_available():
            raise HTTPException(503, "General Chat grant broker unavailable")
        response.headers["Cache-Control"] = "no-store"
        token = issue(user["id"], _research_target(), epoch, identity=identity)
        if token is None:
            raise HTTPException(409, "Sign-in state changed. Reopen General Chat.")
        origin = "" if embedded() else launch_origin()
    await drained_unit(drain_audit(safe_record_security_event(
        db, event_type="general_chat.launch", actor=user, request=request,
    )))
    return {"origin": origin, "token": token}
