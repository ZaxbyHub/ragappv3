"""
Folder API routes for document organization.

User-curated, vault-scoped folder hierarchy (nested via parent_folder_id) and
moving documents between folders. All endpoints enforce vault read/write
permissions, mirroring the tag routes. Mutating endpoints are CSRF-protected.
"""

import logging
import sqlite3
from dataclasses import asdict
from typing import Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_evaluate_policy,
)
from app.config import settings
from app.limiter import limiter
from app.security import csrf_protect
from app.services.folder_store import (
    _UNSET,
    FolderCycleError,
    FolderDuplicateError,
    FolderNotFoundError,
    FolderStore,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/folders", tags=["folders"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _require_vault_read(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")


async def _require_vault_write(evaluate: Callable, user: dict, vault_id: int) -> None:
    if not await evaluate(user, "vault", vault_id, "write"):
        raise HTTPException(status_code=403, detail="No write access to this vault")


def _folder_vault_id(db: sqlite3.Connection, folder_id: int) -> Optional[int]:
    db.row_factory = sqlite3.Row
    row = db.execute(
        "SELECT vault_id FROM folders WHERE id = ?", (folder_id,)
    ).fetchone()
    return row["vault_id"] if row else None


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class FolderCreateRequest(BaseModel):
    vault_id: int
    name: str = Field(..., min_length=1, max_length=200)
    description: str = Field("", max_length=2000)
    parent_folder_id: Optional[int] = None


class FolderUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=2000)
    # parent_folder_id is intentionally nullable: a client may set it to null to
    # move the folder to the root. We distinguish "field omitted" from
    # "explicit null" via model_fields_set in the handler.
    parent_folder_id: Optional[int] = None


class FolderMoveRequest(BaseModel):
    vault_id: int
    # Bounded (aligned with the documents per-page ceiling of 1000 the UI
    # selects against, and far under SQLite's host-parameter limit) so a
    # huge batch cannot hold the global write lock for an arbitrary IN-scan
    # inside move_documents' transaction (issue #700 review, PRR-007).
    # Enforcement: the axis is validated by a field_validator that raises an
    # axis-and-bound message (issue #1410 AC02); the schema keeps the bound
    # visible as maxItems so the OpenAPI spec does not lose it.
    file_ids: list[int] = Field(..., min_length=1, json_schema_extra={"maxItems": 1000})
    # null => move the documents to the root (unfiled).
    folder_id: Optional[int] = None

    @field_validator("file_ids")
    @classmethod
    def _file_ids_within_ceiling(cls, v: list[int]) -> list[int]:
        if len(v) > 1000:
            raise ValueError(f"Too many files: {len(v)} supplied (max 1000)")
        return v


# ---------------------------------------------------------------------------
# Folder CRUD
# ---------------------------------------------------------------------------


@router.get("")
async def list_folders(
    vault_id: int = Query(..., description="Vault ID"),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    await _require_vault_read(evaluate, user, vault_id)
    store = FolderStore(db)
    return {"folders": [asdict(f) for f in store.list_folders(vault_id)]}


@router.post("", status_code=201)
async def create_folder(
    request: FolderCreateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    await _require_vault_write(evaluate, user, request.vault_id)
    store = FolderStore(db)
    try:
        folder = store.create_folder(
            request.vault_id,
            request.name,
            request.description,
            request.parent_folder_id,
        )
    except FolderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FolderDuplicateError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return asdict(folder)


@router.put("/{folder_id}")
async def update_folder(
    folder_id: int,
    request: FolderUpdateRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    vault_id = _folder_vault_id(db, folder_id)
    if vault_id is None:
        raise HTTPException(status_code=404, detail="Folder not found")
    await _require_vault_write(evaluate, user, vault_id)
    store = FolderStore(db)
    # Only reparent when the caller actually included parent_folder_id.
    reparent = "parent_folder_id" in request.model_fields_set
    parent_arg = request.parent_folder_id if reparent else _UNSET
    try:
        updated = store.update_folder(
            folder_id,
            vault_id,
            name=request.name,
            description=request.description,
            parent_folder_id=parent_arg,
        )
    except FolderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FolderCycleError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except FolderDuplicateError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not updated:
        raise HTTPException(status_code=404, detail="Folder not found")
    return asdict(updated)


@router.delete("/{folder_id}", status_code=204)
async def delete_folder(
    folder_id: int,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    vault_id = _folder_vault_id(db, folder_id)
    if vault_id is None:
        raise HTTPException(status_code=404, detail="Folder not found")
    await _require_vault_write(evaluate, user, vault_id)
    store = FolderStore(db)
    store.delete_folder(folder_id, vault_id)


# ---------------------------------------------------------------------------
# Document assignment
# ---------------------------------------------------------------------------


@router.post("/move")
@limiter.limit(settings.admin_rate_limit)
async def move_documents(
    request: Request,
    payload: FolderMoveRequest,
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """Move one or more documents into a folder (or to root when folder_id is
    null). Both the target folder and the files are scoped to the vault."""
    await _require_vault_write(evaluate, user, payload.vault_id)
    store = FolderStore(db)
    try:
        moved = store.move_documents(
            payload.vault_id, payload.file_ids, payload.folder_id
        )
    except FolderNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"moved": moved}
