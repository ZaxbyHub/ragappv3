"""Launch only. Meridian never receives General Chat content."""
from fastapi import APIRouter, Depends, HTTPException, Response

from app.api.deps import get_current_active_user
from app.config import settings, settings_publication_lock
from app.general_access import (
    approved_endpoint,
    generation,
    grant_file,
    issue,
    launch_origin,
)
from app.security import csrf_protect

router = APIRouter(prefix="/general-chat")


def _available() -> bool:
    return bool(settings.users_enabled and settings.general_chat_enabled
                and launch_origin() and grant_file()
                and (not settings.donsetch_url or approved_endpoint(settings.donsetch_url)))


@router.get("/capabilities")
def capabilities(user: dict = Depends(get_current_active_user)):
    return {"enabled": _available()}


@router.post("/launch")
def launch(
    response: Response,
    # Sample before authentication. Revocation during either dependency
    # invalidates this launch, even if it completed in another thread.
    epoch: int = Depends(generation),
    user: dict = Depends(get_current_active_user),
    _csrf_token: str = Depends(csrf_protect),
):
    with settings_publication_lock:
        path = grant_file()
        if not _available() or path is None:
            raise HTTPException(404, "General Chat unavailable")
        response.headers["Cache-Control"] = "no-store"
        token = issue(user["id"], settings.donsetch_url, epoch)
        if token is None:
            raise HTTPException(409, "Sign-in state changed. Reopen General Chat.")
        return {"origin": launch_origin(), "token": token}
