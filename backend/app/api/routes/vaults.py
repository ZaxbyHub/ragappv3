"""
Vault API routes for vault management.

Provides endpoints for listing, creating, updating, and deleting vaults.
Vaults are containers for documents, memories, and chat sessions.
"""

import asyncio
import json
import logging
import shutil
import sqlite3
from datetime import datetime, timezone
from typing import Callable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_effective_vault_permission,
    get_effective_vault_permissions,
    get_evaluate_policy,
    get_vector_store,
    require_role,
    require_vault_permission,
    resolve_granted_by,
)
from app.config import settings
from app.limiter import limiter
from app.models.database import transaction_context
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import csrf_protect
from app.services.authz_policy import (
    direct_vault_admin_ids,
    group_derived_vault_admin_ids,
)
from app.services.draft_deletion import DraftDeletionService
from app.services.draft_input_storage import DraftInputStorage, DraftInputStorageError
from app.services.draft_store import DraftStore
from app.services.security_audit import safe_record_security_event
from app.services.task_drain import (
    drain_audit,
    drain_await,
    drained_commit,
    drained_unit,
)
from app.services.vector_store import VectorStore

logger = logging.getLogger(__name__)


router = APIRouter()


class VaultCreateRequest(BaseModel):
    """Request model for creating a new vault."""

    name: str = Field(..., min_length=1, max_length=255, description="Vault name")
    description: str = Field("", max_length=1000, description="Vault description")
    org_id: Optional[int] = Field(
        None,
        gt=0,
        description="Organization to assign this vault to",
    )
    visibility: str = Field("private", description="Vault visibility: private, org, or public")

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, v):
        if isinstance(v, str):
            return v.strip()
        return v

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v):
        if v not in ("private", "org", "public"):
            raise ValueError("visibility must be 'private', 'org', or 'public'")
        return v


class VaultUpdateRequest(BaseModel):
    """Request model for updating an existing vault."""

    name: Optional[str] = Field(
        None, min_length=1, max_length=255, description="New vault name"
    )
    description: Optional[str] = Field(
        None, max_length=1000, description="New description"
    )
    visibility: Optional[str] = Field(
        None, description="Vault visibility: private, org, or public"
    )
    org_id: Optional[int] = Field(
        None,
        gt=0,
        description=(
            "Organization to adopt this vault into (NULL->org only; org-to-org"
            " reassignment is not supported)"
        ),
    )

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, v):
        if isinstance(v, str):
            return v.strip()
        return v

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v):
        if v is not None and v not in ("private", "org", "public"):
            raise ValueError("visibility must be 'private', 'org', or 'public'")
        return v


def _ensure_org_visibility_coherence(
    visibility: Optional[str], effective_org_id: Optional[int]
) -> None:
    """Reject visibility 'org' when the vault's effective organization is NULL.

    Shared by create and update (issue #1003): the row state
    ``visibility='org' AND org_id IS NULL`` matches NO branch of the
    vault-listing UNION nor of the policy evaluator's org-vault query, so a
    write that would produce it silently locks every non-member out of the
    vault. ``effective_org_id`` is the organization the vault WILL have after
    the write (on update: the adopted org when the same request adopts one).
    """
    if visibility == "org" and effective_org_id is None:
        raise HTTPException(
            status_code=400,
            detail="visibility 'org' requires an organization",
        )


class VaultEnrichmentToggleRequest(BaseModel):
    """Request model for toggling vault-level enrichment override.

    enabled: True  → vault-level ON (overrides global)
    enabled: False → vault-level OFF (overrides global)
    enabled: null  → clears override, falls back to global
    """

    enabled: Optional[bool] = Field(
        None,
        description="True=enable for vault, False=disable for vault, null=inherit global",
    )


class VaultMultimodalToggleRequest(BaseModel):
    """Request model for toggling vault-level multimodal provider opt-in (issue #461).

    enabled: True  → vault-level ON (overrides global)
    enabled: False → vault-level OFF (overrides global)
    enabled: null  → clears override, falls back to global
    """

    enabled: Optional[bool] = Field(
        None,
        description="True=opt in for vault, False=opt out, null=inherit global",
    )


class VaultResponse(BaseModel):
    """Response model for a vault record."""

    id: int
    name: str
    description: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    file_count: int = 0
    memory_count: int = 0
    # Deletion preview (issue #1168 AC4 / #1160 AC5). memory_count stays the
    # total of rows carrying this vault_id (compatibility). Of those,
    # vault_memory_count are vault-scoped (incl. migrated) memories that
    # DELETE /vaults/{id} deletes, and personal_memory_count are personal
    # memories it preserves and detaches (vault_id set to NULL).
    vault_memory_count: int = 0
    personal_memory_count: int = 0
    session_count: int = 0
    # Documents actually retrievable by chat (files.status='indexed' — the
    # same admission unscoped retrieval applies, rag_engine filter seam).
    # file_count counts every row including pending/failed uploads, so UIs
    # must use THIS field for "has content to chat over" decisions
    # (issue #1153 AC4).
    indexed_file_count: int = 0
    org_id: Optional[int] = None
    current_user_permission: Optional[str] = None
    visibility: Optional[str] = None
    enrichment_enabled: Optional[bool] = None
    effective_enrichment_enabled: bool = False
    multimodal_provider_enabled: Optional[bool] = None
    effective_multimodal_enabled: bool = False

    model_config = ConfigDict(from_attributes=True)


class VaultListResponse(BaseModel):
    """Response model for listing vaults.

    ``total`` is the exact authorized count and ``truncated`` is True when the
    1000-row response cap dropped rows, so callers can always detect a capped
    result (issue #725, T1-21-KR-17).
    """

    vaults: List[VaultResponse]
    total: int = 0
    truncated: bool = False


def _row_to_vault_response(row, current_user_permission: Optional[str] = None) -> VaultResponse:
    """Map a database row to VaultResponse."""
    vault_id = row[0]
    # Row structure: id, name, description, created_at, updated_at,
    #               file_count, memory_count, session_count,
    #               org_id, visibility, enrichment_enabled, multimodal_provider_enabled,
    #               indexed_file_count, vault_memory_count, personal_memory_count
    enrichment_enabled_raw = row[10] if len(row) > 10 else None
    multimodal_raw = row[11] if len(row) > 11 else None
    enrichment_override: Optional[bool] = None
    if enrichment_enabled_raw is not None:
        enrichment_override = bool(enrichment_enabled_raw)
    effective = (
        enrichment_override
        if enrichment_override is not None
        else settings.chunk_enrichment_enabled
    )
    multimodal_override: Optional[bool] = None
    if multimodal_raw is not None:
        multimodal_override = bool(multimodal_raw)
    # Multimodal enrichment transmits vault artifacts to an external provider,
    # so it requires an EXPLICIT per-vault opt-in (override is True) in addition
    # to the global switch. A NULL/inherit value is fail-closed and does NOT
    # authorize egress — unlike chunk enrichment (local processing) which may
    # inherit the global switch.
    effective_multimodal = bool(
        settings.multimodal_enrichment_enabled and multimodal_override is True
    )
    return VaultResponse(
        id=vault_id,
        name=row[1],
        description=row[2],
        created_at=row[3],
        updated_at=row[4],
        file_count=row[5] or 0,
        memory_count=row[6] or 0,
        vault_memory_count=(row[13] or 0) if len(row) > 13 else 0,
        personal_memory_count=(row[14] or 0) if len(row) > 14 else 0,
        session_count=row[7] or 0,
        indexed_file_count=(row[12] or 0) if len(row) > 12 else 0,
        org_id=row[8],
        visibility=row[9] if len(row) > 9 else None,
        enrichment_enabled=enrichment_override,
        effective_enrichment_enabled=effective,
        multimodal_provider_enabled=multimodal_override,
        effective_multimodal_enabled=effective_multimodal,
        current_user_permission=current_user_permission,
    )


# Vault-scoped tables that carry vault_id with no FK to vaults(id) and no
# other cleanup path (issue #723 / T1-21-S-03): delete_vault's transaction
# removes their rows explicitly. artifact_delete_pending and
# vector_delete_pending are deliberately-durable cleanup queues and are NOT
# listed; memories follow the #1168 policy in delete_vault (vault-scoped
# rows deleted, personal rows detached, never reassigned to global);
# wiki_claim_sources cascade from the wiki_claims rows deleted here;
# wiki_page_files cascade from the files rows deleted below (wiki_page_versions
# and wiki_page_links are ALSO deleted explicitly above — belt and braces,
# since their parent wiki_pages rows are removed here too). Statements are
# prebuilt literals (no formatting at the call site) so static analysis can
# vouch for them; the table names come only from this module. Statements are prebuilt
# literals (no formatting at the call site) so static analysis can vouch
# for them; the table names come only from this module.
_VAULT_SCOPED_CLEANUP_SQL = {
    "wiki_pages": "DELETE FROM wiki_pages WHERE vault_id = ?",
    "wiki_entities": "DELETE FROM wiki_entities WHERE vault_id = ?",
    "wiki_claims": "DELETE FROM wiki_claims WHERE vault_id = ?",
    "wiki_relations": "DELETE FROM wiki_relations WHERE vault_id = ?",
    "wiki_lint_findings": "DELETE FROM wiki_lint_findings WHERE vault_id = ?",
    "wiki_page_versions": "DELETE FROM wiki_page_versions WHERE vault_id = ?",
    "wiki_page_links": "DELETE FROM wiki_page_links WHERE vault_id = ?",
    "wiki_activity_log": "DELETE FROM wiki_activity_log WHERE vault_id = ?",
    "wiki_compile_jobs": "DELETE FROM wiki_compile_jobs WHERE vault_id = ?",
    "kms_entries": "DELETE FROM kms_entries WHERE vault_id = ?",
    "kms_compile_jobs": "DELETE FROM kms_compile_jobs WHERE vault_id = ?",
    "document_reindex_jobs": "DELETE FROM document_reindex_jobs WHERE vault_id = ?",
    "canvas_artifacts": "DELETE FROM canvas_artifacts WHERE vault_id = ?",
}
_VAULT_SCOPED_CLEANUP_TABLES = tuple(_VAULT_SCOPED_CLEANUP_SQL)

_VAULT_WITH_COUNTS_SQL = """
    SELECT v.id, v.name, v.description, v.created_at, v.updated_at,
           (SELECT COUNT(*) FROM files f WHERE f.vault_id = v.id) as file_count,
           (SELECT COUNT(*) FROM memories m WHERE m.vault_id = v.id) as memory_count,
           (SELECT COUNT(*) FROM chat_sessions cs WHERE cs.vault_id = v.id) as session_count,
           v.org_id,
           v.visibility,
           v.enrichment_enabled,
           v.multimodal_provider_enabled,
           (SELECT COUNT(*) FROM files f
             WHERE f.vault_id = v.id AND f.status = 'indexed') as indexed_file_count,
           (SELECT COUNT(*) FROM memories m
             WHERE m.vault_id = v.id AND m.scope IS NOT 'personal') as vault_memory_count,
           (SELECT COUNT(*) FROM memories m
             WHERE m.vault_id = v.id AND m.scope = 'personal') as personal_memory_count
    FROM vaults v
"""


async def _fetch_vault_with_counts(
    conn: sqlite3.Connection, vault_id: int, user: Optional[dict] = None
) -> Optional[VaultResponse]:
    """Fetch a single vault with file/memory/session counts."""
    row = await to_thread_on_connection(conn,
        lambda: conn.execute(
            _VAULT_WITH_COUNTS_SQL + " WHERE v.id = ? GROUP BY v.id",
            (vault_id,),
        ).fetchone()
    )
    if not row:
        return None
    permission = (
        await get_effective_vault_permission(conn, user, vault_id)
        if user
        else None
    )
    return _row_to_vault_response(row, permission)


async def _count_all_vaults(conn: sqlite3.Connection) -> int:
    """Exact vault count for the admin list endpoint's truncation signal."""
    row = (
        await to_thread_on_connection(conn,
            lambda: conn.execute("SELECT COUNT(*) FROM vaults").fetchone()
        )
    )
    return row[0]


async def _fetch_all_vaults(
    conn: sqlite3.Connection, user: Optional[dict] = None
) -> List[VaultResponse]:
    """Fetch vaults with counts, ordered by creation date (capped at 1000 rows)."""
    rows = await to_thread_on_connection(conn,
        lambda: conn.execute(
            _VAULT_WITH_COUNTS_SQL + " GROUP BY v.id ORDER BY v.created_at ASC LIMIT 1000"
        ).fetchall()
    )
    permissions = (
        await get_effective_vault_permissions(conn, user, [row[0] for row in rows])
        if user
        else {}
    )
    vaults = []
    for row in rows:
        vaults.append(_row_to_vault_response(row, permissions.get(row[0])))
    return vaults


async def _accessible_vaults_with_total(
    conn: sqlite3.Connection, user: Optional[dict] = None
) -> tuple[List[VaultResponse], int, bool]:
    """Fetch only vaults the current user can act on, with an exact count.

    Builds a UNION query to get candidate vault IDs:
    - (a) vaults where user is directly a member
    - (b) vaults accessible via group membership
    - (c) public/org-visible vaults user belongs to
    - (d) all vaults for admin/superadmin users

    Then applies get_effective_vault_permissions on the reduced set; the
    authorized IDs drive BOTH the count and the fetched rows so ``total`` is
    the exact authorized count, never a pre-permission candidate count
    (issue #725 review). Returns ``(vaults, total, truncated)``.
    """
    if user is None:
        return [], 0, False

    user_id = user.get("id")
    user_role = user.get("role", "")

    # Only a missing id means "no principal on this connection": the
    # single-admin sentinel principal carries id 0 and must NOT be treated as
    # absent (issue #725, T1-21-K-03). A role without an id still gets no
    # membership-derived vaults, matching authz_policy's missing-id deny.
    if user_id is None:
        return [], 0, False

    # For admin/superadmin, fetch all vaults (no filtering needed); total is
    # the exact vault count for the truncation signal.
    if user_role in ("admin", "superadmin"):
        vaults = await _fetch_all_vaults(conn, user)
        total = await _count_all_vaults(conn)
        return vaults, total, len(vaults) < total

    # Build UNION query for candidate vault IDs
    # (a) vaults where user is directly a member
    # (b) vaults accessible via group membership
    # (c) public/org-visible vaults user belongs to
    # (d) all vaults for superadmin (already handled above)

    union_query = """
        SELECT DISTINCT v.id FROM vaults v
        WHERE v.id IN (
            SELECT vm.vault_id FROM vault_members vm WHERE vm.user_id = ?
            UNION
            SELECT vga.vault_id FROM vault_group_access vga
            JOIN group_members gm ON vga.group_id = gm.group_id
            JOIN groups g ON g.id = gm.group_id
            WHERE gm.user_id = ?
              AND EXISTS (
                  SELECT 1 FROM org_members om
                  WHERE om.org_id = g.org_id AND om.user_id = ?
              )
            UNION
            SELECT v.id FROM vaults v WHERE v.visibility = 'public' AND v.org_id IS NULL
            UNION
            SELECT v.id FROM vaults v WHERE v.visibility = 'public' AND v.org_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM org_members om WHERE om.org_id = v.org_id AND om.user_id = ?
            )
            UNION
            SELECT v.id FROM vaults v WHERE v.visibility = 'org' AND v.org_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM org_members om WHERE om.org_id = v.org_id AND om.user_id = ?
            )
        )
    """

    rows = await to_thread_on_connection(conn,
        lambda: conn.execute(union_query, (user_id, user_id, user_id, user_id, user_id)).fetchall()
    )

    # Extract vault IDs from rows
    vault_ids = [row[0] for row in rows]

    if not vault_ids:
        return [], 0, False

    # Resolve permissions for the candidate set, then keep ONLY the authorized
    # IDs: the same authorized set drives the count and the fetched rows.
    permissions = await get_effective_vault_permissions(conn, user, vault_ids)
    authorized_ids = [vid for vid in vault_ids if permissions.get(vid) is not None]
    if not authorized_ids:
        return [], 0, False
    total = len(authorized_ids)

    # Fetch full vault records with counts
    placeholders = ",".join("?" for _ in authorized_ids)
    full_query = _VAULT_WITH_COUNTS_SQL + f"""
        WHERE v.id IN ({placeholders})
        GROUP BY v.id
        ORDER BY v.created_at ASC
        LIMIT 1000
    """

    full_rows = await to_thread_on_connection(conn,
        lambda: conn.execute(full_query, tuple(authorized_ids)).fetchall()
    )

    # Build vault responses, filtering out any that resolved to None permission
    # (safety net against TOCTOU between resolution and fetch)
    vaults = []
    for row in full_rows:
        v = _row_to_vault_response(row, permissions.get(row[0]))
        if v.current_user_permission is not None:
            vaults.append(v)

    return vaults, total, len(full_rows) < total


async def _fetch_accessible_vaults(
    conn: sqlite3.Connection, user: Optional[dict] = None
) -> List[VaultResponse]:
    """List-only view of _accessible_vaults_with_total (existing callers/tests)."""
    vaults, _total, _truncated = await _accessible_vaults_with_total(conn, user)
    return vaults


@router.get("/vaults/", response_model=VaultListResponse, include_in_schema=False)
@router.get("/vaults", response_model=VaultListResponse)
async def list_vaults(
    user: dict = Depends(require_role("admin")),
    conn: sqlite3.Connection = Depends(get_db),
):
    """List all vaults with document/memory/session counts and permission info. Admin/superadmin only. Regular users should use the /vaults/accessible endpoint."""
    vaults = await _fetch_all_vaults(conn, user)
    total = await _count_all_vaults(conn)

    return VaultListResponse(
        vaults=vaults, total=total, truncated=len(vaults) < total
    )


@router.get("/vaults/accessible", response_model=VaultListResponse)
async def list_accessible_vaults(
    user: dict = Depends(get_current_active_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Return vaults the current user has access to.

    Results are capped at 1000 vaults; ``total``/``truncated`` in the response
    body signal the cap instead of dropping rows silently.
    """
    vaults, total, truncated = await _accessible_vaults_with_total(conn, user)
    return VaultListResponse(vaults=vaults, total=total, truncated=truncated)


@router.get("/vaults/{vault_id}", response_model=VaultResponse)
async def get_vault(
    vault_id: int,
    user: dict = Depends(get_current_active_user),
    conn: sqlite3.Connection = Depends(get_db),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Get a single vault with counts."""
    vault = await _fetch_vault_with_counts(conn, vault_id, user)
    if vault is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    if not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")

    return vault


@router.post("/vaults/", response_model=VaultResponse, status_code=201, include_in_schema=False)
@router.post("/vaults", response_model=VaultResponse, status_code=201)
@limiter.limit(settings.vault_create_rate_limit)
async def create_vault(
    request: Request,
    body: VaultCreateRequest,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Create a new vault.

    Creates a new vault with the given name, description, and organization.
    org_id is required unless the caller belongs to exactly one organization
    (in which case it is inferred). Superadmins may pass any org_id.
    Returns 400 if visibility is 'org' without an organization.
    Returns 409 if a vault with the same name already exists.
    """
    # Resolve org_id: explicit > inferred > error
    target_org_id = body.org_id
    if target_org_id is None:
        # Try to infer from caller's org memberships
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            "SELECT org_id FROM org_members WHERE user_id = ? ORDER BY org_id LIMIT 2",
            (user["id"],),
        )
        rows = await to_thread_on_connection(conn, cursor.fetchall)
        if len(rows) == 1:
            target_org_id = rows[0][0]
        elif len(rows) > 1:
            raise HTTPException(
                status_code=400,
                detail="User belongs to multiple organizations. Please provide org_id explicitly.",
            )
        # If user has no org, target_org_id remains None (global vault)

    # If org_id provided or inferred, validate it exists and caller is a member
    if target_org_id is not None:
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            "SELECT id FROM organizations WHERE id = ?",
            (target_org_id,),
        )
        if not await to_thread_on_connection(conn, cursor.fetchone):
            raise HTTPException(
                status_code=400,
                detail=f"Organization {target_org_id} not found",
            )
        # Non-superadmins may only create vaults in organizations they belong to
        if user.get("role") != "superadmin":
            cursor = await to_thread_on_connection(conn,
                conn.execute,
                "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
                (target_org_id, user["id"]),
            )
            if not await to_thread_on_connection(conn, cursor.fetchone):
                raise HTTPException(
                    status_code=403,
                    detail="You are not a member of that organization",
                )

    # Org-visibility coherence (issue #1003): a caller with no organization
    # must not mint an org-less org-visible vault — no access-query branch
    # can ever match that row, so the vault would be silently unreadable.
    _ensure_org_visibility_coherence(body.visibility, target_org_id)

    # The name "Default" is reserved: the startup migration and the orphan
    # backfill resolve the system default vault BY NAME (issue #725,
    # S03-SK2-02), so a caller-created or renamed-in "Default" vault would be
    # adopted for every new user and then become unrenamable/undeletable via
    # the guards below (review round: sticky-squat closure).
    if body.name == "Default":
        raise HTTPException(
            status_code=409,
            detail=(
                "The name 'Default' is reserved for the system default vault"
            ),
        )

    # Begin explicit transaction for atomic vault + membership creation
    try:
        await to_thread_on_connection(conn, conn.execute, "BEGIN")
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            "INSERT INTO vaults (name, description, org_id, visibility, owner_id) VALUES (?, ?, ?, ?, ?)",
            (body.name, body.description, target_org_id, body.visibility, user["id"]),
        )
        vault_id = cursor.lastrowid
    except sqlite3.IntegrityError:
        try:
            await to_thread_on_connection(conn, conn.rollback)
        except Exception:
            pass
        raise HTTPException(
            status_code=409, detail=f"Vault with name '{body.name}' already exists"
        )
    except Exception:
        try:
            await to_thread_on_connection(conn, conn.rollback)
        except Exception:
            pass
        # Server-side cause must survive: attach it at ERROR before the fixed
        # 500 (issue #725, T1-21-K-13). Static message only — no vault names at
        # default level (C15 family, #982).
        logger.exception("Failed to create vault")
        raise HTTPException(status_code=500, detail="Failed to create vault")

    if vault_id is None or vault_id <= 0:
        try:
            await to_thread_on_connection(conn, conn.rollback)
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="Failed to create vault")

    # The single-admin sentinel principal has id 0 and no users row: the FK on
    # vault_members.user_id would reject its membership insert. Skip ONLY the
    # membership insert — the vault INSERT itself is always committed below
    # (issue #725, T1-21-K-04); the sentinel's full access flows from its
    # superadmin role, not from a membership row.
    if user.get("id") != 0:
        try:
            await to_thread_on_connection(conn,
                conn.execute,
                # granted_by records the creating caller, identical to the
                # grant route in vault_members.py — the vault-creation writer is
                # the same provenance class (issue #721 sweep, C14 sibling).
                "INSERT INTO vault_members (vault_id, user_id, permission, granted_by) VALUES (?, ?, ?, ?)",
                (vault_id, user["id"], "admin", user["id"]),
            )
        except Exception as e:
            try:
                await to_thread_on_connection(conn, conn.rollback)
            except Exception:
                pass
            logger.error(
                "Error creating vault or assigning membership: %s",
                e,
            )
            raise HTTPException(status_code=500, detail="Failed to create vault or assign membership")

    # Success path: always commit the vault transaction (issue #725 review —
    # skipping this commit would leave the vault invisible to other
    # connections).
    try:
        await to_thread_on_connection(conn, conn.commit)
    except Exception:
        logger.exception("Failed to commit vault creation")
        try:
            await to_thread_on_connection(conn, conn.rollback)
        except Exception as rollback_error:
            # Logged, never swallowed silently (a bare except-pass here would
            # add a new B110 to the SAST baseline — review finding, 4.5 R1).
            logger.warning(
                "Rollback after failed vault-creation commit also failed: %s",
                rollback_error,
            )
        raise HTTPException(status_code=500, detail="Failed to create vault")

    vault = await _fetch_vault_with_counts(conn, vault_id, user)
    if vault is None:
        # Post-commit re-read guard: a vault row that just committed but cannot
        # be re-read must not leak an untyped 500 (issue #725 census, C14 class).
        logger.error("Created vault %s could not be re-read", vault_id)
        raise HTTPException(status_code=500, detail="Failed to create vault")
    return vault


@router.put("/vaults/{vault_id}", response_model=VaultResponse)
async def update_vault(
    vault_id: int,
    request: VaultUpdateRequest,
    http_request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_vault_permission("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Update vault name/description.

    Updates the name and/or description of the vault with the given id.
    Returns 404 if not found.
    Returns 409 if new name conflicts with an existing vault.
    Returns 400 on org-adoption refusals: visibility 'org' without an
    organization (coherence), target org not found, org-to-org reassignment,
    or a foreign-org group-grant conflict.
    Returns 403 if a non-superadmin caller adopts an organization they are
    not a member of.
    """
    # Check if vault exists. Row order: id, name, visibility, org_id — org_id
    # is appended last so the name/visibility indices the guards below use
    # are unchanged.
    row = await to_thread_on_connection(conn,
        lambda: conn.execute(
            "SELECT id, name, visibility, org_id FROM vaults WHERE id = ?", (vault_id,)
        ).fetchone()
    )

    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    current_visibility = row[2]
    current_org_id = row[3]

    # The system default vault is resolved BY NAME across the startup
    # migration and new-user/orphan assignment (deps.
    # assign_user_to_default_vault). Renaming it away would leave that
    # resolver minting a second "Default" vault, so the rename is refused
    # (issue #725, S03-SK2-02). Same-name PUTs and description/visibility-only
    # edits stay allowed.
    if (
        row[1] == "Default"
        and request.name is not None
        and request.name != "Default"
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "The default vault cannot be renamed: new users and the orphan "
                "backfill are assigned to it by name. Rename another vault or "
                "create a new vault instead."
            ),
        )

    # Symmetric guard (review round, sticky-squat closure): renaming a second
    # vault INTO the reserved name would hand the name-keyed resolver slot to
    # a caller-chosen vault, which the delete/rename guards would then freeze.
    if (
        row[1] != "Default"
        and request.name is not None
        and request.name == "Default"
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "The name 'Default' is reserved for the system default vault"
            ),
        )

    # Build update query dynamically based on provided fields
    update_fields = []
    params = []

    if request.name is not None:
        update_fields.append("name = ?")
        params.append(request.name)
    if request.description is not None:
        update_fields.append("description = ?")
        params.append(request.description)
    if request.visibility is not None:
        update_fields.append("visibility = ?")
        params.append(request.visibility)

    adoption_requested = request.org_id is not None

    if not update_fields and not adoption_requested:
        # No fields to update, just fetch and return current record
        vault = await _fetch_vault_with_counts(conn, vault_id, user)
        if vault is None:
            raise HTTPException(
                status_code=404, detail=f"Vault with id {vault_id} not found"
            )
        return vault

    adoption_applied = False
    # In-transaction snapshot of the vault's live (visibility, org_id),
    # captured inside _apply_vault_update (F-005): the outer read above is
    # advisory only (404 check, Default-name guards, old-name rename), so a
    # write committed by another connection between that read and this
    # transaction must not feed the coherence check or the audit metadata a
    # stale snapshot. Pre-initialized from the outer read purely for typing;
    # the txn re-read below always overwrites both on every executed path.
    txn_current_org_id = current_org_id
    txn_current_visibility = current_visibility

    def _apply_vault_update() -> None:
        nonlocal adoption_applied, txn_current_org_id, txn_current_visibility
        # One BEGIN IMMEDIATE over adoption validation and the UPDATE: the
        # adoption branch re-reads the current org inside the transaction so a
        # concurrent grant write (or racing adoption) cannot interleave between
        # the validation and the write (issue #1003). HTTPExceptions roll back
        # through transaction_context; only the duplicate-name IntegrityError
        # translation stays outside.
        with transaction_context(conn):
            fields = list(update_fields)
            bind = list(params)

            # Unconditional in-transaction re-read (F-005): both the
            # org-visibility coherence check and the post-commit audit
            # metadata below must describe the row THIS transaction sees, not
            # the possibly stale outer read.
            txn_row = conn.execute(
                "SELECT visibility, org_id FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()
            if txn_row is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Vault with id {vault_id} not found",
                )
            txn_current_visibility = txn_row[0]
            txn_current_org_id = txn_row[1]

            if adoption_requested:
                # Organization adoption (issue #1003): permission composed
                # with the create flow — the target org must exist and a
                # non-superadmin caller must belong to it. NULL -> org only;
                # an already-adopted vault cannot be reassigned.
                if not conn.execute(
                    "SELECT 1 FROM organizations WHERE id = ?", (request.org_id,)
                ).fetchone():
                    raise HTTPException(
                        status_code=400,
                        detail=f"Organization {request.org_id} not found",
                    )
                if user.get("role") != "superadmin":
                    if not conn.execute(
                        "SELECT 1 FROM org_members WHERE org_id = ? AND user_id = ?",
                        (request.org_id, user["id"]),
                    ).fetchone():
                        raise HTTPException(
                            status_code=403,
                            detail="You are not a member of that organization",
                        )
                if txn_current_org_id == request.org_id:
                    # Same value: no-op, nothing to adopt.
                    pass
                else:
                    if txn_current_org_id is not None:
                        raise HTTPException(
                            status_code=400,
                            detail="reassigning an organization is not supported",
                        )
                    # Foreign-grant conflict: a grant whose group sits in a
                    # different org than the adoption target is unreproducible
                    # through the grant writers (they enforce the same-org
                    # invariant on org'd vaults); silently preserving it would
                    # violate that invariant, so adoption leaves the vault
                    # unchanged and names the offending groups.
                    conflict_rows = conn.execute(
                        """
                        SELECT vga.group_id FROM vault_group_access vga
                        JOIN groups g ON g.id = vga.group_id
                        WHERE vga.vault_id = ? AND g.org_id != ?
                        """,
                        (vault_id, request.org_id),
                    ).fetchall()
                    if conflict_rows:
                        conflict_group_ids = sorted({r[0] for r in conflict_rows})
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                "Vault has group access grants from another"
                                f" organization (group ids {conflict_group_ids});"
                                " revoke them before adopting an organization"
                            ),
                        )
                    fields.append("org_id = ?")
                    bind.append(request.org_id)
                    adoption_applied = True

            if not fields:
                # Same-org adoption with no other fields: nothing to write.
                return

            # Org-visibility coherence (issue #1003): the effective org is
            # the adopted org when this request adopts one (post-validation),
            # else the vault's in-transaction current org — visibility 'org'
            # on an org-less vault matches no access-query branch and would
            # silently lock the vault (F-005: never the stale outer read).
            effective_org_id = (
                request.org_id if adoption_requested else txn_current_org_id
            )
            _ensure_org_visibility_coherence(request.visibility, effective_org_id)

            sql = f"""
                UPDATE vaults
                SET {", ".join(fields)}, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """
            conn.execute(sql, [*bind, vault_id])

    # Issue #1068: the _apply_vault_update helper's transaction_context
    # commit and BOTH conditional audit tails form ONE drained unit — a
    # cancellation delivered exactly at the commit await (after the commit
    # work completed) is absorbed until every tail this request owes
    # (vault.org_id_updated gated on adoption_applied AND
    # vault.visibility_updated gated on the request carrying a visibility)
    # is written, then re-raised. The IntegrityError translation stays
    # verbatim INSIDE the unit.
    async def _unit() -> None:
        try:
            await to_thread_on_connection(conn, _apply_vault_update)
        except sqlite3.IntegrityError:
            raise HTTPException(
                status_code=409, detail=f"Vault with name '{request.name}' already exists"
            )

        if adoption_applied:
            # Access-CHANGE event, recorded after the adoption transaction commits
            # (the helper commits itself). Not labeled widening: for a public
            # org-less vault, adoption NARROWS global reads to the org's members.
            # old_org_id/old_visibility carry the pre-change values from the
            # IN-TRANSACTION re-read (F-005), and new_visibility records the
            # visibility this same request persisted (request.visibility when
            # set, else the in-txn pre-adoption value) — the same metadata
            # convention as vault.visibility_updated (issue #1003, ML-P-1).
            await drain_audit(safe_record_security_event(
                conn,
                event_type="vault.org_id_updated",
                actor=user,
                request=http_request,
                metadata={
                    "vault_id": vault_id,
                    "old_org_id": txn_current_org_id,
                    "new_org_id": request.org_id,
                    "old_visibility": txn_current_visibility,
                    "new_visibility": (
                        request.visibility
                        if request.visibility is not None
                        else txn_current_visibility
                    ),
                },
            ))

        if request.visibility is not None:
            # Visibility-carrying updates are security-relevant events (issue
            # #722 AC1): visibility widens or narrows who can read the vault.
            # Recorded after the commit via the standard tamper-evident helper;
            # the metadata carries old and new values even when equal. The old
            # value is the in-transaction re-read (F-005) — identical to the
            # outer read except under a concurrent visibility flip, where the
            # transactional value is the authoritative pre-image of THIS update.
            await drain_audit(safe_record_security_event(
                conn,
                event_type="vault.visibility_updated",
                actor=user,
                request=http_request,
                metadata={
                    "vault_id": vault_id,
                    "old_visibility": txn_current_visibility,
                    "new_visibility": request.visibility,
                },
            ))

    await drained_unit(_unit())

    # Rename vault folder if name changed
    if request.name is not None:
        try:
            from app.services.upload_path import _rename_vault_folder

            old_name = row[1]  # Original vault name from line 194
            new_name = request.name
            if old_name != new_name:
                await asyncio.to_thread(_rename_vault_folder, vault_id, old_name, new_name)
        except (OSError, shutil.Error) as e:
            # Log but don't fail the rename - folder rename is not critical
            logging.getLogger(__name__).warning(f"Failed to rename vault folder: {e}")

    # Fetch updated record
    vault = await _fetch_vault_with_counts(conn, vault_id, user)

    # Race condition fix: check if vault is None after fetch
    if vault is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    return vault


def _log_vault_dir_rmtree_error(func, path, exc_info):  # noqa: ANN001
    """Log, never raise, per-child failures of deleted-vault directory removal.

    Passing this as ``shutil.rmtree(onerror=...)`` keeps the cleanup
    best-effort (one locked file must not abort the sweep) while making every
    leftover visible in the log instead of silently swallowed.
    """
    logger.warning(
        "Failed to remove %s during deleted-vault directory cleanup: %s",
        path,
        exc_info[1],
    )


async def _drained_vault_recovery(
    conn: sqlite3.Connection,
    vault_id: int,
    restore,  # callable(draft_purge_plan); the caller binds the purge-restoration function
    draft_purge_plan,  # None allowed: rollback only
) -> None:
    """Drain delete_vault's rollback(+restore) recovery unit through
    cancellations (issue #1043 residual 2).

    Outcome contract:

    - Unit completed and a caller cancellation was absorbed: the restore
      finished, then ``asyncio.CancelledError`` is RAISED HERE — the route
      task ends cancelled with the tombstoned bytes back at their live
      paths (the frozen test_vault_delete_restore_drain legs assert exactly
      this).
    - Unit's own error (rollback/restore infrastructure failure): logged
      with the returned exception's traceback, then fall through: today's
      arms treat a restore failure as log-and-continue while the ORIGINAL
      arm exception keeps propagating — preserved.
    - Child task itself cancelled (loop teardown): logged as unrecoverable;
      fall through so the original arm exception propagates.
    - Both absorbed-cancel and unit-error: log the error first, then raise
      ``CancelledError`` — a delivered cancellation never vanishes.
    """
    async def _unit() -> None:
        await to_thread_on_connection(conn, lambda: conn.rollback())
        if draft_purge_plan is not None:
            try:
                await asyncio.to_thread(restore, draft_purge_plan)
            except Exception as restore_exc:
                logger.error(
                    "draft_room_vault_purge_restore_failed vault_id=%s reason=%s",
                    vault_id,
                    type(restore_exc).__name__,
                )

    cancelled, error = await drain_await(asyncio.ensure_future(_unit()))
    if error is not None:
        if isinstance(error, asyncio.CancelledError):
            logger.warning(
                "vault_recovery_unit_cancelled vault_id=%s restore_not_guaranteed",
                vault_id,
            )
        else:
            logger.error(
                "vault_recovery_unit_failed vault_id=%s", vault_id, exc_info=error
            )
    if cancelled:
        raise asyncio.CancelledError


@router.delete("/vaults/{vault_id}")
async def delete_vault(
    vault_id: int,
    http_request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    vector_store: VectorStore = Depends(get_vector_store),
    user: dict = Depends(require_vault_permission("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Delete vault with cascade cleanup.

    Deletes the vault and all associated data:
    - All files in the vault (and their chunks in vector store)
    - All chat sessions and messages (via cascade)
    - All wiki and KMS content and job rows scoped to the vault (the
      vault-scoped tables without an FK to vaults; see
      _VAULT_SCOPED_CLEANUP_TABLES), and pending unified lease jobs
    - Vector chunks for this vault (with durable vector_delete_pending
      tombstones written in the same transaction, before COMMIT, so a
      post-commit crash or cancellation can always re-drive the cleanup)
    - Memories (issue #1168, maintainer decision 2026-11-18): memories
      scoped to this vault — including migrated vault memories — are
      deleted; personal memories carrying this vault_id are preserved and
      detached (vault_id set to NULL, still personal to their author);
      global and other-vault memories are untouched. The predicates match
      VaultResponse.vault_memory_count / personal_memory_count exactly.

    Returns 404 if not found.
    """
    # Check if vault exists
    row = await to_thread_on_connection(conn,
        lambda: conn.execute("SELECT id, name FROM vaults WHERE id = ?", (vault_id,)).fetchone()
    )

    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    vault_name = row[1]

    # Deleting the name-keyed default vault would make the very next resolver
    # call (registration, user creation, orphan backfill) mint a fresh
    # "Default" vault. Refused before ANY cleanup side effects run (issue
    # #725, S03-SK2-02 — same identity protection as the rename guard).
    if vault_name == "Default":
        raise HTTPException(
            status_code=409,
            detail=(
                "The default vault cannot be deleted: new users and the orphan "
                "backfill are assigned to it by name. Remove its contents or "
                "archive it instead."
            ),
        )

    # Prepare the Draft Room purge before the row deletion below: drafts.vault_id
    # cascades on vault delete (ON DELETE CASCADE), losing the rows that name
    # the files to remove. `prepare_purge_for_vault` only tombstones input
    # files on disk — it touches no draft rows and opens no transaction of its
    # own, so it cannot nest inside (or conflict with) the BEGIN IMMEDIATE
    # below. The tombstones are only permanently discarded after that
    # transaction COMMITS (via commit_purge); if it rolls back instead, they
    # are restored (via restore_purge) so the vault's drafts keep their bytes.
    # Not gated on draft_room_enabled (SPEC 9.2) — cleanup must run even if
    # disabled.
    draft_deletion = DraftDeletionService(
        DraftInputStorage(settings.data_dir / "draft-room")
    )
    draft_purge_plan = None
    try:
        draft_store = DraftStore(conn)
        draft_purge_plan = await to_thread_on_connection(conn,
            draft_deletion.prepare_purge_for_vault, draft_store, vault_id
        )
        logger.info(
            "draft_room_vault_purge_prepared vault_id=%s draft_count=%s",
            vault_id,
            len(draft_purge_plan.draft_owner_pairs),
        )
    except (sqlite3.Error, OSError, RuntimeError, DraftInputStorageError) as e:
        # Never block the vault delete, matching the vector-store precedent.
        # DraftInputStorageError is listed explicitly: it derives from Exception,
        # not OSError, so a tombstone/resolve failure would otherwise escape this
        # handler and 500 the delete -- the opposite of what this block promises.
        logger.warning(
            "draft_room_vault_purge_prepare_failed vault_id=%s reason=%s",
            vault_id,
            type(e).__name__,
        )

    # W21 (C19 / RC-17): the vault's file ids, collected inside the
    # transaction below so a post-commit vector-store failure can record
    # per-file `vector_delete_pending` tombstones for the sweep. The stored
    # paths are collected alongside them for the post-commit disk GC (issue
    # #692 / T1-21-S-04): after `DELETE FROM files` the paths are
    # unrecoverable, and the uploaded bytes they name must not outlive the
    # vault the way single-document delete already prevents.
    vault_file_ids: List[int] = []
    vault_file_paths: List[str] = []
    # Initialized here so the recovery arms can honor an absorbed
    # cancellation even when they are entered by a failure BEFORE the commit
    # line (mid-transaction cleanup failures never reach drained_commit).
    # Review PRR-004: without the arm-level checks, a commit failure racing
    # an absorbed cancellation exits through an arm's 500/re-raise and the
    # delivered CancelledError vanishes.
    commit_cancelled = False

    try:
        # Start transaction. BEGIN IMMEDIATE acquires the write lock up front
        # so a concurrent deletion/mutation of the same vault cannot interleave
        # between our reads and writes (avoids SQLITE_BUSY mid-cascade).
        await to_thread_on_connection(conn, conn.execute, "BEGIN IMMEDIATE")

        # Collect the vault's file ids and stored paths BEFORE deleting their
        # rows: they are needed for the post-commit vector reconciliation and
        # disk GC below, and after `DELETE FROM files` they are unrecoverable.
        file_id_rows = await to_thread_on_connection(conn,
            lambda: conn.execute(
                "SELECT id, file_path FROM files WHERE vault_id = ?", (vault_id,)
            ).fetchall()
        )
        vault_file_ids = [int(row[0]) for row in file_id_rows]
        vault_file_paths = [str(row[1]) for row in file_id_rows if row[1]]

        # Issue #723 (T1-21-S2-02): record one durable vector_delete_pending
        # tombstone per file INSIDE this transaction, before COMMIT — the
        # documents.py single-delete pattern extended to vault deletion. The
        # tombstones make the post-commit vector reconciliation re-driveable
        # across a crash or a BaseException (asyncio.CancelledError escapes
        # `except Exception`); they roll back with everything else if the
        # transaction fails, and are removed again once delete_by_vault
        # succeeds below.
        if vault_file_ids:
            await to_thread_on_connection(conn,
                lambda: conn.executemany(
                    "INSERT INTO vector_delete_pending (file_id, vault_id) "
                    "VALUES (?, ?)",
                    [(fid, vault_id) for fid in vault_file_ids],
                )
            )

        # W21 (C19): vector chunks are NOT deleted here. The relational
        # deletion is committed first (durable intent) and the vector store
        # is reconciled AFTER the commit — a pre-commit SQL failure rolls
        # back with BOTH stores intact, and a vector failure after commit is
        # tombstoned for the hourly sweep + startup
        # retry_pending_vector_deletes instead of being swallowed.

        # Memory fate (issue #1168 AC4, maintainer decision 2026-11-18;
        # supersedes the PR #1013 reassign-to-global policy): DELETE the
        # memories scoped to this vault (a legacy NULL scope with this
        # vault_id is a migrated vault memory and goes with them); PRESERVE
        # personal memories, detaching them from the vault. Same transaction
        # as every other cleanup, so a rollback restores both sets. FTS rows
        # follow through the memories_fts triggers; the vault's wiki claims
        # (the only memory-sourced derived rows) are deleted below.
        await to_thread_on_connection(conn,
            conn.execute,
            "DELETE FROM memories WHERE vault_id = ? AND scope IS NOT 'personal'",
            (vault_id,),
        )
        await to_thread_on_connection(conn,
            conn.execute,
            "UPDATE memories SET vault_id = NULL "
            "WHERE vault_id = ? AND scope = 'personal'",
            (vault_id,),
        )

        # Delete chat_sessions (chat_messages will cascade)
        await to_thread_on_connection(conn,
            conn.execute, "DELETE FROM chat_sessions WHERE vault_id = ?", (vault_id,)
        )

        # Tombstone every binary asset path within the vault, in the same
        # transaction, BEFORE deleting the files rows. The collect query reads
        # `document_assets` joined to `files`; deleting files first would cascade
        # the asset rows away and the sweep would never learn about these bytes
        # (issue #460, final-critic finding 1).
        from app.services import artifact_store as _artifact_store

        vault_assets = await to_thread_on_connection(conn,
            _artifact_store.devault_asset_rel_paths, conn, vault_id
        )
        if vault_assets:
            _artifact_store.enqueue_asset_cleanup(
                conn,
                file_id=0,
                vault_id=vault_id,
                rel_paths=vault_assets,
                generation_hash=None,
            )

        # Advisory near-duplicate groupings are vault-scoped; clear them with
        # the files rows so a reused files.id rowid cannot inherit a stale
        # group from a deleted file.
        await to_thread_on_connection(conn,
            conn.execute,
            "DELETE FROM document_near_dups WHERE vault_id = ?",
            (vault_id,),
        )

        # Issue #723 (T1-21-S-03 / T1-21-S-07): every vault-scoped table with
        # no FK to vaults keeps rows past the vault delete unless they are
        # removed here, in the same transaction. The NULL-vault rows some of
        # them carry (e.g. global reindex jobs) are never matched by this
        # predicate and survive by design.
        for cleanup_sql in _VAULT_SCOPED_CLEANUP_SQL.values():
            await to_thread_on_connection(conn, conn.execute, cleanup_sql, (vault_id,))

        # Issue #723 (T1-21-S-07): cancel the vault's pending/running jobs on
        # the shared unified lease table. The legacy job tables were fully
        # deleted above; the unified `jobs` table is shared across queues and
        # vaults, so its rows are cancelled instead — the same
        # status/completed_at pair and json_valid-guarded vault match the
        # KmsStore lease cancel uses. A fenced worker write on a cancelled
        # row then fails on status by design (issue #559). Skipped when the
        # lease table was never created (lease mode never used).
        has_jobs_table = await to_thread_on_connection(conn,
            lambda: conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
            ).fetchone()
        )
        if has_jobs_table:
            await to_thread_on_connection(conn,
                conn.execute,
                """
                UPDATE jobs SET status = 'cancelled', completed_at = ?
                WHERE queue IN ('wiki', 'kms', 'reindex')
                  AND CASE WHEN json_valid(payload_json)
                       THEN CAST(json_extract(payload_json, '$.vault_id') AS INTEGER)
                       ELSE NULL END = ?
                  AND status IN ('pending', 'running')
                """,
                (datetime.now(timezone.utc).isoformat(), vault_id),
            )

        # Delete files
        await to_thread_on_connection(conn,
            conn.execute, "DELETE FROM files WHERE vault_id = ?", (vault_id,)
        )

        # Draft Room evidence freshness (SPEC section 12.6, issue #516
        # DRAFT-001): every purged document invalidates the evidence rows
        # citing it — the same hook, in this same transaction, that the
        # single-document delete path uses. Best effort: the hook is wrapped
        # so it cannot raise into the purge.
        from app.services.draft_evidence_freshness import on_document_changed

        for purged_file_id in vault_file_ids:
            await to_thread_on_connection(conn,
                on_document_changed,
                conn,
                file_id=purged_file_id,
                new_content_sha256=None,
            )

        # Delete the vault itself. drafts.vault_id carries ON DELETE CASCADE
        # to vaults(id) (see app/models/database.py _DRAFT_ROOM_CORE_DDL), and
        # draft_inputs/draft_jobs/draft_revisions/draft_events all cascade
        # from drafts in turn — so this one statement also removes every
        # draft row purged above with no separate DELETE FROM drafts needed.
        # The rowcount gates the audit event below: a concurrent delete that
        # won the race must not double-record vault.deleted (review F-031a).
        def _delete_vault_row() -> int:
            return conn.execute(
                "DELETE FROM vaults WHERE id = ?", (vault_id,)
            ).rowcount

        deleted_vault_rows = await to_thread_on_connection(conn, _delete_vault_row)

        # Commit transaction (durable deletion intent). Issue #1043 residual
        # 3: the bare commit await was an un-drained boundary — a
        # cancellation landing exactly there (after the commit work
        # completed) unwound the handler before the mandatory audit tail
        # below existed. drained_commit never re-raises: a commit FAILURE is
        # re-raised manually so the recovery arms still run, and an absorbed
        # cancellation is deferred until after the mandatory tail.
        commit_cancelled, commit_error = await drained_commit(conn)
        if commit_error is not None:
            raise commit_error
    except HTTPException:
        from app.services.shutdown_gate import critical_shutdown_work

        async with critical_shutdown_work("vault-rollback-restore"):
            await _drained_vault_recovery(
                conn, vault_id, draft_deletion.restore_purge, draft_purge_plan
            )
        if commit_cancelled:
            # Review PRR-004: an absorbed cancellation wins even when the
            # arm was entered by a failure — the mandatory recovery above
            # has completed, so the delivered CancelledError surfaces now.
            raise asyncio.CancelledError
        raise
    except (sqlite3.Error, OSError, RuntimeError):
        from app.services.shutdown_gate import critical_shutdown_work

        async with critical_shutdown_work("vault-rollback-restore"):
            await _drained_vault_recovery(
                conn, vault_id, draft_deletion.restore_purge, draft_purge_plan
            )
        if commit_cancelled:
            raise asyncio.CancelledError
        logger.exception("Error deleting vault %d", vault_id)
        raise HTTPException(status_code=500, detail="Failed to delete vault")
    except BaseException:
        # Issue #723 (T1-21-S2-04): a BaseException (asyncio.CancelledError,
        # KeyboardInterrupt, an exception type outside the two handlers above)
        # must never strand the tombstoned Draft Room bytes while the rows
        # survive. Gating on conn.in_transaction is race-free: before COMMIT
        # the transaction is open (rollback + restore); after COMMIT it is
        # closed, and restoring bytes that belong to already-deleted drafts
        # would be wrong — those tombstones stay in .trash and are discarded
        # by the startup reconcile. The gate is evaluated BEFORE the drained
        # unit starts, so the unit itself never runs post-commit.
        if conn.in_transaction:
            from app.services.shutdown_gate import critical_shutdown_work

            async with critical_shutdown_work("vault-rollback-restore"):
                await _drained_vault_recovery(
                    conn, vault_id, draft_deletion.restore_purge, draft_purge_plan
                )
        if commit_cancelled:
            raise asyncio.CancelledError
        raise

    # Security-relevant event recorded after the relational delete committed
    # (issue #722 AC1) — the same record-after-real-mutation ordering the
    # Draft Room deletions use, so the row only ever reflects a durable
    # deletion. Gated on the DELETE's own rowcount so a concurrent delete
    # that already removed the row records nothing (review F-031a).
    if deleted_vault_rows > 0:
        # Recovery-critical (#854/#799 shutdown gate): the post-commit audit
        # tail is a durable write that absorbs cancellation through the
        # shared drain. It sits on the REQUEST path, so it can outlive the
        # request (a client disconnect cancels the await, the shielded task
        # keeps writing) — the bounded tail exit must not fire while it is
        # live.
        from app.services.shutdown_gate import critical_shutdown_work

        async with critical_shutdown_work("vault-committed-audit"):
            await drain_audit(safe_record_security_event(
                conn,
                event_type="vault.deleted",
                actor=user,
                request=http_request,
                metadata={"vault_id": vault_id, "name": vault_name},
            ))
    if commit_cancelled:
        # The cancellation absorbed at the commit await wins only now, after
        # the mandatory audit tail — before the best-effort vector
        # reconciliation below (tombstoned and swept on failure by design).
        raise asyncio.CancelledError

    # -- Post-commit vector reconciliation (W21 / C19). -------------------
    # The relational delete is durable now; destroy the vault's vectors. On
    # failure, record one `vector_delete_pending` tombstone per collected
    # file (the same insert shape the document-delete path uses) so the
    # hourly sweep and startup retry_pending_vector_deletes reconcile the
    # orphaned chunks. This can never roll back the committed rows.
    try:
        deleted_chunks = await vector_store.delete_by_vault(str(vault_id))
        logger.info(
            "Deleted %d chunks from vector store for vault_id %s",
            deleted_chunks,
            vault_id,
        )
        # Issue #723 (T1-21-S2-02): the intent recorded before COMMIT is now
        # fulfilled — drop those tombstone rows again so the pending table
        # only ever holds unfulfilled intents for the sweep. A crash between
        # the vector delete and this cleanup leaves a stale row the sweep
        # re-drives as a no-op.
        if vault_file_ids:

            def _clear_vector_delete_tombstones() -> None:
                conn.execute(
                    "DELETE FROM vector_delete_pending WHERE vault_id = ? "
                    "AND file_id IN (SELECT value FROM json_each(?))",
                    (vault_id, json.dumps(vault_file_ids)),
                )
                conn.commit()

            try:
                await to_thread_on_connection(conn, _clear_vector_delete_tombstones)
            except sqlite3.Error as clear_exc:
                # Issue #723 review: a failed intent-cleanup is a different
                # event from a failed chunk delete — the chunks are already
                # gone and the stale rows are swept as no-ops. Log it as its
                # own warning so operators are not sent chasing orphaned
                # chunks that do not exist.
                logger.warning(
                    "Vault %s chunks deleted but vector_delete_pending cleanup "
                    "failed; stale rows remain until the sweep: %s",
                    vault_id,
                    clear_exc,
                )
    except Exception as e:  # noqa: BLE001 — reconcile, never fail the response
        # The in-transaction tombstones written before COMMIT stay in place:
        # the hourly sweep and startup retry_pending_vector_deletes reconcile
        # the orphaned chunks from them.
        logger.warning(
            "Error deleting chunks from vector store for vault %s; leaving "
            "%d in-transaction vector_delete_pending tombstone(s) for the "
            "sweep: %s",
            vault_id,
            len(vault_file_ids),
            e,
        )

    if draft_purge_plan is not None:
        try:
            await asyncio.to_thread(draft_deletion.commit_purge, draft_purge_plan)
        except Exception as e:
            # Bytes are already tombstoned in `.trash`; failing to finish
            # discarding them must not turn a successful vault delete
            # into an error response.
            logger.warning(
                "draft_room_vault_purge_commit_failed vault_id=%s reason=%s",
                vault_id,
                type(e).__name__,
            )

    # -- Post-commit disk GC (issue #692 / T1-21-S-04). ---------------------
    # Parity with single-document delete: the rows are durably gone, so the
    # uploaded originals they named are unreachable orphans now. Unlink each
    # one through the same root-containment helper the document-delete path
    # uses, THEN remove the vault's whole storage directory. Order matters:
    # _unlink_document_file resolves the vault's upload/document roots, whose
    # accessors recreate missing directories, so running the rmtree first
    # would let the unlinks rebuild data/vaults/{id}/ after its removal.
    try:
        from app.api.routes.documents import _unlink_document_file

        for stored_path in vault_file_paths:
            await asyncio.to_thread(_unlink_document_file, stored_path, vault_id)

        vault_dir = settings.data_dir / "vaults" / str(vault_id)
        if vault_dir.is_dir():
            await asyncio.to_thread(
                shutil.rmtree, vault_dir, False, _log_vault_dir_rmtree_error
            )
    except Exception as e:  # noqa: BLE001 — GC must not fail the response
        logger.warning(
            "Post-commit disk cleanup for deleted vault %s incomplete: %s",
            vault_id,
            e,
        )

    return {
        "message": f"Vault '{vault_name}' (id: {vault_id}) deleted successfully"
    }


@router.put("/vaults/{vault_id}/enrichment-toggle", response_model=VaultResponse)
async def toggle_vault_enrichment(
    vault_id: int,
    request: VaultEnrichmentToggleRequest,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_vault_permission("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Set or clear the per-vault enrichment override.

    Requires admin permission on the vault.
    - enabled=true  → vault-level ON (overrides global)
    - enabled=false → vault-level OFF (overrides global)
    - enabled=null → clears override, falls back to global

    Returns the updated vault with effective_enrichment_enabled computed.
    """
    # Check vault exists
    row = await to_thread_on_connection(conn,
        lambda: conn.execute(
            "SELECT id FROM vaults WHERE id = ?", (vault_id,)
        ).fetchone()
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    # Apply the override (NULL to clear, 1 to enable, 0 to disable)
    if request.enabled is None:
        new_value: Optional[int] = None
    else:
        new_value = 1 if request.enabled else 0

    await to_thread_on_connection(conn,
        conn.execute,
        "UPDATE vaults SET enrichment_enabled = ? WHERE id = ?",
        (new_value, vault_id),
    )
    await to_thread_on_connection(conn, conn.commit)

    # Return updated vault
    vault = await _fetch_vault_with_counts(conn, vault_id, user)
    if vault is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )
    return vault


@router.put("/vaults/{vault_id}/multimodal-provider-toggle", response_model=VaultResponse)
async def toggle_vault_multimodal_provider(
    vault_id: int,
    request: VaultMultimodalToggleRequest,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_vault_permission("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Set or clear the per-vault multimodal provider opt-in (issue #461).

    Requires admin permission on the vault. This is a *vault authorization*
    gate only; outbound calls additionally require the global
    multimodal_enrichment_enabled switch, exact-origin allowlisting, and SSRF
    safety (evaluated at enqueue and immediately before every provider call).
    - enabled=true  → vault-level opt-in (required for egress)
    - enabled=false → vault-level opt-out
    - enabled=null  → clears override; fail-closed for egress (not opted in)

    Returns the updated vault with effective_multimodal_enabled computed.
    """
    row = await to_thread_on_connection(conn,
        lambda: conn.execute(
            "SELECT id FROM vaults WHERE id = ?", (vault_id,)
        ).fetchone()
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    if request.enabled is None:
        new_value: Optional[int] = None
    else:
        new_value = 1 if request.enabled else 0

    await to_thread_on_connection(conn,
        conn.execute,
        "UPDATE vaults SET multimodal_provider_enabled = ? WHERE id = ?",
        (new_value, vault_id),
    )
    await to_thread_on_connection(conn, conn.commit)

    vault = await _fetch_vault_with_counts(conn, vault_id, user)
    if vault is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )
    return vault


class GroupAccessItem(BaseModel):
    """Single group + permission pair for vault group access updates."""

    group_id: int
    permission: str = "read"

    @field_validator("permission")
    @classmethod
    def validate_permission(cls, v: str) -> str:
        if v not in ("read", "write", "admin"):
            raise ValueError("permission must be read, write, or admin")
        return v


class VaultGroupsUpdateRequest(BaseModel):
    """Request model for updating vault group access.

    Preferred: ``vault_access: [{group_id, permission}]``
    Legacy: ``group_ids: [int]`` (all get 'read' permission)

    At least one field must be EXPLICITLY present (an empty list counts):
    omitting both is rejected with 422 so an empty-body PUT can never be
    confused with "clear all access" (issue #725, T1-21-KR-11).
    """

    vault_access: Optional[List[GroupAccessItem]] = None
    group_ids: Optional[List[int]] = None

    def any_field_set(self) -> bool:
        """True when at least one replace-set field was explicitly provided."""
        return self.vault_access is not None or self.group_ids is not None

    def resolved_access(self) -> List[GroupAccessItem]:
        """Return the canonical list of group+permission pairs."""
        if self.vault_access is not None:
            return self.vault_access
        if self.group_ids:
            return [GroupAccessItem(group_id=gid, permission="read") for gid in self.group_ids]
        return []


class VaultGroupResponse(BaseModel):
    """Response model for a group with vault access."""

    id: int
    name: str
    description: str


class VaultGroupsListResponse(BaseModel):
    """Response model for listing groups with vault access."""

    groups: List[VaultGroupResponse]


@router.get("/vaults/{vault_id}/groups", response_model=VaultGroupsListResponse)
async def get_vault_groups(
    vault_id: int,
    user: dict = Depends(get_current_active_user),
    conn: sqlite3.Connection = Depends(get_db),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """
    Get all groups that have access to this vault.

    Returns a list of groups with vault access.
    Requires admin permission on the vault.
    Returns 404 if vault doesn't exist.
    """
    # Check if vault exists
    row = await to_thread_on_connection(conn,
        lambda: conn.execute("SELECT id FROM vaults WHERE id = ?", (vault_id,)).fetchone()
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    # Check admin permission on vault
    if not await evaluate(user, "vault", vault_id, "admin"):
        raise HTTPException(status_code=403, detail="No admin access to this vault")

    # Fetch groups with access to this vault
    rows = await to_thread_on_connection(conn,
        lambda: conn.execute(
            """
            SELECT g.id, g.name, g.description
            FROM groups g
            JOIN vault_group_access vga ON g.id = vga.group_id
            WHERE vga.vault_id = ?
            ORDER BY g.name
            """,
            (vault_id,),
        ).fetchall()
    )

    groups = [
        VaultGroupResponse(id=row[0], name=row[1], description=row[2] or "")
        for row in rows
    ]

    return VaultGroupsListResponse(groups=groups)


@router.put("/vaults/{vault_id}/groups", response_model=VaultGroupsListResponse)
async def update_vault_groups(
    vault_id: int,
    request: VaultGroupsUpdateRequest,
    http_request: Request,
    user: dict = Depends(require_vault_permission("admin")),
    conn: sqlite3.Connection = Depends(get_db),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Update which groups have access to this vault.

    Replaces the current group access list with the provided group_ids.
    Validates all group_ids exist and, when the vault belongs to an
    organization, that each group belongs to the same organization. POLICY
    (issue #721 AC9): a vault whose org_id is NULL is org-less/global and
    accepts groups from ANY organization — the pinned, explicitly-decided
    behavior (test_allows_null_org_vault_to_accept_any_org_group_on_replace
    and the sibling POST route's test_allows_null_org_id_vault_accepts_any_
    org_group); a vault WITH an org rejects groups from a different one.
    Returns the updated list of groups with vault access.
    Returns 400 if any group_ids are invalid or belong to a different org.
    Returns 404 if vault doesn't exist.
    Returns 409 if the replacement would leave the vault with zero effective
    admins.
    """
    # Check if vault exists (existence only — the org is re-read inside the
    # transaction below so the same-org validation cannot race an adoption).
    vault_row = await to_thread_on_connection(conn,
        lambda: conn.execute("SELECT id FROM vaults WHERE id = ?", (vault_id,)).fetchone()
    )
    if vault_row is None:
        raise HTTPException(
            status_code=404, detail=f"Vault with id {vault_id} not found"
        )

    # Omitted (or null) list fields are NOT an explicit clear: reject before
    # any DELETE or audit event runs (issue #725, T1-21-KR-11). An explicit
    # empty list is the only way to clear.
    if not request.any_field_set():
        raise HTTPException(
            status_code=422,
            detail=(
                "Provide at least one of 'vault_access' or 'group_ids' "
                "(an explicit empty list clears all group access)"
            ),
        )

    access_items = request.resolved_access()

    # granted_by is FK-safe: the single-admin sentinel (id 0, no users row)
    # records NULL provenance instead of tripping the granted_by FK (issue
    # #1025, PRR-001; at base commit this INSERT loop answered 500 in
    # single-admin mode).
    granted_by = resolve_granted_by(user)

    # Deduplicated items that will actually be PERSISTED, recorded for the
    # post-commit audit event: the metadata must name the persisted rows, not
    # the raw request list — duplicates are dropped before the insert loop
    # (L1-6; on the empty-clear path this stays [], matching the no-rows
    # outcome).
    deduped_items: List[GroupAccessItem] = []

    def _replace_access() -> None:
        nonlocal deduped_items
        # One BEGIN IMMEDIATE (transaction_context) over validation, the
        # pre-state read, DELETE, INSERTs, and the ACTUAL post-state re-read:
        # the last-effective-admin guard must observe persisted rows, not a
        # hypothetical view of the incoming list (issue #1025, PRR-010), and
        # the vault-org validation must not race an adoption (issue #1003).
        # A 409 raised inside rolls the whole replacement back.
        with transaction_context(conn):
            org_row = conn.execute(
                "SELECT org_id FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()
            if org_row is None:
                raise HTTPException(
                    status_code=404, detail=f"Vault with id {vault_id} not found"
                )
            vault_org_id = org_row[0]

            # Pre-state: does this vault have ANY effective admin today?
            pre_nonempty = bool(
                direct_vault_admin_ids(conn, vault_id)
                | group_derived_vault_admin_ids(conn, vault_id)
            )

            if access_items:
                group_ids = [item.group_id for item in access_items]
                placeholders = ",".join("?" * len(group_ids))
                group_rows = conn.execute(
                    f"""
                    SELECT id, org_id FROM groups
                    WHERE id IN ({placeholders})
                    """,
                    tuple(group_ids),
                ).fetchall()

                found_group_ids = {row[0] for row in group_rows}
                missing_group_ids = set(group_ids) - found_group_ids
                if missing_group_ids:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Group(s) not found: {sorted(missing_group_ids)}",
                    )

                # Validate all groups belong to the same org as the vault.
                # Safe NULL comparison: only reject if both have non-NULL org
                # ids that differ — an org-less vault accepts any org's
                # groups (pinned policy, issue #721 AC9).
                invalid_org_groups = [
                    row[0]
                    for row in group_rows
                    if (
                        row[1] is not None
                        and vault_org_id is not None
                        and row[1] != vault_org_id
                    )
                ]
                if invalid_org_groups:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Group(s) belong to a different organization:"
                            f" {sorted(invalid_org_groups)}"
                        ),
                    )

            conn.execute(
                "DELETE FROM vault_group_access WHERE vault_id = ?",
                (vault_id,),
            )

            # Deduplicate by group id before the insert loop:
            # vault_group_access has a UNIQUE(vault_id, group_id) constraint
            # and a duplicate id in one body would 500 on the second insert
            # (issue #725, S02-SK-03; the groups.py writers dedupe the same
            # way).
            seen_group_ids: set = set()
            for item in access_items:
                if item.group_id not in seen_group_ids:
                    seen_group_ids.add(item.group_id)
                    deduped_items.append(item)
            for item in deduped_items:
                conn.execute(
                    """
                        INSERT INTO vault_group_access (vault_id, group_id, permission, granted_by)
                        VALUES (?, ?, ?, ?)
                    """,
                    (vault_id, item.group_id, item.permission, granted_by),
                )

            # ACTUAL post-state re-read over the persisted rows: the union of
            # direct admins and the group-derived admins the new grant set
            # confers. Refusing only when the vault HAD effective admins keeps
            # an already-broken vault repairable.
            post_admins = direct_vault_admin_ids(
                conn, vault_id
            ) | group_derived_vault_admin_ids(conn, vault_id)
            if pre_nonempty and not post_admins:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Cannot clear/replace the last effective admin for"
                        f" vault {vault_id}: a vault must keep at least one"
                        " effective admin"
                    ),
                )

    # Issue #1068: the _replace_access helper's transaction_context commit and
    # the vault.group_access_replaced audit tail form ONE drained unit — a
    # cancellation delivered exactly at the commit await (after the commit
    # work completed) is absorbed until the audit row is written, then
    # re-raised.
    async def _unit() -> None:
        await to_thread_on_connection(conn, _replace_access)

        # Security-relevant event on every replace path, recorded after the commit
        # (issue #722 AC1) — clearing all group access is the most
        # security-relevant form of this mutation. group_ids names the DEDUPED
        # persisted rows (L1-6): a duplicated id in the request body is inserted
        # once, and the event must not claim a grant that was never persisted
        # ([] on the empty-clear path, where no rows survive).
        await drain_audit(safe_record_security_event(
            conn,
            event_type="vault.group_access_replaced",
            actor=user,
            request=http_request,
            metadata={
                "vault_id": vault_id,
                "group_ids": [item.group_id for item in deduped_items],
            },
        ))

    await drained_unit(_unit())

    # If no access items were provided, all access is now cleared.
    if not access_items:
        return VaultGroupsListResponse(groups=[])

    # Fetch and return updated groups
    rows = await to_thread_on_connection(conn,
        lambda: conn.execute(
            """
            SELECT g.id, g.name, g.description
            FROM groups g
            JOIN vault_group_access vga ON g.id = vga.group_id
            WHERE vga.vault_id = ?
            ORDER BY g.name
            """,
            (vault_id,),
        ).fetchall()
    )

    groups = [
        VaultGroupResponse(id=row[0], name=row[1], description=row[2] or "")
        for row in rows
    ]

    return VaultGroupsListResponse(groups=groups)
