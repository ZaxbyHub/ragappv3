"""Service-account API key management (FR-014).

Provides issuance, rotation, and revocation of scoped service-account API keys.
Service accounts are independent of human users and are authenticated via a
Bearer key that is hashed (sha256) and stored as key_hash in the service_accounts
table. The raw key is returned exactly once at issuance and is never stored.

Management endpoints (/api/service-accounts/*) require admin:config scope.
"""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.config import settings
from app.models.database import get_pool
from app.models.db_lease import (
    lease_checkout,
    to_thread_on_connection,
    unregister_lease,
)
from app.security import (
    admin_scope_fingerprint,
    csrf_protect,
    require_scope,
)

logger = logging.getLogger(__name__)

# Issue #724 (T1-01-S-09): the previous key stays valid for a bounded grace
# after a rotation, so an undelivered rotation response is recoverable
# without a second rotation.
_ROTATION_GRACE_SECONDS = 24 * 60 * 60
router = APIRouter(prefix="/service-accounts", tags=["service-accounts"])


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------


class ServiceAccountCreate(BaseModel):
    name: str
    scopes: list[str]


class ServiceAccountIssueResponse(BaseModel):
    id: int
    name: str
    scopes: list[str]
    key: str  # Raw key — returned EXACTLY once at issuance
    created_at: str


class ServiceAccountMetadata(BaseModel):
    id: int
    name: str
    scopes: list[str]
    created_at: str
    last_rotated_at: str | None = None
    revoked_at: str | None = None


class ServiceAccountRotateResponse(BaseModel):
    id: int
    name: str
    scopes: list[str]
    key: str  # Raw key — returned EXACTLY once at rotation
    last_rotated_at: str


class ServiceAccountRevokeResponse(BaseModel):
    id: int
    revoked_at: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SERVICE_KEY_PREFIX = "sak_"


def _generate_service_key() -> tuple[str, str]:
    """Generate a raw service-account key and its sha256 hash.

    Returns (raw_key, key_hash). The raw key uses a recognizable prefix
    followed by 32 bytes of cryptographically secure random data.
    """
    raw_key = f"{SERVICE_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    return raw_key, key_hash


# ---------------------------------------------------------------------------
# Routes — all require admin:config scope
# ---------------------------------------------------------------------------


@router.post("", response_model=ServiceAccountIssueResponse, status_code=201)
async def create_service_account(
    payload: ServiceAccountCreate,
    _auth: dict = Depends(require_scope("admin:config")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Issue a new service-account API key.

    The raw key is returned exactly once and is never stored — only its
    sha256 hash. Store the raw key securely; it cannot be retrieved again.
    """
    if not payload.name.strip():
        raise HTTPException(status_code=400, detail="name cannot be empty")
    if not payload.scopes:
        raise HTTPException(status_code=400, detail="at least one scope is required")
    if any(not s.strip() for s in payload.scopes):
        raise HTTPException(status_code=400, detail="scope strings cannot be empty")

    raw_key, key_hash = _generate_service_key()
    scopes_str = ",".join(payload.scopes)
    now = datetime.now(timezone.utc).isoformat()

    pool = get_pool(str(settings.sqlite_path))
    conn = await pool.get_connection_async()
    lease = lease_checkout(pool, conn)
    try:
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            """
            INSERT INTO service_accounts
                (name, key_hash, scopes, created_at, created_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (payload.name.strip(), key_hash, scopes_str, now,
             # created_by is a non-secret fingerprint of the creating admin's
             # SCOPES (not the token), via the shared security helper.
             admin_scope_fingerprint(_auth.get("user_id", ""))),
        )
        await to_thread_on_connection(conn, conn.commit)
        sa_id = cursor.lastrowid
    except Exception as exc:
        await to_thread_on_connection(conn, conn.rollback)
        if "UNIQUE constraint failed" in str(exc):
            raise HTTPException(
                status_code=409,
                detail="A service account with this key hash already exists (collision)",
            )
        raise
    finally:
        unregister_lease(conn)
        lease.release_when_idle()

    return ServiceAccountIssueResponse(
        id=sa_id,
        name=payload.name.strip(),
        scopes=payload.scopes,
        key=raw_key,
        created_at=now,
    )


@router.get("", response_model=list[ServiceAccountMetadata])
async def list_service_accounts(
    _auth: dict = Depends(require_scope("admin:config")),
):
    """List all service accounts (metadata only — raw keys are never returned)."""
    pool = get_pool(str(settings.sqlite_path))
    conn = await pool.get_connection_async()
    lease = lease_checkout(pool, conn)
    try:
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            """
            SELECT id, name, scopes, created_at, last_rotated_at, revoked_at
            FROM service_accounts
            ORDER BY id ASC
            """,
        )
        rows = await to_thread_on_connection(conn, cursor.fetchall)
    finally:
        unregister_lease(conn)
        lease.release_when_idle()

    return [
        ServiceAccountMetadata(
            id=row[0],
            name=row[1],
            scopes=[s.strip() for s in row[2].split(",") if s.strip()],
            created_at=row[3],
            last_rotated_at=row[4],
            revoked_at=row[5],
        )
        for row in rows
    ]


@router.post("/{sa_id}/rotate", response_model=ServiceAccountRotateResponse)
async def rotate_service_account_key(
    sa_id: int,
    _auth: dict = Depends(require_scope("admin:config")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Rotate a service account's API key.

    Supersedes the current key with a new one. The previous key stays valid
    until the NEW key is first used or the rotation grace TTL expires
    (issue #724 T1-01-S-09): an undelivered rotation response must be
    recoverable without a second rotation. The new raw key is returned once.
    """
    now = datetime.now(timezone.utc)
    grace_expires = (
        now + timedelta(seconds=_ROTATION_GRACE_SECONDS)
    ).isoformat()
    now = now.isoformat()

    pool = get_pool(str(settings.sqlite_path))
    conn = await pool.get_connection_async()
    lease = lease_checkout(pool, conn)
    try:
        # Generate new key BEFORE the atomic conditional UPDATE to avoid
        # allocating entropy on a row that may already be revoked.
        new_raw, new_hash = _generate_service_key()

        # Atomic conditional UPDATE: only succeeds if the SA is not revoked.
        # Uses rowcount to detect the already-revoked / not-found case.
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            """
            UPDATE service_accounts
            SET previous_key_hash = key_hash,
                previous_key_expires_at = ?,
                key_hash = ?,
                last_rotated_at = ?
            WHERE id = ? AND revoked_at IS NULL
            """,
            (grace_expires, new_hash, now, sa_id),
        )
        await to_thread_on_connection(conn, conn.commit)

        if cursor.rowcount == 0:
            # Determine whether it was "not found" or "already revoked" by
            # doing a lightweight existence check (not worth a full SELECT).
            check = await to_thread_on_connection(conn,
                conn.execute,
                "SELECT revoked_at IS NOT NULL FROM service_accounts WHERE id = ?",
                (sa_id,),
            )
            row = await to_thread_on_connection(conn, check.fetchone)
            if row is None:
                raise HTTPException(status_code=404, detail="Service account not found")
            raise HTTPException(status_code=400, detail="Cannot rotate a revoked service account")

        # Fetch metadata for response
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            "SELECT id, name, scopes, last_rotated_at FROM service_accounts WHERE id = ?",
            (sa_id,),
        )
        meta_row = await to_thread_on_connection(conn, cursor.fetchone)
    finally:
        unregister_lease(conn)
        lease.release_when_idle()

    return ServiceAccountRotateResponse(
        id=meta_row[0],
        name=meta_row[1],
        scopes=[s.strip() for s in meta_row[2].split(",") if s.strip()],
        key=new_raw,
        last_rotated_at=meta_row[3],
    )


@router.post("/{sa_id}/revoke", response_model=ServiceAccountRevokeResponse)
async def revoke_service_account(
    sa_id: int,
    _auth: dict = Depends(require_scope("admin:config")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Revoke a service account immediately.

    Sets revoked_at; the associated key stops working immediately.
    """
    now = datetime.now(timezone.utc).isoformat()

    pool = get_pool(str(settings.sqlite_path))
    conn = await pool.get_connection_async()
    lease = lease_checkout(pool, conn)
    try:
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            "SELECT id, revoked_at FROM service_accounts WHERE id = ?",
            (sa_id,),
        )
        row = await to_thread_on_connection(conn, cursor.fetchone)

        if row is None:
            raise HTTPException(status_code=404, detail="Service account not found")
        if row[1] is not None:
            raise HTTPException(status_code=400, detail="Service account is already revoked")

        await to_thread_on_connection(conn,
            conn.execute,
            "UPDATE service_accounts SET revoked_at = ? WHERE id = ?",
            (now, sa_id),
        )
        await to_thread_on_connection(conn, conn.commit)
    finally:
        unregister_lease(conn)
        lease.release_when_idle()

    return ServiceAccountRevokeResponse(id=sa_id, revoked_at=now)
