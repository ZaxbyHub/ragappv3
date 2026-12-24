"""
Wiki / Knowledge Compiler API routes.

All endpoints are vault-scoped. Access follows vault access permissions.
"""

import asyncio
import concurrent.futures
import json
import logging
import sqlite3
import threading
from dataclasses import asdict
from typing import Callable, Dict, List, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.deps import (
    _evaluate_policy,
    _resolve_active_user,
    get_current_active_user,
    get_current_user_or_service_account,
    get_db,
    get_evaluate_policy,
    log_db_released,
    require_model_ready,
)
from app.config import settings
from app.models.db_lease import (
    lease_for,
    scope_active,
    to_thread_on_connection,
)
from app.security import csrf_protect
from app.services.admission import (
    AdmissionClass,
    AdmissionRejected,
    get_admission_controller,
)
from app.services.wiki_compiler import MemoryAlreadyPromotedError, WikiCompiler
from app.services.wiki_events import get_wiki_event_bus
from app.services.wiki_linter import WikiLinter
from app.services.wiki_store import WikiStore

logger = logging.getLogger(__name__)


async def require_wiki_enabled() -> None:
    """Master switch (config.wiki_enabled). When off, the entire wiki subsystem —
    reads, writes, and job creation — is unavailable.

    Returns 503 (Service Unavailable) since the subsystem is intentionally
    turned off, not an authorization failure.
    """
    if not settings.wiki_enabled:
        raise HTTPException(status_code=503, detail="Wiki subsystem is disabled")


# Dedicated bounded executor for the wiki lint scan (swarm-pr-review
# PRR-001, pr1113-20261111): run_lint is a synchronous five-query
# full-vault scan. Running it on the shared default executor (bare
# asyncio.to_thread) let concurrent scans occupy default-executor workers
# and delay unrelated to_thread work. This bound does NOT eliminate
# contention — each queued run still pins a pooled DB connection, and a
# burst can exhaust the pool (OOB review F-02, execution-proven) — it
# moves the stall off the loop and serializes scans. A queue bound or
# admission gate is the follow-up if that ever surfaces in practice.
_WIKI_LINT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="wiki-lint"
)
_WIKI_LINT_EXECUTOR_LOCK = threading.Lock()


def _wiki_lint_executor() -> concurrent.futures.ThreadPoolExecutor:
    """Return the dedicated lint executor, recreating it after shutdown.

    Lifespan shutdown tears the module-level executor down (queued scans
    must not extend interpreter exit), so any later dispatch — a test
    ordering that runs an app-shutdown test ahead of lint-route tests in
    the same worker process, or an embedded/multi-cycle server — hit
    'cannot schedule new futures after shutdown' (post-merge master CI
    run 43283445925: two FAILED tests at tree-identical content that was
    green in PR CI; the pool was poisoned by an earlier lifespan-shutdown
    test in the same worker). Dispatch and shutdown both happen on the
    event-loop thread; the lock makes the recreation safe unconditionally.
    """
    global _WIKI_LINT_EXECUTOR
    with _WIKI_LINT_EXECUTOR_LOCK:
        # `_shutdown` is a CPython-internal bool, stable 3.9–3.14; reading
        # it here detects ANY shutdown path (lifespan, direct call, tests)
        # without bookkeeping our own flag in two modules.
        if _WIKI_LINT_EXECUTOR is None or _WIKI_LINT_EXECUTOR._shutdown:
            _WIKI_LINT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="wiki-lint"
            )
        return _WIKI_LINT_EXECUTOR


# Bounded admission for the lint-run route (issue #1117, follow-up to the
# PRR-001 executor comment above): every request the route admits holds its
# pooled DB connection for the whole executor round-trip — including the
# queue wait on the single-worker executor — so an unbounded burst pins the
# pool (execution-proven at 10/10 connections, OOB review F-02). The bound
# counts IN-FLIGHT admitted runs and rejects the excess with a 503-family
# response at admission time, before any wait. Default 2, not 1: the
# frontend deliberately supports two overlapping lint calls (a vault switch
# mid-scan starts a second run — wiki-jobs-ui-checks.test.tsx); a bound of
# 2 admits exactly that flow while capping pinned connections at 2 of the
# 10-connection pool.
_WIKI_LINT_MAX_CONCURRENT_RUNS = 2
_wiki_lint_in_flight = 0
_wiki_lint_admission_lock = threading.Lock()


def _wiki_lint_try_acquire() -> bool:
    """Admit one lint run when under the bound.

    Reads `_WIKI_LINT_MAX_CONCURRENT_RUNS` from the module namespace at
    call time (operators and tests may patch it between requests); the
    lock makes check-and-increment atomic for every caller thread.
    """
    global _wiki_lint_in_flight
    with _wiki_lint_admission_lock:
        if _wiki_lint_in_flight >= _WIKI_LINT_MAX_CONCURRENT_RUNS:
            return False
        _wiki_lint_in_flight += 1
        return True


def _wiki_lint_release() -> None:
    """Release one admission slot (floor 0: releases are best-effort and
    must never drive the counter negative)."""
    global _wiki_lint_in_flight
    with _wiki_lint_admission_lock:
        if _wiki_lint_in_flight > 0:
            _wiki_lint_in_flight -= 1

router = APIRouter(dependencies=[Depends(require_wiki_enabled)])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _as_dict(obj) -> dict:
    try:
        return asdict(obj)
    except Exception:
        return obj if isinstance(obj, dict) else {}


def _page_dict(page) -> dict:
    if page is None:
        return {}
    d = _as_dict(page)
    d["claims"] = [_as_dict(c) for c in (page.claims or [])]
    d["entities"] = [_as_dict(e) for e in (page.entities or [])]
    d["lint_findings"] = [_as_dict(f) for f in (page.lint_findings or [])]
    return d


async def _require_vault_read(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")


async def _require_vault_write(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "write"):
        raise HTTPException(status_code=403, detail="No write access to this vault")


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------
# Issue #796: request-model vocabularies mirror the schema CHECK constraints
# exactly (wiki_pages / wiki_claims, database.py — both DDL occurrences).
# Values the store always rejected now fail request validation (422) instead
# of surfacing as SQLite IntegrityError (generic 400 on create, unhandled 500
# on update). `claim_type` deliberately stays str: wiki_claims has no CHECK
# on it, so a Literal would invent a vocabulary narrower than the store.

WikiPageTypeName = Literal[
    "entity", "procedure", "system", "acronym", "qa",
    "contradiction", "open_question", "overview", "manual",
]
WikiPageStatusName = Literal[
    "draft", "verified", "stale", "needs_review", "archived",
]
WikiClaimStatusName = Literal[
    "active", "contradicted", "superseded", "unverified",
    "archived", "needs_review",
]
WikiClaimSourceTypeName = Literal[
    "document", "memory", "chat_synthesis", "manual", "mixed",
]
# 5-value CHECK vocabulary of wiki_lint_findings.status. The STORE's
# actionable set (resolved/dismissed/acknowledged, wiki_store.py) is
# deliberately narrower — users cannot SET open/auto_resolved (issue #791
# contract, pinned by test_o01_lint_resolve_route.py) — so those two
# in-vocabulary values still reach the store's ValueError -> 400.
LintFindingStatusName = Literal[
    "open", "acknowledged", "resolved", "dismissed", "auto_resolved",
]


class WikiPageCreateRequest(BaseModel):
    vault_id: int
    title: str = Field(..., min_length=1, max_length=500)
    page_type: WikiPageTypeName
    slug: Optional[str] = None
    markdown: str = ""
    summary: str = ""
    status: WikiPageStatusName = "draft"
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    parent_id: Optional[int] = None


class WikiPageUpdateRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=500)
    page_type: Optional[WikiPageTypeName] = None
    slug: Optional[str] = None
    markdown: Optional[str] = None
    summary: Optional[str] = None
    status: Optional[WikiPageStatusName] = None
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0)
    parent_id: Optional[int] = None
    expected_version: Optional[int] = None


class WikiClaimCreateRequest(BaseModel):
    vault_id: int
    claim_text: str = Field(..., min_length=1, max_length=2000)
    source_type: WikiClaimSourceTypeName
    page_id: Optional[int] = None
    claim_type: str = "fact"
    subject: Optional[str] = None
    predicate: Optional[str] = None
    object: Optional[str] = None
    status: WikiClaimStatusName = "active"
    confidence: float = Field(0.0, ge=0.0, le=1.0)


class WikiClaimUpdateRequest(BaseModel):
    claim_text: Optional[str] = Field(None, min_length=1, max_length=2000)
    source_type: Optional[WikiClaimSourceTypeName] = None
    page_id: Optional[int] = None
    claim_type: Optional[str] = None
    subject: Optional[str] = None
    predicate: Optional[str] = None
    object: Optional[str] = None
    status: Optional[WikiClaimStatusName] = None
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0)


class PromoteMemoryRequest(BaseModel):
    memory_id: int
    vault_id: int
    page_type: Optional[WikiPageTypeName] = None
    target_page_id: Optional[int] = None
    status: WikiPageStatusName = "needs_review"


class LintRunRequest(BaseModel):
    vault_id: int


class WikiFileAttachRequest(BaseModel):
    vault_id: int
    file_id: int


class WikiPageBulkUpdateFields(BaseModel):
    """Typed bulk-update payload (issue #796): the same bounds/vocabularies
    as WikiPageUpdateRequest for every field a bulk caller may set.
    ``expected_version`` is deliberately excluded (per-page optimistic
    concurrency has no bulk meaning — mirroring it would flow version-
    conflict ValueErrors into an unhandled bulk 500), as is
    ``last_compiled_at`` (compile-internal; in the store's allowed set but
    never sent by any bulk caller — exposing it would be new surface)."""
    title: Optional[str] = Field(None, min_length=1, max_length=500)
    page_type: Optional[WikiPageTypeName] = None
    slug: Optional[str] = None
    markdown: Optional[str] = None
    summary: Optional[str] = None
    status: Optional[WikiPageStatusName] = None
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0)
    parent_id: Optional[int] = None


class WikiBulkRequest(BaseModel):
    vault_id: int
    page_ids: list[int] = Field(..., min_length=1)
    action: str = Field(..., description="Action: delete or update")
    updates: Optional[WikiPageBulkUpdateFields] = None


# ---------------------------------------------------------------------------
# Pages endpoints
# ---------------------------------------------------------------------------

@router.get("/wiki/pages")
async def list_wiki_pages(
    vault_id: int = Query(..., ge=1, le=2**63 - 1, description="Vault ID"),
    page_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    result = store.list_pages(vault_id, page_type=page_type, status=status, search=search, page=page, per_page=per_page)
    # AC34 (#515): expose ``total`` (rows matching the same filters, no
    # LIMIT/OFFSET) so the UI can offer Load-more pagination.
    return {
        "pages": [_as_dict(p) for p in result],
        "page": page,
        "per_page": per_page,
        "total": result.total,
    }


@router.post("/wiki/pages", status_code=201)
async def create_wiki_page(
    request: WikiPageCreateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    store = WikiStore(db)
    try:
        page = store.create_page(
            vault_id=request.vault_id,
            title=request.title,
            page_type=request.page_type,
            slug=request.slug,
            markdown=request.markdown,
            summary=request.summary,
            status=request.status,
            confidence=request.confidence,
            created_by=user.get("id"),
            parent_id=request.parent_id,
        )
    except Exception:
        logger.exception("Error creating wiki page")
        raise HTTPException(status_code=400, detail="Failed to create wiki page")
    return _page_dict(page)


@router.get("/wiki/pages/{page_id}")
async def get_wiki_page(
    page_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    # SQLite binds 64-bit signed integers; an id at or above 2**63 raises
    # OverflowError at execute() time and would surface as a 500. Reject it
    # as a plain 404 (the id cannot name a stored page).
    if not 0 < page_id <= 2**63 - 1:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    store = WikiStore(db)
    page = store.get_page(page_id)
    if not page:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    # F-003: collapse a vault-access denial to 404 so an unauthorized caller cannot
    # distinguish "exists in another vault" (403) from "does not exist" (404).
    try:
        await _require_vault_read(evaluate, user, page.vault_id)
    except HTTPException as exc:
        if exc.status_code == 403:
            raise HTTPException(status_code=404, detail="Wiki page not found")
        raise
    return {**_page_dict(page), "source_memory_missing": store.page_source_memory_missing(page_id)}


@router.put("/wiki/pages/{page_id}")
async def update_wiki_page(
    page_id: int,
    request: WikiPageUpdateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    store = WikiStore(db)
    page = store.get_page(page_id, load_relations=False)
    if not page:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    # F-003: collapse a vault-access denial to 404 (existence non-distinguishable).
    try:
        await _require_vault_write(evaluate, user, page.vault_id)
    except HTTPException as exc:
        if exc.status_code == 403:
            raise HTTPException(status_code=404, detail="Wiki page not found")
        raise
    # API-002 (#515): build the update payload from ``model_fields_set`` so an
    # EXPLICIT ``{"parent_id": null}` clears the parent while an ABSENT field
    # (empty body / title-only) preserves it. The previous
    # ``model_dump(exclude_none=True)`` dropped explicit nulls, making the
    # parent unclearable. Explicit nulls pass through only for nullable
    # columns; a null on a NOT NULL column keeps the old drop-it behavior
    # instead of turning into a 500 from the UPDATE.
    nullable_update_fields = frozenset({"parent_id", "summary"})
    fields_set = request.model_fields_set
    expected_version = request.expected_version if "expected_version" in fields_set else None
    updates: Dict[str, object] = {}
    for field_name in fields_set:
        if field_name == "expected_version":
            continue
        value = getattr(request, field_name)
        if value is None and field_name not in nullable_update_fields:
            continue
        updates[field_name] = value
    try:
        updated = store.update_page(
            page_id,
            page.vault_id,
            expected_version=expected_version,
            edited_by=user.get("id"),
            **updates,
        )
    except ValueError as e:
        if "Version conflict" in str(e):
            raise HTTPException(status_code=409, detail=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    result = _page_dict(updated)
    result["version"] = updated.version if updated else None
    result["source_memory_missing"] = store.page_source_memory_missing(page_id)
    return result


@router.delete("/wiki/pages/{page_id}", status_code=204)
async def delete_wiki_page(
    page_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    store = WikiStore(db)
    page = store.get_page(page_id, load_relations=False)
    if not page:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    # F-003: collapse a vault-access denial to 404 (existence non-distinguishable).
    try:
        await _require_vault_write(evaluate, user, page.vault_id)
    except HTTPException as exc:
        if exc.status_code == 403:
            raise HTTPException(status_code=404, detail="Wiki page not found")
        raise
    store.delete_page(page_id, page.vault_id)


# ---------------------------------------------------------------------------
# Page version history (DD-C003)
# ---------------------------------------------------------------------------

@router.get("/wiki/pages/{page_id}/versions")
async def list_page_versions(
    page_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    page = store.get_page(page_id, load_relations=False)
    if not page:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if page.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    versions = store.list_versions(page_id)
    return {"versions": [_as_dict(v) for v in versions]}


# ---------------------------------------------------------------------------
# Page file attachments (DD-C019)
# ---------------------------------------------------------------------------

@router.post("/wiki/pages/{page_id}/files", status_code=201)
async def attach_file_to_page(
    page_id: int,
    request: WikiFileAttachRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    store = WikiStore(db)
    page = store.get_page(page_id, load_relations=False)
    if not page:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if page.vault_id != request.vault_id:
        raise HTTPException(status_code=403, detail="Page does not belong to this vault")
    try:
        pf = store.attach_file(page_id, request.file_id, request.vault_id)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="File already attached to this page")
    except Exception:
        logger.exception("Error attaching file to wiki page")
        raise HTTPException(status_code=400, detail="Failed to attach file to page")
    return _as_dict(pf)


@router.delete("/wiki/pages/{page_id}/files/{file_id}", status_code=204)
async def detach_file_from_page(
    page_id: int,
    file_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, vault_id)
    store = WikiStore(db)
    removed = store.detach_file(page_id, file_id, vault_id)
    if not removed:
        raise HTTPException(status_code=404, detail="File attachment not found")


@router.get("/wiki/pages/{page_id}/files")
async def list_page_files(
    page_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    page = store.get_page(page_id, load_relations=False)
    if not page:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if page.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    files = store.list_page_files(page_id)
    return {"files": [_as_dict(f) for f in files]}


# ---------------------------------------------------------------------------
# Backlinks (DD-C030)
# ---------------------------------------------------------------------------

@router.get("/wiki/pages/{page_id}/backlinks")
async def list_page_backlinks(
    page_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    page = store.get_page(page_id, load_relations=False)
    if not page:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if page.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    backlinks = store.list_backlinks(page_id, vault_id)
    return {"backlinks": [_as_dict(bl) for bl in backlinks]}


# ---------------------------------------------------------------------------
# Activity feed (DD-C026)
# ---------------------------------------------------------------------------

@router.get("/wiki/activity")
async def list_wiki_activity(
    vault_id: int = Query(...),
    limit: int = Query(50, ge=1, le=200),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    entries = store.list_activity(vault_id, limit=limit)
    return {"activity": [_as_dict(e) for e in entries]}


# ---------------------------------------------------------------------------
# Bulk operations (DD-C025)
# ---------------------------------------------------------------------------

@router.post("/wiki/pages/bulk")
async def bulk_wiki_pages(
    request: WikiBulkRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    store = WikiStore(db)
    if request.action == "delete":
        count = store.bulk_delete_pages(request.page_ids, request.vault_id)
        return {"action": "delete", "deleted": count}
    elif request.action == "update":
        # Issue #796: the typed model is always truthy (even when no field
        # was set), so the old `if not request.updates` guard is replaced by
        # an explicit no-fields-set check that preserves BOTH historical 400
        # shapes: absent `updates` and an empty `{}` payload.
        fields_set = (
            request.updates.model_fields_set if request.updates is not None else set()
        )
        if not fields_set:
            raise HTTPException(status_code=400, detail="updates field required for update action")
        # Same explicit-null semantics as update_wiki_page: a null on a
        # NOT NULL column is dropped (a no-op) instead of being written and
        # turning into a store IntegrityError; nullable fields accept null.
        nullable_update_fields = frozenset({"parent_id", "summary"})
        updates: Dict[str, object] = {}
        for field_name in fields_set:
            value = getattr(request.updates, field_name)
            if value is None and field_name not in nullable_update_fields:
                continue
            updates[field_name] = value
        if not updates:
            raise HTTPException(status_code=400, detail="updates field required for update action")
        pages = store.bulk_update_pages(request.page_ids, request.vault_id, **updates)
        return {"action": "update", "updated": len(pages), "pages": [_as_dict(p) for p in pages]}
    else:
        raise HTTPException(status_code=400, detail=f"Unknown bulk action: {request.action}")


# ---------------------------------------------------------------------------
# Entities endpoints
# ---------------------------------------------------------------------------

@router.get("/wiki/entities")
async def list_wiki_entities(
    vault_id: int = Query(...),
    search: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    entities = store.list_entities(vault_id, search=search, limit=limit, offset=offset)
    return {"entities": [_as_dict(e) for e in entities]}


# ---------------------------------------------------------------------------
# Claims endpoints
# ---------------------------------------------------------------------------

@router.get("/wiki/claims")
async def list_wiki_claims(
    vault_id: int = Query(...),
    page_id: Optional[int] = Query(None),
    entity: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    claims = store.list_claims(
        vault_id, page_id=page_id, entity=entity, search=search, status=status,
        limit=limit, offset=offset,
    )
    return {"claims": [_as_dict(c) for c in claims]}


@router.post("/wiki/claims", status_code=201)
async def create_wiki_claim(
    request: WikiClaimCreateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    store = WikiStore(db)
    claim = store.create_claim(
        vault_id=request.vault_id,
        claim_text=request.claim_text,
        source_type=request.source_type,
        page_id=request.page_id,
        claim_type=request.claim_type,
        subject=request.subject,
        predicate=request.predicate,
        object=request.object,
        status=request.status,
        confidence=request.confidence,
        created_by=user.get("id"),
    )
    return _as_dict(claim)


@router.put("/wiki/claims/{claim_id}")
async def update_wiki_claim(
    claim_id: int,
    request: WikiClaimUpdateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    store = WikiStore(db)
    claim = store.get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    await _require_vault_write(evaluate, user, claim.vault_id)
    updates = request.model_dump(exclude_none=True)

    # PR C: server-side source-quote re-verification on transitions to
    # 'active'. Curator-authored claims default to 'needs_review' or
    # 'active' depending on the curator mode setting; the operator can
    # later promote a needs_review claim via this PUT, but ONLY if the
    # source_quote stored on the claim's source row still matches the
    # underlying chunk text. Otherwise the source has changed (or was
    # never verifiable in the first place) and we must reject the
    # promotion rather than silently activate an unverifiable claim.
    new_status = updates.get("status")
    if (
        new_status == "active"
        and claim.status != "active"
        and claim.created_by_kind == "llm_curator"
    ):
        from app.services.wiki_curator import verify_quote

        # Fetch every source row for this claim and require at least
        # one verifiable quote against the file's parsed_text.
        source_rows = await to_thread_on_connection(db,
            lambda: db.execute(
                "SELECT * FROM wiki_claim_sources WHERE claim_id = ?",
                (claim_id,),
            ).fetchall()
        )
        verified = False
        any_file_source = False
        any_quote = False
        for src_row in source_rows:
            try:
                src = dict(src_row) if hasattr(src_row, "keys") else {}
            except Exception:
                src = {}
            quote = src.get("quote")
            file_id = src.get("file_id")
            if quote:
                any_quote = True
            if not quote or file_id is None:
                continue
            any_file_source = True
            file_row = await to_thread_on_connection(db,
                lambda fid=int(file_id): db.execute(
                    "SELECT parsed_text FROM files WHERE id = ?",
                    (fid,),
                ).fetchone()
            )
            if not file_row:
                continue
            try:
                parsed_text = file_row["parsed_text"]
            except (KeyError, IndexError, TypeError):
                parsed_text = file_row[0] if len(file_row) else None
            if not parsed_text:
                continue
            if verify_quote(quote, parsed_text):
                verified = True
                break
        if not verified:
            # Distinguish "verifiable but mismatched" from "no file
            # source attached" so the operator gets an actionable
            # message rather than a generic 400. Curator claims
            # authored on the query/manual trigger have file_id=None
            # on every source row and can NEVER be auto-promoted to
            # active — they must be edited manually or replaced.
            if not any_file_source:
                detail = (
                    "Cannot auto-activate curator-authored claim: no source "
                    "row references a document file (this claim was likely "
                    "produced from a chat-query or manual-promote curator "
                    "trigger, or its curator run could not verify a chunk "
                    "id). Edit the claim and attach a file source, or "
                    "leave it in 'needs_review' status for manual handling."
                )
            elif not any_quote:
                detail = (
                    "Cannot auto-activate curator-authored claim: no source "
                    "row carries a stored quote. Re-run the wiki compile "
                    "or attach a verifiable source."
                )
            else:
                detail = (
                    "Cannot auto-activate curator-authored claim: source_quote "
                    "no longer verifiable in any associated source. The "
                    "underlying document may have changed; re-run the wiki "
                    "compile or attach a new verifiable source."
                )
            raise HTTPException(status_code=400, detail=detail)

    updated = store.update_claim(claim_id, claim.vault_id, **updates)
    return _as_dict(updated)


@router.delete("/wiki/claims/{claim_id}", status_code=204)
async def delete_wiki_claim(
    claim_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    store = WikiStore(db)
    claim = store.get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    await _require_vault_write(evaluate, user, claim.vault_id)
    store.delete_claim(claim_id, claim.vault_id)


# ---------------------------------------------------------------------------
# Lint endpoints
# ---------------------------------------------------------------------------

def _lint_source_filename(db: sqlite3.Connection, finding) -> Optional[str]:
    """Issue #1161 (D7/F10): the source filename a lint finding rests on.

    Joined over the finding's JSON relationship columns: claim findings
    reach files through the claim's sources; page findings through the
    page's file associations (fallback: the page's claims' sources). The
    lexicographically smallest name wins for multi-file relationships
    (deterministic); malformed JSON columns contribute nothing (the #950
    malformed-JSON class), and unresolvable findings yield None.
    """
    try:
        claim_ids = json.loads(finding.related_claim_ids_json or "[]")
    except ValueError:
        claim_ids = []
    try:
        page_ids = json.loads(finding.related_page_ids_json or "[]")
    except ValueError:
        page_ids = []
    names: list[str] = []

    def _collect(sql: str, ids: list) -> None:
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        rows = db.execute(sql.format(ph=placeholders), ids).fetchall()
        names.extend(r[0] for r in rows if r[0])

    _collect(
        "SELECT MIN(f.file_name) FROM wiki_claim_sources wcs "
        "JOIN files f ON f.id = wcs.file_id "
        "WHERE wcs.claim_id IN ({ph}) AND f.file_name IS NOT NULL",
        [int(c) for c in claim_ids if str(c).lstrip("-").isdigit()],
    )
    _collect(
        "SELECT MIN(f.file_name) FROM wiki_page_files wpf "
        "JOIN files f ON f.id = wpf.file_id "
        "WHERE wpf.page_id IN ({ph}) AND f.file_name IS NOT NULL",
        [int(p) for p in page_ids if str(p).lstrip("-").isdigit()],
    )
    _collect(
        "SELECT MIN(f.file_name) FROM wiki_claims wc "
        "JOIN wiki_claim_sources wcs ON wcs.claim_id = wc.id "
        "JOIN files f ON f.id = wcs.file_id "
        "WHERE wc.page_id IN ({ph}) AND f.file_name IS NOT NULL",
        [int(p) for p in page_ids if str(p).lstrip("-").isdigit()],
    )
    return min(names) if names else None


@router.get("/wiki/lint")
async def get_lint_findings(
    vault_id: int = Query(...),
    status: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    findings = store.list_lint_findings(vault_id, status=status, severity=severity)
    return {
        "findings": [
            {**_as_dict(f), "source_filename": _lint_source_filename(db, f)}
            for f in findings
        ]
    }


@router.post("/wiki/lint/run")
async def run_wiki_lint(
    request: LintRunRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    if not settings.wiki_lint_enabled:
        raise HTTPException(status_code=503, detail="Wiki lint is disabled")
    # Issue #1117: bounded admission BEFORE any wait. Each admitted run
    # pins its pooled connection for the whole executor round-trip, so the
    # excess of a burst must be rejected here (503-family, retryable), not
    # queued. The release is tied to WORKER COMPLETION via the future's
    # done-callback, not to handler exit: cancelling the await mid-scan
    # must not free the slot while the single worker is still occupied.
    if not _wiki_lint_try_acquire():
        raise HTTPException(
            status_code=503,
            detail="Wiki lint scan capacity reached; retry shortly",
        )
    cf_future = None
    lease = None
    token = None
    # One admission, exactly one release. The done-callback (worker thread)
    # and the rollback below (loop thread) both route through this
    # release-once guard: its flag flips under a per-admission lock, so the
    # two release paths can never double-count one acquire no matter where
    # a signal-class BaseException lands — including the one-bytecode
    # window between add_done_callback() returning and any flag store
    # (swarm review FR-001: a plain boolean keyed on that ordering left a
    # double-release there, masked by the floor-at-0 as over-admission).
    # The lock is per-request, so there is no contention.
    release_state = {"done": False}
    release_guard = threading.Lock()

    def _release_once() -> None:
        with release_guard:
            if release_state["done"]:
                return
            release_state["done"] = True
        _wiki_lint_release()

    try:
        store = WikiStore(db)
        linter = WikiLinter(db, store)
        # Issue #935 item 1: run_lint is synchronous full-table work; running
        # it inline on the event loop stalls every other request in the
        # process for the scan's duration. Dispatch to the dedicated bounded
        # executor above (review PRR-001; the admission bound above now also
        # bounds the pool pinning F-02 called out there).
        # Issue #1292: the scan writes ``wiki_lint_findings`` through the
        # request-scoped connection, so it must hold a worker token on that
        # connection's lease before dispatch. Without it, a cancellation that
        # unwinds the await below lets ``get_db`` release and requeue a handle
        # the scan is still writing through.
        #
        # Outside a request scope (direct invocation, background callers) there
        # is nothing to lease and the submit behaves exactly as before; inside a
        # scope an UNLEASED connection is a wiring error, so it fails closed
        # rather than looking protected.
        lease = lease_for(db)
        if lease is None:
            if scope_active():
                raise HTTPException(
                    status_code=500,
                    detail="connection lease unavailable for the wiki lint worker",
                )
        else:
            token = lease.begin_worker()
        cf_future = _wiki_lint_executor().submit(
            linter.run_lint, request.vault_id
        )

        def _release_when_done(_f):
            # Release DIRECTLY from the worker thread: the admission lock
            # serializes every counter mutation, so the release does not
            # depend on the submitting event loop's lifecycle at all. (A
            # call_soon_threadsafe marshalling would silently DROP the
            # release when the loop is stopped-but-not-closed at completion
            # time — the callback is accepted but never run before close,
            # permanently leaking the slot on embedded/multi-cycle servers.)
            #
            # Issue #1292: settle the connection worker token here, on worker
            # completion, so a cancellation that unwinds the await above cannot
            # let get_db release and requeue a handle the scan is still writing
            # through (wiki_lint_findings). ``end_worker`` is idempotent per
            # token, so the cancel path below may also reach it safely.
            if lease is not None and token is not None:
                lease.end_worker(token)
            _release_once()

        cf_future.add_done_callback(_release_when_done)
    except BaseException:
        if cf_future is not None:
            # An async-injected BaseException (signal class) landed in the
            # dispatch/registration span. If the scan is still QUEUED,
            # cancel it so the orphan does not run to completion holding
            # the request-scoped pooled connection (FR-006); on a running
            # scan cancel() is a harmless False. If the done-callback was
            # already invoked inline (future already done), cancel() is a
            # no-op on the CANCELLED/finished state and the guard has
            # already claimed the release. cancel() on a queued future
            # fires its done-callbacks inline, which routes through the
            # same guard — exactly one release either way.
            #
            # Issue #1292: a scan that was still QUEUED never started, so its
            # done-callback does not exist yet; settle the worker token here or
            # the lease would stay deferred for the rest of the process. A
            # running scan returns False and settles its own token from the
            # completion callback.
            if cf_future.cancel() and lease is not None and token is not None:
                lease.end_worker(token)
        elif lease is not None and token is not None:
            # begin_worker() succeeded but submit() never produced a future.
            lease.end_worker(token)
        _release_once()
        raise
    findings = await asyncio.wrap_future(cf_future)
    return {"findings": [_as_dict(f) for f in findings], "count": len(findings)}


# ---------------------------------------------------------------------------
# Promote memory endpoint
# ---------------------------------------------------------------------------

@router.post("/wiki/promote-memory")
async def promote_memory_to_wiki(
    request: PromoteMemoryRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    store = WikiStore(db)
    compiler = WikiCompiler(db, store)
    try:
        # Run the synchronous compiler off the event loop. promote_memory does
        # sync entity extraction + DB writes and, when the curator is enabled,
        # blocks up to wiki_llm_curator_timeout_sec via the curator offload
        # executor (issue #276 A6-2). Thread-safe: the request-scoped db
        # connection is opened with check_same_thread=False and the pool hands
        # out exclusive connections, matching the to_thread pattern at 531/552.
        # E3 closure (#518): this interactive route runs curator LLM
        # inference; gate it on the shared BACKGROUND admission budget like
        # the compile processors (route-level only — the processors already
        # hold their own gate when they drive the compiler, and the
        # controller is explicitly non-reentrant). The default
        # foreground=True is deliberate: this is an interactive user
        # request, so it keeps first-refusal ordering when a budget frees
        # up (preemption itself only applies to BACKGROUND-class holders
        # and is out of scope for this class either way — PR #595 F-006).
        try:
            async with get_admission_controller().admit(
                AdmissionClass.BACKGROUND
            ):
                result = await to_thread_on_connection(db,
                    compiler.promote_memory,
                    memory_id=request.memory_id,
                    vault_id=request.vault_id,
                    page_type=request.page_type,
                    target_page_id=request.target_page_id,
                    status=request.status,
                    created_by=user.get("id"),
                    # Global memories are admin-only (issue #404): a
                    # vault-writer must not be able to promote a global
                    # memory and thereby read its content. The global gate
                    # raises ValueError (→ 404 via the handler below) so a
                    # non-admin cannot distinguish "no such memory" from
                    # "global memory exists" (PRR-008 existence-oracle);
                    # the cross-vault PermissionError remains 403.
                    is_admin=user.get("role") in ("superadmin", "admin"),
                )
        except AdmissionRejected as exc:
            logger.warning("Promote-memory admission rejected: %s", exc)
            raise HTTPException(
                status_code=503,
                detail="Wiki promotion capacity is saturated; retry shortly",
            ) from exc
    except MemoryAlreadyPromotedError as exc:
        detail = {"message": "Memory has already been promoted"}
        if exc.vault_id == request.vault_id:
            if exc.page_deleted:
                detail["message"] = "The promoted Wiki page was deleted. This memory cannot be promoted again."
            elif exc.page_id is not None:
                detail["page_id"] = exc.page_id
        raise HTTPException(status_code=409, detail=detail) from exc
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except HTTPException:
        # The admission-saturation 503 (and any other deliberate HTTP
        # status) must pass through: HTTPException is an Exception, so the
        # broad handler below would otherwise remap it to a 500.
        raise
    except Exception:
        logger.exception("Error promoting memory to wiki")
        raise HTTPException(status_code=500, detail="Failed to promote memory to wiki")

    # Issue #723 review (F-8): the compile worker's vault-existence guard
    # returns a skip shape without page/claims keys when the vault was
    # deleted mid-flight; the interactive route must answer 404 instead of
    # KeyErroring on the missing keys.
    if result.get("skipped"):
        raise HTTPException(
            status_code=404, detail=result.get("reason", "vault no longer exists")
        )

    return {
        "page": _page_dict(result["page"]),
        "claims": [_as_dict(c) for c in result["claims"]],
        "entities": [_as_dict(e) for e in result["entities"]],
        "relations": [_as_dict(r) for r in result["relations"]],
    }


# ---------------------------------------------------------------------------
# Jobs endpoints
# ---------------------------------------------------------------------------

@router.get("/wiki/jobs")
async def list_wiki_jobs(
    vault_id: int = Query(...),
    status: Optional[str] = Query(None),
    # Server-side row bound (#774 / TQ-sweep-B09-01, default added for
    # #1157 AC3): WikiStore.list_jobs already accepts a limit. Omitting it
    # now returns the default page (50) instead of the vault's entire job
    # history; an explicit limit up to 500 still fetches deeper. Payload
    # shape is unchanged — the bound only limits the row count.
    limit: int = Query(50, ge=1, le=500),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    jobs = store.list_jobs(vault_id, status=status, limit=limit)
    return {"jobs": [_as_dict(j) for j in jobs]}


@router.get("/wiki/events")
async def wiki_events_stream(
    request: Request,
    vault_id: int = Query(...),
):
    """SSE stream of terminal-state wiki compile job events for a vault.

    Emits ``data: {json}\\n\\n`` lines whenever a wiki compile job finishes
    (completed / failed / cancelled). Clients refetch the canonical state via
    the existing REST endpoints on each event. A 15-second keepalive comment
    keeps proxies and load balancers from idling the connection out.

    Connection-lifecycle note: auth + the vault read-permission check are
    resolved against a SHORT-LIVED pooled connection (sourced from
    request.app.state.db_pool) that is released BEFORE the StreamingResponse
    begins — mirroring the /chat/stream get_stream_auth pattern (issue #301).
    Previously this endpoint held one pooled connection for the entire stream
    lifetime via Depends(get_db); FastAPI only ran get_db's teardown after the
    stream completed, pinning a pool slot indefinitely.
    """
    pool = request.app.state.db_pool
    async with pool.connection_async() as conn:
        user = await _resolve_active_user(
            conn,
            request,
            request.headers.get("authorization"),
            request.cookies.get("access_token"),
        )
        if not await _evaluate_policy(conn, user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="No read access to this vault")
    # <-- pooled connection released here, before the SSE stream starts.
    log_db_released("wiki_events_stream", vault_id=vault_id)

    bus = get_wiki_event_bus()
    queue = bus.subscribe(vault_id)

    async def event_generator():
        try:
            # Hello event so the client has positive proof of subscription.
            yield f"data: {json.dumps({'type': 'subscribed', 'vault_id': vault_id})}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    # Comment-line keepalive (ignored by EventSource clients).
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            bus.unsubscribe(vault_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Search endpoint
# ---------------------------------------------------------------------------

@router.get("/wiki/search")
async def search_wiki(
    vault_id: int = Query(...),
    q: str = Query(..., min_length=1),
    page_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    sort_by: Optional[str] = Query(None, description="Sort pages by: title, updated_at, confidence"),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_model_ready),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    results = store.search(
        vault_id, q, page_type=page_type, status=status, sort_by=sort_by, current_only=True
    )
    return {
        "query": q,
        "pages": [_as_dict(p) for p in results["pages"]],
        "claims": [_as_dict(c) for c in results["claims"]],
        "entities": [_as_dict(e) for e in results["entities"]],
    }


# ---------------------------------------------------------------------------
# Job management routes
# ---------------------------------------------------------------------------

@router.get("/wiki/jobs/{job_id}")
async def get_wiki_job(
    job_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    job = store.get_job(job_id, vault_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return _as_dict(job)


@router.post("/wiki/jobs/{job_id}/retry", status_code=200)
async def retry_wiki_job(
    job_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, vault_id)
    store = WikiStore(db)
    job = store.retry_job(job_id, vault_id)
    if not job:
        raise HTTPException(
            status_code=404,
            detail=f"Job {job_id} not found or not in 'failed' state",
        )
    return _as_dict(job)


@router.post("/wiki/jobs/{job_id}/cancel", status_code=200)
async def cancel_wiki_job(
    job_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, vault_id)
    store = WikiStore(db)
    cancelled = store.cancel_job(job_id, vault_id)
    if not cancelled:
        raise HTTPException(
            status_code=404,
            detail=f"Job {job_id} not found or not cancellable",
        )
    # Issue #955: announce the cancellation on the wiki event bus so SSE
    # consumers refetch — the row settled above is otherwise invisible to
    # the event-driven UI. Call-time import (the processor's
    # _publish_event pattern) and best-effort: a fan-out failure must
    # never fail a settle that already committed.
    try:
        from app.services.wiki_events import get_wiki_event_bus

        settled = store.get_job(job_id, vault_id)
        get_wiki_event_bus().publish(
            vault_id,
            {
                "type": "job_cancelled",
                "job_id": job_id,
                "vault_id": vault_id,
                "trigger_type": (settled.trigger_type if settled else "manual"),
            },
        )
    except Exception as exc:  # noqa: BLE001 — fan-out must never fail the route
        # PRR-015: keep the cause diagnosable (the sibling fan-out guards
        # in the processor and the bus all log exc_info=True).
        logger.warning(
            "wiki cancel event publish failed for job %s: %s",
            job_id,
            exc,
            exc_info=True,
        )
    return {"job_id": job_id, "status": "cancelled"}


# ---------------------------------------------------------------------------
# Document wiki status routes
# ---------------------------------------------------------------------------

@router.post("/wiki/documents/{file_id}/compile", status_code=202)
async def compile_document_wiki(
    file_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """Manually enqueue a wiki ingest job for an already-indexed document."""
    await _require_vault_write(evaluate, user, vault_id)
    db.row_factory = sqlite3.Row
    file_row = db.execute(
        "SELECT id, file_name FROM files WHERE id = ? AND vault_id = ?",
        (file_id, vault_id),
    ).fetchone()
    if not file_row:
        raise HTTPException(status_code=404, detail=f"File {file_id} not found in vault {vault_id}")
    store = WikiStore(db)
    # Idempotent re-click (#765): while an ingest job for this file is still
    # active (pending or running), a second Compile returns the existing job
    # instead of enqueueing a duplicate. The lookup -> create sequence runs
    # under BEGIN IMMEDIATE (review round 1, PRR-012: the check-then-act was
    # not atomic across processes) so a concurrent request cannot observe
    # "no active job" between this request's lookup and its insert; both
    # storage arms tolerate the caller-owned transaction (job_lease._write_txn
    # yields ownership when one is already open, and the legacy arm's commit
    # releases the write lock after the insert).
    db.execute("BEGIN IMMEDIATE")
    try:
        for active_status in ("pending", "running"):
            active_jobs = store.list_jobs(
                vault_id,
                status=active_status,
                trigger_type="ingest",
                trigger_id=f"file:{file_id}",
                limit=1,
            )
            if active_jobs:
                existing = active_jobs[0]
                db.commit()
                return {"job_id": existing.id, "status": existing.status}
        job = store.create_job(
            vault_id=vault_id,
            trigger_type="ingest",
            trigger_id=f"file:{file_id}",
            input_json={"file_id": file_id, "vault_id": vault_id},
        )
        # Commit before releasing the request connection: the unified-storage
        # arm inserts under the caller-owned transaction (job_lease._write_txn
        # yields ownership when one is open) and the production pool ROLLS
        # BACK a dirty connection at release — without this commit the
        # created job would be silently discarded (caught by the round-2
        # check-amendment author; the C2 harness hit the same missing
        # request-boundary commit).
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return {"job_id": job.id, "status": job.status}


@router.get("/wiki/documents/{file_id}/status")
async def get_document_wiki_status(
    file_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Return semantic wiki status, counts, linked pages/claims, and latest job for a document."""
    await _require_vault_read(evaluate, user, vault_id)
    db.row_factory = sqlite3.Row
    store = WikiStore(db)

    # Collect ingest jobs for this file (filtered + bounded in SQL — F-012)
    file_jobs = store.list_jobs(
        vault_id,
        trigger_type="ingest",
        trigger_id=f"file:{file_id}",
        limit=50,
    )
    latest_job = file_jobs[0] if file_jobs else None

    # Derive semantic status
    if latest_job is None:
        wiki_status = "not_compiled"
    elif latest_job.status == "running":
        wiki_status = "compiling"
    elif latest_job.status == "pending":
        # Every job starts pending (wiki_store.create_job); a queued job is a
        # transient state the frontend must poll to completion, not the
        # terminal not_compiled it was previously collapsed into (#765).
        wiki_status = "compiling"
    elif latest_job.status == "failed":
        wiki_status = "failed"
    elif latest_job.status == "cancelled":
        wiki_status = "not_compiled"
    elif latest_job.status == "completed":
        try:
            result = json.loads(latest_job.result_json or "{}")
        except (json.JSONDecodeError, TypeError):
            result = {}
        if result.get("skipped"):
            wiki_status = "skipped"
        else:
            wiki_status = "compiled"
    else:
        wiki_status = "not_compiled"

    # Count claims sourced from this file
    claims_rows = db.execute(
        """SELECT wc.id, wc.status, wc.page_id
           FROM wiki_claims wc
           JOIN wiki_claim_sources wcs ON wcs.claim_id = wc.id
           WHERE wcs.file_id = ? AND wc.vault_id = ?""",
        (file_id, vault_id),
    ).fetchall()
    claims_total = len(claims_rows)
    active_claims = sum(1 for r in claims_rows if dict(r)["status"] == "active")

    # Collect linked page IDs. WIKI-011 (#515): the union is NOT claim-derived
    # only — a compiled plain document materializes a page with zero claims,
    # so also include (a) the page-file associations for this file and (b) the
    # page named by the latest completed job's result_json.
    page_ids = {dict(r)["page_id"] for r in claims_rows if dict(r)["page_id"]}
    assoc_rows = db.execute(
        "SELECT page_id FROM wiki_page_files WHERE file_id = ? AND vault_id = ?",
        (file_id, vault_id),
    ).fetchall()
    page_ids.update(
        dict(r)["page_id"] for r in assoc_rows if dict(r)["page_id"]
    )
    if latest_job is not None and latest_job.status == "completed":
        try:
            latest_result = json.loads(latest_job.result_json or "{}")
        except (json.JSONDecodeError, TypeError):
            latest_result = {}
        job_page = latest_result.get("page")
        if isinstance(job_page, dict) and job_page.get("id"):
            page_ids.add(job_page["id"])

    pages_info = []
    for pid in page_ids:
        row = db.execute(
            "SELECT id, slug, title, page_type, status FROM wiki_pages WHERE id = ? AND vault_id = ?",
            (pid, vault_id),
        ).fetchone()
        if row:
            pages_info.append(dict(row))

    # A completed job that produced NOTHING (no claims, no materialized page,
    # no association) is "skipped" — no extractable knowledge. WIKI-011
    # (#515): a compiled plain document (page created, zero claims) now has a
    # non-empty pages union above and stays "compiled".
    if wiki_status == "compiled" and claims_total == 0 and not pages_info:
        wiki_status = "skipped"

    # Count open lint findings related to linked pages
    lint_count = 0
    if page_ids:
        lint_rows = db.execute(
            "SELECT related_page_ids_json FROM wiki_lint_findings WHERE vault_id = ? AND status = 'open'",
            (vault_id,),
        ).fetchall()
        for lr in lint_rows:
            try:
                related = json.loads(dict(lr)["related_page_ids_json"] or "[]")
                if any(pid in page_ids for pid in related):
                    lint_count += 1
            except (json.JSONDecodeError, TypeError):
                pass

    return {
        "file_id": file_id,
        "wiki_status": wiki_status,
        "pages_count": len(pages_info),
        "claims_count": claims_total,
        "active_claims": active_claims,
        "lint_count": lint_count,
        "pages": pages_info,
        "latest_job": _as_dict(latest_job) if latest_job else None,
        "job_count": len(file_jobs),
    }


# ---------------------------------------------------------------------------
# Memory wiki status route
# ---------------------------------------------------------------------------

@router.get("/wiki/memories/{memory_id}/status")
async def get_memory_wiki_status(
    memory_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Return semantic wiki status, linked pages/claims, and latest job for a memory record."""
    await _require_vault_read(evaluate, user, vault_id)
    db.row_factory = sqlite3.Row
    store = WikiStore(db)

    return await to_thread_on_connection(
        db, _memory_wiki_status_payload, db, store, memory_id, vault_id,
        is_admin=user.get("role") in ("superadmin", "admin"),
    )


def _eligible_wiki_memory(db, memory_id: int, vault_id: int, *, is_admin: bool):
    if not 0 < memory_id <= 2**63 - 1:
        return None
    memory = db.execute(
        "SELECT scope, vault_id FROM memories WHERE id = ?", (memory_id,)
    ).fetchone()
    if memory is None or memory["scope"] == "personal":
        return None
    memory_vault_id = memory["vault_id"]
    if memory_vault_id is None:
        return memory if is_admin else None
    return memory if memory_vault_id == vault_id else None


def _memory_wiki_status_payload(
    db: sqlite3.Connection, store: WikiStore, memory_id: int, vault_id: int,
    *, is_admin: bool,
) -> dict:
    """Resolve authorized direct promotion state for both status routes."""
    result = {
        "memory_id": memory_id,
        "wiki_status": "not_promoted",
        "claims_count": 0,
        "active_claims": 0,
        "stale_claims": 0,
        "linked_pages": [],
        "latest_job": None,
        "job_count": 0,
        "promotion_needs_review": False,
    }
    memory = _eligible_wiki_memory(db, memory_id, vault_id, is_admin=is_admin)
    if memory is None:
        return result

    association = store.get_memory_promotion(memory_id)
    needs_review = False
    if association is None:
        candidate, needs_review = store.resolve_memory_promotion(
            memory_id, memory["vault_id"], repair=False
        )
        if candidate is not None and candidate["vault_id"] == vault_id:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                primary_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if primary_code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                raise HTTPException(
                    status_code=503,
                    detail="Wiki promotion status is busy; retry shortly",
                    headers={"Retry-After": "1"},
                ) from exc
            try:
                fresh = _eligible_wiki_memory(db, memory_id, vault_id, is_admin=is_admin)
                if fresh is None:
                    db.rollback()
                    return result
                current, needs_review = store.resolve_memory_promotion(
                    memory_id, fresh["vault_id"], repair=False
                )
                if current is not None and current["vault_id"] == vault_id:
                    association, needs_review = store.resolve_memory_promotion(
                        memory_id, fresh["vault_id"]
                    )
                db.commit()
            except BaseException:
                db.rollback()
                raise

    jobs = store.list_jobs(vault_id, trigger_id=f"memory:{memory_id}", limit=50)
    mem_jobs = [j for j in jobs if j.trigger_type in ("memory", "manual")]
    latest_job = mem_jobs[0] if mem_jobs else None

    claims_rows = db.execute(
        """SELECT wc.id, wc.status, wc.page_id, wc.claim_text
           FROM wiki_claims wc
           JOIN wiki_claim_sources wcs ON wcs.claim_id = wc.id
           WHERE wcs.memory_id = ? AND wc.vault_id = ?""",
        (memory_id, vault_id),
    ).fetchall()

    claims_data = [dict(r) for r in claims_rows]
    active_claims = sum(1 for c in claims_data if c["status"] == "active")
    stale_claims = sum(1 for c in claims_data if c["status"] == "superseded")

    linked_pages = []
    if association is not None and association["vault_id"] == vault_id:
        page_id = association["page_id"]
        if page_id is None:
            needs_review = True
        else:
            row = db.execute(
                "SELECT id, slug, title, page_type, status FROM wiki_pages WHERE id = ? AND vault_id = ?",
                (page_id, vault_id),
            ).fetchone()
            if row is not None:
                linked_pages.append(dict(row))

    wiki_status = "not_promoted"
    if latest_job and latest_job.status == "running":
        wiki_status = "promoting"
    elif linked_pages:
        wiki_status = "stale" if stale_claims > 0 and active_claims == 0 else "promoted"

    return {
        **result,
        "wiki_status": wiki_status,
        "claims_count": len(claims_data),
        "active_claims": active_claims,
        "stale_claims": stale_claims,
        "linked_pages": linked_pages,
        "latest_job": _as_dict(latest_job) if latest_job else None,
        "job_count": len(mem_jobs),
        "promotion_needs_review": needs_review,
    }


@router.post("/wiki/memories/batch-status")
async def batch_memory_wiki_status(
    vault_id: int = Query(...),
    body: Dict[str, List[int]] = Body(default_factory=lambda: {"memory_ids": []}),
    _csrf_token: str = Depends(csrf_protect),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Return wiki-status payloads for many memories in one request.

    Collapses the per-memory N+1 fan-out from MemoryPage into a single
    request (UI-PERF-4). Memory ids are read from the JSON request body
    (``{"memory_ids": [1, 2, …]}``) rather than a repeated query param, so
    the array survives axios's default serialization. Returns
    ``{ "statuses": { "<memory_id>": <payload> } }``.
    """
    await _require_vault_read(evaluate, user, vault_id)
    db.row_factory = sqlite3.Row
    store = WikiStore(db)
    memory_ids = body.get("memory_ids") or []
    is_admin = user.get("role") in ("superadmin", "admin")

    def load_statuses() -> dict[str, dict]:
        # A legacy repair can wait for a SQLite write lock. Keep the
        # connection's reads and any repair transactions on its worker.
        return {
            str(mid): _memory_wiki_status_payload(db, store, mid, vault_id, is_admin=is_admin)
            for mid in memory_ids[:200]
        }

    return {"statuses": await to_thread_on_connection(db, load_statuses)}


# ---------------------------------------------------------------------------
# Relations route
# ---------------------------------------------------------------------------

@router.get("/wiki/relations")
async def list_wiki_relations(
    vault_id: int = Query(...),
    entity_id: Optional[int] = Query(None),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = WikiStore(db)
    relations = store.list_relations(vault_id=vault_id, entity_id=entity_id)
    return {"relations": [_as_dict(r) for r in relations]}


# ---------------------------------------------------------------------------
# Lint finding management
# ---------------------------------------------------------------------------

class LintFindingUpdateRequest(BaseModel):
    status: LintFindingStatusName = Field(..., description="New status: resolved, dismissed, or acknowledged")


@router.post("/wiki/lint/{finding_id}/resolve", status_code=200)
async def resolve_lint_finding(
    finding_id: int,
    body: LintFindingUpdateRequest,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, vault_id)
    store = WikiStore(db)
    try:
        finding = store.update_lint_finding(finding_id, vault_id, body.status)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not finding:
        raise HTTPException(status_code=404, detail=f"Lint finding {finding_id} not found")
    return _as_dict(finding)


# ---------------------------------------------------------------------------
# Full vault recompile
# ---------------------------------------------------------------------------

@router.post("/wiki/recompile", status_code=202)
async def recompile_vault_wiki(
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """Enqueue a settings_reindex job to re-derive all stale claims in a vault."""
    await _require_vault_write(evaluate, user, vault_id)
    store = WikiStore(db)
    job = store.create_job(
        vault_id=vault_id,
        trigger_type="settings_reindex",
        trigger_id=f"vault:{vault_id}",
        input_json={"vault_id": vault_id},
    )
    return {"job_id": job.id, "status": job.status}
