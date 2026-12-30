"""FastAPI dependency functions."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import sqlite3
import time
from collections.abc import Callable
from enum import IntEnum
from threading import Lock
from typing import TYPE_CHECKING, Optional

import anyio
import anyio.to_thread
from fastapi import Cookie, Depends, Header, HTTPException, Query, Request

from app.config import Settings, settings
from app.models.database import (
    SQLiteConnectionPool,
    get_pool,
    lookup_service_account,
)
from app.models.db_lease import (
    lease_checkout,
    release_checkout,
    to_thread_on_connection,
)
from app.security import constant_time_equals, get_csrf_manager  # noqa: F401
from app.security.recovery_routes import is_recovery_exempt
from app.services.auth_service import (
    TokenExpiredError,
    TokenInvalidError,
    compute_client_fingerprint,
    decode_access_token,
    is_access_token_denied,
)

logger = logging.getLogger(__name__)

# SQLite thread-safety guard for parallelized vault permission queries.
# asyncio.to_thread runs callables in separate OS threads; sharing a single
# sqlite3.Connection across those threads is only safe when SQLite is built
# with SERIALIZED threading (sqlite3.threadsafety == 3). Otherwise, fall back
# to sequential to_thread calls to avoid "SQLite objects created in a thread
# can only be used in that same thread" and subtle data corruption.
#
# Issue #480 (D3): the canonical vault-permission constants, helpers, and the
# policy evaluator now live in the SERVICE layer (``app.services.authz_policy``)
# so service modules (e.g. vision_evidence) do not invert the dependency by
# importing from this API-layer module. They are re-imported here as thin
# aliases so existing ``from app.api.deps import ...`` callers are unchanged.
from app.services.authz_policy import (  # noqa: E402,F401
    _SQLITE_SERIALIZED,
    VAULT_ACTION_LEVELS,
    VAULT_PERMISSION_LEVELS,
    VAULT_PERMISSION_NAMES,
    get_effective_vault_permission,
    get_effective_vault_permissions,
)
from app.services.authz_policy import (  # noqa: E402,F401
    evaluate_policy as _evaluate_policy,
)


class UserRole(IntEnum):
    """Canonical role hierarchy used for all authorization checks.

    Two-role model (by design — do not conflate them):
      - ``users.role`` (this enum) is SYSTEM-WIDE: ``superadmin``/``admin`` are
        system operators who see all orgs and all vaults; ``member``/``viewer``
        are baseline user levels.
      - ``org_members.role`` is PER-ORG (owner/admin/member within one
        organization) and is unrelated to this hierarchy.

    When a PR changes either role concept, its description must state which
    one it touches (audit #202 F-6.1).
    """

    VIEWER = 1
    MEMBER = 2
    ADMIN = 3
    SUPERADMIN = 4

    @classmethod
    def level(cls, role_name: str) -> int:
        """Get numeric level for a role string, defaulting to 0 for unknown roles."""
        try:
            return cls[role_name.upper()].value
        except (KeyError, AttributeError):
            return 0


# Per-process in-memory cache. Multi-worker deployments (uvicorn --workers > 1,
# multiple replicas, etc.) do NOT share this dict. Operators running more than
# one worker must keep active_user_cache_ttl_seconds short or provide external
# coordination, because invalidate_active_user_cache only affects this process.
_ACTIVE_USER_CACHE: dict[str, tuple[dict, float]] = {}
_ACTIVE_USER_CACHE_LOCK = Lock()
_ACTIVE_USER_CACHE_KEY_FORMAT = "active_user:{user_id}"
# Bumped by every invalidation (#798 AC2): a reader whose DB fetch was in
# flight when the invalidation landed sees a changed generation and must
# not write its (now stale) snapshot back into the cache. Same pattern as
# maintenance.py / toggle_manager.py.
_ACTIVE_USER_CACHE_GENERATION = 0


def _build_active_user_cache_key(user_id: int) -> str:
    return _ACTIVE_USER_CACHE_KEY_FORMAT.format(user_id=user_id)


def _get_active_user_cache_ttl() -> int | float:
    """Return active-user cache TTL if it is a real number, else 0."""
    ttl = settings.active_user_cache_ttl_seconds
    if isinstance(ttl, (int, float)):
        return ttl
    return 0


def invalidate_active_user_cache(user_id: int, *, revoke_grants: bool = True) -> None:
    """Clear the active-user cache and revoke chat grants after security changes.
    Profile-only edits can preserve grants by passing revoke_grants=False.
    """
    global _ACTIVE_USER_CACHE_GENERATION
    cache_key = _build_active_user_cache_key(user_id)
    from app.general_access import revoke

    with _ACTIVE_USER_CACHE_LOCK:
        _ACTIVE_USER_CACHE.pop(cache_key, None)
        _ACTIVE_USER_CACHE_GENERATION += 1
    if revoke_grants:
        revoke(user_id)


# Lazy imports — services are only loaded when their getter is actually called.
# This prevents heavy imports (unstructured, aioimaplib, torch, etc.) from
# blocking every request handler import chain.
if TYPE_CHECKING:
    from app.services.background_tasks import BackgroundProcessor
    from app.services.email_service import EmailIngestionService
    from app.services.embeddings import EmbeddingService
    from app.services.llm_client import LLMClient
    from app.services.llm_health import LLMHealthChecker
    from app.services.maintenance import MaintenanceService
    from app.services.memory_store import MemoryStore
    from app.services.model_checker import ModelChecker
    from app.services.rag_engine import RAGEngine
    from app.services.secret_manager import SecretManager
    from app.services.toggle_manager import ToggleManager
    from app.services.vector_store import VectorStore


# Release tasks whose awaiting request teardown was cancelled (see get_db).
_pending_releases: set[asyncio.Future] = set()


async def get_db():
    """Yield a database connection from the pool, releasing it when done.

    An ``async`` generator so the checkout runs on the pool's dedicated
    checkout executor (``get_connection_async``) instead of the anyio worker
    pool: a sync generator held a worker token for the whole wait on an
    exhausted pool, starving every sync dependency such as ``csrf_protect``
    (issue #1220). ``get_connection_async`` keeps the exhaustion
    ``RuntimeError`` and returns a connection whose checkout completes after
    the awaiting request was cancelled.

    The release runs on a worker thread, as the sync generator's teardown did:
    ``release_connection`` rolls back a connection left in a transaction, and
    when a cancelled request's ``asyncio.to_thread`` write is still running on
    the connection that rollback waits on the SQLite mutex for up to
    ``busy_timeout``, which would stall the event loop. The thread gets a
    fresh ``CapacityLimiter(1)`` (as FastAPI's ``contextmanager_in_threadpool``
    exit does) so teardown never queues behind the default worker pool that an
    exhausted pool can saturate (#1220). The release is scheduled as its own
    task and awaited through ``asyncio.shield``: a cancellation that reaches
    the teardown interrupts only the wait, never the release itself (a bare
    ``await`` would let a cancel delivered at anyio's pre-submit checkpoint
    skip the release and leak the connection), and is re-raised.

    The scheduled call is ``ConnectionLease.release_when_idle`` rather than
    ``pool.release_connection`` (issue #1292): a worker thread still using the
    connection defers the release until it finishes, so the next borrower never
    shares the handle with a stranded thread.
    """
    pool = get_pool(str(settings.sqlite_path))
    conn = await pool.get_connection_async()
    # Issue #1292: the connection is leased for this request so a worker thread
    # still using it cannot be undercut by the release. The lease is published on
    # a context variable that ``to_thread_on_connection`` reads; teardown releases
    # *when idle*, which is immediate on the normal path and deferred to the last
    # worker's completion after a cancellation. ``lease_checkout`` releases the
    # raw checkout if creating or publishing the lease fails, so it cannot leak.
    lease = lease_checkout(pool, conn)
    try:
        yield conn
    finally:
        release = asyncio.ensure_future(
            anyio.to_thread.run_sync(
                release_checkout,
                lease,
                pool,
                conn,
                limiter=anyio.CapacityLimiter(1),
            )
        )
        try:
            await asyncio.shield(release)
        except asyncio.CancelledError:
            # Only this wait was cancelled; the shielded task still completes
            # the release. Hold a strong reference until it does (the event
            # loop keeps only weak references to tasks).
            _pending_releases.add(release)
            release.add_done_callback(_pending_releases.discard)
            raise


def get_db_pool(request: Request) -> SQLiteConnectionPool:
    """Return the database pool from app state."""
    return request.app.state.db_pool


def log_db_released(scope: str, *, vault_id: int | None = None) -> None:
    """Emit a structured ``db_released`` event.

    Called by streaming-route auth boundaries (get_stream_auth, wiki_events_stream)
    immediately after they release the short-lived pooled connection acquired for
    pre-stream auth/permission checks. This makes the #301 connection-lifecycle
    fix observable: the event fires before the SSE stream begins, proving the
    auth connection did not span the generation. Pair with the ``pool_exhausted``
    event in SQLiteConnectionPool.get_connection for end-to-end pool visibility.
    """
    extra = {"event": "db_released", "scope": scope}
    if vault_id is not None:
        extra["vault_id"] = vault_id
    logger.info("db_released scope=%s", scope, extra=extra)


def get_settings() -> Settings:
    """Return the application settings."""
    return settings


def get_llm_client(request: Request) -> LLMClient:
    """Return the LLM client from app state."""
    return request.app.state.llm_client


def get_embedding_service(request: Request) -> EmbeddingService:
    """Return the embedding service from app state."""
    return request.app.state.embedding_service


def get_vector_store(request: Request) -> VectorStore:
    """Return the vector store from app state."""
    return request.app.state.vector_store


def require_model_ready(vector_store: VectorStore = Depends(get_vector_store)) -> VectorStore:
    """Return the vector store only if it is initialized and ready.

    Raises HTTPException 503 if the vector store is None (not initialized) or
    if its _ready flag is False (embedding model mismatch — reindex required)
    UNLESS a staged rebuild is open (issue #696): while ``rebuild_in_progress``
    is True the live table is still the previous, internally consistent
    generation, so queries are admitted against it (the query-embedding path
    pins to that generation's identity via the serving-override funnel). The
    flag probe is a STRICT singleton-bool check so ``getattr`` defaults are
    not defeated by MagicMock auto-attributes in existing 503 suites.
    """
    if vector_store is None:
        raise HTTPException(
            status_code=503,
            detail="Vector store is not initialized.",
        )
    if getattr(vector_store, '_ready', True) is False:
        if getattr(vector_store, 'rebuild_in_progress', False) is True:
            # Serving the previous generation while a staged rebuild builds
            # the next one (issue #696) — not an outage.
            return vector_store
        raise HTTPException(
            status_code=503,
            detail="Embedding model mismatch — admin reindex required",
        )
    return vector_store


def require_ingest_ready(
    vector_store: VectorStore = Depends(get_vector_store),
) -> VectorStore:
    """Return the vector store only if NEW documents can be ingested safely.

    Ingest gate for routes that enqueue new embeddable content (issue #736:
    uploads and directory scans). Unlike ``require_model_ready`` — which
    ADMITS queries during a staged rebuild because the live table is still
    the previous, internally consistent generation — new ingestion is refused
    under EITHER condition, each with its own operator message:

    * ``_ready`` is False: the configured embedding identity no longer
      matches the stored one. Embedding a new upload now would write
      new-model vectors into the old-model table (a silently mixed index).
      Recovery is an all-vault reindex (POST /documents/reindex).
    * ``rebuild_in_progress`` is True: a staged rebuild is in flight and the
      live table it would write to is replaced at cutover, discarding the
      write (the #837-review M-UNC-002 deferral). Retry after completion.

    Both probes are STRICT singleton-bool checks (same style as
    ``require_model_ready``) so ``getattr`` defaults are not defeated by
    MagicMock auto-attributes in existing suites.
    """
    if vector_store is None:
        raise HTTPException(
            status_code=503,
            detail="Vector store is not initialized.",
        )
    if getattr(vector_store, '_ready', True) is False:
        logger.warning(
            "Ingest refused: embedding identity gate is down (admin "
            "reindex required)"
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Embedding model mismatch — admin reindex required before "
                "ingesting documents"
            ),
        )
    if getattr(vector_store, 'rebuild_in_progress', False) is True:
        logger.warning(
            "Ingest refused: a staged document reindex is in progress"
        )
        raise HTTPException(
            status_code=503,
            detail="Document reindex in progress — retry when it completes",
        )
    return vector_store


def get_memory_store(request: Request) -> MemoryStore:
    """Return the memory store from app state."""
    return request.app.state.memory_store


def get_reranking_service(request: Request):
    """Return the RerankingService from app state."""
    return request.app.state.reranking_service


def get_rag_engine(request: Request) -> RAGEngine:
    """Return the cached RAGEngine singleton from app state."""
    return request.app.state.rag_engine


def get_toggle_manager(request: Request) -> ToggleManager:
    """Return the toggle manager from app state."""
    return request.app.state.toggle_manager


def get_secret_manager(request: Request) -> SecretManager:
    """Return the secret manager from app state."""
    return request.app.state.secret_manager


def get_background_processor(request: Request) -> BackgroundProcessor:
    """Return the background processor from app state."""
    return request.app.state.background_processor


def get_draft_job_processor(request: Request):
    """Return the Draft Room job processor from app state (``None`` when absent).

    Reads through ``scope.get("app")`` rather than ``Request.app`` so direct
    handler invocations whose scope carries no ``app`` key (the
    commit-boundary harness) resolve ``None`` instead of raising — review
    PRR-002. Production ASGI servers always set ``scope["app"]``.
    """
    app = request.scope.get("app")
    state = getattr(app, "state", None) if app is not None else None
    return getattr(state, "draft_job_processor", None)


def get_maintenance_service(request: Request) -> MaintenanceService:
    """Return the maintenance service from app state."""
    return request.app.state.maintenance_service


def get_llm_health_checker(request: Request) -> LLMHealthChecker:
    """Return the LLM health checker from app state."""
    return request.app.state.llm_health_checker


def get_model_checker(request: Request) -> ModelChecker:
    """Return the model checker from app state."""
    return request.app.state.model_checker


def get_email_service(request: Request) -> EmailIngestionService:
    """Return the email ingestion service from app state."""
    return request.app.state.email_service


def resolve_granted_by(user: dict) -> int | None:
    """Map a principal to an FK-safe ``granted_by`` value.

    The single-admin sentinel principal minted by ``_resolve_active_user``
    (``users_enabled=False``) carries ``id: 0`` and has no ``users`` row,
    while every ``granted_by`` column is an ``INTEGER ... REFERENCES users(id)``
    foreign key enforced on pooled connections (``PRAGMA foreign_keys = ON``).
    Binding the raw id would raise IntegrityError, so sharing writers bind
    ``resolve_granted_by(current_user)`` instead: the sentinel records NULL
    provenance, every real user records their id (issue #1025, PRR-001).

    The guard is a strict int type check (F-008): only a genuine non-zero int
    id is returned as-is. Every other shape — ``None``, the id-0 sentinel, or
    a NON-INT id such as a service-account principal's ``"sa:<id>"`` string —
    maps to NULL, so a truthy-but-non-int principal can never be bound into
    the users(id) FK.
    """
    uid = user.get("id")
    if isinstance(uid, int) and uid != 0:
        return uid
    return None


def _fetch_user_row_with_pwc(db: sqlite3.Connection, user_id: int) -> tuple | None:
    """Fetch a user row (7 columns, including ``password_changed_at``).

    The ``password_changed_at`` column is added by migration
    ``migrate_add_password_changed_at``, which startup runs before serving
    (database.py -> lifespan.py). A schema missing the column fails LOUDLY
    here (``OperationalError``) instead of silently substituting epoch 0.0,
    which would disable FR-007 password-change token invalidation (#798
    AC3). Test fixtures that hand-roll a ``users`` table must carry the
    column (user_route_helpers.py's production-schema template does).
    """
    return db.execute(
        "SELECT id, username, full_name, role, is_active, must_change_password, password_changed_at "
        "FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()


async def _resolve_active_user(
    conn: sqlite3.Connection | None,
    request: Request,
    authorization: str | None,
    access_token: str | None,
) -> dict:
    """Resolve and validate the active user from request credentials.

    Shared implementation for the request-scoped DI dependency
    ``get_current_active_user`` (which receives a pooled connection via
    ``Depends(get_db)``) and the streaming-chat auth boundary in
    ``chat_stream`` (which uses a short-lived connection released before the
    SSE stream begins — see issue #301). Keeping a single code path guarantees
    both callers enforce identical authentication and post-auth checks:

    admin-secret fallback (users_enabled=False), JWT decode + token-type check,
    denylist (``is_access_token_denied``), fingerprint, active-user cache,
    ``is_active``, ``must_change_password`` path exemption, and password-change
    invalidation.

    ``conn`` may be unused on the ``users_enabled=False`` admin-secret branch
    (that path takes no DB); every other branch uses ``conn`` exactly as the
    legacy DI dependency did. Returns the validated user dict.
    """
    # Extract token from Authorization header or fall back to cookie
    if authorization and authorization.lower().startswith("bearer "):
        parts = authorization.split(" ", 1)
        if len(parts) >= 2 and parts[1].strip():
            token = parts[1].strip()
        else:
            token = access_token
    else:
        token = access_token

    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    # When users are disabled, fall back to admin token authentication
    if not settings.users_enabled:
        DEFAULT_TOKEN = "admin-secret-token"

        if not settings.admin_secret_token and constant_time_equals(
            token, DEFAULT_TOKEN
        ):
            raise HTTPException(
                status_code=403,
                detail="Invalid credentials - change default admin token",
            )

        if not constant_time_equals(token, settings.admin_secret_token):
            raise HTTPException(status_code=403, detail="Invalid credentials")

        return {
            "id": 0,
            "username": "admin",
            "full_name": "Admin",
            "role": "superadmin",
            "is_active": True,
            "must_change_password": False,
        }

    # User authentication enabled - validate JWT token
    try:
        payload = decode_access_token(token)
    except TokenExpiredError:
        raise HTTPException(
            status_code=401,
            detail="token_expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except TokenInvalidError:
        raise HTTPException(
            status_code=401,
            detail="token_invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Enforce token type — reject refresh tokens used as access tokens
    if payload.get("type") != "access":
        raise HTTPException(
            status_code=401,
            detail="token_invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Denylist check: verify when jti is present, skip when absent (backward compatible).
    jti = payload.get("jti")
    if jti and is_access_token_denied(conn, jti):
        raise HTTPException(
            status_code=401,
            detail="token_invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Fingerprint check: verify when present, skip when absent (backward compatible).
    token_fpt = payload.get("fpt")
    if token_fpt is not None:
        current_ua = request.headers.get("user-agent", "")
        current_fpt = compute_client_fingerprint(current_ua)
        if not constant_time_equals(token_fpt, current_fpt):
            raise HTTPException(
                status_code=401,
                detail="token_invalid",
                headers={"WWW-Authenticate": "Bearer"},
            )

    try:
        user_id = int(payload.get("sub", 0))
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=401,
            detail="token_invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="token_invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )

    cache_key = _build_active_user_cache_key(user_id)
    ttl = _get_active_user_cache_ttl()
    cached_user = None
    # Generation at cache-read time (#798 AC2): compared again at write-back
    # so a snapshot whose key was invalidated mid-read is never re-cached.
    read_generation = 0

    if ttl > 0:
        with _ACTIVE_USER_CACHE_LOCK:
            read_generation = _ACTIVE_USER_CACHE_GENERATION
            cached_entry = _ACTIVE_USER_CACHE.get(cache_key)
            if cached_entry is not None:
                _cached_user, expires_at = cached_entry
                if expires_at > time.monotonic():
                    cached_user = _cached_user
                else:
                    _ACTIVE_USER_CACHE.pop(cache_key, None)

    if cached_user is None:
        row = await to_thread_on_connection(conn,
            lambda: _fetch_user_row_with_pwc(conn, user_id)
        )

        if not row:
            raise HTTPException(
                status_code=401,
                detail="token_invalid",
                headers={"WWW-Authenticate": "Bearer"},
            )

        user = {
            "id": row[0],
            "username": row[1],
            "full_name": row[2] or "",
            "role": row[3],
            "is_active": bool(row[4]),
            "must_change_password": bool(row[5])
            if len(row) > 5 and row[5] is not None
            else False,
            # Real rows always carry password_changed_at (#798 AC3 made
            # _fetch_user_row_with_pwc loud on a missing column), but mock
            # harnesses that bypass the SQL layer still feed 6-tuples, so
            # the length guard stays; None maps to epoch (never bumped).
            "password_changed_at": float(row[6]) if len(row) > 6 and row[6] is not None else 0.0,
        }

        if ttl > 0:
            with _ACTIVE_USER_CACHE_LOCK:
                # Double-check: if the entry was invalidated between the DB read and
                # this write-back, do not re-cache a stale snapshot. Key absence
                # alone cannot distinguish "invalidated mid-read" from "never
                # cached" (#798 AC2), so the generation captured before the DB
                # read must also be unchanged (maintenance/toggle_manager
                # pattern); the narrow race stays bounded by the TTL floor (5s)
                # and single-writer SQLite.
                if (
                    _ACTIVE_USER_CACHE.get(cache_key) is None
                    and _ACTIVE_USER_CACHE_GENERATION == read_generation
                ):
                    _ACTIVE_USER_CACHE[cache_key] = (user, time.monotonic() + ttl)
    else:
        user = cached_user

    if not user["is_active"]:
        raise HTTPException(
            status_code=401,
            detail="user_inactive",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Enforce must_change_password: flagged users can only access explicit
    # auth recovery routes. Include both router-local and mounted runtime paths.
    if user.get("must_change_password"):
        # The exemption decision is ONE shared method-aware canonicalizing
        # predicate (issue #1058): the same table and spelling rules the
        # maintenance middleware's write-block exemption consumes, so the two
        # gates can no longer disagree (a flagged user authenticating during a
        # maintenance window always has a working exit). GET /auth/me stays
        # exempt there (SPA rehydration read); every other method on /auth/me
        # stays blocked so the forced-change flow is the only way out.
        # Note: request.url.path does NOT include root_path (FastAPI strips it before routing),
        # so prefixed paths like /meridian/api/... are never seen here — only /api/...
        if not is_recovery_exempt(request.method, request.url.path):
            raise HTTPException(
                status_code=403,
                detail="must_change_password",
            )

    # FR-007: invalidate access tokens issued before the user's last password change.
    # password_changed_at epoch is bumped by change_password and admin_reset_password
    # (real password-change events). Login rehash is NOT a password change.
    #
    # The strict `<` comparison means a token whose integer-second iat equals
    # password_changed_at is ACCEPTED. This 1-second acceptance floor is the natural
    # precision of JWT NumericDate (RFC 7519, integer seconds); change_password also
    # deletes all refresh sessions, so only an access token issued in the same second
    # can survive, valid for at most ACCESS_TOKEN_EXPIRE_MINUTES.
    pwd_epoch = user.get("password_changed_at") or 0
    token_iat = payload.get("iat", 0) if isinstance(payload, dict) else 0
    if pwd_epoch > 0 and token_iat < int(pwd_epoch):
        invalidate_active_user_cache(user_id)
        raise HTTPException(
            status_code=401,
            detail="token_invalidated_by_password_change",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Issue #1447: a session-bound access token is only valid while its session
    # row exists. Tokens without sid skip this (backward compatible, same pattern
    # as the jti/fpt checks). Session ids are fetched conditionally and cached
    # alongside the user; they are stripped from the returned principal below.
    session_id = payload.get("sid")
    if isinstance(session_id, int):
        session_ids = user.get("session_ids")
        if session_ids is None:
            rows = await to_thread_on_connection(
                conn,
                lambda: conn.execute(
                    "SELECT id FROM user_sessions WHERE user_id = ?", (user_id,)
                ).fetchall(),
            )
            session_ids = frozenset(row[0] for row in rows)
            user["session_ids"] = session_ids
            if ttl > 0:
                with _ACTIVE_USER_CACHE_LOCK:
                    cached_entry = _ACTIVE_USER_CACHE.get(cache_key)
                    if cached_entry is not None and cached_entry[0] is user:
                        _ACTIVE_USER_CACHE[cache_key] = (user, cached_entry[1])
        if session_id not in session_ids:
            raise HTTPException(
                status_code=401,
                detail="session_revoked",
                headers={"WWW-Authenticate": "Bearer"},
            )

    result = dict(user)
    result.pop("session_ids", None)
    return result


async def get_current_active_user(
    request: Request,
    authorization: str | None = Header(None),
    access_token: str | None = Cookie(None),
    db: sqlite3.Connection = Depends(get_db),
) -> dict:
    """
    FastAPI dependency to get the current authenticated user.

    When users_enabled=False: Validates against admin_secret_token
    When users_enabled=True: Validates JWT token and fetches user from database

    Thin wrapper around ``_resolve_active_user`` so that the request-scoped
    pooled connection (``Depends(get_db)``) and the streaming-chat short-lived
    connection share one identical auth implementation.
    """
    return await _resolve_active_user(db, request, authorization, access_token)


async def get_current_user_or_service_account(
    request: Request,
    authorization: Optional[str] = Header(None),
    db=Depends(get_db),
) -> dict:
    """Combined dependency that accepts either a JWT (human user) or a service-account Bearer key.

    Tries JWT auth first via get_current_active_user. If that returns 401, falls back
    to service-account validation. Returns a principal dict that downstream
    evaluate() can handle.

    For service-account callers, returns a mapped principal:
      - id: f"sa:{service_account_id}"
      - role: "superadmin" (SA tokens bypass per-vault scoping for read)
      - is_service_account: True
      - is_active: True
      - scopes: list of SA scopes
      - name: SA name

    Raises HTTPException 401 if neither JWT nor service-account auth succeeds.
    """
    # Path 1: Try JWT auth — respect any test dependency overrides for get_current_active_user.
    # Test overrides are typically lambda: {dict} (returns a dict directly, no await needed).
    # Call without kwargs when an override exists since lambdas don't accept them.
    _override = request.app.dependency_overrides.get(get_current_active_user)
    if _override is not None:
        _result = _override()
        user = await _result if inspect.iscoroutine(_result) else _result
        return user
    try:
        user = await get_current_active_user(
            request=request,
            authorization=authorization,
            access_token=request.cookies.get("access_token"),
            db=db,
        )
        return user
    except HTTPException as exc:
        if exc.status_code != 401:
            raise  # preserve 403 must_change_password, etc.
        # Keep the human-path failure (its detail and WWW-Authenticate
        # challenge) so a caller whose bearer is NOT a sak_ key sees the
        # same contract the JWT-only routes gave before this combined
        # dependency existed; the SA path re-raises a generic 401 only for
        # sak_-shaped keys it cannot validate.
        jwt_error = exc

    # Path 2: Service-account auth
    if not authorization or not authorization.lower().startswith("bearer "):
        raise jwt_error
    parts = authorization.split(" ", 1)
    if len(parts) < 2 or not parts[1].strip():
        raise jwt_error
    raw_key = parts[1].strip()
    if not raw_key.startswith("sak_"):
        raise jwt_error

    # Hash the raw key and look up service_accounts
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

    # F-3: run the synchronous DB read off the event loop, mirroring
    # _resolve_active_user's _fetch_user_row_with_pwc + asyncio.to_thread pattern.
    # Issue #724 (T1-01-S-09): the shared lookup carries the rotation grace —
    # the previous key stays valid here exactly as on require_service_account.
    row, _via_previous = await to_thread_on_connection(db,
        lookup_service_account, db, key_hash
    )
    if not row:
        raise HTTPException(status_code=401, detail="Not authenticated")
    sa_id, sa_name, sa_scopes_str, revoked_at = row
    if revoked_at is not None:
        raise HTTPException(status_code=401, detail="Not authenticated")

    # Check required scope
    sa_scopes = {s.strip().lower() for s in (sa_scopes_str or "").split(",") if s.strip()}
    if "documents:read" not in sa_scopes:
        raise HTTPException(status_code=403, detail="Missing required scope")

    return {
        "id": f"sa:{sa_id}",
        "role": "superadmin",
        "is_service_account": True,
        "is_active": True,
        "scopes": list(sa_scopes),
        "name": sa_name,
        "username": f"sa:{sa_name}",
    }


async def require_health_probe_auth(
    request: Request,
    authorization: str | None = Header(None),
    access_token: str | None = Cookie(None),
) -> dict:
    """Authentication gate for routes that trigger real provider generations
    (deep health probes: ``GET /api/health?deep=true`` and
    ``GET /api/llm-health/modes``, issue #551 C12).

    Accepts either:

    - header ``X-API-Key`` equal to ``settings.health_check_api_key`` — the
      same credential the rate limiter's whitelist already honors, so
      monitoring systems configured with only that key keep working
      (fail-closed: when the setting is empty or unset, this path is dead);
    - an authenticated user, resolved by calling ``get_current_active_user``
      itself — including any ``app.dependency_overrides`` entry for it, the
      exact pattern ``get_current_user_or_service_account`` uses, so the
      existing test-suite override pathway keeps working.

    Raises the underlying 401 otherwise.

    The DB connection is acquired LAZILY — only on the user path, only after
    the key path and any override miss. Declaring ``Depends(get_db)`` here
    instead would make FastAPI check out a pooled connection on every call
    before this body runs, putting a blocking pool checkout back on the
    anonymous shallow heartbeat that #549 C02 removed (PR #606 review
    PRR-001). These routes never touch the DB after auth, so the connection
    is released as soon as the principal is resolved.
    """
    key = request.headers.get("X-API-Key")
    if (
        key
        and settings.health_check_api_key
        and constant_time_equals(key, settings.health_check_api_key)
    ):
        # id stays an int to match the codebase-wide user-dict invariant;
        # the principal is never passed to authz checks (role is a marker).
        return {
            "id": 0,
            "username": "health-api-key",
            "role": "monitor",
            "is_active": True,
        }
    override = request.app.dependency_overrides.get(get_current_active_user)
    if override is not None:
        result = override()
        return await result if inspect.iscoroutine(result) else result
    pool = get_pool(str(settings.sqlite_path))
    conn = await pool.get_connection_async()
    lease = lease_checkout(pool, conn)
    try:
        return await _resolve_active_user(conn, request, authorization, access_token)
    finally:
        release_checkout(lease, pool, conn)


async def require_deep_health_probe_auth(
    request: Request,
    deep: bool = Query(False),
    authorization: str | None = Header(None),
    access_token: str | None = Cookie(None),
) -> dict | None:
    """deep-only variant of ``require_health_probe_auth`` for ``/api/health``.

    The shallow poll (``deep`` omitted/false) stays anonymous-open — it is the
    frontend banner's heartbeat and never triggers provider work inline
    (issue #551: "deep=false ... is unchanged"). Only an actual deep probe is
    gated. Returns None for shallow calls, the principal for authenticated
    deep calls, and raises the underlying 401 otherwise.

    ``deep`` is parsed by FastAPI/pydantic (the same coercion the route's own
    ``deep: bool = Query(False)`` parameter gets), so every spelling pydantic
    accepts as true — ``true``/``1``/``yes``/``on``/``t``/``y``, any case —
    is gated. Hand-rolling a truthy-string set here would diverge from the
    route parameter and reopen the anonymous-probe bypass (final-critic
    round 1: ``?deep=t`` ran the provider sweep unauthenticated).
    """
    if not deep:
        return None
    return await require_health_probe_auth(request, authorization, access_token)


def get_evaluate_policy(
    db: sqlite3.Connection = Depends(get_db),
) -> Callable:
    """FastAPI dependency that returns an evaluate function with injected database.

    Usage:
        evaluate = Depends(get_evaluate_policy)
        if await evaluate(user, "vault", vault_id, "read"):
            # permission granted
    """

    async def _evaluate(
        principal: dict,
        resource_type: str,
        resource_id: int | None,
        action: str,
    ) -> bool:
        return await _evaluate_policy(db, principal, resource_type, resource_id, action)

    return _evaluate


async def evaluate_policy(
    principal: dict,
    resource_type: str,
    resource_id: int | None,
    action: str,
) -> bool:
    """
    Original evaluate_policy - creates pool for backward compatibility.

    Resolution order (vault resources):
    1. superadmin -> True for all actions
    2. admin -> baseline level from admin role (read/write), then membership and group permissions layered on top
    3. vault_members row -> use permission column (highest of baseline and explicit)
    4. vault_group_access (user in group) -> highest permission wins
    5. vault.visibility == 'public' -> True (org-scoped for vaults with org_id)
    6. vault.visibility == 'org' -> True only if user is a member of the vault's org
    7. Otherwise -> False
    """
    pool = get_pool(str(settings.sqlite_path))
    conn = await pool.get_connection_async()
    lease = lease_checkout(pool, conn)
    try:
        return await _evaluate_policy(
            conn, principal, resource_type, resource_id, action
        )
    finally:
        release_checkout(lease, pool, conn)


def require_vault_permission(*actions: str):
    """
    FastAPI dependency for vault permission checks.

    Creates a dependency that validates the current user has at least
    one of the specified permissions on the given vault.

    Usage: Depends(require_vault_permission("read", "admin"))
    """

    async def _check(
        vault_id: int,
        user: dict = Depends(get_current_active_user),
        db: sqlite3.Connection = Depends(get_db),
    ):
        evaluate = get_evaluate_policy(db)
        for action in actions:
            if await evaluate(user, "vault", vault_id, action):
                return dict(user)
        raise HTTPException(status_code=403, detail="Insufficient vault permissions")

    return _check


def require_role(role: str):
    """
    FastAPI dependency to require a specific role or higher.

    Uses UserRole enum for canonical hierarchy:
    superadmin(4) > admin(3) > member(2) > viewer(1)

    Usage: Depends(require_role("admin"))
    """
    required_level = UserRole.level(role)

    async def _check_role(user: dict = Depends(get_current_active_user)) -> dict:
        user_role = user.get("role", "viewer")
        user_level = UserRole.level(user_role)

        if user_level < required_level:
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient privileges. Required role: {role}",
            )

        return user

    return _check_role


async def require_admin_role(user: dict = Depends(get_current_active_user)) -> dict:
    """
    Dependency that requires the user to have admin or superadmin role.
    Uses UserRole enum for canonical hierarchy check.
    """
    user_role = user.get("role", "")
    if UserRole.level(user_role) < UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Admin access required",
        )
    return user


async def get_user_accessible_vault_ids(user: dict, db) -> list:
    """
    Get all vault IDs that a user has access to.

    Returns list of vault IDs based on:
    - Direct vault_members permissions
    - vault_group_access via group membership
    - For superadmin/admin: returns empty list (means "all vaults")
    """
    user_role = user.get("role", "")

    # superadmin/admin can access all vaults
    if user_role in ("superadmin", "admin"):
        return []  # Empty list means "all vaults"

    rows = await to_thread_on_connection(db, lambda: db.execute("SELECT id FROM vaults").fetchall())
    vault_ids = [row[0] for row in rows]
    permissions = await get_effective_vault_permissions(db, user, vault_ids)
    return [
        vault_id
        for vault_id, permission in permissions.items()
        if permission is not None
    ]


class MultipleOrgError(Exception):
    """Raised when a user belongs to multiple organizations."""

    pass


async def get_user_orgs(user_id: int, db: sqlite3.Connection) -> list[int]:
    """Get all organization IDs for a user.

    Args:
        user_id: The user's ID
        db: Database connection

    Returns:
        List of organization IDs the user belongs to
    """
    rows = await to_thread_on_connection(db,
        lambda: db.execute(
            "SELECT org_id FROM org_members WHERE user_id = ?", (user_id,)
        ).fetchall()
    )
    return [row[0] for row in rows]


async def get_user_primary_org(user_id: int, db: sqlite3.Connection) -> int | None:
    """Get the primary organization ID for a user.

    Args:
        user_id: The user's ID
        db: Database connection

    Returns:
        The organization ID if user belongs to exactly one org
        None if user belongs to no orgs

    Raises:
        MultipleOrgError: If user belongs to multiple organizations
    """
    orgs = await get_user_orgs(user_id, db)
    if len(orgs) == 0:
        return None
    if len(orgs) == 1:
        return orgs[0]
    raise MultipleOrgError(f"User {user_id} belongs to multiple organizations: {orgs}")


def assign_user_to_default_vault(db: sqlite3.Connection, user_id: int) -> None:
    """
    Assign a user to the Default vault with read permission.

    Idempotent — uses INSERT OR IGNORE. Creates the Default vault if it
    doesn't exist. Gracefully handles pre-migration state when the vaults
    or vault_members tables don't exist yet.
    """
    try:
        cursor = db.execute("SELECT id FROM vaults WHERE name = ?", ("Default",))
        row = cursor.fetchone()
        if row:
            vault_id = row[0]
        else:
            cursor = db.execute(
                "INSERT OR IGNORE INTO vaults (name, description) VALUES (?, ?)",
                ("Default", "Default vault for all users"),
            )
            vault_id = cursor.lastrowid or db.execute(
                "SELECT id FROM vaults WHERE name = ?", ("Default",)
            ).fetchone()[0]
        db.execute(
            "INSERT OR IGNORE INTO vault_members (vault_id, user_id, permission) VALUES (?, ?, ?)",
            (vault_id, user_id, "read"),
        )
    except sqlite3.OperationalError:
        # vaults or vault_members table doesn't exist yet (pre-migration)
        logger.warning("Could not assign user %d to Default vault (tables may not exist yet)", user_id)
