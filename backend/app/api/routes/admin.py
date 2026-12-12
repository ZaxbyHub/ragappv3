"""Admin routes for managing feature toggles."""

import asyncio
import hashlib
import hmac
import logging
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.api.deps import (
    get_db,
    get_maintenance_service,
    get_secret_manager,
    get_toggle_manager,
)
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import admin_scope_fingerprint, csrf_protect, require_scope
from app.services.maintenance import MaintenanceAudit, MaintenanceService
from app.services.secret_manager import SecretManager
from app.services.toggle_manager import ToggleManager

router = APIRouter(prefix="/admin", tags=["admin"])

logger = logging.getLogger(__name__)


class TogglePayload(BaseModel):
    feature: str
    enabled: bool


class MaintenancePayload(BaseModel):
    enabled: bool
    reason: str = ""


class MaintenanceResponse(BaseModel):
    enabled: bool
    reason: str
    version: int
    updated_at: str | None


def _compute_hmac(key: bytes, feature: str, enabled: bool, user_id: str | None, ip: str | None) -> tuple[str, str]:
    timestamp = datetime.now(timezone.utc).isoformat()
    message = f"{feature}|{int(enabled)}|{user_id or ''}|{ip or ''}|{timestamp}"
    digest = hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest, timestamp


def _maintenance_response(service: MaintenanceService) -> MaintenanceResponse:
    flag = service.get_flag()
    return MaintenanceResponse(
        enabled=flag.enabled,
        reason=flag.reason,
        version=flag.version,
        updated_at=flag.updated_at,
    )


def _write_toggle_with_audit(
    conn: sqlite3.Connection,
    toggle_manager: ToggleManager,
    feature: str,
    enabled: bool,
    user_id: str | None,
    ip: str | None,
    key_version: str,
    hmac_digest: str,
    timestamp: str,
) -> None:
    if conn.in_transaction:
        conn.rollback()
    try:
        conn.execute("BEGIN IMMEDIATE")
        toggle_manager.set_toggle_on_connection(conn, feature, enabled)
        conn.execute(
            """
            INSERT INTO audit_toggle_log(feature, enabled, user_id, ip, timestamp, key_version, hmac_sha256)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                feature,
                int(enabled),
                user_id,
                ip,
                timestamp,
                key_version,
                hmac_digest,
            ),
        )
        # Commit and cache publish are one atomic step (issue #603): two
        # concurrent toggle writers must never publish out of commit order.
        toggle_manager.commit_and_publish(conn, feature, enabled)
    except Exception:
        conn.rollback()
        raise


@router.post("/toggles")
async def set_toggle(
    payload: TogglePayload,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    toggle_manager: ToggleManager = Depends(get_toggle_manager),
    secret_manager: SecretManager = Depends(get_secret_manager),
    auth: dict = Depends(require_scope("admin:config")),
    _csrf_token: str = Depends(csrf_protect),
):
    key, key_version = secret_manager.get_hmac_key()
    # Audit identity is the non-secret scope fingerprint, never the bearer
    # token (issue #709 class (a)): the token must not live in a durable
    # audit column or an HMAC message derived into one.
    actor = admin_scope_fingerprint(auth.get("user_id", ""))
    try:
        hmac_digest, timestamp = _compute_hmac(
            key,
            payload.feature,
            payload.enabled,
            actor,
            request.client.host if request.client else None,
        )
    except Exception:
        logger.exception("Failed to compute audit HMAC for feature toggle")
        raise HTTPException(status_code=500, detail="Failed to compute audit HMAC")
    try:
        await to_thread_on_connection(conn,
            _write_toggle_with_audit,
            conn,
            toggle_manager,
            payload.feature,
            payload.enabled,
            actor,
            request.client.host if request.client else None,
            key_version,
            hmac_digest,
            timestamp,
        )
    except sqlite3.Error:
        logger.exception("Failed to update feature toggle")
        raise HTTPException(status_code=500, detail="Failed to update toggle")
    except RuntimeError:
        # Issue #724 (S06-SK-06): the pool raises RuntimeError on checkout
        # exhaustion/closure — a different failure class from sqlite3.Error,
        # mapped to 503 (dependency unavailable), not the write-failure 500.
        logger.exception("Feature toggle dependency unavailable")
        raise HTTPException(status_code=503, detail="Toggle storage temporarily unavailable")
    return {"feature": payload.feature, "enabled": payload.enabled, "hmac": hmac_digest}


@router.get("/maintenance", response_model=MaintenanceResponse)
async def get_maintenance(
    service: MaintenanceService = Depends(get_maintenance_service),
    _auth: dict = Depends(require_scope("admin:config")),
) -> MaintenanceResponse:
    """Return current write-blocking maintenance flag state."""
    return await asyncio.to_thread(_maintenance_response, service)


@router.post("/maintenance", response_model=MaintenanceResponse)
async def set_maintenance(
    payload: MaintenancePayload,
    request: Request,
    service: MaintenanceService = Depends(get_maintenance_service),
    secret_manager: SecretManager = Depends(get_secret_manager),
    auth: dict = Depends(require_scope("admin:config")),
    _csrf_token: str = Depends(csrf_protect),
) -> MaintenanceResponse:
    """Set write-blocking maintenance flag state."""
    key, key_version = secret_manager.get_hmac_key()
    ip = request.client.host if request.client else None
    # Non-secret audit identity (issue #709 class (a)) — see set_toggle.
    actor = admin_scope_fingerprint(auth.get("user_id", ""))
    try:
        hmac_digest, timestamp = _compute_hmac(
            key,
            MaintenanceService.FLAG_NAME,
            payload.enabled,
            actor,
            ip,
        )
    except Exception:
        logger.exception("Failed to compute audit HMAC for maintenance flag")
        raise HTTPException(
            status_code=500, detail="Failed to compute audit HMAC"
        )
    try:
        await asyncio.to_thread(
            service.set_flag,
            payload.enabled,
            payload.reason,
            MaintenanceAudit(
                user_id=actor,
                ip=ip,
                key_version=key_version,
                hmac_sha256=hmac_digest,
                timestamp=timestamp,
            ),
        )
    except sqlite3.Error:
        logger.exception("Failed to update maintenance flag")
        raise HTTPException(
            status_code=500, detail="Failed to update maintenance flag"
        )
    return await asyncio.to_thread(_maintenance_response, service)
