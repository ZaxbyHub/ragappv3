"""Authentication routes."""

import hashlib
import logging
import sqlite3
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import (
    _resolve_active_user,
    assign_user_to_default_vault,
    get_current_active_user,
    get_db,
    invalidate_active_user_cache,
)
from app.config import settings
from app.general_access import pause_owner as pause_general_grants
from app.general_access import revoke as revoke_general_grants
from app.limiter import limiter
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import (
    CSRF_COOKIE_NAME,
    csrf_protect,
    get_csrf_manager,
    issue_csrf_token,
)
from app.services.auth_service import (
    async_hash_password,
    async_verify_password,
    compute_client_fingerprint,
    create_access_token,
    create_refresh_token,
    decode_access_token,
    deny_access_token,
    expired_access_matches_session,
    password_needs_rehash,
    password_strength_check,
    purge_expired_denied_tokens,
)
from app.services.security_audit import (
    _request_ip,
    safe_record_security_event,
)
from app.services.task_drain import drain_audit, drained_unit
from app.utils.paths import csrf_cookie_path, refresh_cookie_path

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_TOKEN_COOKIE_NAME = "refresh_token"
REFRESH_TOKEN_MAX_AGE_DAYS = 30


def _record_failed_attempt_db(db, user_id: int) -> int:
    """Record a failed login attempt and lock out the account if threshold reached.

    F-2.4 (#393): re-reads ``failed_attempts`` inside ``BEGIN IMMEDIATE`` after
    the atomic UPDATE so concurrent incrementers cannot bypass the lockout
    threshold on a stale snapshot. Executes in a single transaction with
    rollback on failure.

    Returns the fresh post-increment ``failed_attempts`` count so the caller
    can choose an accurate HTTP status for the trip request (401 vs 423)
    without re-reading — the stale caller-snapshotted value cannot be trusted
    under concurrency.
    """
    try:
        # Defense in depth: a prior DML statement can leave an implicit
        # transaction open (a plain SELECT cannot under isolation_level=""),
        # and an open transaction would make the BEGIN IMMEDIATE below fail.
        if db.in_transaction:
            db.rollback()
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE users SET failed_attempts = failed_attempts + 1 WHERE id = ?",
            (user_id,),
        )
        # F-2.4: re-read the post-UPDATE value under the write lock before
        # deciding whether to set locked_until. The stale caller-snapshotted
        # value is intentionally ignored — concurrent failed logins can each
        # observe a stale read of N and skip lockout even at >= 5 attempts.
        # PRR-002: guard the None case — if the user row was deleted between
        # the login SELECT and this re-read (concurrent superadmin delete),
        # fetchone() returns None. Roll back the no-op UPDATE and return 0 so
        # the caller issues a generic 401 rather than a TypeError → 500.
        row = db.execute(
            "SELECT failed_attempts FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if row is None:
            db.rollback()
            return 0
        fresh = row[0]
        if fresh >= 5:
            lockout_until = datetime.now(timezone.utc) + timedelta(minutes=15)
            db.execute(
                "UPDATE users SET locked_until = ? WHERE id = ?",
                (lockout_until.isoformat(), user_id),
            )
        db.commit()
        return fresh
    except Exception:
        db.rollback()
        raise


def _rotate_refresh_token_block(
    db,
    session_id: int,
    token_hash: str,
    user_id: int,
    new_refresh_token_hash: str,
    new_expires_at: datetime,
    request: Request = None,
) -> int:
    """Execute the exclusive-lock block for refresh token rotation.

    Raises HTTPException on auth failure, re-raises other exceptions.
    """
    exclusive_started = False
    try:
        db.execute("BEGIN EXCLUSIVE")
        exclusive_started = True
    except sqlite3.OperationalError as exc:
        # Already in a transaction (e.g., from connection pool wrapper) — proceed without exclusive lock
        logger.warning(
            "BEGIN EXCLUSIVE failed for session %s (user %s) — falling back to existing transaction: %s",
            session_id,
            user_id,
            exc,
        )

    try:
        # Re-verify the session still exists (prevents TOCTOU)
        cursor = db.execute(
            "SELECT id FROM user_sessions WHERE id = ? AND refresh_token_hash = ?",
            (session_id, token_hash),
        )
        if not cursor.fetchone():
            # Logout may have removed this session after refresh initially read
            # it. Only a still-existing row with a changed hash proves reuse.
            still_exists = db.execute(
                "SELECT 1 FROM user_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            ).fetchone()
            if not still_exists:
                if exclusive_started and db.in_transaction:
                    db.execute("ROLLBACK")
                raise HTTPException(
                    status_code=401, detail="Refresh token already used",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            # FR-003: refresh-token reuse detected — revoke entire family + emit audit event
            try:
                db.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
                try:
                    from app.services.security_audit import record_security_event
                    record_security_event(
                        db,
                        event_type="auth.refresh_reuse_detected",
                        target_user_id=user_id,
                        ip_address=_request_ip(request),
                        user_agent=request.headers.get("user-agent") if request else None,
                        metadata={"session_id": session_id, "reason": "stale_token_fetchone"},
                    )
                except Exception:
                    logger.warning(
                        "Failed to record refresh_reuse_detected audit event for user %s", user_id, exc_info=True,
                    )
                from app.api.deps import invalidate_active_user_cache
                invalidate_active_user_cache(user_id)
            finally:
                if exclusive_started and db.in_transaction:
                    db.execute("ROLLBACK")
            raise HTTPException(status_code=401, detail="Refresh token already used", headers={"WWW-Authenticate": "Bearer"})

        # Issue #1447 (review F-4): rotate the refresh hash IN PLACE instead of
        # INSERT-new/DELETE-old. The session row — and therefore its id, which is
        # the ``sid`` claim every access token for this session carries — survives
        # rotation, so sibling tabs holding the pre-rotation access token keep
        # working. If the UPDATE fails the old session remains valid (crash-safe,
        # same guarantee the old INSERT-before-DELETE gave).
        cursor = db.execute(
            "UPDATE user_sessions SET refresh_token_hash = ?, expires_at = ?, last_used_at = ? "
            "WHERE id = ? AND refresh_token_hash = ?",
            (
                new_refresh_token_hash,
                new_expires_at.isoformat(),
                datetime.now(timezone.utc).isoformat(),
                session_id,
                token_hash,
            ),
        )
        if cursor.rowcount != 1:
            # Unreachable under BEGIN EXCLUSIVE (the re-verify SELECT above already
            # matched id + hash and no other connection can intervene). Treat a
            # zero-row UPDATE as reuse rather than minting a token for a row that
            # is no longer there.
            if exclusive_started and db.in_transaction:
                db.execute("ROLLBACK")
            raise HTTPException(
                status_code=401,
                detail="Refresh token already used",
                headers={"WWW-Authenticate": "Bearer"},
            )
        db.execute("COMMIT")
        from app.api.deps import invalidate_active_user_cache
        invalidate_active_user_cache(user_id, revoke_grants=False)
        return session_id
    except sqlite3.IntegrityError:
        # FR-003: refresh-token reuse detected — revoke entire family + emit audit event
        try:
            db.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            try:
                from app.services.security_audit import record_security_event
                record_security_event(
                    db,
                    event_type="auth.refresh_reuse_detected",
                    target_user_id=user_id,
                    ip_address=_request_ip(request),
                    user_agent=request.headers.get("user-agent") if request else None,
                    metadata={"session_id": session_id, "reason": "integrity_error"},
                )
            except Exception:
                logger.warning(
                    "Failed to record refresh_reuse_detected audit event for user %s", user_id, exc_info=True,
                )
            from app.api.deps import invalidate_active_user_cache
            invalidate_active_user_cache(user_id)
        except Exception:
            logger.warning("Failed to revoke family on refresh reuse", exc_info=True)
        finally:
            # F-1: close the EXCLUSIVE transaction before the connection returns to the
            # pool. A failed record_security_event leaves the DELETE above in an open
            # transaction; the pool now rolls back a dirty release as defense in depth
            # (issue #548), but the explicit ROLLBACK keeps this branch's discard
            # semantics local and independent of connection lifecycle: it discards
            # that DELETE — when audit logging fails the family revocation is
            # abandoned (only this request gets a 401). This matches the sibling
            # stale_token_fetchone branch above and is accepted for parity.
            if exclusive_started and db.in_transaction:
                db.execute("ROLLBACK")
        raise HTTPException(status_code=401, detail="Refresh token already used", headers={"WWW-Authenticate": "Bearer"})
    except HTTPException:
        raise
    except Exception:
        if exclusive_started:
            try:
                db.execute("ROLLBACK")
            except Exception:
                pass
        raise


def _delete_expired_session_db(db, session_id: int, token_hash: str) -> None:
    """Delete an expired session from the database with rollback on failure.

    The delete is guarded by the refresh hash: a concurrent rotation keeps the
    session id but changes the hash, so a stale expired lookup must not delete
    the freshly rotated row (issue #1447 review R1).
    """
    try:
        db.execute(
            "DELETE FROM user_sessions WHERE id = ? AND refresh_token_hash = ?",
            (session_id, token_hash),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise


def _is_secure_request(request: Request) -> bool:
    """Return True if the request came in over HTTPS or a trusted proxy header."""
    forwarded = request.headers.get("x-forwarded-proto", "")
    return request.url.scheme == "https" or forwarded.lower() == "https"


class RegisterRequest(BaseModel):
    # NOTE: no Pydantic ``min_length`` here by design. The 3-char username floor
    # is enforced manually in ``register()`` below so a too-short username
    # returns a clean HTTP 400 with a domain-specific message rather than a
    # generic FastAPI 422 validation envelope. The 3-char minimum is a deliberate
    # tradeoff (issue #395 LOW-4): it is loose enough to allow short handles
    # while resisting trivial spoofing/collision, and raising it would break
    # existing 3-char accounts. It matches the admin path (CreateUserRequest).
    username: str = Field(max_length=255)
    password: str = Field(max_length=128)
    full_name: str = Field(default="", max_length=255)


class LoginRequest(BaseModel):
    username: str = Field(max_length=255)
    password: str = Field(max_length=128)


class UpdateProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    full_name: Optional[str] = Field(default=None, max_length=255)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: str = Field(max_length=128)


@router.post("/register")
@limiter.limit("5/hour")
async def register(
    request: Request,
    response: Response,
    body: RegisterRequest,
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Register a new user. First user becomes superadmin. Issues CSRF token on success."""
    if not settings.users_enabled:
        raise HTTPException(
            status_code=403,
            detail="User registration is disabled in single-admin mode",
        )
    # 3-char username floor — see RegisterRequest for the rationale (issue #395
    # LOW-4). Kept here (not as Pydantic min_length) to preserve the 400 response.
    # Length is measured AFTER stripping, matching the admin create/update
    # contract (issue #725, T1-21-KR-12 sibling): a whitespace-padded
    # 2-character handle must not slip through a raw-length check.
    if not body.username or len(body.username.strip()) < 3:
        raise HTTPException(
            status_code=400, detail="Username must be at least 3 characters"
        )
    try:
        password_strength_check(body.password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Check username uniqueness (case-insensitive) — performed INSIDE the
    # BEGIN IMMEDIATE transaction below (F-2.1, #393) so concurrent
    # registrations of the same username get a clean 409 instead of racing
    # the pre-check SELECT and surfacing an IntegrityError as HTTP 500.

    hashed_pw = await async_hash_password(body.password)

    # F-2.3 (#393): hoist refresh-token + cookie inputs above _register_db so
    # they are in closure scope when the session INSERT is merged into the
    # same transaction as the user INSERT. These are pure computations
    # independent of the transaction; if the transaction rolls back, the
    # generated hashes are simply discarded.
    user_agent = request.headers.get("user-agent", "")
    refresh_token_raw, refresh_token_hash = create_refresh_token()
    expires_at = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_MAX_AGE_DAYS)
    ip_address = _request_ip(request)

    # Bound by the drained unit below; pre-initialized purely so the unit's
    # `nonlocal` targets exist (the unit either assigns all three or raises).
    user_id = 0
    role = "member"
    access_token = None

    # Issue #1068: the _register_db worker's commit and the mandatory
    # user.register audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised. The worker's
    # exception translation stays verbatim INSIDE the unit so a worker failure
    # still answers 409/500 while a post-commit token/cookie failure keeps
    # its original propagation and skips the audit.
    async def _unit() -> None:
        nonlocal user_id, role, access_token
        try:
            def _register_db():
                try:
                    # Defense in depth: a prior DML statement can leave an implicit
                    # transaction open (a plain SELECT cannot under
                    # isolation_level=""), and an open transaction would make the
                    # BEGIN IMMEDIATE below fail.
                    if db.in_transaction:
                        db.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    # F-2.1: uniqueness check INSIDE the write lock so concurrent
                    # registrations cannot both pass the check before either
                    # acquires BEGIN IMMEDIATE.
                    existing = db.execute(
                        "SELECT id FROM users WHERE username = ? COLLATE NOCASE",
                        (body.username,),
                    ).fetchone()
                    if existing:
                        db.rollback()
                        raise HTTPException(status_code=409, detail="Username already exists")
                    # Atomic: count read and insert are in the same transaction
                    user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                    role = "superadmin" if user_count == 0 else "member"
                    try:
                        user_id = db.execute(
                            "INSERT INTO users (username, hashed_password, full_name, role, is_active) VALUES (?, ?, ?, ?, 1)",
                            (body.username, hashed_pw, body.full_name, role),
                        ).lastrowid
                    except sqlite3.IntegrityError:
                        # F-2.1 defense-in-depth: a concurrent INSERT that landed
                        # between our in-txn SELECT and INSERT (cannot happen
                        # under a single BEGIN IMMEDIATE writer, but cheap
                        # insurance). Narrow to the user INSERT only so vault /
                        # session IntegrityErrors are not mislabeled.
                        db.rollback()
                        raise HTTPException(status_code=409, detail="Username already exists")
                    assign_user_to_default_vault(db, user_id)
                    # F-2.3: session INSERT in the SAME transaction as the user
                    # INSERT so a crash between cannot leave a registered user
                    # with no login session.
                    session_id = db.execute(
                        "INSERT INTO user_sessions (user_id, refresh_token_hash, expires_at, ip_address, user_agent) VALUES (?, ?, ?, ?, ?)",
                        (user_id, refresh_token_hash, expires_at.isoformat(), ip_address, user_agent),
                    ).lastrowid
                    db.commit()
                    invalidate_active_user_cache(user_id, revoke_grants=False)
                    return user_id, role, session_id
                except HTTPException:
                    raise
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    raise

            user_id, role, session_id = await to_thread_on_connection(db, _register_db)
        except HTTPException:
            # F-2.1: let the 409 from _register_db propagate unchanged. Without
            # this branch the broad `except Exception` below would convert the
            # 409 into a 500 (HTTPException is a subclass of Exception).
            raise
        except Exception:
            logger.error("Failed to create user with default assignments", exc_info=True)
            raise HTTPException(status_code=500, detail="An internal error occurred. Please try again later.")

        # Create access token for auto-login (depends on user_id/role from above).
        access_token = create_access_token(
            user_id, body.username, role, client_fingerprint=compute_client_fingerprint(user_agent),
            session_id=session_id,
        )

        # Set refresh token cookie
        response.set_cookie(
            key=REFRESH_TOKEN_COOKIE_NAME,
            value=refresh_token_raw,
            httponly=True,
            secure=_is_secure_request(request),
            samesite="lax",
            max_age=REFRESH_TOKEN_MAX_AGE_DAYS * 24 * 60 * 60,
            path=refresh_cookie_path(),
        )
        await drain_audit(safe_record_security_event(
            db,
            event_type="user.register",
            target_user_id=user_id,
            target_username=body.username,
            request=request,
            metadata={"role": role},
        ))

    await drained_unit(_unit())

    try:
        csrf_manager = get_csrf_manager(request)
        issue_csrf_token(response, csrf_manager)
    except Exception:
        # Issue #724 (S02-SK2-11): a client getting 200 with no CSRF cookie
        # was previously indistinguishable from success in the logs.
        logger.warning("csrf_token_issuance_failed", exc_info=True)

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 900,
        "user": {
            "id": user_id,
            "username": body.username,
            "full_name": body.full_name or "",
            "role": role,
            "is_active": True,
        },
        "message": "Registration successful",
    }


@router.post("/login")
@limiter.limit("10/minute")
async def login(
    request: Request,
    response: Response,
    body: LoginRequest,
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Login and receive access token + refresh cookie."""
    row = await to_thread_on_connection(db,
        lambda: db.execute(
            "SELECT id, username, hashed_password, full_name, role, is_active, failed_attempts, locked_until, must_change_password FROM users WHERE username = ? COLLATE NOCASE",
            (body.username,),
        ).fetchone()
    )

    if not row:
        await drain_audit(safe_record_security_event(
            db,
            event_type="auth.login_failed",
            target_username=body.username,
            request=request,
            metadata={"reason": "unknown_user"},
        ))
        raise HTTPException(status_code=401, detail="Invalid username or password")

    (
        user_id,
        db_username,
        hashed_pw,
        full_name,
        role,
        is_active,
        failed_attempts,
        locked_until,
        must_change_password,
    ) = row

    if not is_active:
        await drain_audit(safe_record_security_event(
            db,
            event_type="auth.login_failed",
            target_user_id=user_id,
            target_username=db_username,
            request=request,
            metadata={"reason": "inactive"},
        ))
        raise HTTPException(status_code=403, detail="User account is inactive")

    # Lockout check (before password verify)
    if locked_until:
        locked_until_dt = datetime.fromisoformat(locked_until)
        if locked_until_dt > datetime.now(timezone.utc):
            retry_after = int(
                (locked_until_dt - datetime.now(timezone.utc)).total_seconds()
            )
            await drain_audit(safe_record_security_event(
                db,
                event_type="auth.login_failed",
                target_user_id=user_id,
                target_username=db_username,
                request=request,
                metadata={"reason": "locked", "retry_after": retry_after},
            ))
            raise HTTPException(
                status_code=423,
                detail=f"Account locked. Try again in {retry_after // 60} minutes.",
                headers={"Retry-After": str(retry_after)},
            )

    if not await async_verify_password(body.password, hashed_pw):
        # F-2.4: use the fresh post-increment count returned by
        # _record_failed_attempt_db (re-read under BEGIN IMMEDIATE) for both
        # the audit metadata and the trip-response status. The stale
        # ``failed_attempts`` snapshot read before any lock cannot be trusted
        # under concurrency — using it could return 401 for the very request
        # that trips the lockout (DB counter already at 5).
        fresh_failed_attempts = 0

        # Issue #1068: the counter/lockout commit (BEGIN IMMEDIATE inside
        # _record_failed_attempt_db) and the auth.login_failed audit tail
        # form ONE drained unit — a cancellation landing exactly at the
        # commit await must not lose the lockout-counter audit row.
        async def _unit() -> None:
            nonlocal fresh_failed_attempts
            fresh_failed_attempts = await to_thread_on_connection(db,
                _record_failed_attempt_db, db, user_id
            )
            await drain_audit(safe_record_security_event(
                db,
                event_type="auth.login_failed",
                target_user_id=user_id,
                target_username=db_username,
                request=request,
                metadata={
                    "reason": "bad_password",
                    "failed_attempts": fresh_failed_attempts,
                },
            ))

        await drained_unit(_unit())
        if fresh_failed_attempts >= 5:
            raise HTTPException(
                status_code=423,
                detail="Account locked due to too many failed attempts. Try again in 15 minutes.",
                headers={"Retry-After": "900"},
            )
        raise HTTPException(status_code=401, detail="Invalid username or password")

    # Transparent hash upgrade: if the stored hash is a legacy scheme (bcrypt),
    # re-hash with the current default (Argon2id) inside the session-create transaction.
    upgrade_hash = password_needs_rehash(hashed_pw)
    if upgrade_hash:
        new_hashed_password = await async_hash_password(body.password)
    else:
        new_hashed_password = None

    # Create tokens
    user_agent = request.headers.get("user-agent", "")
    access_token = None
    session_id = None
    refresh_token_raw, refresh_token_hash = create_refresh_token()

    # Store refresh token session
    expires_at = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_MAX_AGE_DAYS)
    ip_address = _request_ip(request)

    # Issue #1068: the _login_create_session worker's commit and the
    # auth.login_success audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised. The
    # worker's exception translation and the best-effort CSRF issuance stay
    # verbatim INSIDE the unit (errors keep their current translation /
    # best-effort semantics).
    async def _unit() -> None:
        nonlocal access_token
        try:
            def _login_create_session():
                nonlocal session_id, access_token
                try:
                    session_id = db.execute(
                        "INSERT INTO user_sessions (user_id, refresh_token_hash, expires_at, ip_address, user_agent) VALUES (?, ?, ?, ?, ?)",
                        (
                            user_id,
                            refresh_token_hash,
                            expires_at.isoformat(),
                            ip_address,
                            user_agent,
                        ),
                    ).lastrowid
                    # Opportunistic expiry purge, mirroring the access-token
                    # denylist's purge-on-use: remove THIS user's already-expired
                    # session rows without their cookies ever being presented
                    # (issue #722 AC10). Strict '<' never touches unexpired rows.
                    db.execute(
                        "DELETE FROM user_sessions WHERE user_id = ? AND expires_at < ?",
                        (user_id, datetime.now(timezone.utc).isoformat()),
                    )
                    if new_hashed_password:
                        db.execute(
                            "UPDATE users SET failed_attempts = 0, locked_until = NULL, last_login_at = ?, hashed_password = ? WHERE id = ?",
                            (datetime.now(timezone.utc).isoformat(), new_hashed_password, user_id),
                        )
                    else:
                        db.execute(
                            "UPDATE users SET failed_attempts = 0, locked_until = NULL, last_login_at = ? WHERE id = ?",
                            (datetime.now(timezone.utc).isoformat(), user_id),
                        )
                    # Issue #1447 (review F-7/SC-1): mint the access token BEFORE
                    # committing, so a signing failure (e.g. a bad JWT_ALGORITHM)
                    # rolls back the session row and login bookkeeping instead of
                    # orphaning a durable session and returning 500.
                    access_token = create_access_token(
                        user_id, db_username, role,
                        client_fingerprint=compute_client_fingerprint(user_agent),
                        session_id=session_id,
                    )
                    db.commit()
                    invalidate_active_user_cache(user_id, revoke_grants=False)
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    raise

            await to_thread_on_connection(db, _login_create_session)
        except Exception:
            logger.error("Failed to create session", exc_info=True)
            raise HTTPException(status_code=500, detail="An internal error occurred. Please try again later.")

        # Set httpOnly refresh cookie
        response.set_cookie(
            key=REFRESH_TOKEN_COOKIE_NAME,
            value=refresh_token_raw,
            httponly=True,
            secure=_is_secure_request(request),
            samesite="lax",
            max_age=REFRESH_TOKEN_MAX_AGE_DAYS * 24 * 60 * 60,
            path=refresh_cookie_path(),
        )

        try:
            csrf_manager = get_csrf_manager(request)
            issue_csrf_token(response, csrf_manager)
        except Exception:
            # Issue #724 (S02-SK2-11): a client getting 200 with no CSRF cookie
            # was previously indistinguishable from success in the logs.
            logger.warning("csrf_token_issuance_failed", exc_info=True)
        await drain_audit(safe_record_security_event(
            db,
            event_type="auth.login_success",
            actor={"id": user_id, "username": db_username},
            target_user_id=user_id,
            target_username=db_username,
            request=request,
            metadata={"role": role},
        ))

    await drained_unit(_unit())

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 15 * 60,
        "user": {
            "id": user_id,
            "username": db_username,
            "full_name": full_name,
            "role": role,
            "is_active": bool(is_active),
            "must_change_password": bool(must_change_password),
        },
    }


@router.post("/refresh")
@limiter.limit("30/minute")
async def refresh(
    request: Request,
    response: Response,
    refresh_token: Optional[str] = Cookie(None, alias=REFRESH_TOKEN_COOKIE_NAME),
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Refresh access token using httpOnly refresh cookie. Rotates refresh token."""
    if not refresh_token:
        raise HTTPException(status_code=401, detail="Refresh token missing", headers={"WWW-Authenticate": "Bearer"})

    token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()

    # Initial token lookup
    row = await to_thread_on_connection(db,
        lambda: db.execute(
            """SELECT s.id, s.user_id, s.expires_at, u.username, u.role, u.is_active
               FROM user_sessions s JOIN users u ON s.user_id = u.id
               WHERE s.refresh_token_hash = ?""",
            (token_hash,),
        ).fetchone()
    )

    if not row:
        raise HTTPException(status_code=401, detail="Invalid refresh token", headers={"WWW-Authenticate": "Bearer"})

    session_id, user_id, expires_at_str, username, role, is_active = row

    # Check expiry
    expires_at = datetime.fromisoformat(expires_at_str)
    if expires_at < datetime.now(timezone.utc):
        # Issue #1447: the expired-session delete and its cache invalidation
        # form ONE drained unit, so a cancellation delivered at the commit await
        # cannot leave the deleted session cached (PC-7).
        async def _expiry_unit() -> None:
            await to_thread_on_connection(db, _delete_expired_session_db, db, session_id, token_hash)
            invalidate_active_user_cache(user_id, revoke_grants=False)
        await drained_unit(_expiry_unit())
        raise HTTPException(status_code=401, detail="Refresh token expired", headers={"WWW-Authenticate": "Bearer"})

    if not is_active:
        raise HTTPException(status_code=403, detail="User account is inactive")

    # Rotate: update the session row in place (stable sid) under SQLite serialization
    new_refresh_token_raw, new_refresh_token_hash = create_refresh_token()
    new_expires_at = datetime.now(timezone.utc) + timedelta(
        days=REFRESH_TOKEN_MAX_AGE_DAYS
    )

    try:
        # Wrap entire exclusive-lock block in a single to_thread call
        new_session_id = await to_thread_on_connection(db, lambda: _rotate_refresh_token_block(
            db, session_id, token_hash, user_id, new_refresh_token_hash, new_expires_at, request
        ))
    except HTTPException:
        raise
    except Exception:
        logger.error("Session rotation failed", exc_info=True)
        raise HTTPException(status_code=500, detail="An internal error occurred. Please try again later.")

    # Bind new access token to same client fingerprint as the refresh request
    user_agent = request.headers.get("user-agent", "")
    access_token = create_access_token(
        user_id, username, role, client_fingerprint=compute_client_fingerprint(user_agent),
        session_id=new_session_id,
    )

    response.set_cookie(
        key=REFRESH_TOKEN_COOKIE_NAME,
        value=new_refresh_token_raw,
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
        max_age=REFRESH_TOKEN_MAX_AGE_DAYS * 24 * 60 * 60,
        path=refresh_cookie_path(),
    )

    try:
        csrf_manager = get_csrf_manager(request)
        issue_csrf_token(response, csrf_manager)
    except Exception:
        # Issue #724 (S02-SK2-11): a client getting 200 with no CSRF cookie
        # was previously indistinguishable from success in the logs.
        logger.warning("csrf_token_issuance_failed", exc_info=True)

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 15 * 60,
    }


@router.post("/logout")
@router.post("/refresh/logout")
async def logout(
    request: Request,
    response: Response,
    authorization: Optional[str] = Header(None),
    refresh_token: Optional[str] = Cookie(None, alias=REFRESH_TOKEN_COOKIE_NAME),
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Revoke grants. The legacy route cannot confirm sign-out without the scoped cookie."""
    audit_user = None
    general_chat_revoked = False
    preserve_cookies = False

    # Issue #1068: bearer denial, session deletion and the logout audit form
    # one drained unit. Cancellation at the session-delete commit await
    # (after the denial mutations are already durable) is absorbed until the
    # audit row is written, then re-raised. The try/except around _logout_db
    # stays verbatim INSIDE the unit, preserving logout's site-specific
    # commit-failure-still-audits behavior.
    async def _unit_body(pause_stack: ExitStack) -> None:
        nonlocal audit_user, general_chat_revoked, preserve_cookies
        bearer_user_id = None
        bearer_actor = None
        token_payload = None
        access_token_str: str | None = None
        restricted_payload = None
        if authorization and authorization.lower().startswith("bearer "):
            access_token_str = authorization.split(" ", 1)[1].strip()
            if access_token_str:
                try:
                    # Use the same type, fingerprint, denylist and account checks
                    # as other authenticated endpoints before selecting an owner.
                    token_payload = decode_access_token(access_token_str)
                    user = await _resolve_active_user(db, request, authorization, None)
                    bearer_user_id = int(user["id"])
                    if bearer_user_id <= 0:
                        bearer_user_id = None
                    else:
                        bearer_actor = {"id": bearer_user_id, "username": user["username"]}
                except Exception as exc:
                    # Retain signed claims only for a matching live refresh
                    # session or for confirming a previously completed sign-out.
                    # Failed account checks alone authorize no mutations.
                    if isinstance(exc, HTTPException):
                        restricted_payload = token_payload
                    # Drop partially resolved identity if any account field was invalid.
                    bearer_user_id = None
                    bearer_actor = None
                    token_payload = None
        token_hash = None
        refresh_user_id = None
        refresh_owner_id = None
        refresh_session_id = None
        refresh_lookup_failed = False
        if refresh_token:
            token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
            try:
                row = await to_thread_on_connection(db,
                    lambda: db.execute(
                        """SELECT u.id, u.username, s.expires_at, s.id
                           FROM user_sessions s JOIN users u ON s.user_id = u.id
                           WHERE s.refresh_token_hash = ?""",
                        (token_hash,),
                    ).fetchone()
                )
                if row:
                    refresh_owner_id = row[0]
                    refresh_session_id = row[3]
                    try:
                        expiry = datetime.fromisoformat(row[2])
                    except (TypeError, ValueError):
                        expiry = datetime.min.replace(tzinfo=timezone.utc)
                    # Legacy SQLite timestamps are UTC with no numeric offset.
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                    if expiry > datetime.now(timezone.utc):
                        refresh_user_id = row[0]
                        audit_user = {"id": row[0], "username": row[1]}
            except Exception:
                refresh_lookup_failed = True
                logger.warning("Unable to verify refresh session during logout", exc_info=True)

        # The browser's owner hint is a veto only. Older clients can present
        # an expired access token alongside a still-current refresh cookie.
        # Confirm these belong together before touching that session.
        owner_hint = request.headers.get("X-Logout-Owner")
        restricted_sid = restricted_payload.get("sid") if restricted_payload is not None else None
        sid_matches = restricted_sid is None or (
            type(restricted_sid) is int and restricted_sid == refresh_session_id
        )
        if (not sid_matches and refresh_user_id is not None
                and restricted_payload is not None and restricted_payload.get("type") == "access"
                and restricted_payload.get("sub") == str(refresh_user_id)
                and owner_hint in (None, str(refresh_user_id))
                and type(restricted_sid) is int and restricted_sid > 0):
            # A restricted bearer can describe a session which has already
            # ended. Only the current cookie authorizes signing out. Do not
            # use rejected credentials to terminate another live session.
            try:
                previous = await to_thread_on_connection(db, lambda: db.execute(
                    "SELECT 1 FROM user_sessions WHERE id = ? AND user_id = ?",
                    (restricted_sid, refresh_user_id),
                ).fetchone())
                sid_matches = previous is None
            except Exception:
                refresh_lookup_failed = True
                logger.warning("Unable to verify the previous logout session", exc_info=True)
        if (
            restricted_payload is not None and refresh_user_id is not None
            and restricted_payload.get("type") == "access"
            and restricted_payload.get("sub") == str(refresh_user_id)
            and sid_matches
            and owner_hint in (None, str(refresh_user_id))
        ):
            # The live refresh session is the authority. Deny its matching
            # bearer too, without changing any resource or recovery permissions.
            bearer_user_id = refresh_user_id
            bearer_actor = audit_user
            token_payload = restricted_payload
        scoped_logout = request.url.path.rstrip("/").endswith("/refresh/logout")
        already_ended = False
        ended_sid = None
        # A signed but rejected bearer cannot authorize mutations. It can only
        # identify an earlier successful logout of the same now-absent session.
        if scoped_logout and not token_hash and restricted_payload is not None:
            subject = restricted_payload.get("sub")
            candidate_sid = restricted_payload.get("sid")
            if (restricted_payload.get("type") == "access" and isinstance(subject, str)
                    and subject.isdecimal() and int(subject) > 0
                    and type(candidate_sid) is int and candidate_sid > 0
                    and owner_hint in (None, subject)):
                try:
                    ended = await to_thread_on_connection(db, lambda: db.execute(
                        """SELECT u.id, u.username FROM users u
                           WHERE u.id = ?
                             AND NOT EXISTS (SELECT 1 FROM user_sessions WHERE id = ? AND user_id = u.id)
                             AND EXISTS (SELECT 1 FROM security_audit_log a
                                 WHERE a.event_type = 'auth.logout' AND a.actor_user_id = u.id
                                   AND CASE WHEN json_valid(a.metadata_json)
                                       THEN json_extract(a.metadata_json, '$.session_id') END = ?
                                   AND CASE WHEN json_valid(a.metadata_json)
                                       THEN json_extract(a.metadata_json, '$.general_chat_revoked') END = 1)""",
                        (int(subject), candidate_sid, candidate_sid),
                    ).fetchone())
                    if ended:
                        already_ended = True
                        ended_sid = candidate_sid
                        audit_user = {"id": ended[0], "username": ended[1]}
                except Exception:
                    logger.warning("Unable to verify previous logout", exc_info=True)
        veto_bearer = (
            owner_hint is not None and bearer_user_id is not None and owner_hint != str(bearer_user_id)
        )
        different_owner = (
            not veto_bearer and bearer_user_id is not None and refresh_owner_id is not None
            and bearer_user_id != refresh_owner_id
        )
        conflict = refresh_lookup_failed or different_owner or (
            owner_hint is not None and any(
                str(user_id) != owner_hint
                for user_id in (bearer_user_id, refresh_owner_id) if user_id is not None
            )
        ) or (
            bool(access_token_str) and bearer_user_id is None and (
                refresh_user_id is None or not access_token_str
                or not expired_access_matches_session(access_token_str, refresh_user_id, refresh_session_id)
            )
        )
        # A different owner's cookie is preserved; the verified bearer still
        # authorizes ending its own session and revoking its own grants.
        preserve_cookies = conflict and (bool(token_hash) or scoped_logout)
        audit_user = bearer_actor or (None if different_owner else audit_user)
        owner_id = None if veto_bearer else bearer_user_id or (None if conflict else refresh_user_id)
        first_revoke_failed = False
        if owner_id is not None:
            try:
                pause_stack.enter_context(pause_general_grants(owner_id))
                revoke_general_grants(owner_id)
                general_chat_revoked = bool(token_hash) or scoped_logout
            except Exception:
                first_revoke_failed = True
                preserve_cookies = True
                logger.error("Failed to revoke General Chat grants during logout", exc_info=True)

        # Only a verified different owner proves that the preserved cookie
        # cannot renew this account. A failed lookup or a mismatched client
        # hint alone cannot establish that sign-out finished.
        if conflict and not different_owner:
            general_chat_revoked = False
        # With a different account's cookie, only the signed bearer session
        # belongs to this tab. An absent cookie on the scoped route also
        # leaves the bearer as the only available session identifier.
        sid = token_payload.get("sid") if bearer_user_id and token_payload else None
        signed_session = type(sid) is int and sid > 0
        if (different_owner or not token_hash) and not signed_session:
            general_chat_revoked = False
        by_sid = signed_session and (
            different_owner or (not token_hash and not conflict and scoped_logout)
        )
        deletion_failed = False
        denial_done = False
        if not first_revoke_failed and (by_sid or (token_hash and not conflict)):
            try:
                def _logout_db(db_ref, token):
                    try:
                        confirmed = False
                        if not by_sid:
                            removed = db_ref.execute(
                                "DELETE FROM user_sessions WHERE refresh_token_hash = ?", (token,))
                            confirmed = removed.rowcount == 1
                            if (not confirmed and refresh_session_id is not None and signed_session
                                    and bearer_user_id == refresh_owner_id):
                                # A renewal can commit between the earlier lookup and
                                # this transaction. The verified owner and stable row
                                # identify the presented session after hash rotation.
                                removed = db_ref.execute(
                                    "DELETE FROM user_sessions WHERE id = ? AND user_id = ?",
                                    (refresh_session_id, refresh_owner_id),
                                )
                                confirmed = removed.rowcount == 1
                        # A second sign-in to the same account can replace the
                        # browser cookie while the first tab still holds a
                        # different signed session. End both presented sessions
                        # atomically, leaving other devices alone. A verified
                        # owner-bound sid also handles an already-rotated hash.
                        if signed_session and (by_sid or sid != refresh_session_id):
                            removed = db_ref.execute(
                                "DELETE FROM user_sessions WHERE id = ? AND user_id = ?",
                                (sid, bearer_user_id),
                            )
                            confirmed = removed.rowcount == 1 or confirmed
                        if bearer_user_id is not None and token_payload is not None:
                            jti = token_payload.get("jti")
                            exp = token_payload.get("exp")
                            if jti and exp:
                                expires_at = datetime.fromtimestamp(exp, tz=timezone.utc).strftime(
                                    "%Y-%m-%d %H:%M:%S"
                                )
                                deny_access_token(db_ref, jti, bearer_user_id, expires_at, commit=False)
                        if owner_id is not None:
                            revoke_general_grants(owner_id)
                        db_ref.commit()
                        return confirmed
                    except Exception:
                        try:
                            db_ref.rollback()
                        except Exception:
                            pass
                        raise

                removed = await to_thread_on_connection(db, _logout_db, db, token_hash)
                denial_done = True
                if owner_id is not None:
                    invalidate_active_user_cache(owner_id, revoke_grants=False)
                if not by_sid and row and row[0] != owner_id:
                    invalidate_active_user_cache(row[0], revoke_grants=False)
                if not removed:
                    # A concurrent renewal can leave a replacement cookie in
                    # flight. Confirming existing grants alone would overstate
                    # the result when we could not terminate that session.
                    general_chat_revoked = False
                    preserve_cookies = True
            except Exception:
                general_chat_revoked = False
                preserve_cookies = True
                deletion_failed = True
                logger.error("Failed to delete session during logout", exc_info=True)
        if (bearer_user_id is not None and token_payload is not None and not first_revoke_failed
                and not deletion_failed and not denial_done
                and (not conflict or different_owner)):
            try:
                jti = token_payload.get("jti")
                exp = token_payload.get("exp")
                if jti and exp:
                    expires_at = datetime.fromtimestamp(exp, tz=timezone.utc).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )

                    def _deny():
                        deny_access_token(db, jti, bearer_user_id, expires_at)
                        purge_expired_denied_tokens(db)

                    await to_thread_on_connection(db, _deny)
            except Exception:
                general_chat_revoked = False
                preserve_cookies = True
                logger.warning("Failed to deny access token during logout", exc_info=True)
        if owner_id is not None and not first_revoke_failed and not denial_done and not deletion_failed:
            try:
                revoke_general_grants(owner_id)
            except Exception:
                general_chat_revoked = False
                preserve_cookies = True
                logger.error("Failed to finalize General Chat sign-out", exc_info=True)
        if already_ended:
            general_chat_revoked = True
            preserve_cookies = False
        if denial_done and bearer_user_id is not None:
            try:
                await to_thread_on_connection(db, purge_expired_denied_tokens, db)
            except Exception:
                logger.warning("Failed to purge expired denied tokens", exc_info=True)
        await drain_audit(safe_record_security_event(
            db,
            event_type="auth.logout",
            metadata={"general_chat_revoked": general_chat_revoked, "session_id": sid or ended_sid},
            actor=audit_user,
            target_user_id=audit_user.get("id") if audit_user else None,
            target_username=audit_user.get("username") if audit_user else None,
            request=request,
        ))

    async def _unit() -> None:
        with ExitStack() as pause_stack:
            await _unit_body(pause_stack)

    await drained_unit(_unit())

    if not preserve_cookies:
        response.delete_cookie(key=REFRESH_TOKEN_COOKIE_NAME, path=refresh_cookie_path())
        response.delete_cookie(key=CSRF_COOKIE_NAME, path=csrf_cookie_path())
    return {
        "message": "Logged out successfully" if general_chat_revoked else "Sign-out incomplete",
        "general_chat_revoked": general_chat_revoked,
    }


@router.get("/setup-status")
async def setup_status(db=Depends(get_db)):
    """Check if initial setup is needed (no users exist). No auth required."""
    if not settings.users_enabled:
        return {
            "needs_setup": False,
            "users_enabled": False,
            "auth_mode": "single_admin",
        }
    user_count = await to_thread_on_connection(db,
        lambda: db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    )
    return {
        "needs_setup": user_count == 0,
        "users_enabled": True,
        "auth_mode": "jwt",
    }


@router.get("/me")
async def get_me(user: dict = Depends(get_current_active_user)):
    """Get current user profile. Includes must_change_password flag."""
    return {
        "id": user["id"],
        "username": user["username"],
        "full_name": user.get("full_name", ""),
        "role": user["role"],
        "is_active": user["is_active"],
        "must_change_password": user.get("must_change_password", False),
    }


@router.patch("/me")
@router.post("/me", include_in_schema=False)
async def update_me(
    body: UpdateProfileRequest,
    user: dict = Depends(get_current_active_user),
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Update current user profile (full_name only)."""
    user_id = user["id"]

    if body.full_name is None:
        raise HTTPException(status_code=400, detail="No fields to update")

    try:
        def _update_me_db():
            try:
                db.execute("UPDATE users SET full_name = ? WHERE id = ?", (body.full_name, user_id))
                db.commit()
                return db.execute(
                    "SELECT id, username, full_name, role, is_active FROM users WHERE id = ?",
                    (user_id,),
                ).fetchone()
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
                raise

        row = await to_thread_on_connection(db, _update_me_db)
    except Exception:
        logger.error("Failed to update user", exc_info=True)
        raise HTTPException(status_code=500, detail="An internal error occurred. Please try again later.")

    invalidate_active_user_cache(user_id, revoke_grants=False)

    return {
        "id": row[0],
        "username": row[1],
        "full_name": row[2],
        "role": row[3],
        "is_active": bool(row[4]),
        "message": "Profile updated successfully",
    }


@router.post("/change-password")
@limiter.limit("10/minute")
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    response: Response,
    user: dict = Depends(get_current_active_user),
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Change current user's password. Requires current password verification.
    Revokes all existing sessions, clears must_change_password flag, and returns new tokens.
    """
    user_id = user["id"]
    username = user["username"]
    role = user["role"]

    # Fetch current hashed password
    row = await to_thread_on_connection(db,
        lambda: db.execute(
            "SELECT hashed_password FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    )
    if not row:
        raise HTTPException(status_code=404, detail="User not found")

    current_hashed_pw = row[0]

    # Verify current password
    if not await async_verify_password(body.current_password, current_hashed_pw):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    # Reject if new password matches current (verify against stored hash)
    if await async_verify_password(body.new_password, current_hashed_pw):
        raise HTTPException(status_code=400, detail="New password must differ from current password")

    # Validate new password strength
    try:
        password_strength_check(body.new_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Hash new password and compute epoch for token invalidation (FR-007)
    new_hashed_pw = await async_hash_password(body.new_password)
    new_epoch = datetime.now(timezone.utc).timestamp()

    # F-2.2 (#393): hoist refresh-token + cookie inputs above _change_password_db
    # so they are in closure scope when the new-session INSERT is merged into
    # the same transaction as the password UPDATE + session DELETE. These are
    # pure computations independent of the transaction; if the transaction
    # rolls back, the generated hashes are simply discarded.
    user_agent = request.headers.get("user-agent", "")
    ip_address = _request_ip(request)
    refresh_token_raw, refresh_token_hash = create_refresh_token()
    expires_at = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_MAX_AGE_DAYS)

    # Update password, clear must_change_password, bump password_changed_at epoch (FR-007)
    # and revoke all sessions in a transaction
    # Issue #1068: the _change_password_db worker's commit, the post-commit
    # cache invalidation, and the auth.password_changed audit tail form ONE
    # drained unit — a cancellation delivered exactly at the commit await
    # (after the commit work completed) is absorbed until the audit row is
    # written, then re-raised. The worker's exception translation stays
    # verbatim INSIDE the unit, while an invalidate_active_user_cache failure
    # keeps its original propagation and skips the audit.
    new_session_id = None

    async def _unit() -> None:
        nonlocal new_session_id
        try:
            def _change_password_db():
                nonlocal new_session_id
                try:
                    db.execute(
                        "UPDATE users SET hashed_password = ?, must_change_password = 0, password_changed_at = ? WHERE id = ?",
                        (new_hashed_pw, new_epoch, user_id),
                    )
                    db.execute(
                        "DELETE FROM user_sessions WHERE user_id = ?",
                        (user_id,),
                    )
                    # F-2.2: new-session INSERT in the SAME transaction as the
                    # password UPDATE + old-session DELETE, so a crash between
                    # cannot leave the user with a changed password and no valid
                    # session (old sessions deleted, new one never committed).
                    # Include ip_address/user_agent for audit-trail parity with
                    # the register and login session INSERTs (PRR-005).
                    new_session_id = db.execute(
                        "INSERT INTO user_sessions (user_id, refresh_token_hash, expires_at, ip_address, user_agent) VALUES (?, ?, ?, ?, ?)",
                        (user_id, refresh_token_hash, expires_at.isoformat(), ip_address, user_agent),
                    ).lastrowid
                    db.commit()
                except HTTPException:
                    raise
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    raise

            await to_thread_on_connection(db, _change_password_db)
        except HTTPException:
            # PRR-003: let any HTTPException from inside _change_password_db
            # propagate unchanged, mirroring the register handler's F-2.1 shim.
            # Without this branch the broad `except Exception` below would
            # convert it to 500 (HTTPException is a subclass of Exception).
            raise
        except Exception:
            logger.error("Failed to change password", exc_info=True)
            raise HTTPException(status_code=500, detail="An internal error occurred. Please try again later.")

        invalidate_active_user_cache(user_id)
        await drain_audit(safe_record_security_event(
            db,
            event_type="auth.password_changed",
            actor=user,
            target_user_id=user_id,
            target_username=username,
            request=request,
            metadata={"sessions_revoked": True},
        ))

    await drained_unit(_unit())

    # Generate new access token (username/role/user_id already in scope).
    access_token = create_access_token(
        user_id, username, role, client_fingerprint=compute_client_fingerprint(user_agent),
        session_id=new_session_id,
    )

    # Set httpOnly refresh cookie
    response.set_cookie(
        key=REFRESH_TOKEN_COOKIE_NAME,
        value=refresh_token_raw,
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
        max_age=REFRESH_TOKEN_MAX_AGE_DAYS * 24 * 60 * 60,
        path=refresh_cookie_path(),
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 15 * 60,
    }


@router.get("/sessions", responses={401: {"description": "Authentication required"}})
@router.get("/refresh/sessions", responses={401: {"description": "Authentication required"}})
async def list_sessions(
    request: Request,
    user: dict = Depends(get_current_active_user),
    db=Depends(get_db),
):
    """List all active sessions for the current user.

    Returns sessions with: id, ip_address, user_agent, created_at, expires_at
    Never returns token hashes.
    """
    refresh_token = request.cookies.get(REFRESH_TOKEN_COOKIE_NAME)
    current_token_hash = (
        hashlib.sha256(refresh_token.encode()).hexdigest() if refresh_token else None
    )
    # expires_at is stored as aware-UTC ISO-8601 (every writer uses
    # datetime.now(timezone.utc).isoformat()), so comparing against a bound
    # ISO parameter of the same shape is order-correct across dates AND
    # within a day — SQLite's datetime('now') renders a space separator that
    # a same-day ISO 'T' value sorts above ('T' > ' '), which used to keep
    # earlier-today expiries listed as active (issue #722 AC9).
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = await to_thread_on_connection(db,
        lambda: db.execute(
            """SELECT id, user_id, refresh_token_hash, ip_address, user_agent, created_at, expires_at
               FROM user_sessions
               WHERE user_id = ? AND expires_at > ?
               ORDER BY created_at DESC""",
            (user["id"], now_iso),
        ).fetchall()
    )

    sessions = []
    for row in rows:
        sessions.append(
            {
                "id": row[0],
                "user_id": row[1],
                "ip_address": row[3],
                "user_agent": row[4],
                "created_at": row[5],
                "expires_at": row[6],
                "is_current": bool(current_token_hash and row[2] == current_token_hash),
            }
        )

    return {"sessions": sessions}


@router.delete("/sessions/{session_id}")
async def revoke_session(
    session_id: int,
    request: Request,
    user: dict = Depends(get_current_active_user),
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Revoke a specific session.

    Users can only revoke their own sessions.
    Returns 204 on success.
    """
    # Verify session belongs to user
    row = await to_thread_on_connection(db,
        lambda: db.execute(
            "SELECT id FROM user_sessions WHERE id = ? AND user_id = ?",
            (session_id, user["id"]),
        ).fetchone()
    )

    if not row:
        raise HTTPException(status_code=404, detail="Session not found")

    # Delete the session
    # Issue #1068: the _revoke_session_db worker's commit and the
    # auth.session_revoked audit tail form ONE drained unit — a cancellation
    # delivered exactly at the commit await (after the commit work completed)
    # is absorbed until the audit row is written, then re-raised.
    async def _unit() -> None:
        try:
            def _revoke_session_db():
                try:
                    db.execute(
                        "DELETE FROM user_sessions WHERE id = ?",
                        (session_id,),
                    )
                    db.commit()
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    raise

            await to_thread_on_connection(db, _revoke_session_db)
            invalidate_active_user_cache(user["id"])
            revoke_general_grants(user["id"])
        except Exception:
            logger.error("Failed to revoke session", exc_info=True)
            raise HTTPException(status_code=500, detail="An internal error occurred. Please try again later.")
        await drain_audit(safe_record_security_event(
            db,
            event_type="auth.session_revoked",
            actor=user,
            target_user_id=user.get("id"),
            target_username=user.get("username"),
            request=request,
            metadata={"session_id": session_id},
        ))

    await drained_unit(_unit())

    return Response(status_code=204)


@router.delete(
    "/sessions",
    responses={
        401: {"description": "Authentication or refresh token required"},
        403: {"description": "CSRF validation failed"},
    },
)
@router.delete(
    "/refresh/sessions",
    responses={
        401: {"description": "Authentication or refresh token required"},
        403: {"description": "CSRF validation failed"},
    },
)
async def revoke_all_sessions(
    response: Response,
    request: Request,
    user: dict = Depends(get_current_active_user),
    db=Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """Revoke all sessions except the current one.

    Rotates the current refresh token and returns new tokens.
    """
    # Get current session from cookie
    refresh_token = request.cookies.get(REFRESH_TOKEN_COOKIE_NAME)
    if not refresh_token:
        raise HTTPException(status_code=401, detail="Refresh token missing", headers={"WWW-Authenticate": "Bearer"})

    token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()

    # Find current session
    row = await to_thread_on_connection(db,
        lambda: db.execute(
            "SELECT id FROM user_sessions WHERE refresh_token_hash = ? AND user_id = ?",
            (token_hash, user["id"]),
        ).fetchone()
    )

    if not row:
        raise HTTPException(status_code=401, detail="Invalid refresh token", headers={"WWW-Authenticate": "Bearer"})

    current_session_id = row[0]

    # Generate new refresh token for current session
    new_refresh_token_raw, new_refresh_token_hash = create_refresh_token()
    new_expires_at = datetime.now(timezone.utc) + timedelta(
        days=REFRESH_TOKEN_MAX_AGE_DAYS
    )

    # Bind the drained unit's nonlocal target before it assigns the access token.
    access_token = None

    # Issue #1068: the _revoke_all_sessions_db worker's commit, the
    # post-commit access-token creation, and the auth.sessions_revoked audit
    # tail form ONE drained unit — a cancellation delivered exactly at the
    # commit await (after the commit work completed) is absorbed until the
    # audit row is written, then re-raised. The worker's exception
    # translation stays verbatim INSIDE the unit, while a token-creation
    # failure keeps its original propagation and skips the audit.
    async def _unit() -> None:
        nonlocal access_token
        try:
            def _revoke_all_sessions_db():
                try:
                    db.execute(
                        "DELETE FROM user_sessions WHERE user_id = ? AND id != ?",
                        (user["id"], current_session_id),
                    )
                    cursor = db.execute(
                        "UPDATE user_sessions SET refresh_token_hash = ?, expires_at = ? "
                        "WHERE id = ? AND refresh_token_hash = ?",
                        (
                            new_refresh_token_hash,
                            new_expires_at.isoformat(),
                            current_session_id,
                            token_hash,
                        ),
                    )
                    # Issue #1447 (review F-6/R2): the kept session must still exist
                    # AND still carry the hash we looked it up by. A zero-row UPDATE
                    # means it vanished or was concurrently rotated between lookup and
                    # rotation; roll the sibling delete back too and fail loudly instead
                    # of minting a token bound to a stale or dead session.
                    if cursor.rowcount != 1:
                        raise RuntimeError(
                            f"revoke_all: kept session {current_session_id} missing or rotated at rotation"
                        )
                    db.commit()
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    raise

            await to_thread_on_connection(db, _revoke_all_sessions_db)
            invalidate_active_user_cache(user["id"])
            revoke_general_grants(user["id"])
        except Exception:
            logger.error("Failed to revoke all sessions", exc_info=True)
            raise HTTPException(status_code=500, detail="An internal error occurred. Please try again later.")

        user_agent = request.headers.get("user-agent", "")
        access_token = create_access_token(
            user["id"], user["username"], user["role"],
            client_fingerprint=compute_client_fingerprint(user_agent),
            session_id=current_session_id,
        )
        await drain_audit(safe_record_security_event(
            db,
            event_type="auth.sessions_revoked",
            actor=user,
            target_user_id=user.get("id"),
            target_username=user.get("username"),
            request=request,
            metadata={"kept_session_id": current_session_id},
        ))

    await drained_unit(_unit())

    # Set new refresh cookie
    response.set_cookie(
        key=REFRESH_TOKEN_COOKIE_NAME,
        value=new_refresh_token_raw,
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
        max_age=REFRESH_TOKEN_MAX_AGE_DAYS * 24 * 60 * 60,
        path=refresh_cookie_path(),
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 15 * 60,
    }
