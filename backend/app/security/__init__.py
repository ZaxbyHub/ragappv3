"""Authentication, CSRF, and toggle utilities."""

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import threading
import time
from typing import Callable, Dict
from urllib.parse import unquote, urlsplit

import redis
from fastapi import Header, HTTPException, Request, Response

from app.config import settings
from app.models.db_lease import (
    lease_checkout,
    to_thread_on_connection,
    unregister_lease,
)
from app.utils.paths import csrf_cookie_path

logger = logging.getLogger("security")
# T4c: Meridian-specific cookie name. The previous generic name
# ("X-CSRF-Token") can collide with another application's cookie on a
# shared host (a `Path=/` duplicate then rides along on every request and
# breaks the strict double-submit comparison in csrf_protect). A
# deployment-specific name removes the collision class entirely; the old
# cookie is simply ignored (users are never locked out — the next token
# issuance sets the new one). The request HEADER name is unchanged.
CSRF_COOKIE_NAME = "meridian-csrf-token"


def constant_time_equals(left: object, right: object) -> bool:
    """Constant-time equality for credential-shaped strings.

    ``secrets.compare_digest`` raises ``TypeError`` when comparing ``str``
    values and either side contains non-ASCII characters, and callers pass
    user-controlled header strings here (a bearer value or API key can carry
    arbitrary bytes, latin-1-decoded server-side) — turning a 401/403 into
    an unhandled 500 (issue #993). Compare utf-8 bytes instead, which the
    same primitive accepts totally, and fail closed on non-``str`` input
    (e.g. a forged non-string ``fpt`` JWT claim) instead of raising. Lone
    surrogates (e.g. a JWT claim JSON-decoded from ``"\\ud800"``) cannot
    encode to utf-8; they fail closed too rather than raising
    ``UnicodeEncodeError`` (PR #996 review round).
    """
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    try:
        return secrets.compare_digest(
            left.encode("utf-8"), right.encode("utf-8")
        )
    except UnicodeEncodeError:
        return False


class _InMemoryCSRFStore:
    """Thread-safe in-memory fallback for CSRF tokens when Redis is unavailable.

    Includes max-size eviction and lazy cleanup to prevent unbounded memory growth.
    """

    MAX_SIZE = 10_000

    def __init__(self, ttl: int = 900) -> None:
        self.ttl = ttl
        self._store: Dict[str, float] = {}
        self._lock = threading.Lock()

    def _cleanup_expired(self) -> None:
        """Remove expired tokens. Must be called with lock held."""
        now = time.time()
        expired = [k for k, exp in self._store.items() if now > exp]
        for k in expired:
            del self._store[k]

    def setex(self, key: str, ttl: int, value: str) -> None:
        with self._lock:
            # Periodic cleanup on write to prevent unbounded growth
            if len(self._store) >= self.MAX_SIZE:
                self._cleanup_expired()
            # If still at capacity after cleanup, evict oldest entry
            if len(self._store) >= self.MAX_SIZE:
                oldest_key = min(self._store, key=self._store.get)
                del self._store[oldest_key]
            self._store[key] = time.time() + ttl

    def get(self, key: str) -> str | None:
        with self._lock:
            expiry = self._store.get(key)
            if expiry is None:
                return None
            if time.time() > expiry:
                del self._store[key]
                return None
            return "1"

    def expire(self, key: str, ttl: int) -> None:
        with self._lock:
            if key in self._store:
                self._store[key] = time.time() + ttl

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)

    def ping(self) -> bool:
        return True


class _SQLiteCSRFStore:
    """Worker-safe SQLite-backed CSRF token store.

    All workers share the same SQLite database file, so tokens generated
    by one worker are visible to all workers. Replaces _InMemoryCSRFStore
    as the primary fallback when Redis is unavailable.
    """

    def __init__(self, db_path: str, ttl: int = 900) -> None:
        self.ttl = ttl
        # Issue #724 (T1-21-S2-05): keyword timeout >= the app pool's 30s
        # busy_timeout, so a long writer on the shared app DB no longer
        # starves CSRF validation into the 5s default.
        self._conn = sqlite3.connect(
            db_path, timeout=30, check_same_thread=False
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS csrf_tokens (token_hash TEXT PRIMARY KEY, created_at REAL NOT NULL, expires_at REAL NOT NULL)"
        )
        self._conn.commit()
        self._lock = threading.Lock()

    @staticmethod
    def _hashed(key: str) -> str:
        # Issue #724 (T1-21-K-11): the token_hash column finally holds a
        # hash — the raw bearer token never rests in the DB file. Unsalted
        # SHA-256 is adequate: the keys are 128-bit urlsafe randoms.
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def _cleanup_expired(self) -> None:
        try:
            self._conn.execute(
                "DELETE FROM csrf_tokens WHERE expires_at <= ?",
                (time.time(),),
            )
            self._conn.commit()
        except sqlite3.Error:
            pass

    def setex(self, key: str, ttl: int, value: str) -> None:
        with self._lock:
            self._cleanup_expired()
            expires_at = time.time() + ttl
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO csrf_tokens (token_hash, created_at, expires_at) VALUES (?, ?, ?)",
                    (self._hashed(key), time.time(), expires_at),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                logger.error("SQLite CSRF store error during setex: %s", exc)
                raise RuntimeError("CSRF storage unavailable") from exc

    def get(self, key: str) -> str | None:
        with self._lock:
            now = time.time()
            try:
                cursor = self._conn.execute(
                    "SELECT 1 FROM csrf_tokens WHERE token_hash = ? AND expires_at > ?",
                    (self._hashed(key), now),
                )
                if cursor.fetchone():
                    return "1"
                # Issue #724 (T1-21-K-11): a row written by pre-fix code
                # stores the raw key. Same expiry predicate, and on hit the
                # row is upgraded in place — hashed copy preserving the
                # original expires_at, raw copy deleted in the same step.
                cursor = self._conn.execute(
                    "SELECT expires_at FROM csrf_tokens WHERE token_hash = ? AND expires_at > ?",
                    (key, now),
                )
                row = cursor.fetchone()
                if not row:
                    return None
                self._conn.execute(
                    "INSERT OR REPLACE INTO csrf_tokens (token_hash, created_at, expires_at) VALUES (?, ?, ?)",
                    (self._hashed(key), now, float(row[0])),
                )
                self._conn.execute(
                    "DELETE FROM csrf_tokens WHERE token_hash = ?", (key,)
                )
                self._conn.commit()
                return "1"
            except sqlite3.Error as exc:
                logger.error("SQLite CSRF store error during get: %s", exc)
                raise RuntimeError("CSRF storage unavailable") from exc

    def expire(self, key: str, ttl: int) -> None:
        with self._lock:
            expires_at = time.time() + ttl
            try:
                self._conn.execute(
                    "UPDATE csrf_tokens SET expires_at = ? WHERE token_hash = ? OR token_hash = ?",
                    (expires_at, self._hashed(key), key),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                logger.error("SQLite CSRF store error during expire: %s", exc)
                raise RuntimeError("CSRF storage unavailable") from exc

    def delete(self, key: str) -> None:
        with self._lock:
            try:
                # Hashed first, raw legacy arm second (issue #724 T1-21-K-11).
                self._conn.execute(
                    "DELETE FROM csrf_tokens WHERE token_hash = ? OR token_hash = ?",
                    (self._hashed(key), key),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                logger.error("SQLite CSRF store error during delete: %s", exc)
                raise RuntimeError("CSRF storage unavailable") from exc

    def ping(self) -> bool:
        with self._lock:
            try:
                self._conn.execute("SELECT 1")
                return True
            except sqlite3.Error:
                return False


# Issue #724 (RT-S2-03): a refused localhost connect must not stall the
# request path when the recovery ping actually fires.
_REDIS_CONNECT_TIMEOUT_SECONDS = 2.0


class CSRFManager:
    # Issue #724 (RT-S2-03): the recovery ping is rate-limited so a dead
    # Redis cannot add a ~2s refused-connect to every token operation, and
    # the client gets a bounded connect timeout for the rare real ping.
    _RECOVERY_PING_INTERVAL_SECONDS = 30.0

    def __init__(self, redis_url: str, ttl: int = 900, db_path: str = "") -> None:
        self.ttl = ttl
        self._redis: redis.Redis | None = None
        self._fallback_store: _InMemoryCSRFStore | _SQLiteCSRFStore | None = None
        self._use_fallback = False
        self._lock = threading.Lock()
        self._next_recovery_ping_at = 0.0
        # Issue #724 (T1-21-S-02): db_path is retained (not just forwarded)
        # so the after-boot failover edge can lazily build the same durable
        # fallback store instead of silently downgrading to in-memory.
        self._db_path = db_path

        if redis_url:
            try:
                self._redis = redis.from_url(
                    redis_url,
                    decode_responses=True,
                    socket_connect_timeout=_REDIS_CONNECT_TIMEOUT_SECONDS,
                    socket_timeout=_REDIS_CONNECT_TIMEOUT_SECONDS,
                )
                self._redis.ping()
                logger.info("CSRFManager connected to Redis successfully")
            except Exception as exc:
                logger.warning("Redis unavailable for CSRF: %s", exc)
                self._use_fallback = True
                self._fallback_store = None
                self._init_fallback_store(ttl=ttl, db_path=db_path)
        else:
            # Documented no-Redis configuration (REDIS_URL="", used by CI and
            # supported deployments): a quiet, supported mode — not a Redis
            # outage. Skip the from_url attempt (an empty URL raises a scheme
            # error that previously logged a misleading WARNING on every
            # boot) and go straight to the durable fallback store
            # (issue #558 C16). Mirrors the `if settings.redis_url:` guards
            # at the sibling from_url sites (embeddings.py, query_transformer.py).
            logger.info("CSRF Redis disabled (empty REDIS_URL); using fallback store")
            self._use_fallback = True
            self._fallback_store = None
            self._init_fallback_store(ttl=ttl, db_path=db_path)

    def _init_fallback_store(self, ttl: int, db_path: str) -> None:
        """Select the persistent fallback store: SQLite first (shared across
        workers), then in-memory as the last resort."""
        if db_path:
            try:
                self._fallback_store = _SQLiteCSRFStore(db_path, ttl=ttl)
                logger.info("CSRFManager using SQLite-backed store at %s", db_path)
            except Exception as sqlexc:
                logger.warning("SQLite CSRF store init failed: %s", sqlexc)
        if not self._fallback_store:
            self._fallback_store = _InMemoryCSRFStore(ttl=ttl)
            logger.warning("CSRFManager using in-memory fallback (not worker-safe!)")

    def _get_store(self):
        """Returns the active store (Redis or in-memory fallback)."""
        if self._use_fallback and self._fallback_store:
            return self._fallback_store
        if self._redis:
            return self._redis
        raise HTTPException(status_code=503, detail="CSRF storage unavailable")

    def _engage_fallback(self) -> None:
        """Issue #724 (T1-21-S-02): the missing after-boot edge — Redis died
        mid-run, so switch to the (lazily built) durable fallback store."""
        with self._lock:
            if not self._use_fallback:
                if self._fallback_store is None:
                    self._init_fallback_store(ttl=self.ttl, db_path=self._db_path)
                # Publish the store before the flag: _get_store reads both
                # lock-free and must never see the flag without a store.
                self._use_fallback = True
                logger.warning(
                    "Redis failed mid-run; CSRF manager failing over to the "
                    "fallback store"
                )

    def _check_redis_available(self) -> bool:
        """Check if Redis is available, switch back from fallback if recovered."""
        with self._lock:
            if self._use_fallback and self._redis:
                if time.monotonic() < self._next_recovery_ping_at:
                    return False
                try:
                    self._redis.ping()
                    logger.info(
                        "Redis recovered, switching from in-memory fallback to Redis"
                    )
                    self._use_fallback = False
                    self._fallback_store = None
                    self._next_recovery_ping_at = 0.0
                    return True
                except redis.RedisError:
                    self._next_recovery_ping_at = (
                        time.monotonic() + self._RECOVERY_PING_INTERVAL_SECONDS
                    )
            return not self._use_fallback

    def generate_token(self) -> str:
        self._check_redis_available()
        store = self._get_store()
        token = secrets.token_urlsafe(16)
        key = f"csrf:{token}"
        try:
            store.setex(key, self.ttl, "1")
        except (redis.RedisError, ConnectionError, TimeoutError, RuntimeError) as exc:
            logger.error("Storage error during token generation: %s", exc)
            # Issue #724 (T1-21-S-02): fail over after a healthy boot instead
            # of 503-ing every subsequent call. A failed retry keeps today's
            # 503 mapping (never a raw RuntimeError 500).
            self._engage_fallback()
            try:
                self._get_store().setex(key, self.ttl, "1")
            except (redis.RedisError, ConnectionError, TimeoutError, RuntimeError):
                logger.error("Fallback store also failed during token generation")
                raise HTTPException(
                    status_code=503, detail="CSRF storage unavailable"
                )
        return token

    def validate_token(self, token: str) -> bool:
        if not token:
            return False
        self._check_redis_available()
        store = self._get_store()
        key = f"csrf:{token}"
        try:
            exists = store.get(key)
        except (redis.RedisError, ConnectionError, TimeoutError, RuntimeError) as exc:
            logger.error("Storage error during token validation: %s", exc)
            self._engage_fallback()
            try:
                exists = self._get_store().get(key)
            except (redis.RedisError, ConnectionError, TimeoutError, RuntimeError):
                logger.error("Fallback store also failed during token validation")
                raise HTTPException(
                    status_code=503, detail="CSRF storage unavailable"
                )
        if exists:
            try:
                # Issue #724 review (Copilot): after a mid-run failover the
                # fresh fallback store holds the token - extend on the store
                # that answered the read, not the stale capture.
                self._get_store().expire(key, self.ttl)
            except (redis.RedisError, ConnectionError, TimeoutError, RuntimeError):
                logger.warning("Failed to extend CSRF token TTL")
            return True
        return False

    def revoke_token(self, token: str) -> None:
        store = self._get_store()
        try:
            store.delete(f"csrf:{token}")
        except (redis.RedisError, ConnectionError, TimeoutError, RuntimeError):
            logger.warning("Failed to revoke CSRF token (storage error)")


def get_csrf_manager(request: Request) -> CSRFManager:
    manager = getattr(request.app.state, "csrf_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="CSRF service unavailable")
    return manager


def admin_scope_fingerprint(token: str) -> str:
    """Non-secret fingerprint of the admin token's scope set.

    The admin-token auth model exposes no per-admin identity besides the
    secret token itself, so durable audit columns (``created_by``) record
    this fingerprint instead of the token — the secret must never be
    persisted or echoed. Scope-set is the available non-secret
    distinguisher (same formula the service-accounts route uses).
    """
    scopes = settings.admin_token_scopes.get(token, [])
    return hashlib.sha256(
        ",".join(sorted(scopes)).encode()
    ).hexdigest()[:16]


def require_scope(scope: str) -> Callable:
    """Require a specific scope derived from a server-side token→scopes mapping.

    The X-Scopes header is INTENTIONALLY IGNORED for security — it was a
    privilege-escalation vector where any caller with a valid admin token
    could claim any scope. Scopes now derive from settings.admin_token_scopes
    (a server-side dict) keyed on the verified admin token.

    Authentication is verified FIRST via secrets.compare_digest (constant-time),
    then authorization is checked via the server-side scope mapping. This
    order prevents timing side-channels in the dict lookup and ensures the
    scope decision is only made for authenticated callers.
    """
    def dependency(
        authorization: str | None = Header(None),
    ) -> dict[str, str]:
        if not authorization:
            raise HTTPException(status_code=401, detail="Authorization header missing")
        if not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Invalid authorization header")
        parts = authorization.split(" ", 1)
        if len(parts) < 2 or not parts[1].strip():
            raise HTTPException(status_code=401, detail="Invalid authorization header")
        token = parts[1].strip()
        # Guard: if admin_secret_token is empty/unset, fail explicitly rather
        # than silently accepting any token (which would happen because
        # compare_digest(token, "") is True when token == "").
        if not settings.admin_secret_token:
            raise HTTPException(status_code=503, detail="Authentication not configured")
        # Authentication FIRST: verify token identity with constant-time comparison.
        # This must happen before any authz decision to avoid timing side-channels
        # and to ensure the scope lookup is only performed for authenticated callers.
        if not constant_time_equals(token, settings.admin_secret_token):
            raise HTTPException(status_code=403, detail="Unauthorized token")
        # Authorization: derive scopes from server-side mapping (NOT from any
        # client-supplied header). The X-Scopes header is intentionally ignored.
        token_scopes = settings.admin_token_scopes.get(token, [])
        if scope.lower() not in [s.lower() for s in token_scopes]:
            raise HTTPException(status_code=403, detail="Missing required scope")
        return {"user_id": token}

    return dependency


def require_service_account(required_scopes: list[str]):
    """Require a valid service-account API key with specific scopes.

    Service accounts are independent of human users — they are authenticated
    via a Bearer key that is hashed (sha256) and stored as key_hash in the
    service_accounts table. The raw key is returned exactly once at issuance
    and is never stored.

    Authorization checks that the service account's scopes include ALL of the
    required_scopes. Uses hash-then-lookup for key validation.

    Raises:
        401: Authorization header missing/invalid, or key not found/revoked.
        403: Key is valid but scopes are insufficient.
    """
    # Import here to avoid circular import at module load time.
    from app.config import settings
    from app.models.database import get_pool, lookup_service_account

    async def dependency(
        authorization: str | None = Header(None),
    ) -> dict:
        if not authorization:
            raise HTTPException(status_code=401, detail="Authorization header missing")
        if not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Invalid authorization header")
        parts = authorization.split(" ", 1)
        if len(parts) < 2 or not parts[1].strip():
            raise HTTPException(status_code=401, detail="Invalid authorization header")
        raw_key = parts[1].strip()

        # Hash the raw key and look up in service_accounts.
        # Store only the hash; the raw key is returned once at issuance.
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

        pool = get_pool(str(settings.sqlite_path))
        conn = await pool.get_connection_async()
        lease = lease_checkout(pool, conn)
        try:
            row, _via_previous = await to_thread_on_connection(conn,
                lookup_service_account, conn, key_hash
            )
        finally:
            unregister_lease(conn)
            lease.release_when_idle()

        if row is None:
            raise HTTPException(status_code=401, detail="Invalid or unknown service account key")
        sa_id, name, scopes_str, revoked_at = row
        if revoked_at is not None:
            raise HTTPException(status_code=401, detail="Service account has been revoked")
        # Parse comma-separated scopes
        sa_scopes = [s.strip() for s in scopes_str.split(",") if s.strip()]
        # Check all required scopes are present (case-insensitive)
        required_lower = {s.lower() for s in required_scopes}
        sa_scopes_lower = {s.lower() for s in sa_scopes}
        missing = required_lower - sa_scopes_lower
        if missing:
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient service account scopes: missing {', '.join(sorted(missing))}",
            )
        return {"service_account_id": sa_id, "name": name, "scopes": sa_scopes}

    return dependency


def _csrf_test_bypass_active() -> bool:
    """Test-only CSRF bypass, active only under pytest.

    Returns True ONLY when BOTH signals are present:
      - ``PYTEST_CURRENT_TEST`` — set automatically by pytest while a test runs.
      - ``RAGAPP_CSRF_TEST_BYPASS=1`` — toggled per-test by the test harness for
        CSRF-naive route suites (many build their own app and don't reconstruct
        the double-submit cookie/header flow).

    Both conditions can never hold in production, so this cannot disable CSRF
    for real traffic. The dedicated CSRF suites leave the toggle off and
    therefore exercise the real validator below.
    """
    return (
        os.environ.get("RAGAPP_CSRF_TEST_BYPASS") == "1"
        and "PYTEST_CURRENT_TEST" in os.environ
    )


def _normalize_origin(value: str) -> str | None:
    """Reduce a URL or origin string to ``scheme://host[:port]`` (lowercased).

    Returns ``None`` when the value cannot be parsed into a scheme + authority,
    so callers can treat it as "no usable origin".
    """
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc:
        return None
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    # Drop the default port so "https://h" and "https://h:443" compare equal
    # (browsers omit the default port, but non-browser clients may include it).
    if (scheme == "https" and netloc.endswith(":443")) or (
        scheme == "http" and netloc.endswith(":80")
    ):
        netloc = netloc.rsplit(":", 1)[0]
    return f"{scheme}://{netloc}"


def _csrf_allowed_origins() -> set[str] | None:
    """Origin allowlist derived from the configured CORS origins.

    Returns ``None`` to signal "do not enforce" when the allowlist is empty or
    contains a ``*`` wildcard — enforcing in those cases would either reject all
    browser traffic or be meaningless. A legitimate browser's ``Origin`` is the
    app's own public origin, which must already appear in ``backend_cors_origins``
    for the SPA's credentialed requests to pass CORS, so this list is the
    authoritative set of trusted origins.
    """
    raw = settings.backend_cors_origins or []
    if any(str(o).strip() == "*" for o in raw):
        return None
    allowed = {_normalize_origin(str(o)) for o in raw}
    allowed.discard(None)
    return allowed or None


def _validate_csrf_origin(request: Request) -> None:
    """Reject state-changing requests whose Origin/Referer is not trusted.

    Defense-in-depth on top of the double-submit cookie + SameSite=Lax. Kept
    deliberately conservative to avoid breaking legitimate or proxied traffic:
      * No ``Origin`` and no ``Referer`` header -> allow (non-browser/legacy
        clients; matches the existing contract that the token endpoint works
        without an Origin).
      * Allowlist empty or wildcard -> allow (enforcement disabled).
      * Otherwise the request's origin must be in the allowlist.
    """
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return
    allowed = _csrf_allowed_origins()
    if allowed is None:
        return
    if _normalize_origin(source) not in allowed:
        raise HTTPException(status_code=403, detail="CSRF origin validation failed")


def _csrf_error_detail(request: Request, detail: str) -> HTTPException:
    """Build a 403 that also sets the ``x-csrf-error: true`` header.

    The frontend CSRF retry (``attachCsrfInterceptor`` in ``core.ts``)
    recognises CSRF failures via this header or a "csrf" substring in the
    detail, then refreshes its token and retries once. Stamping the header
    makes that contract explicit and robust against detail rewording.
    """
    exc = HTTPException(status_code=403, detail=detail)
    exc.headers = {"x-csrf-error": "true"}
    return exc


def _cookie_candidates(request: Request, name: str) -> list[str]:
    """All values sent for a cookie name, in transmission order.

    Browsers forward one ``Cookie`` header line per cookie jar entry that
    matches the request path, so duplicate names (a stale ``Path=/`` cookie
    plus the current scoped one) arrive as repeated name=value pairs.
    Starlette's ``request.cookies`` collapses those to a single last-wins
    value, which silently discards the valid token. Return every candidate
    so double-submit comparison can accept a match against ANY transmitted
    value; the echoed header is the same-origin proof, the cookie just has
    to be present in the request at all.
    """
    header = request.headers.get("cookie") or ""
    values: list[str] = []
    for part in header.split(";"):
        part = part.strip()
        if part.startswith(name + "="):
            values.append(unquote(part[len(name) + 1 :]))
    return values


def csrf_protect(
    request: Request,
    x_csrf_token: str = Header(""),
) -> str:
    if _csrf_test_bypass_active():
        return "test-bypass"
    _validate_csrf_origin(request)
    csrf_manager = get_csrf_manager(request)
    cookie_values = _cookie_candidates(request, CSRF_COOKIE_NAME)
    if not cookie_values or not x_csrf_token:
        raise _csrf_error_detail(request, "CSRF token missing or mismatch")
    # Strict double-submit against the FIRST transmitted value. RFC 6265
    # section 5.4 orders cookies longest-path-first, so the first value is
    # the most path-specific one — in a subpath deployment that is the
    # app-scoped cookie, not a broader-path shadow, so a stale Path=/
    # duplicate cannot satisfy the comparison. Comparing against ANY
    # transmitted value would additionally accept a value an attacker
    # injected via a cookie write, weakening the check below master's
    # single-cookie strictness. When the header matches a non-first
    # duplicate (e.g. the SPA echo of a stale shadow), the request fails
    # with 403 and the frontend's forced token refetch heals the jar.
    # validate_token is a bearer existence/TTL check (no session binding),
    # so the double-submit equality is the binding check and stays strict.
    matched = x_csrf_token == cookie_values[0]
    if not matched:
        raise _csrf_error_detail(request, "CSRF token missing or mismatch")
    if not csrf_manager.validate_token(x_csrf_token):
        raise _csrf_error_detail(request, "Invalid CSRF token")
    return x_csrf_token


def issue_csrf_token(response: Response, csrf_manager: CSRFManager) -> str:
    token = csrf_manager.generate_token()
    response.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        max_age=settings.csrf_token_ttl,
        samesite="lax",
        secure=settings.csrf_cookie_secure,
        httponly=False,
        path=csrf_cookie_path(),
    )
    return token


def require_auth(
    authorization: str | None = Header(None),
) -> dict:
    """Simple Bearer token auth. Requires valid token when admin_secret_token is configured."""
    # Authentication is always required - check if token is configured
    if not settings.admin_secret_token:
        # No token configured - require auth header to be set
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Please set ADMIN_SECRET_TOKEN in environment.",
        )
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header required")
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization scheme")
    parts = authorization.split(" ", 1)
    if len(parts) < 2 or not parts[1].strip():
        raise HTTPException(status_code=401, detail="Invalid authorization header")
    token = parts[1].strip()
    if not constant_time_equals(token, settings.admin_secret_token):
        raise HTTPException(status_code=403, detail="Invalid API key")
    return {"authenticated": True}


def log_action_digest(key: bytes, *parts: str) -> str:
    message = "|".join(parts)
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()
