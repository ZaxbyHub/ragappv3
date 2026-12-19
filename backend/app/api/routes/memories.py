"""
Memory API routes for CRUD operations on memories.

Provides endpoints for listing, creating, updating, deleting, and searching memories.
"""

import asyncio
import contextlib
import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Callable, List, Literal, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_evaluate_policy,
    get_memory_store,
    require_model_ready,
)
from app.config import settings
from app.limiter import limiter
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import csrf_protect
from app.services.admission import (
    AdmissionClass,
    AdmissionRejected,
    get_admission_controller,
    mark_embedding_admission,
)
from app.services.memory_store import MemoryRecord, MemoryStore, MemoryStoreError

# Issue #1168: the scopes a caller may name on create/update.
MemoryScope = Literal["personal", "vault", "global"]

logger = logging.getLogger(__name__)


router = APIRouter()


def _normalize_tags(tags: Optional[str]) -> Optional[str]:
    """Normalize tags to a valid JSON string."""
    if tags is None:
        return None
    tags = tags.strip()
    if not tags:
        return None
    # If it looks like a JSON array, validate it
    if tags.startswith("["):
        try:
            parsed = json.loads(tags)
            if not isinstance(parsed, list):
                raise ValueError("Tags must be a JSON array")
            # Every element must be a non-empty string (issue #515, AC18):
            # a string-form array like "[1]" would otherwise persist and later
            # break typed List[str] response serialization with a 500.
            if not all(isinstance(tag, str) and tag.strip() for tag in parsed):
                raise ValueError("Tags must be a JSON array of non-empty strings")
            return json.dumps(parsed)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON array for tags: {e}")
    # Otherwise, treat as comma-separated and convert to JSON array
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    return json.dumps(tag_list) if tag_list else None


def _normalize_tags_input(tags: Optional[Union[str, List[str]]]) -> Optional[str]:
    """Normalize tags from strings or lists into a JSON array string."""
    if tags is None:
        return None
    if isinstance(tags, list):
        cleaned = [
            str(tag).strip() for tag in tags if isinstance(tag, str) and tag.strip()
        ]
        return json.dumps(cleaned) if cleaned else None
    return _normalize_tags(tags)


class MemoryCreateRequest(BaseModel):
    """Request model for creating a new memory."""

    content: str = Field(
        ..., min_length=1, max_length=10000, description="Memory content"
    )
    category: Optional[str] = Field(
        None, max_length=255, description="Optional category"
    )
    tags: Optional[str] = Field(
        None,
        max_length=1000,
        description="Optional tags (JSON array or comma-separated)",
    )
    source: Optional[str] = Field(
        None, max_length=500, description="Optional source reference"
    )
    vault_id: Optional[int] = Field(
        None, description="Optional vault ID to scope this memory"
    )
    scope: Optional[MemoryScope] = Field(
        None,
        description=(
            "Memory scope (issue #1168): 'personal' (used only in answers to "
            "its author; vault_id optional and requires read access), 'vault' "
            "(used for every reader of vault_id; requires write access) or "
            "'global' (no vault_id; admin only). Omitted keeps the legacy "
            "meaning: vault when vault_id is set, global otherwise."
        ),
    )
    importance: float = Field(
        0.5, ge=0.0, le=1.0, description="Retention importance from 0 to 1"
    )
    expires_at: Optional[str] = Field(
        None, description="Optional ISO timestamp after which the memory expires"
    )

    @field_validator("tags", mode="before")
    @classmethod
    def validate_tags(cls, v):
        return _normalize_tags_input(v)

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, v):
        if not v:
            return None
        try:
            parsed = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("expires_at must be an ISO timestamp") from exc
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.isoformat()


class MemoryUpdateRequest(BaseModel):
    """Request model for updating an existing memory."""

    content: Optional[str] = Field(
        None, min_length=1, max_length=10000, description="Memory content"
    )
    category: Optional[str] = Field(
        None, max_length=255, description="Optional category"
    )
    tags: Optional[str] = Field(None, max_length=1000, description="Optional tags")
    source: Optional[str] = Field(
        None, max_length=500, description="Optional source reference"
    )
    importance: Optional[float] = Field(
        None, ge=0.0, le=1.0, description="Retention importance from 0 to 1"
    )
    expires_at: Optional[str] = Field(
        None, description="Optional ISO timestamp after which the memory expires"
    )
    scope: Optional[MemoryScope] = Field(
        None,
        description=(
            "Optional new scope (issue #1168), validated exactly like create "
            "against vault_id (when sent) or the stored vault_id. Only the "
            "memory's recorded author may change it to 'personal' (authorship "
            "is never transferred), and not while it is published in a vault "
            "wiki."
        ),
    )
    vault_id: Optional[int] = Field(
        None,
        description=(
            "Target vault for a scope change; accepted only together with "
            "scope (null clears the vault)."
        ),
    )
    expected_updated_at: Optional[str] = Field(
        None,
        max_length=64,
        description=(
            "Optional concurrency token: the updated_at value the caller last "
            "read. When provided and no longer current, the update is "
            "rejected with 409 (issue #686, T1-02-S-05)."
        ),
    )

    @field_validator("tags", mode="before")
    @classmethod
    def validate_tags(cls, v):
        return _normalize_tags_input(v)

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, v):
        if not v:
            return None
        try:
            parsed = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("expires_at must be an ISO timestamp") from exc
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.isoformat()


class MemoryMetadata(BaseModel):
    """Metadata object for memory responses (frontend compatibility)."""

    category: Optional[str] = None
    tags: Optional[List[str]] = None
    source: Optional[str] = None


class MemoryResponse(BaseModel):
    """Response model for a memory record (frontend compatible)."""

    id: str
    content: str
    metadata: Optional[MemoryMetadata] = None
    score: Optional[float] = None
    importance: float = 0.5
    expires_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    # Issue #1168: effective scope and the vault the memory is attached to.
    scope: Optional[str] = None
    vault_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class MemoryListResponse(BaseModel):
    """Response model for listing memories."""

    memories: List[MemoryResponse]


class MemorySearchResponse(BaseModel):
    """Response model for memory search results (frontend compatible)."""

    results: List[MemoryResponse]
    total: int


class MemorySearchRequest(BaseModel):
    query: Optional[str] = Field(
        default="",
        max_length=10000,
        description=(
            "Search query string (capped at 10000 chars, matching memory "
            "content; longer queries are rejected before any embedding work "
            "— issue #939)"
        ),
    )
    limit: int = Field(default=5, ge=1, le=100, description="Maximum number of results")
    vault_id: Optional[int] = Field(
        None, description="Optional vault ID to filter search"
    )


def _parse_tags_to_list(tags: Optional[str]) -> Optional[List[str]]:
    """Parse tags JSON string to list."""
    if not tags:
        return None
    try:
        parsed = json.loads(tags)
        if isinstance(parsed, list):
            # Keep only string members so legacy pre-#515 rows with
            # non-string elements cannot 500 the typed List[str] response
            # (issue #686, T1-02-S-06). The write path already rejects
            # non-string arrays (#515 AC18); this guards rows written before.
            return [tag for tag in parsed if isinstance(tag, str)]
        # If JSON parsed but is not a list, fallback to string split
        return [t.strip() for t in str(parsed).split(",") if t.strip()]
    except json.JSONDecodeError:
        # Try comma-separated fallback
        return [t.strip() for t in tags.split(",") if t.strip()]
    return None


def _memory_record_to_response(
    record: MemoryRecord, score: Optional[float] = None
) -> MemoryResponse:
    """Convert a MemoryRecord to a MemoryResponse (frontend compatible format)."""
    metadata = (
        MemoryMetadata(
            category=record.category,
            tags=_parse_tags_to_list(record.tags),
            source=record.source,
        )
        if any([record.category, record.tags, record.source])
        else None
    )

    return MemoryResponse(
        id=str(record.id),
        content=record.content,
        metadata=metadata,
        score=score,
        importance=record.importance,
        expires_at=record.expires_at,
        created_at=record.created_at,
        updated_at=record.updated_at,
        # getattr: record doubles that predate #1168 carry neither field.
        scope=_effective_scope(
            getattr(record, "scope", None), getattr(record, "vault_id", None)
        ),
        vault_id=getattr(record, "vault_id", None),
    )


def _effective_scope(scope: Optional[str], vault_id: Optional[int]) -> str:
    """Scope of a stored row; a legacy NULL reads by vault_id (issue #1168)."""
    if scope:
        return scope
    return "global" if vault_id is None else "vault"


def _memory_row_to_response(row) -> MemoryResponse:
    """Map a route row to a MemoryResponse.

    Row shape (list + update reads): id, content, category, tags, source,
    importance, expires_at, created_at, updated_at, vault_id, scope.
    """
    metadata = (
        MemoryMetadata(
            category=row[2],
            tags=_parse_tags_to_list(row[3]),
            source=row[4],
        )
        if any([row[2], row[3], row[4]])
        else None
    )
    return MemoryResponse(
        id=str(row[0]),
        content=row[1],
        metadata=metadata,
        # None-guard (not truthiness) so importance 0.0 round-trips instead
        # of being coerced to the 0.5 default (issue #686, T1-02-K-03).
        importance=float(row[5]) if row[5] is not None else 0.5,
        expires_at=row[6],
        created_at=row[7],
        updated_at=row[8],
        scope=_effective_scope(row[10], row[9]),
        vault_id=row[9],
    )


def _author_id(user: dict) -> Optional[int]:
    """The caller's user id when it can own a personal memory (issue #1168).

    Only an int id qualifies (the single-admin sentinel's id 0 included); a
    missing id or a non-int principal (e.g. a service account's ``"sa:<id>"``)
    has no author identity, so it can neither create nor match a personal
    memory.
    """
    uid = user.get("id")
    if isinstance(uid, int) and not isinstance(uid, bool):
        return uid
    return None


async def _authorize_scope_target(
    user: dict,
    evaluate: Callable,
    scope: Optional[str],
    vault_id: Optional[int],
) -> None:
    """Validate a create/update target scope against the caller (issue #1168).

    ``scope=None`` keeps the pre-#1168 rules (vault write access, or admin
    for a global memory). Explicit scopes: ``personal`` needs an author and,
    when it carries a vault, read access to that vault; ``vault`` needs a
    vault the caller can write to; ``global`` must carry no vault and needs
    admin. Shape errors are 422, authorization failures 403.
    """
    if scope is None or scope == "global":
        if scope == "global" and vault_id is not None:
            raise HTTPException(
                status_code=422,
                detail="Global memories cannot carry a vault_id",
            )
        # Global-memory tier (vault_id IS NULL) is admin-only (issue #404).
        _require_admin_for_global(user, vault_id)
        if vault_id is not None:
            if not await evaluate(user, "vault", vault_id, "write"):
                raise HTTPException(status_code=403, detail="No write access to this vault")
        return
    if scope == "vault":
        if vault_id is None:
            raise HTTPException(
                status_code=422,
                detail="Vault memories require a vault_id",
            )
        if not await evaluate(user, "vault", vault_id, "write"):
            raise HTTPException(status_code=403, detail="No write access to this vault")
        return
    # personal
    if _author_id(user) is None:
        raise HTTPException(
            status_code=422,
            detail="Personal memories require an authenticated author",
        )
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="No read access to this vault")


async def _authorize_existing_memory(
    user: dict,
    evaluate: Callable,
    memory_id: int,
    vault_id: Optional[int],
    scope: Optional[str],
    created_by: Optional[int],
    level: str,
    denied_detail: str,
) -> None:
    """Gate a mutation of a stored memory row (issue #1168).

    A personal memory belongs to its author alone: anyone else — admins
    included — gets the same 404 as a missing row, so the route is not an
    existence oracle for other users' personal memories. Every other row
    keeps the #404 rules: global rows are admin-only and vault rows need
    ``level`` on their vault.
    """
    if _effective_scope(scope, vault_id) == "personal":
        author = _author_id(user)
        if author is None or created_by != author:
            raise HTTPException(
                status_code=404, detail=f"Memory with id {memory_id} not found"
            )
        return
    _require_admin_for_global(user, vault_id)
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, level):
            raise HTTPException(status_code=403, detail=denied_detail)


async def _authorize_memory_update(
    user: dict,
    evaluate: Callable,
    memory_id: int,
    body: "MemoryUpdateRequest",
    vault_id: Optional[int],
    scope: Optional[str],
    created_by: Optional[int],
) -> tuple:
    """Authorize a PUT against one state of the stored row (issue #1168).

    Run on the request-time read and again, under the write lock, whenever
    the row's ``vault_id``/``scope``/``created_by`` changed in between, so a
    concurrent re-scope cannot widen what this caller may change. Returns
    ``(memory_scope, target_vault_id, scope_change, leaves_vault)``.
    """
    memory_scope = _effective_scope(scope, vault_id)
    # Global memories (vault_id IS NULL) are admin-only (issue #404);
    # personal memories belong to their author alone (issue #1168).
    await _authorize_existing_memory(
        user,
        evaluate,
        memory_id,
        vault_id,
        scope,
        created_by,
        "write",
        "No write access to this vault",
    )
    # Scope change: validated like create against the target vault (the
    # sent vault_id, else the stored one).
    fields_set = body.model_fields_set
    scope_change = "scope" in fields_set and body.scope is not None
    target_vault_id = vault_id
    if scope_change:
        if "vault_id" in fields_set:
            target_vault_id = body.vault_id
        await _authorize_scope_target(user, evaluate, body.scope, target_vault_id)
    if scope_change and body.scope == "personal" and memory_scope != "personal":
        # Only the author may make a memory personal: a re-scope never
        # transfers ownership, so vault admins and app admins are refused,
        # and a row with no recorded author (pre-#1168) cannot become
        # personal at all. Admins can still delete per the vault policy.
        if created_by is None:
            raise HTTPException(
                status_code=403,
                detail="This memory has no recorded author, so it cannot be made personal",
            )
        if created_by != _author_id(user):
            raise HTTPException(
                status_code=403,
                detail="Only the memory's author can make it personal",
            )
    # A vault memory that stops being readable in its vault (re-scoped or
    # moved) invalidates the wiki claims it sourced there, like an edit.
    leaves_vault = (
        scope_change
        and memory_scope == "vault"
        and (body.scope != "vault" or target_vault_id != vault_id)
    )
    # Taking a memory away from its vault's readers is a removal from that
    # vault. A caller who is not its author needs vault admin (the bar DELETE
    # sets for a vault memory); its author may withdraw their own memory with
    # the write access already checked above. That is a lower bar than
    # DELETE, which needs vault admin even for the author: once the author
    # has made it personal, they can delete it as its owner.
    if (
        leaves_vault
        and (created_by is None or created_by != _author_id(user))
        and not await evaluate(user, "vault", vault_id, "admin")
    ):
        raise HTTPException(status_code=403, detail="No admin access to this vault")
    return memory_scope, target_vault_id, scope_change, leaves_vault


def _memory_published_to_wiki(
    conn: sqlite3.Connection,
    memory_id: int,
    content: str,
    vault_id: Optional[int],
) -> bool:
    """True while any vault wiki still holds content sourced from the memory.

    Checked in every vault: a wiki claim citing the memory (any status — a
    stale claim still shows its text) or a page recorded as created from it
    by promotion. A page whose body is exactly the memory's current text (a
    page promoted before that record existed) counts only in a vault the
    memory could have been promoted into: its own vault for a vault memory,
    any vault for a global one (``vault_id`` None) — an identical page in an
    unrelated vault is not this memory's and must not block (or reveal) it.
    A memory that is still published cannot become personal (issue #1168).
    """
    row = conn.execute(
        """
        SELECT
            EXISTS (
                SELECT 1 FROM wiki_memory_promotions WHERE memory_id = ? AND page_id IS NOT NULL
            )
            OR EXISTS (SELECT 1 FROM wiki_claim_sources WHERE memory_id = ?)
            OR EXISTS (
                SELECT 1 FROM wiki_activity_log a
                JOIN wiki_pages p ON p.id = a.target_id AND p.vault_id = a.vault_id
                WHERE a.action = 'page_created' AND a.target_type = 'page'
                  AND json_valid(a.details_json)
                  AND json_extract(a.details_json, '$.source_memory_id') = ?
            )
            OR EXISTS (
                SELECT 1 FROM wiki_pages
                WHERE markdown = ? AND (? IS NULL OR vault_id = ?)
            )
        """,
        (memory_id, memory_id, memory_id, content, vault_id, vault_id),
    ).fetchone()
    return bool(row and row[0])


def _require_admin_for_global(user: dict, vault_id: Optional[int]) -> None:
    """Global memories (``vault_id IS NULL``) are admin/superadmin only.

    Enforced on every memory read/create/update/delete path so the global
    tier cannot be reached by a non-admin via any route. Vault-scoped
    operations (``vault_id is not None``) delegate to the existing
    per-vault ``evaluate()`` checks at the call site (issue #404,
    MEDIUM-11).
    """
    if vault_id is None and user.get("role") not in ("superadmin", "admin"):
        raise HTTPException(
            status_code=403,
            detail="Global memories are admin-only. Specify a vault_id for vault-scoped access.",
        )


def _is_admin(user: dict) -> bool:
    """True when the caller may see/write global (vault_id IS NULL) memories."""
    return user.get("role") in ("superadmin", "admin")


@contextlib.asynccontextmanager
async def _atomic_memory_write(conn: sqlite3.Connection):
    """Run memory content plus its derived-state writes in one transaction.

    Pool connections keep Python's default isolation level, where an
    outermost SAVEPOINT RELEASE commits immediately (issue #686, T1-02-S-01),
    so the route — the transaction owner since #253 — must open the
    transaction itself. Any leftover transaction on a reused pooled
    connection is rolled back first (the admin routes use the same pattern):
    the production pool rolls back on release, but defensive reset keeps a
    stale write from joining this transaction.
    """
    if conn.in_transaction:
        await to_thread_on_connection(conn, conn.rollback)
    await to_thread_on_connection(conn, conn.execute, "BEGIN IMMEDIATE")
    # Recovery-critical (#799/#854 shutdown gate): the commit/rollback arms
    # are a durability decision that absorbs cancellation — while this
    # transaction is open, the bounded tail exit must not fire.
    from app.services.shutdown_gate import critical_shutdown_work

    async with critical_shutdown_work("memory-transaction"):
        try:
            yield
        except BaseException:
            try:
                await to_thread_on_connection(conn, conn.rollback)
            except sqlite3.Error:
                logger.exception("Rollback failed after memory write error")
            raise
        else:
            await to_thread_on_connection(conn, conn.commit)


def _get_backfill_lock(memory_store: MemoryStore) -> asyncio.Lock:
    """Per-event-loop single-flight lock for backfill runs (issue #937).

    Delegates to the store-level lock so all three backfill callers — the
    lifespan startup task, the periodic embed-heal loop, and this module's
    superadmin route — serialize on ONE per-loop lock (the store keeps the
    loop-keyed weakref map because a module-level ``asyncio.Lock`` binds to
    the first loop that acquires it and raises on later loops; starlette's
    TestClient spins a fresh loop per request). Previously module-local
    (issue #686, T1-02-S2-07); moved to the store when the heal loop made
    overlap possible beyond in-request scope.
    """
    return memory_store.get_backfill_lock()


async def _perform_memory_search(
    memory_store: MemoryStore,
    query: str,
    limit: int,
    vault_id: Optional[int] = None,
    include_global: bool = False,
    user_id: Optional[int] = None,
) -> List[MemoryResponse]:
    # Precompute the query embedding ON THIS LOOP (issue #712) so the sync
    # search below never spins a fresh event loop against the main-loop-bound
    # embedding client. Own try/except: any precompute failure (service error
    # or a store double without an awaitable embed_query) degrades to
    # WARNING + FTS-only; the kwarg is still PASSED (as None) so the store's
    # never-attempted WARNING cannot misfire on an attempted-but-failed
    # precompute. Store doubles without an embedding_service attribute get
    # no kwarg at all.
    has_embedder = (
        getattr(memory_store, "embedding_service", None) is not None
    )
    query_embedding = None
    if has_embedder and query and query.strip():
        try:
            # Same total budget + EMBEDDING admission as the engine-side
            # precompute (#939): one asyncio.timeout window covers BOTH the
            # admission acquire (unbounded without a default admission
            # deadline) and the embed await; either a budget expiry or a
            # saturated budget degrades this request FTS-only. (Provider
            # errors do NOT reach these arms: MemoryStore.embed_query
            # swallows them and logs its own degrade WARNING.)
            async with asyncio.timeout(settings.memory_embed_budget_seconds):
                async with get_admission_controller().admit(
                    AdmissionClass.EMBEDDING
                ) as lease:
                    with mark_embedding_admission(lease):
                        query_embedding = await memory_store.embed_query(query)
        except asyncio.TimeoutError:
            # asyncio.timeout's TimeoutError carries no message, so name
            # the budget explicitly (swarm-review F-003).
            logger.warning(
                "Memory query embedding precompute exceeded the %.1fs "
                "memory_embed_budget_seconds budget; continuing FTS-only",
                settings.memory_embed_budget_seconds,
            )
            query_embedding = None
        except AdmissionRejected as exc:
            logger.warning(
                "Memory query embedding admission rejected (%s); "
                "continuing FTS-only",
                exc,
            )
            query_embedding = None
        except Exception as exc:  # noqa: BLE001 — degrade, not fail the request
            logger.warning(
                "Memory query embedding precompute failed; continuing "
                "FTS-only: %s",
                exc,
            )
            query_embedding = None
    search_kwargs: dict = {"vault_id": vault_id, "include_global": include_global}
    if has_embedder:
        search_kwargs["query_embedding"] = query_embedding
    # Personal memories surface only for their author (issue #1168); the
    # kwarg is omitted when there is no author identity (store doubles keep
    # their pre-#1168 signature, and the store reads None as fail-closed).
    if user_id is not None:
        search_kwargs["user_id"] = user_id
    try:
        records = await asyncio.to_thread(
            memory_store.search_memories,
            query=query,
            limit=limit,
            **search_kwargs,
        )
    except MemoryStoreError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return [
        _memory_record_to_response(record, getattr(record, "score", None))
        for record in records
    ]


@router.get("/memories/", response_model=MemoryListResponse, include_in_schema=False)
@router.get("/memories", response_model=MemoryListResponse)
async def list_memories(
    vault_id: Optional[int] = Query(None, description="Filter by vault ID"),
    limit: int = Query(
        200, ge=1, le=500, description="Maximum number of memories to return"
    ),
    offset: int = Query(0, ge=0, description="Number of memories to skip"),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """
    List memories.

    Returns memories with their id, content, category, tags, source,
    created_at, and updated_at fields, newest first, bounded by ``limit``
    (default 200, max 500) with ``offset`` paging (issue #686, T1-02-S2-09 —
    the read must stay bounded; the default still covers what the Memory
    page shows today).

    Authorization:
    - vault_id=N: requires read access to vault N. Admin/superadmin callers
      also see global (vault_id IS NULL) memories alongside the vault's own;
      non-admin callers see ONLY the vault's own memories (issue #404,
      MEDIUM-11 — global memories are admin-only to prevent cross-tenant
      leakage).
    - vault_id=None: admin/superadmin only (returns all memories across all
      vaults). Non-admin callers must specify vault_id explicitly.
    """
    # Personal memories (issue #1168) are listed only for their author, in
    # the vault they carry or — with no vault — in every vault view; another
    # user's personal row never lists, admins included. ``author`` is None
    # for a principal without a user id, which matches no personal row.
    author = _author_id(user)
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="No read access to this vault")
        # Global memories (vault_id IS NULL) are admin-only. Non-admins get
        # Two static SQL branches (no f-string interpolation) so bandit B608
        # is not triggered. Non-admins get vault-scoped rows exclusively;
        # admins get the union with global (vault_id IS NULL) memories.
        # Mirrors the include_global flag threaded through
        # MemoryStore.search_memories (issue #404, MEDIUM-11).
        if _is_admin(user):
            sql = """
            SELECT id, content, category, tags, source, importance, expires_at, created_at, updated_at, vault_id, scope
            FROM memories
            WHERE (
                (scope IS NOT 'personal' AND (vault_id = ? OR vault_id IS NULL))
                OR (scope = 'personal' AND created_by = ?
                    AND (vault_id = ? OR vault_id IS NULL))
            )
              AND (expires_at IS NULL OR datetime(expires_at) > datetime('now'))
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """
        else:
            sql = """
            SELECT id, content, category, tags, source, importance, expires_at, created_at, updated_at, vault_id, scope
            FROM memories
            WHERE (
                (scope IS NOT 'personal' AND vault_id = ?)
                OR (scope = 'personal' AND created_by = ?
                    AND (vault_id = ? OR vault_id IS NULL))
            )
              AND (expires_at IS NULL OR datetime(expires_at) > datetime('now'))
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """
        cursor = await to_thread_on_connection(conn,
            conn.execute, sql, (vault_id, author, vault_id, limit, offset)
        )
    else:
        # Listing across all vaults — restrict to admin/superadmin to prevent
        # cross-vault leakage. Non-admin users must specify a vault_id.
        if user.get("role") not in ("superadmin", "admin"):
            raise HTTPException(
                status_code=403,
                detail="Listing memories across all vaults requires admin access. Please specify a vault_id.",
            )
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            """
            SELECT id, content, category, tags, source, importance, expires_at, created_at, updated_at, vault_id, scope
            FROM memories
            WHERE (scope IS NOT 'personal' OR created_by = ?)
              AND (expires_at IS NULL OR datetime(expires_at) > datetime('now'))
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (author, limit, offset),
        )
    rows = await to_thread_on_connection(conn, cursor.fetchall)

    memories = [_memory_row_to_response(row) for row in rows]

    return MemoryListResponse(memories=memories)


@router.post("/memories/", response_model=MemoryResponse, include_in_schema=False)
@router.post("/memories", response_model=MemoryResponse)
@limiter.limit(settings.memory_mutation_rate_limit)
async def create_memory(
    request: Request,
    body: MemoryCreateRequest,
    memory_store: MemoryStore = Depends(get_memory_store),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
    conn: sqlite3.Connection = Depends(get_db),
):
    """
    Create a new memory.

    Uses MemoryStore.add_memory to add a new memory to the database.

    Authorization: vault-scoped memories require write access to the vault;
    global memories (vault_id is None) require admin/superadmin (issue #404);
    personal memories need an authenticated author and, when they carry a
    vault, read access to it (issue #1168). The caller is recorded as the
    memory's author (``created_by``).
    """
    # Global-memory tier (vault_id IS NULL) is admin-only. Checked before the
    # per-vault write check so a non-admin POSTing {"vault_id": null} is
    # rejected rather than silently persisting an unscoped memory. The scope
    # helper keeps that rule for an omitted scope and validates explicit
    # personal/vault/global targets (issue #1168).
    await _authorize_scope_target(user, evaluate, body.scope, body.vault_id)
    # Whitespace-only content is not a usable memory (issue #515, DEEP-D-02):
    # reject before any persistence instead of storing a blank row.
    if not body.content.strip():
        raise HTTPException(status_code=422, detail="Content cannot be empty")
    try:
        record = await asyncio.to_thread(
            memory_store.add_memory,
            content=body.content,
            category=body.category,
            tags=body.tags,
            source=body.source,
            vault_id=body.vault_id,
            importance=body.importance,
            expires_at=body.expires_at,
            scope=body.scope,
            created_by=_author_id(user),
        )
    except MemoryStoreError as e:
        logger.exception(
            "MemoryStoreError in create_memory (content length: %d)",
            len(body.content),
        )
        raise HTTPException(status_code=400, detail=str(e))
    except sqlite3.Error:
        logger.exception(
            "Database error in create_memory (content length: %d)", len(body.content)
        )
        raise HTTPException(status_code=500, detail="Database error")
    except (ValueError, TypeError, RuntimeError):
        logger.exception(
            "Unexpected error in create_memory (content length: %d)",
            len(body.content),
        )
        raise HTTPException(status_code=500, detail="Server error")

    # Embed on THIS loop right after the insert (issue #712): add_memory no
    # longer bridges into the embedding service synchronously. Best-effort —
    # a failure leaves the row FTS-only (observable via the WARNING); the
    # healing paths are the startup backfill task, the periodic embed-heal
    # task (issue #937), and the superadmin backfill route.
    if getattr(memory_store, "embedding_service", None) is not None:
        try:
            outcome = await memory_store.embed_and_store(record.id, body.content)
            if outcome != "stored":
                logger.warning(
                    "Memory stored without embedding (id=%s, outcome=%s); "
                    "dense recall degraded to FTS-only for this row (healed "
                    "by the startup backfill task, the periodic embed-heal "
                    "task, or the superadmin backfill route)",
                    record.id,
                    outcome,
                )
        except Exception:  # noqa: BLE001 — never fail the created row
            logger.warning(
                "Memory embedding after create failed (id=%s); dense recall "
                "degraded to FTS-only for this row (healed by the startup "
                "backfill task, the periodic embed-heal task, or the "
                "superadmin backfill route)",
                record.id,
                exc_info=True,
            )

    return _memory_record_to_response(record)


@router.put("/memories/{memory_id}", response_model=MemoryResponse)
@limiter.limit(settings.memory_mutation_rate_limit)
async def update_memory(
    request: Request,
    memory_id: int,
    body: MemoryUpdateRequest,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    memory_store: MemoryStore = Depends(get_memory_store),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Update an existing memory.

    Updates content, category, tags, and/or source fields in the database.
    Returns 404 if the memory is not found.
    """
    try:
        # Check if memory exists and get vault_id + current content and the
        # concurrency-token baseline (the content is the no-op-save baseline
        # for the claim invalidation below).
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            "SELECT id, vault_id, content, updated_at, scope, created_by FROM memories WHERE id = ?",
            (memory_id,),
        )
        row = await to_thread_on_connection(conn, cursor.fetchone)
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"Memory with id {memory_id} not found"
            )

        # Authorization (issue #404 global tier, issue #1168 scopes) against
        # the request-time row; re-run under the write lock below if the
        # row's vault/scope/author changed in between.
        fields_set = body.model_fields_set
        auth_state = (row[1], row[4], row[5])
        memory_scope, target_vault_id, scope_change, leaves_vault = (
            await _authorize_memory_update(
                user, evaluate, memory_id, body, *auth_state
            )
        )
        # vault_id alone is not a move operation, so it is only accepted with
        # scope. Checked after authorization so a non-author of a personal
        # memory gets the same 404 whatever the body shape (no 422-vs-404
        # existence oracle).
        if "vault_id" in fields_set and not scope_change:
            raise HTTPException(
                status_code=422,
                detail="vault_id can only be changed together with scope",
            )

        # Whitespace-only content is not a usable memory (issue #515,
        # DEEP-D-02): reject before any write so the row is not blanked.
        if body.content is not None and not body.content.strip():
            raise HTTPException(status_code=422, detail="Content cannot be empty")

        # Optional optimistic-concurrency token (issue #686, T1-02-S-05): a
        # caller that echoes the updated_at it read gets a 409 when another
        # writer committed first; omitting the token keeps the update
        # unconditional (all pre-existing callers).
        if (
            body.expected_updated_at is not None
            and body.expected_updated_at != row[3]
        ):
            raise HTTPException(
                status_code=409,
                detail="Memory was modified by another session",
            )

        # Build update query dynamically based on provided fields. The
        # embedding-clearing entries and the no-op-save decision are added
        # inside the transaction below, against the freshest stored content
        # re-read under the write lock (a concurrent write between the
        # request-time read and the lock must not produce a stale baseline).
        update_fields = []
        params = []

        if body.content is not None:
            update_fields.append("content = ?")
            params.append(body.content)
        # scope/vault_id are added under the write lock below, from the
        # authorization of the row as it is there.
        # Explicit-null vs omitted (issue #515, AC19, extended to
        # category/source by issue #686, T1-02-K-02): a JSON null CLEARS the
        # column (SET ... = NULL), while an omitted field preserves the
        # stored value. The distinction is made via pydantic v2
        # model_fields_set: the field counts as "provided" when it was
        # explicitly sent, even when its validated value is None.
        # Documented asymmetry: the tags/expires_at before-validators
        # normalize "" to None (so an empty-string tags CLEARS), while
        # category/source have no such validator (an empty string stores
        # ''). The Memory page always sends null for cleared fields, so the
        # asymmetry is intentional and unchanged.
        if "category" in fields_set:
            update_fields.append("category = ?")
            params.append(body.category)
        if "tags" in fields_set:
            update_fields.append("tags = ?")
            params.append(body.tags)
        if "source" in fields_set:
            update_fields.append("source = ?")
            params.append(body.source)
        if body.importance is not None:
            # Value-guard (not fields_set) BY DESIGN: importance has no
            # meaningful cleared state, so explicit null preserves the stored
            # value — unlike category/tags/source/expires_at, whose
            # explicit-null clears are documented in the release notes.
            update_fields.append("importance = ?")
            params.append(body.importance)
        if "expires_at" in fields_set:
            update_fields.append("expires_at = ?")
            params.append(body.expires_at)

        if not update_fields and not scope_change:
            # No fields to update, just fetch and return current record
            cursor = await to_thread_on_connection(conn,
                conn.execute,
                """
                SELECT id, content, category, tags, source, importance, expires_at, created_at, updated_at, vault_id, scope
                FROM memories WHERE id = ?
                """,
                (memory_id,),
            )
            row = await to_thread_on_connection(conn, cursor.fetchone)
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"Memory with id {memory_id} not found"
                )
            return _memory_row_to_response(row)

        # One transaction covers the content UPDATE and the claim
        # invalidation (issue #686, T1-02-S-02): the helper opens BEGIN
        # IMMEDIATE and rolls both back on any failure, so the previously
        # stored content survives an invalidation error.
        try:
            async with _atomic_memory_write(conn):
                # Authoritative re-read under the write lock: no other writer
                # can commit between this read and our UPDATE. The optional
                # token is compared here (string equality on
                # CURRENT_TIMESTAMP has 1-second resolution, so same-second
                # races remain possible by design — a monotonic version
                # column would close them; no schema change here), and the
                # no-op-save baseline is refreshed from this same read.
                recheck = await to_thread_on_connection(conn,
                    conn.execute,
                    "SELECT updated_at, content, vault_id, scope, created_by "
                    "FROM memories WHERE id = ?",
                    (memory_id,),
                )
                fresh = await to_thread_on_connection(conn, recheck.fetchone)
                if fresh is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Memory with id {memory_id} not found",
                    )
                if (
                    body.expected_updated_at is not None
                    and body.expected_updated_at != fresh[0]
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Memory was modified by another session",
                    )
                # A concurrent write changed who may touch this row (e.g. its
                # author re-scoped it to personal): authorize again against
                # the row as it is now, answering as a fresh request would.
                fresh_auth_state = (fresh[2], fresh[3], fresh[4])
                if fresh_auth_state != auth_state:
                    memory_scope, target_vault_id, scope_change, leaves_vault = (
                        await _authorize_memory_update(
                            user, evaluate, memory_id, body, *fresh_auth_state
                        )
                    )
                memory_vault_id = fresh[2]
                # A memory still published in any vault wiki cannot become
                # personal: its wiki claims/pages stay readable by the
                # vault's readers (issue #1168).
                if (
                    scope_change
                    and body.scope == "personal"
                    and memory_scope != "personal"
                    and await to_thread_on_connection(conn,
                        _memory_published_to_wiki,
                        conn,
                        memory_id,
                        fresh[1],
                        memory_vault_id,
                    )
                ):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "This memory is published in a vault wiki. Remove its "
                            "wiki claims and pages first, then make it personal."
                        ),
                    )

                # No-op save detection (issue #515, AC27): the wiki-claim
                # invalidation below must only fire when the submitted
                # content actually differs from the stored content — an
                # identical-content save cannot have changed any derived
                # claim.
                content_changed = (
                    body.content is not None and body.content != fresh[1]
                )

                sql_fields = list(update_fields)
                sql_params = list(params)
                if scope_change:
                    sql_fields.append("scope = ?")
                    sql_params.append(body.scope)
                    sql_fields.append("vault_id = ?")
                    sql_params.append(target_vault_id)
                sql_params.append(memory_id)
                if content_changed and memory_store._has_embedding_columns(conn):
                    # Clear the stale embedding only when the content
                    # actually changed (issue #686, T1-02-S-03): an
                    # identical-content save keeps the stored vector.
                    # embed_and_store below recomputes best-effort after
                    # commit.
                    sql_fields.append("embedding = NULL")
                    sql_fields.append("embedding_model = NULL")

                sql = f"""
                    UPDATE memories
                    SET {", ".join(sql_fields)}, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """
                await to_thread_on_connection(conn, conn.execute, sql, sql_params)

                # Mark wiki claims stale since the source memory content
                # changed. No-op guard (issue #515, AC27): identical-content
                # saves keep sole-source claims active. The helper no longer
                # commits (DD-C009 / #108); our transaction commits it with
                # the content change or rolls both back.
                moves_to_another_vault = (
                    scope_change
                    and target_vault_id is not None
                    and target_vault_id != memory_vault_id
                )
                if content_changed or leaves_vault or moves_to_another_vault:
                    from app.services.wiki_store import WikiStore as _WikiStore

                    store = _WikiStore(conn)
                    claim_vaults = set()
                    if memory_vault_id is not None:
                        claim_vaults.add(memory_vault_id)
                    elif content_changed:
                        promotion = await to_thread_on_connection(
                            conn, store.get_memory_promotion, memory_id
                        )
                        if promotion is not None and promotion["page_id"] is not None:
                            claim_vaults.add(promotion["vault_id"])
                    if moves_to_another_vault:
                        claim_vaults.update(await to_thread_on_connection(
                            conn,
                            store.detach_memory_promotions,
                            memory_id,
                            memory_vault_id,
                            keep_vault_id=target_vault_id,
                        ))
                    for claim_vault in claim_vaults:
                        await to_thread_on_connection(
                            conn, store.mark_claims_stale_by_memory, memory_id, claim_vault
                        )
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to update memory %d", memory_id)
            raise HTTPException(status_code=500, detail="Failed to update memory")

        # If content changed, recompute embedding so semantic search stays fresh.
        # embed_and_store is best-effort: if the embedding service is down, FTS
        # fallback remains intact and the old embedding (now stale) is NULLed first
        # inside the method so searches won't use misleading vectors.
        if (
            content_changed
            and body.content is not None
            # "skipped" means no embedding service is configured at all — an
            # FTS-only deployment, not a degradation to warn about.
            and getattr(memory_store, "embedding_service", None) is not None
        ):
            try:
                outcome = await memory_store.embed_and_store(memory_id, body.content)
                if outcome != "stored":
                    logger.warning(
                        "Memory update left the row without an embedding "
                        "(id=%s, outcome=%s); dense recall degraded to "
                        "FTS-only for this row (healed by the startup "
                        "backfill task, the periodic embed-heal task, or "
                        "the superadmin backfill route)",
                        memory_id,
                        outcome,
                    )
            except Exception:
                logger.warning(
                    "Could not recompute embedding for memory %d after "
                    "content update; dense recall degraded to FTS-only for "
                    "this row (healed by the startup backfill task, the "
                    "periodic embed-heal task, or the superadmin backfill "
                    "route)",
                    memory_id,
                )

        # Fetch updated record
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            """
            SELECT id, content, category, tags, source, importance, expires_at, created_at, updated_at, vault_id, scope
            FROM memories WHERE id = ?
            """,
            (memory_id,),
        )
        row = await to_thread_on_connection(conn, cursor.fetchone)

        # Race condition fix: check if row is None after fetch
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"Memory with id {memory_id} not found"
            )

        return _memory_row_to_response(row)
    except HTTPException:
        raise
    except (sqlite3.Error, OSError):
        logger.exception("Database error during memory update")
        raise HTTPException(status_code=500, detail="Failed to update memory")


@router.delete("/memories/{memory_id}")
@limiter.limit(settings.memory_mutation_rate_limit)
async def delete_memory(
    request: Request,
    memory_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Delete a memory.

    Deletes the memory with the given id from the database.
    Returns 404 if the memory is not found.
    """
    # Check if memory exists and get vault_id
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        "SELECT id, vault_id, scope, created_by FROM memories WHERE id = ?",
        (memory_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Memory with id {memory_id} not found"
        )

    # Check vault admin permission
    memory_vault_id = row[1]
    # Global memories (vault_id IS NULL) are admin-only (issue #404);
    # personal memories belong to their author alone (issue #1168).
    await _authorize_existing_memory(
        user,
        evaluate,
        memory_id,
        memory_vault_id,
        row[2],
        row[3],
        "admin",
        "No admin access to this vault",
    )

    # Mark wiki claims stale and delete the memory in ONE transaction
    # (issue #686, T1-02-S-01 / T1-02-K-09): the helper opens BEGIN
    # IMMEDIATE and rolls everything back on any failure — an outermost
    # SAVEPOINT RELEASE on these connections would commit the marking before
    # the DELETE runs, and a marking failure must abort the delete rather
    # than fall through to it (DD-C009 / #108 contract, now actually held).
    try:
        async with _atomic_memory_write(conn):
            # Authoritative re-read under the write lock (issue #1168): a
            # concurrent re-scope (e.g. the author making it personal) must
            # be authorized against the row as it is now, answering as a
            # fresh request would.
            recheck = await to_thread_on_connection(conn,
                conn.execute,
                "SELECT vault_id, scope, created_by FROM memories WHERE id = ?",
                (memory_id,),
            )
            fresh = await to_thread_on_connection(conn, recheck.fetchone)
            if fresh is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Memory with id {memory_id} not found",
                )
            if tuple(fresh) != (row[1], row[2], row[3]):
                await _authorize_existing_memory(
                    user,
                    evaluate,
                    memory_id,
                    fresh[0],
                    fresh[1],
                    fresh[2],
                    "admin",
                    "No admin access to this vault",
                )
            from app.services.wiki_store import WikiStore as _WikiStore

            store = _WikiStore(conn)
            memory_vault_id = fresh[0]
            claim_vaults = await to_thread_on_connection(
                conn, store.detach_memory_promotions, memory_id, memory_vault_id
            )
            if memory_vault_id is not None:
                claim_vaults.add(memory_vault_id)
            for source_vault_id in claim_vaults:
                await to_thread_on_connection(
                    conn, store.mark_claims_stale_by_memory, memory_id, source_vault_id
                )
            cursor = await to_thread_on_connection(conn,
                conn.execute, "DELETE FROM memories WHERE id = ?", (memory_id,)
            )
            # In-transaction re-check (mirrors update_memory): if another
            # request deleted the row between the pre-check and our write
            # lock, surface 404 instead of a success for a row we did not
            # delete.
            if cursor.rowcount == 0:
                raise HTTPException(
                    status_code=404,
                    detail=f"Memory with id {memory_id} not found",
                )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to delete memory %d", memory_id)
        raise HTTPException(status_code=500, detail="Failed to delete memory")

    return {"message": f"Memory {memory_id} deleted successfully", "forgotten": True}


async def _authorize_memory_search(
    evaluate: Callable, user: dict, vault_id: Optional[int]
) -> None:
    """Enforce vault read access for memory search/list operations.

    - vault_id=N → require read access on vault N.
    - vault_id=None → admin/superadmin only (broad search across all vaults).
    """
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="No read access to this vault")
    else:
        if user.get("role") not in ("superadmin", "admin"):
            raise HTTPException(
                status_code=403,
                detail="Searching memories across all vaults requires admin access. Please specify a vault_id.",
            )


@router.get("/memories/search", response_model=MemorySearchResponse)
async def search_memories(
    query: str = Query(
        ...,
        min_length=1,
        max_length=10000,
        description=(
            "Search query string (capped at 10000 chars, matching memory "
            "content — issue #939)"
        ),
    ),
    limit: int = Query(5, ge=1, le=100, description="Maximum number of results"),
    vault_id: Optional[int] = Query(None, description="Filter by vault ID"),
    conn: sqlite3.Connection = Depends(get_db),
    memory_store: MemoryStore = Depends(get_memory_store),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _: None = Depends(require_model_ready),
):
    """
    Search memories using full-text search.

    Uses MemoryStore.search_memories to search memories via FTS5.
    Returns matching memories ordered by relevance.

    Authorization: requires vault read access when vault_id is provided;
    admin/superadmin only when vault_id is omitted (cross-vault search).
    Global memories (vault_id IS NULL) are only returned to admin/superadmin
    callers (issue #404, MEDIUM-11).
    """
    await _authorize_memory_search(evaluate, user, vault_id)
    results = await _perform_memory_search(
        memory_store,
        query,
        limit,
        vault_id,
        include_global=_is_admin(user),
        user_id=_author_id(user),
    )
    return MemorySearchResponse(results=results, total=len(results))


@router.post("/memories/search", response_model=MemorySearchResponse)
async def search_memories_post(
    request: MemorySearchRequest,
    memory_store: MemoryStore = Depends(get_memory_store),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
    _: None = Depends(require_model_ready),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Search memories via POST (request body).

    Authorization: requires vault read access when vault_id is provided;
    admin/superadmin only when vault_id is omitted (cross-vault search).
    Global memories (vault_id IS NULL) are only returned to admin/superadmin
    callers (issue #404, MEDIUM-11).
    """
    await _authorize_memory_search(evaluate, user, request.vault_id)
    # Handle empty or whitespace-only queries gracefully
    if not request.query or not request.query.strip():
        return MemorySearchResponse(results=[], total=0)
    results = await _perform_memory_search(
        memory_store,
        request.query,
        request.limit,
        request.vault_id,
        include_global=_is_admin(user),
        user_id=_author_id(user),
    )
    return MemorySearchResponse(results=results, total=len(results))


@router.post("/memories/backfill-embeddings")
async def backfill_memory_embeddings(
    memory_store: MemoryStore = Depends(get_memory_store),
    user: dict = Depends(get_current_active_user),
    _csrf_token: str = Depends(csrf_protect),
):
    """Trigger embedding backfill for memories missing embeddings or with stale models.

    Superadmin only. Runs synchronously and returns a progress summary.
    Single-flight (issue #686, T1-02-S2-07): concurrent requests serialize
    on a per-loop lock so at most one backfill runs at a time per process.
    """
    if user.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    async with _get_backfill_lock(memory_store):
        summary = await memory_store.backfill_missing_embeddings()
    return {"status": "complete", "summary": summary}
