"""
Tag API routes for document organization.

User-curated, vault-scoped tags and their assignment to documents. All
endpoints enforce vault read/write permissions, mirroring the KMS routes.
Mutating endpoints are CSRF-protected.
"""

import logging
import sqlite3
from dataclasses import asdict
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from app.api.deps import (
    get_current_active_user,
    get_current_user_or_service_account,
    get_db,
    get_evaluate_policy,
)
from app.models.db_lease import to_thread_on_connection
from app.security import csrf_protect
from app.services.tag_store import TagDuplicateError, TagStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tags", tags=["tags"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _require_vault_read(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")


async def _require_vault_write(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "write"):
        raise HTTPException(status_code=403, detail="No write access to this vault")


def _tag_vault_id(db: sqlite3.Connection, tag_id: int) -> Optional[int]:
    db.row_factory = sqlite3.Row
    row = db.execute("SELECT vault_id FROM tags WHERE id = ?", (tag_id,)).fetchone()
    return row["vault_id"] if row else None


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class TagCreateRequest(BaseModel):
    vault_id: int
    name: str = Field(..., min_length=1, max_length=100)
    color: str = Field("", max_length=32)


class TagUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    color: Optional[str] = Field(None, max_length=32)


class TagAssignRequest(BaseModel):
    vault_id: int
    # Both batch axes are bounded (issue #800 AC6, via #1187): unbounded
    # file_ids accepted a 40,000-id batch that reached assign_tags, whose
    # vault-filtering IN-scan then exceeded SQLite's 32766 host-parameter
    # limit. The file ceiling matches FolderMoveRequest (aligned with the
    # documents per-page ceiling of 1000 the UI selects against). The tag
    # ceiling is a request-size bound, not a per-vault tag-count cap (tag
    # creation is uncapped): it keeps the files x tags INSERT loop at most
    # 100,000 pairs per request. Both stay far under the host-parameter limit.
    # Enforcement: each axis is validated by a field_validator that raises an
    # axis-and-bound message (issue #1410 AC02); the schema keeps the bound
    # visible as maxItems so the OpenAPI spec does not lose it.
    file_ids: list[int] = Field(..., min_length=1, json_schema_extra={"maxItems": 1000})
    tag_ids: list[int] = Field(..., min_length=1, json_schema_extra={"maxItems": 100})

    @field_validator("file_ids")
    @classmethod
    def _file_ids_within_ceiling(cls, v: list[int]) -> list[int]:
        if len(v) > 1000:
            raise ValueError(f"Too many files: {len(v)} supplied (max 1000)")
        return v

    @field_validator("tag_ids")
    @classmethod
    def _tag_ids_within_ceiling(cls, v: list[int]) -> list[int]:
        if len(v) > 100:
            raise ValueError(f"Too many tags: {len(v)} supplied (max 100)")
        return v


class DocumentTagsSetRequest(BaseModel):
    vault_id: int
    # Bounded at 100 tag_ids (issue #1410 AC01): a document-set request is a
    # one-at-a-time full-set replacement, not a bulk selection, so the tag
    # ceiling keeps the assignment loop bounded and answers over-ceiling
    # requests with a limit-specific 422 (axis + bound), before any mutation.
    tag_ids: list[int] = Field(default_factory=list, json_schema_extra={"maxItems": 100})

    @field_validator("tag_ids")
    @classmethod
    def _tag_ids_within_ceiling(cls, v: list[int]) -> list[int]:
        if len(v) > 100:
            raise ValueError(f"Too many tags: {len(v)} supplied (max 100)")
        return v


# ---------------------------------------------------------------------------
# Tag CRUD
# ---------------------------------------------------------------------------


@router.get("")
async def list_tags(
    vault_id: int = Query(..., description="Vault ID"),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = TagStore(db)
    return {"tags": [asdict(t) for t in store.list_tags(vault_id)]}


@router.post("", status_code=201)
async def create_tag(
    request: TagCreateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    store = TagStore(db)
    try:
        tag = store.create_tag(request.vault_id, request.name, request.color)
    except TagDuplicateError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return asdict(tag)


@router.put("/{tag_id}")
async def update_tag(
    tag_id: int,
    request: TagUpdateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    vault_id = _tag_vault_id(db, tag_id)
    if vault_id is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    await _require_vault_write(evaluate, user, vault_id)
    store = TagStore(db)
    try:
        updated = store.update_tag(
            tag_id, vault_id, name=request.name, color=request.color
        )
    except TagDuplicateError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not updated:
        raise HTTPException(status_code=404, detail="Tag not found")
    return asdict(updated)


@router.delete("/{tag_id}", status_code=204)
async def delete_tag(
    tag_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    vault_id = _tag_vault_id(db, tag_id)
    if vault_id is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    await _require_vault_write(evaluate, user, vault_id)
    store = TagStore(db)
    store.delete_tag(tag_id, vault_id)


# ---------------------------------------------------------------------------
# Assignment
# ---------------------------------------------------------------------------


@router.post("/assign")
async def assign_tags(
    request: TagAssignRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """Bulk-assign one or more tags to one or more documents in a vault."""
    await _require_vault_write(evaluate, user, request.vault_id)
    store = TagStore(db)
    # Offload the per-pair insert loop to the connection's worker thread: the
    # batch must not hold the event loop for its duration (issue #1410 AC05).
    created = await to_thread_on_connection(
        db, store.assign_tags, request.vault_id, request.file_ids, request.tag_ids
    )
    return {"assigned": created}


@router.get("/documents/{file_id}")
async def list_document_tags(
    file_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    db.row_factory = sqlite3.Row
    row = db.execute(
        "SELECT id FROM files WHERE id = ? AND vault_id = ?", (file_id, vault_id)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found in vault")
    store = TagStore(db)
    return {"tags": [asdict(t) for t in store.get_tags_for_document(file_id)]}


@router.put("/documents/{file_id}")
async def set_document_tags(
    file_id: int,
    request: DocumentTagsSetRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """Replace the full tag set for a single document."""
    await _require_vault_write(evaluate, user, request.vault_id)
    db.row_factory = sqlite3.Row
    row = db.execute(
        "SELECT id FROM files WHERE id = ? AND vault_id = ?",
        (file_id, request.vault_id),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found in vault")
    store = TagStore(db)
    tags = store.set_document_tags(request.vault_id, file_id, request.tag_ids)
    return {"tags": [asdict(t) for t in tags]}


@router.delete("/{tag_id}/documents/{file_id}", status_code=204)
async def unassign_tag(
    tag_id: int,
    file_id: int,
    vault_id: int = Query(...),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, vault_id)
    store = TagStore(db)
    store.unassign_tag(vault_id, file_id, tag_id)
