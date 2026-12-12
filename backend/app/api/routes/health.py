"""
Health check API route.

Provides a health endpoint to check backend status. Expensive model checks
run on ?deep=true and their results are cached so shallow polls can serve
last-known service status instead of nulls ("not checked") that clients
historically coerced into "down".
"""

import asyncio
import logging
import os
import sqlite3
import time

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_llm_health_checker,
    get_model_checker,
    require_deep_health_probe_auth,
    require_health_probe_auth,
)
from app.config import settings
from app.limiter import limiter
from app.services.embeddings import EmbeddingError, EmbeddingService
from app.services.llm_health import LLMHealthChecker
from app.services.model_checker import ModelChecker
from app.services.ssrf import URLBlocked

logger = logging.getLogger(__name__)

router = APIRouter()


# --- Last-known service status cache for shallow /health polls ---------------
#
# Shallow polls are the frontend's 30s heartbeat. They used to return null for
# embeddings/chat ("not checked this cycle"), which clients treated as "down".
# Instead, shallow responses now serve the last deep result (with its age) and
# lazily kick a background deep refresh once it goes stale — polls stay cheap
# but the reported booleans stay truthful for every client, not just the one
# that happened to send ?deep=true.
_SHALLOW_CACHE_TTL = 50.0  # seconds; refresh when older
_deep_cache: dict = {"services": None, "ts": 0.0}
# Plain flag (not asyncio.Lock): the check-and-set below runs without an await
# between the two steps, so the event loop's single-threadedness already makes
# it atomic — and a flag carries no event-loop affinity, which matters for
# test clients that run the app on fresh loops per request.
_deep_refresh_in_flight = False
_refresh_tasks: set = set()  # keep strong refs so tasks aren't GC'd mid-flight

# Per-process in-memory cache (deps.py convention). Multi-worker deployments
# (uvicorn --workers > 1, WEB_CONCURRENCY != 1, multiple replicas) do NOT
# share these globals: each worker keeps its own copy, so the single-flight
# refresh and the services_age_seconds freshness claim are per-worker only.
# The guard below encodes that constraint and warns once per process when the
# module cache is served under more than one worker (issue #494 FU-006).
_SINGLE_WORKER_ASSERTION = os.getenv("WEB_CONCURRENCY", "1") == "1"
_worker_warning_emitted = False


def _warn_multi_worker_cache() -> None:
    """Log once per process when the cache runs under WEB_CONCURRENCY != 1."""
    global _worker_warning_emitted
    if _SINGLE_WORKER_ASSERTION or _worker_warning_emitted:
        return
    _worker_warning_emitted = True
    logger.warning(
        "WEB_CONCURRENCY=%s: the /health last-known status cache is "
        "per-worker — single-flight refresh and services_age_seconds are NOT "
        "shared across workers",
        os.getenv("WEB_CONCURRENCY", "1"),
    )


def _cache_age() -> float:
    return time.monotonic() - _deep_cache["ts"]


def _update_deep_cache(deep_state: dict) -> None:
    _deep_cache["services"] = deep_state["services"]
    _deep_cache["ts"] = time.monotonic()


async def _refresh_deep_cache(app_state, llm_checker, model_checker) -> None:
    """Refresh the last-known cache if stale (single-flight per staleness window)."""
    global _deep_refresh_in_flight
    try:
        if _cache_age() < _SHALLOW_CACHE_TTL:
            return  # another request already refreshed it
        deep_state = await _collect_deep_state(app_state, llm_checker, model_checker)
        _update_deep_cache(deep_state)
    except Exception as exc:
        # Keep the previous (stale) cache rather than poisoning it with a
        # partial failure; the age field lets clients judge staleness.
        logger.debug("background deep-health refresh failed: %s", exc)
    finally:
        _deep_refresh_in_flight = False


def _spawn_refresh_task(request, llm_checker, model_checker) -> None:
    global _deep_refresh_in_flight
    if _deep_refresh_in_flight:
        return
    _deep_refresh_in_flight = True
    task = asyncio.create_task(
        _refresh_deep_cache(request.app.state, llm_checker, model_checker)
    )
    _refresh_tasks.add(task)
    task.add_done_callback(_refresh_tasks.discard)


# Non-identifying replacements for deep-health detail text below admin
# (issue #672): the ok/available/status signal fields are preserved for every
# principal; only the identifying detail is swapped out.
_DEEP_MODEL_DETAIL_HIDDEN = "model not configured or unavailable"
_DEEP_SERVICE_DETAIL_HIDDEN = "service unavailable or not configured"
# Dimension-neutral wording for the stale-index case: the sibling
# ``stale_embeddings`` boolean stays true and the index is healthy
# (``ok: true``), so a generic "unavailable" message would contradict it.
_DEEP_STALE_DETAIL_HIDDEN = "embedding index needs re-indexing"

# The marker role ``require_health_probe_auth`` mints for the X-API-Key
# monitoring credential (app/api/deps.py) — the ONLY mint site; no real user
# row can carry it (``users.role`` has a DB CHECK constraint on the four
# UserRole names, enforced since the initial schema, and the writer path
# validates against VALID_ROLES). Named here so the consumer side of the
# contract is greppable to its producer.
_MONITOR_ROLE = "monitor"


def _redact_deep_detail_for_non_admin(deep_state: dict, role: str) -> dict:
    """Replace identifying deep-health error text for below-admin principals.

    The #672 disclosure class: the ModelChecker/LLMHealthChecker/vector-probe
    error strings embed configured model names, provider URLs and store
    paths, while ``GET /settings`` blanks exactly those values for the same
    principal via ``_redact_infra_for_non_admin`` (issue #660). This applies
    the same role-aware boundary to the deep-health response: a shallow
    copy is returned with the ``models``/``llm``/``vector_store`` error
    detail replaced by fixed non-identifying messages; ``available``/``ok``/
    ``status``/``stale_embeddings`` signal fields are untouched, and the
    HTTP-error ``status_code`` each model probe attaches is nulled (it
    distinguishes 401-vs-404-vs-5xx on admin-only endpoints — provider-key
    validity the settings sibling also suppresses). Retained non-identifying
    fields: ``vector_store.rows``, ``llm_modes`` booleans, and the
    ``not_configured`` status markers — all disclosed in the release
    fragment.

    Admins and superadmins are returned unchanged. The X-API-Key monitoring
    principal is exempt too: ``require_health_probe_auth`` mints it with
    ``role == _MONITOR_ROLE`` only from the server-side operator key, no real
    user row can hold that role (see the CHECK-constraint note above), and
    issue #551's C12 contract exists so monitoring systems configured with
    only that key keep full diagnostics.
    """
    from app.api.deps import UserRole

    if role == _MONITOR_ROLE or UserRole.level(role) >= UserRole.level("admin"):
        return deep_state

    redacted = dict(deep_state)

    models = redacted.get("models")
    if isinstance(models, dict):
        entries = {}
        for key, entry in models.items():
            if isinstance(entry, dict) and entry.get("error"):
                entry = {**entry, "error": _DEEP_MODEL_DETAIL_HIDDEN}
            if isinstance(entry, dict) and "status_code" in entry:
                entry = {**entry, "status_code": None}
            entries[key] = entry
        redacted["models"] = entries

    llm = redacted.get("llm")
    if isinstance(llm, dict):
        scrubbed = dict(llm)
        for section in ("embeddings", "chat"):
            sub = scrubbed.get(section)
            if isinstance(sub, dict) and sub.get("error"):
                scrubbed[section] = {**sub, "error": _DEEP_SERVICE_DETAIL_HIDDEN}
        if scrubbed.get("error"):
            scrubbed["error"] = _DEEP_SERVICE_DETAIL_HIDDEN
        redacted["llm"] = scrubbed

    vector = redacted.get("vector_store")
    if isinstance(vector, dict):
        scrubbed = dict(vector)
        if scrubbed.get("error"):
            scrubbed["error"] = _DEEP_SERVICE_DETAIL_HIDDEN
        if scrubbed.get("stale_embeddings_detail"):
            scrubbed["stale_embeddings_detail"] = _DEEP_STALE_DETAIL_HIDDEN
        redacted["vector_store"] = scrubbed

    return redacted


async def _collect_deep_state(app_state, llm_checker, model_checker) -> dict:
    """Run all deep checks; returns the deep-only portion of the response."""
    llm_status = await llm_checker.check_all()
    try:
        llm_mode_status = await llm_checker.check_chat_modes()
    except Exception as exc:
        logger.debug("check_chat_modes unavailable: %s", exc)
        llm_mode_status = {"thinking": False, "instant": False}
    models_status = await model_checker.check_models()

    # Probe vector store connectivity and embedding dimension consistency
    vector_status = {"ok": False}
    try:
        vector_store = getattr(app_state, "vector_store", None)
        if vector_store and vector_store.table:
            row_count = await vector_store.table.count_rows()
            vector_status = {"ok": True, "rows": row_count}

            # Issue #2: Warn if stored embedding dimension mismatches configured dim.
            # A mismatch means documents were indexed with a different model and
            # searches will return empty or incorrect results until re-embedded.
            try:
                from app.config import settings as _settings
                stored_dim = await vector_store._get_expected_embedding_dim()
                configured_dim = _settings.embedding_dim
                if stored_dim and stored_dim != configured_dim:
                    vector_status["stale_embeddings"] = True
                    vector_status["stale_embeddings_detail"] = (
                        f"LanceDB index was built with {stored_dim}-dim embeddings but "
                        f"EMBEDDING_DIM is now {configured_dim}. "
                        "Back up the data directory and stop the application, "
                        "then preview the migration from the repo root with the "
                        "backend dependencies installed (the script needs "
                        "lancedb: pip install -r backend/requirements-lock.txt). "
                        "Run: python scripts/migrate_embeddings.py --dry-run "
                        "--lancedb-path ./data/lancedb --sqlite-path ./data/app.db "
                        "(from the repo root; adjust the paths to your data "
                        "directory if you changed HOST_DATA_DIR — see the "
                        "script's --help). Inspect its output, then re-run the "
                        "same command without --dry-run to apply it."
                    )
                    logger.warning(
                        "Stale embedding dimensions detected: stored=%d, configured=%d. "
                        "Documents will not be searchable until re-embedded. "
                        "Back up the data directory and stop the application, then "
                        "preview the migration from the repo root with the backend "
                        "dependencies installed (the script needs lancedb: pip install "
                        "-r backend/requirements-lock.txt). "
                        "Run: python scripts/migrate_embeddings.py --dry-run --lancedb-path "
                        "./data/lancedb --sqlite-path ./data/app.db (from the repo "
                        "root; adjust the paths to your data directory if you "
                        "changed HOST_DATA_DIR — see the script's --help). Inspect "
                        "its output, then re-run without --dry-run to apply it.",
                        stored_dim,
                        configured_dim,
                    )
            except Exception as _dim_exc:
                logger.debug("Embedding dimension check failed (non-fatal): %s", _dim_exc)

        elif vector_store:
            vector_status = {"ok": True, "rows": 0}
        else:
            vector_status = {"ok": False, "error": "not initialized"}
    except Exception as e:
        logger.debug("Vector store health probe failed: %s", e)
        vector_status = {"ok": False, "error": str(e)}

    services = {
        "backend": True,
        "embeddings": llm_status.get("embeddings", {}).get("ok", False),
        "chat": llm_status.get("chat", {}).get("ok", False),
        "vector_store": vector_status.get("ok", False),
    }

    return {
        "llm": llm_status,
        "llm_modes": llm_mode_status,
        "models": models_status,
        "vector_store": vector_status,
        "services": services,
    }


def _vector_reconciliation_status(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS pending_count,
            MIN(created_at) AS oldest_pending_created_at,
            MAX(attempts) AS max_attempts
        FROM vector_delete_pending
        """
    ).fetchone()
    pending_count = int(row[0] or 0) if row else 0
    max_attempts = int(row[2] or 0) if row and row[2] is not None else 0
    return {
        "ok": pending_count == 0,
        "pending_count": pending_count,
        "oldest_pending_created_at": row[1] if row else None,
        "max_attempts": max_attempts,
    }


_deep_bool = TypeAdapter(bool)


def _deep_probe_requested(request: Request) -> bool:
    """True when the request actually asks for the expensive deep probe.

    Used with slowapi's ``exempt_when`` so the route-level limit consumes the
    bucket ONLY for deep probes: issue #551 keeps the shallow-poll contract
    unchanged, and the frontend banner (plus NAT-shared deployments) polls it
    anonymously every 30 s — a shallow 429 after 30 polls per egress IP would
    flap the reconnect banner.

    Parsing uses pydantic's own bool coercion — the SAME engine FastAPI uses
    for the route's ``deep: bool = Query(False)`` parameter — so every
    spelling pydantic reads as true (``true``/``1``/``yes``/``on``/``t``/
    ``y``, any case) is limited as a deep probe and nothing else is. A
    hand-rolled set here diverged from pydantic once already (``?deep=t``
    ran the provider sweep unauthenticated and limiter-exempt; final-critic
    round 1). Unparseable strings are shallow here and 422 at the route
    parameter, so the gate is never weaker than the probe.
    """
    raw = request.query_params.get("deep")
    if raw is None:
        return False
    try:
        return _deep_bool.validate_python(raw)
    except ValueError:
        return False


@router.get("/health")
@limiter.limit(settings.health_probe_rate_limit, exempt_when=lambda r: not _deep_probe_requested(r))
async def health_check(
    request: Request,
    deep: bool = Query(False, description="Run expensive model availability checks"),
    llm_checker: LLMHealthChecker = Depends(get_llm_health_checker),
    model_checker: ModelChecker = Depends(get_model_checker),
    user: dict | None = Depends(require_deep_health_probe_auth),
):
    """
    Health check endpoint.

    By default (deep=false), returns immediately with backend status plus the
    last known embeddings/chat/vector_store status (from the most recent deep
    check, with ``services_age_seconds`` indicating its age). A stale cache
    triggers a background deep refresh; the current response still returns
    instantly with the last-known values.

    With deep=true, runs the full LLM/service/model/vector checks inline and
    refreshes the last-known cache.
    """
    _warn_multi_worker_cache()

    result = {
        "status": "ok",
        "services": {"backend": True, "embeddings": None, "chat": None, "vector_store": None},
    }

    # Expose the ingestion/enrichment backlog depth so operators can observe a
    # stuck BackgroundProcessor without tailing logs (the queue_size property
    # was previously defined but never consumed by any application code).
    # Off the event loop (issue #702 review): in lease mode the property
    # reads the durable jobs table through a pooled SQLite connection, and a
    # saturated pool blocks the checkout — never the request loop.
    bg_processor = getattr(request.app.state, "background_processor", None)
    if bg_processor is not None:
        try:
            result["ingestion_queue_size"] = await asyncio.to_thread(
                lambda: bg_processor.queue_size
            )
        except Exception as exc:
            logger.warning("ingestion queue_size probe failed: %s", exc)

    if deep:
        deep_state = await _collect_deep_state(request.app.state, llm_checker, model_checker)
        _update_deep_cache(deep_state)
        # The deep cache stores only the services booleans, so the redacted
        # view below affects just this response (issue #672): identifying
        # model/provider/store detail is hidden from below-admin USER
        # principals while admins and the X-API-Key monitor keep it.
        result.update(
            _redact_deep_detail_for_non_admin(deep_state, (user or {}).get("role", ""))
        )
    else:
        cached = _deep_cache["services"]
        if cached is not None:
            result["services"] = dict(cached)
            result["services_cached"] = True
            result["services_age_seconds"] = round(_cache_age(), 1)
        if _cache_age() >= _SHALLOW_CACHE_TTL:
            _spawn_refresh_task(request, llm_checker, model_checker)

    return result


@router.get("/health/vector-reconciliation")
async def vector_reconciliation_health(
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
):
    """Return runtime status for pending SQLite-to-vector-store reconciliation."""
    try:
        return _vector_reconciliation_status(conn)
    except sqlite3.Error as exc:
        logger.warning("Vector reconciliation status probe failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "pending_count": None,
                "oldest_pending_created_at": None,
                "max_attempts": None,
                "error": str(exc),
            },
        )


@router.get("/llm-health/modes")
@limiter.limit(settings.health_probe_rate_limit)
async def llm_mode_health(
    request: Request,
    llm_checker: LLMHealthChecker = Depends(get_llm_health_checker),
    user: dict = Depends(require_health_probe_auth),
):
    """Probe both Thinking and Instant LLM endpoints.

    Returns ``{"thinking": bool, "instant": bool}``. Used by the chat
    composer to enable/disable the per-message mode toggle.
    """
    return await llm_checker.check_chat_modes()


# Throttle for the degraded-embedding re-check (issue #1245): /api/healthz is
# unauthenticated, so a probe flood must not tie up executor threads with DNS
# lookups. The last result is reused for this many seconds for the same URL;
# a changed URL is re-checked at once. Per-worker, like _deep_cache.
_EMBEDDING_RECHECK_TTL_SECONDS = 30.0
_embedding_recheck_cache: dict = {"url": None, "ts": 0.0, "unusable": True}


async def _embedding_endpoint_still_unusable() -> bool:
    """Re-run the embedding startup URL check against the live setting.

    Off the event loop: the SSRF guard resolves the hostname (issue #1245).
    An empty URL short-circuits without a thread; other results are cached
    for ``_EMBEDDING_RECHECK_TTL_SECONDS`` per URL.
    """
    url = settings.ollama_embedding_url
    if not url or not url.strip():
        return True
    cache = _embedding_recheck_cache
    now = time.monotonic()
    if cache["url"] == url and now - cache["ts"] < _EMBEDDING_RECHECK_TTL_SECONDS:
        return cache["unusable"]
    try:
        await asyncio.to_thread(EmbeddingService.validate_base_url, url)
        unusable = False
    except (EmbeddingError, URLBlocked):
        unusable = True
    cache.update(url=url, ts=time.monotonic(), unusable=unusable)
    return unusable


@router.get("/healthz")
async def healthz(request: Request):
    """
    Lightweight readiness probe.

    Returns 200 when critical services (db, vector store, embedding) are initialized.
    Returns 503 with a list of issues otherwise.
    Suitable for Kubernetes liveness/readiness probes and load-balancer health checks.
    Does not run expensive model availability checks.

    Degraded startup states are surfaced from in-memory state only (issue #550,
    never a per-request pooled DB read — issue #549 C02):

    - a failed startup migration (recorded by lifespan on app.state) blocks readiness;
    - a positive per-file upload migration error count is reported in "details";
    - a vector store left not-ready by an embedding-model mismatch blocks readiness;
    - a DB pool that recently forced a caller to wait for a connection blocks readiness;
    - an enabled maintenance flag is reported under "warnings" WITHOUT blocking the
      route — maintenance is an intentional state, not a fault — and is read via the
      cached off-loop get_flag_async() path.
    """
    state = request.app.state
    issues = []
    warnings = []

    if not getattr(state, "db_pool", None):
        issues.append("db_pool not initialized")
    if getattr(state, "migrations_ok", None) is False:
        issues.append("database migration failed at startup")
    # Upload-migration outcome (#799 AC7): the lifespan records the outcome of
    # the "continuing anyway" upload migration; a FAILED migration must
    # surface as degraded readiness instead of staying invisible. Absent
    # attribute (older state / un-run migration path) stays inert, mirroring
    # migrations_ok's getattr-None contract.
    if getattr(state, "upload_migration_ok", None) is False:
        issues.append("upload migration failed at startup")
    vector_store = getattr(state, "vector_store", None)
    if not vector_store:
        issues.append("vector_store not initialized")
    elif not getattr(vector_store, "table", None):
        issues.append("vector_store not connected")
    elif not getattr(vector_store, "_ready", True):
        if getattr(vector_store, "rebuild_in_progress", False) is True:
            # Serving the previous generation while a staged rebuild builds
            # the next one (issue #696) — the readiness gate admits queries,
            # so healthz must not report degraded for the same state. The
            # strict singleton-bool probe matches require_model_ready's.
            warnings.append(
                "serving previous embedding generation during staged rebuild"
            )
            if not getattr(vector_store, "_serving_pin", None):
                # Accurate in BOTH directions now: the pin is resolved once
                # at rebuild open (vector_store.begin_dimension_rebuild), so
                # a persisted-but-valid snapshot never reads as "unpinned"
                # before the first query, and a stale/mismatched snapshot
                # that the pin refused DOES read as unpinned here.
                warnings.append(
                    "query embedding identity unpinned - degraded dense "
                    "retrieval until cutover (per-process view)"
                )
        else:
            issues.append(
                "vector_store not ready (embedding model mismatch - reindex required)"
            )
    if not getattr(state, "embedding_service", None):
        issues.append("embedding_service not initialized")
    # Embedding endpoint that failed the startup check (issue #1245): the
    # lifespan degraded instead of aborting. Re-evaluated live so a node whose
    # endpoint became usable (DNS now resolves, URL fixed) recovers without a
    # restart; a settings save of the URL also clears the flag. Absent
    # attribute stays inert, mirroring upload_migration_ok.
    if getattr(state, "embedding_config_ok", None) is False:
        if await _embedding_endpoint_still_unusable():
            issues.append("embedding endpoint misconfigured at startup")
        else:
            state.embedding_config_ok = True
    pool = getattr(state, "db_pool", None)
    if pool is not None:
        recent_wait = getattr(pool, "recent_capacity_wait", None)
        if recent_wait is not None and recent_wait():
            issues.append("db pool saturated: recent connection wait")

    maintenance_service = getattr(state, "maintenance_service", None)
    flag_getter = getattr(maintenance_service, "get_flag_async", None)
    if flag_getter is not None:
        try:
            flag = await flag_getter()
            if flag.enabled:
                # Deliberately WITHOUT the operator-set reason string: this is an
                # unauthenticated probe (PR #600 review PRR-001), and the reason
                # is admin-set free text readable via GET /api/admin/maintenance.
                warnings.append("maintenance mode enabled")
        except Exception as exc:
            logger.debug("healthz maintenance flag read failed (non-blocking): %s", exc)

    content: dict[str, str | list[str] | dict[str, int]] = {
        "status": "degraded" if issues else "ok",
    }
    if warnings:
        content["warnings"] = warnings
    migration_errors = getattr(state, "upload_migration_error_count", 0)
    if migration_errors > 0:
        content["details"] = {"upload_migration_error_count": migration_errors}
    if issues:
        content["issues"] = issues
        return JSONResponse(
            status_code=503,
            content=content,
        )
    return content
