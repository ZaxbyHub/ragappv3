"""
KMS / Knowledge Management API routes.

User-curated documentation entries, scoped per vault. Entries may be authored
manually or compiled from ingested documents (source_type='document'). All
endpoints follow vault access permissions, mirroring the wiki routes.
"""

import logging
import sqlite3
from dataclasses import asdict
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_evaluate_policy,
)
from app.config import settings
from app.security import csrf_protect
from app.services.kms_store import KMSStore

logger = logging.getLogger(__name__)


async def require_kms_enabled() -> None:
    """Master switch (config.kms_enabled). When off, the entire KMS subsystem —
    reads, writes, and job creation — is unavailable, not just auto-ingest.

    Returns 503 (Service Unavailable) since the subsystem is intentionally
    turned off, not an authorization failure."""
    if not settings.kms_enabled:
        raise HTTPException(status_code=503, detail="KMS subsystem is disabled")


# Apply the master switch to every KMS route. CSRF is added per-route on the
# mutating endpoints below.
router = APIRouter(dependencies=[Depends(require_kms_enabled)])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _entry_dict(entry) -> dict:
    d = asdict(entry)
    d["tags"] = entry.tags
    return d


async def _require_vault_read(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")


async def _require_vault_write(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "write"):
        raise HTTPException(status_code=403, detail="No write access to this vault")


# ---------------------------------------------------------------------------
# Request and response models
# ---------------------------------------------------------------------------


class KMSEntryCreateRequest(BaseModel):
    vault_id: int
    title: str = Field(..., min_length=1, max_length=500)
    body: str = ""
    summary: str = Field("", max_length=2000)
    tags: list[str] = Field(default_factory=list)
    slug: Optional[str] = Field(None, min_length=1, max_length=500)
    status: str = "draft"


class KMSEntryUpdateRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=500)
    body: Optional[str] = None
    summary: Optional[str] = Field(None, max_length=2000)
    tags: Optional[list[str]] = None
    slug: Optional[str] = Field(None, min_length=1, max_length=500)
    status: Optional[str] = None


class KMSEntryResponse(BaseModel):
    id: int
    vault_id: int
    file_id: int | None
    slug: str
    title: str
    body: str
    summary: str
    tags_json: str
    tags: list[Any] | dict[str, Any] | str | bool | int | float | None = Field(
        description="Decoded entry tags. Current writes use an array of strings."
    )
    source_type: str
    status: str
    created_by: int | None
    created_at: str | None
    updated_at: str | None
    last_compiled_at: str | None
    body_chars: int | None = Field(
        description="Full body character count when the response uses the list projection."
    )


class KMSEntryListResponse(BaseModel):
    entries: list[KMSEntryResponse]
    total: int
    page: int
    per_page: int


class KMSEntrySearchResponse(KMSEntryListResponse):
    query: str


class KMSCompileAcceptedResponse(BaseModel):
    job_id: int
    status: str


class KMSCompileJobResponse(BaseModel):
    id: int
    vault_id: int
    trigger_type: str
    trigger_id: str | None
    status: str
    error: str | None
    result_json: str
    created_at: str | None
    started_at: str | None
    completed_at: str | None
    input_json: str | dict[str, Any] | list[Any] | bool | int | float | None = Field(
        description="Serialized job input or a decoded value from an existing lease payload."
    )
    retry_count: int


class KMSJobListResponse(BaseModel):
    jobs: list[KMSCompileJobResponse]


_VALID_STATUSES = {"draft", "published", "archived"}


def _validate_status(status: Optional[str]) -> None:
    if status is not None and status not in _VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status {status!r}. Allowed: {sorted(_VALID_STATUSES)}",
        )


# ---------------------------------------------------------------------------
# Entry endpoints
# ---------------------------------------------------------------------------


@router.get("/kms/entries", response_model=KMSEntryListResponse)
async def list_kms_entries(
    vault_id: int = Query(..., description="Vault ID"),
    status: Optional[str] = Query(None),
    tag: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = KMSStore(db)
    entries = store.list_entries(
        vault_id, status=status, tag=tag, search=search, page=page, per_page=per_page
    )
    total = store.count_entries(vault_id, status=status, tag=tag, search=search)
    return {
        "entries": [_entry_dict(e) for e in entries],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


@router.post("/kms/entries", status_code=201, response_model=KMSEntryResponse)
async def create_kms_entry(
    request: KMSEntryCreateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    _validate_status(request.status)
    store = KMSStore(db)
    try:
        entry = store.create_entry(
            vault_id=request.vault_id,
            title=request.title,
            body=request.body,
            summary=request.summary,
            tags=request.tags,
            slug=request.slug,
            source_type="manual",
            status=request.status,
            created_by=user.get("id"),
        )
    except Exception:
        # Issue #796 (TQ-sweep-B03-03): KMSStore.create_entry has no
        # deliberate input-validation raises (slug uniqueness is resolved
        # internally; _validate_status ran before this try), so anything
        # landing here is a server-side failure. Report a generic 500 — the
        # raw text stays in the server log via logger.exception, never in
        # the response (every other status site in this file already uses
        # specific codes with fixed messages).
        logger.exception("Error creating KMS entry")
        raise HTTPException(status_code=500, detail="Failed to create KMS entry")
    return _entry_dict(entry)


@router.get("/kms/entries/{entry_id}", response_model=KMSEntryResponse)
async def get_kms_entry(
    entry_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
):
    store = KMSStore(db)
    entry = store.get_entry(entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="KMS entry not found")
    await _require_vault_read(evaluate, user, entry.vault_id)
    return _entry_dict(entry)


@router.put("/kms/entries/{entry_id}", response_model=KMSEntryResponse)
async def update_kms_entry(
    entry_id: int,
    request: KMSEntryUpdateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
    _csrf_token: str = Depends(csrf_protect),
):
    store = KMSStore(db)
    entry = store.get_entry(entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="KMS entry not found")
    await _require_vault_write(evaluate, user, entry.vault_id)
    _validate_status(request.status)
    updates = request.model_dump(exclude_none=True)
    updated = store.update_entry(entry_id, entry.vault_id, **updates)
    if not updated:
        raise HTTPException(status_code=404, detail="KMS entry not found")
    return _entry_dict(updated)


@router.delete("/kms/entries/{entry_id}", status_code=204)
async def delete_kms_entry(
    entry_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
    _csrf_token: str = Depends(csrf_protect),
):
    store = KMSStore(db)
    entry = store.get_entry(entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="KMS entry not found")
    await _require_vault_write(evaluate, user, entry.vault_id)
    store.delete_entry(entry_id, entry.vault_id)


# ---------------------------------------------------------------------------
# Search endpoint
# ---------------------------------------------------------------------------


@router.get("/kms/search", response_model=KMSEntrySearchResponse)
async def search_kms(
    vault_id: int = Query(...),
    q: str = Query(..., min_length=1),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
):
    """Search KMS entries (pure SQLite FTS — no vector-store dependency).

    Issue #515 (C20 / API-004): this route must keep working while the vector
    store is unready or awaiting an embedding-model reindex, so it does NOT
    gate on ``require_model_ready``. The ``kms_enabled`` master switch (503)
    above still applies.
    """
    await _require_vault_read(evaluate, user, vault_id)
    store = KMSStore(db)
    entries = store.list_entries(
        vault_id, search=q, page=page, per_page=per_page, current_only=True
    )
    total = store.count_entries(vault_id, search=q, current_only=True)
    return {
        "query": q,
        "entries": [_entry_dict(e) for e in entries],
        "total": total,
        "page": page,
        "per_page": per_page,
    }


# ---------------------------------------------------------------------------
# Compile endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/kms/documents/{file_id}/compile",
    status_code=202,
    response_model=KMSCompileAcceptedResponse,
)
async def compile_document_kms(
    file_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
    _csrf_token: str = Depends(csrf_protect),
):
    """Enqueue a KMS ingest job for an already-indexed document."""
    await _require_vault_write(evaluate, user, vault_id)
    db.row_factory = sqlite3.Row
    file_row = db.execute(
        "SELECT id FROM files WHERE id = ? AND vault_id = ?",
        (file_id, vault_id),
    ).fetchone()
    if not file_row:
        raise HTTPException(
            status_code=404, detail=f"File {file_id} not found in vault {vault_id}"
        )
    store = KMSStore(db)
    job = store.create_job(
        vault_id=vault_id,
        trigger_type="ingest",
        trigger_id=f"file:{file_id}",
        input_json={"file_id": file_id, "vault_id": vault_id},
    )
    return {"job_id": job.id, "status": job.status}


@router.post(
    "/kms/recompile", status_code=202, response_model=KMSCompileAcceptedResponse
)
async def recompile_vault_kms(
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
    _csrf_token: str = Depends(csrf_protect),
):
    """Enqueue a settings_reindex job to recompile all document entries in a vault."""
    await _require_vault_write(evaluate, user, vault_id)
    store = KMSStore(db)
    job = store.create_job(
        vault_id=vault_id,
        trigger_type="settings_reindex",
        trigger_id=f"vault:{vault_id}",
        input_json={"vault_id": vault_id},
    )
    return {"job_id": job.id, "status": job.status}


# ---------------------------------------------------------------------------
# Job status endpoints
# ---------------------------------------------------------------------------


@router.get("/kms/jobs", response_model=KMSJobListResponse)
async def list_kms_jobs(
    vault_id: int = Query(...),
    status: Optional[str] = Query(None),
    # Default row bound (#1157 AC3, parity with /wiki/jobs): an omitted
    # limit returns the default page (50); an explicit limit still fetches
    # deeper. KMSStore.list_jobs gained the LIMIT in both lease branches.
    limit: int = Query(50, ge=1, le=500),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = KMSStore(db)
    jobs = store.list_jobs(vault_id, status=status, limit=limit)
    return {"jobs": [asdict(j) for j in jobs]}


@router.get("/kms/jobs/{job_id}", response_model=KMSCompileJobResponse)
async def get_kms_job(
    job_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_kms_enabled),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = KMSStore(db)
    job = store.get_job(job_id, vault_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return asdict(job)
