"""Admin routes for managing feature toggles."""

import asyncio
import hashlib
import hmac
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel

from app.api.deps import (
    get_db,
    get_maintenance_service,
    get_secret_manager,
    get_toggle_manager,
    require_admin_role,
)
from app.config import settings
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import admin_scope_fingerprint, csrf_protect, require_scope
from app.services.background_tasks import MAX_VECTOR_DELETE_ATTEMPTS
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


class StuckVectorDelete(BaseModel):
    id: int
    file_id: int
    vault_id: int | None
    attempts: int


class StuckLeaseJob(BaseModel):
    id: int
    queue: str
    attempts: int


class StuckLeaseQueue(BaseModel):
    queue: str
    count: int
    items: list[StuckLeaseJob]


class StuckDraftJob(BaseModel):
    id: int
    draft_id: int
    vault_id: int
    job_type: str
    attempts: int


class StuckStatesResponse(BaseModel):
    last_refreshed_at: str
    jobs_max_attempts: int
    vector_delete_count: int
    vector_deletes: list[StuckVectorDelete]
    lease_job_count: int
    lease_jobs_by_queue: list[StuckLeaseQueue]
    draft_job_count: int
    draft_jobs: list[StuckDraftJob]


class StuckStateRecordResponse(BaseModel):
    kind: Literal["vector-delete", "draft-job"]
    record_id: int
    attempts: int
    attempt_cap: int
    file_id: int | None = None
    vault_id: int | None = None
    draft_id: int | None = None
    job_type: str | None = None


STUCK_STATE_ITEM_LIMIT = 100


def _read_stuck_states(conn: sqlite3.Connection) -> StuckStatesResponse:
    """Read bounded operator diagnostics without exposing paths or error text."""
    refreshed_at = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now')").fetchone()[0]
    attempts_cap = settings.jobs_max_attempts

    vector_delete_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM vector_delete_pending WHERE attempts >= ?",
            (MAX_VECTOR_DELETE_ATTEMPTS,),
        ).fetchone()[0]
    )
    vector_delete_rows = conn.execute(
        "SELECT id, file_id, vault_id, attempts FROM vector_delete_pending "
        "WHERE attempts >= ? ORDER BY attempts DESC, id DESC LIMIT ?",
        (MAX_VECTOR_DELETE_ATTEMPTS, STUCK_STATE_ITEM_LIMIT),
    ).fetchall()

    lease_counts = conn.execute(
        "SELECT queue, COUNT(*) AS item_count FROM jobs "
        "WHERE status = 'failed' AND worker_id IS NULL AND heartbeat_at IS NULL "
        "AND attempts >= ? AND error IS NOT 'lease_disabled_rollback' "
        "GROUP BY queue ORDER BY queue",
        (attempts_cap,),
    ).fetchall()
    lease_rows = conn.execute(
        "SELECT id, queue, attempts FROM jobs "
        "WHERE status = 'failed' AND worker_id IS NULL AND heartbeat_at IS NULL "
        "AND attempts >= ? AND error IS NOT 'lease_disabled_rollback' "
        "ORDER BY completed_at DESC, id DESC LIMIT ?",
        (attempts_cap, STUCK_STATE_ITEM_LIMIT),
    ).fetchall()

    draft_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM draft_jobs WHERE status = 'failed' "
            "AND worker_id IS NULL AND heartbeat_at IS NULL AND attempts >= ?",
            (attempts_cap,),
        ).fetchone()[0]
    )
    draft_rows = conn.execute(
        "SELECT id, draft_id, vault_id, job_type, attempts FROM draft_jobs "
        "WHERE status = 'failed' AND worker_id IS NULL AND heartbeat_at IS NULL "
        "AND attempts >= ? ORDER BY completed_at DESC, id DESC LIMIT ?",
        (attempts_cap, STUCK_STATE_ITEM_LIMIT),
    ).fetchall()

    grouped_jobs: dict[str, list[StuckLeaseJob]] = {}
    for row in lease_rows:
        grouped_jobs.setdefault(str(row["queue"]), []).append(
            StuckLeaseJob(id=int(row["id"]), queue=str(row["queue"]), attempts=int(row["attempts"]))
        )
    queue_items = [
        StuckLeaseQueue(
            queue=str(row["queue"]),
            count=int(row["item_count"]),
            items=grouped_jobs.get(str(row["queue"]), []),
        )
        for row in lease_counts
    ]

    return StuckStatesResponse(
        last_refreshed_at=str(refreshed_at),
        jobs_max_attempts=attempts_cap,
        vector_delete_count=vector_delete_count,
        vector_deletes=[
            StuckVectorDelete(
                id=int(row["id"]),
                file_id=int(row["file_id"]),
                vault_id=int(row["vault_id"]) if row["vault_id"] is not None else None,
                attempts=int(row["attempts"]),
            )
            for row in vector_delete_rows
        ],
        lease_job_count=sum(int(row["item_count"]) for row in lease_counts),
        lease_jobs_by_queue=queue_items,
        draft_job_count=draft_count,
        draft_jobs=[
            StuckDraftJob(
                id=int(row["id"]),
                draft_id=int(row["draft_id"]),
                vault_id=int(row["vault_id"]),
                job_type=str(row["job_type"]),
                attempts=int(row["attempts"]),
            )
            for row in draft_rows
        ],
    )


@router.get("/stuck-states", response_model=StuckStatesResponse)
async def get_stuck_states(
    conn: sqlite3.Connection = Depends(get_db),
    _admin: dict = Depends(require_admin_role),
) -> StuckStatesResponse:
    """Return current capped-work diagnostics for administrators."""
    return await to_thread_on_connection(conn, _read_stuck_states, conn)


def _read_stuck_state_record(
    conn: sqlite3.Connection,
    kind: Literal["vector-delete", "draft-job"],
    record_id: int,
) -> StuckStateRecordResponse:
    if kind == "vector-delete":
        row = conn.execute(
            "SELECT id, file_id, vault_id, attempts FROM vector_delete_pending "
            "WHERE id = ? AND attempts >= ? LIMIT 1",
            (record_id, MAX_VECTOR_DELETE_ATTEMPTS),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Stuck diagnostic record is unavailable")
        return StuckStateRecordResponse(
            kind=kind,
            record_id=int(row["id"]),
            attempts=int(row["attempts"]),
            attempt_cap=MAX_VECTOR_DELETE_ATTEMPTS,
            file_id=int(row["file_id"]),
            vault_id=int(row["vault_id"]) if row["vault_id"] is not None else None,
        )

    row = conn.execute(
        "SELECT id, draft_id, vault_id, job_type, attempts FROM draft_jobs "
        "WHERE id = ? AND status = 'failed' AND worker_id IS NULL "
        "AND heartbeat_at IS NULL AND attempts >= ? LIMIT 1",
        (record_id, max(int(settings.jobs_max_attempts), 1)),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Stuck diagnostic record is unavailable")
    return StuckStateRecordResponse(
        kind=kind,
        record_id=int(row["id"]),
        attempts=int(row["attempts"]),
        attempt_cap=max(int(settings.jobs_max_attempts), 1),
        vault_id=int(row["vault_id"]),
        draft_id=int(row["draft_id"]),
        job_type=str(row["job_type"]),
    )


@router.get("/stuck-states/records/{kind}/{record_id}", response_model=StuckStateRecordResponse)
async def get_stuck_state_record(
    kind: Literal["vector-delete", "draft-job"],
    record_id: int = Path(ge=1, le=2**63 - 1),
    conn: sqlite3.Connection = Depends(get_db),
    _admin: dict = Depends(require_admin_role),
) -> StuckStateRecordResponse:
    """Resolve one current stuck record without crossing document or draft ACLs."""
    return await to_thread_on_connection(conn, _read_stuck_state_record, conn, kind, record_id)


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
