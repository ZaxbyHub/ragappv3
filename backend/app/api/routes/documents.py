"""
Documents API routes for file management and processing.

Provides endpoints for listing documents, uploading files, scanning directories,
and managing document processing status.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import sqlite3
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Callable, List, Mapping, Optional, Sequence

import aiofiles
from fastapi import (
    APIRouter,
    Body,
    Depends,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import (
    UserRole,
    get_background_processor,
    get_current_active_user,
    get_current_user_or_service_account,
    get_db,
    get_db_pool,
    get_embedding_service,
    get_evaluate_policy,
    get_secret_manager,
    get_settings,
    get_user_accessible_vault_ids,
    get_vector_store,
    require_admin_role,
    require_ingest_ready,
    require_vault_permission,
)
from app.config import Settings, settings
from app.limiter import limiter
from app.models.database import SQLiteConnectionPool
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.security import csrf_protect
from app.services.artifact_store import (
    RASTER_MIME_ALLOWLIST,
    compute_asset_rel_path,
    resolve_confined,
    sniff_raster_mime,
)
from app.services.atomic_write import temp_sibling
from app.services.background_tasks import BackgroundProcessor
from app.services.document_processor import (
    DocumentProcessingError,
    DocumentProcessor,
    DuplicateFileError,
)
from app.services.embeddings import EmbeddingService
from app.services.fts_query import FTS_SNIPPET_MAX_COLUMN_BYTES, build_fts_match_query
from app.services.job_lease import redact_legacy_result_json
from app.services.near_duplicates import (
    clear_file_centroid,
    get_near_duplicate_group,
)
from app.services.secret_manager import SecretManager
from app.services.upload_path import UploadPathProvider
from app.services.upload_validation import (
    _IMAGE_MAGIC_BYTES,
    _MAGIC_BYTES,  # noqa: F401  # re-exported: referenced by existing tests
    _OOXML_REQUIRED_MEMBERS,
    _check_image_magic,
    _check_magic_bytes,
    _validate_ooxml_member,
    secure_filename,
    validate_image_content,
)
from app.services.vector_store import VectorStore, _list_table_names

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/documents", tags=["documents"])


async def _optional_current_user(
    request: Request,
    authorization: str | None = Header(None),
    db: sqlite3.Connection = Depends(get_db),
) -> dict | None:
    """Try to get JWT user, return None if auth is disabled or token invalid."""
    if not settings.users_enabled or not authorization:
        return None
    try:
        return await get_current_active_user(
            request=request, authorization=authorization, db=db
        )
    except HTTPException:
        return None


def _record_document_action(
    file_id: int,
    action: str,
    status: str,
    user_id: str,
    secret_manager: SecretManager,
    conn: sqlite3.Connection,
) -> None:
    key, key_version = secret_manager.get_hmac_key()
    message = f"{file_id}|{action}|{status}|{user_id}"
    digest = hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()
    conn.execute(
        """
        INSERT INTO document_actions(file_id, action, status, user_id, hmac_sha256)
        VALUES (?, ?, ?, ?, ?)
        """,
        (file_id, action, status, user_id, digest),
    )


def _user_id_str(user: dict | None) -> str:
    if user and user.get("id"):
        return str(user["id"])
    return "unknown"


async def _safe_record_action(
    file_id: int,
    action: str,
    status: str,
    user: dict | None,
    secret_manager: Optional[SecretManager],
    conn: sqlite3.Connection,
) -> None:
    """Best-effort HMAC audit log against the request connection (DD-C010).

    Never raises — auditing must not break the user-facing operation. No-op when
    ``secret_manager`` is unavailable (e.g. before lifespan startup).
    """
    if secret_manager is None:
        return
    try:
        await to_thread_on_connection(conn,
            _record_document_action,
            file_id,
            action,
            status,
            _user_id_str(user),
            secret_manager,
            conn,
        )
        await to_thread_on_connection(conn, conn.commit)
    except Exception as exc:  # noqa: BLE001 — audit failures must not propagate
        logger.warning(
            "Audit logging failed (%s/%s) for file_id=%s: %s",
            action,
            status,
            file_id,
            exc,
        )


async def _record_upload_audit(
    file_id: int,
    user: dict | None,
    secret_manager: Optional[SecretManager],
    conn: sqlite3.Connection,
) -> None:
    """Best-effort upload audit on the request connection (DD-C010).

    The upload handlers hold the request-scoped ``Depends(get_db)``
    connection through their ``require_vault_permission`` auth chain, so the
    single INSERT runs on that same connection instead of borrowing a second
    pooled one (issue #1217). A failed write rolls back what it opened so the
    shared connection is never left mid-transaction.

    No-op when ``secret_manager`` is unavailable (e.g. before lifespan startup)."""
    if secret_manager is None:
        return

    def _write() -> None:
        try:
            _record_document_action(
                file_id, "upload", "success", _user_id_str(user), secret_manager, conn
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    try:
        await to_thread_on_connection(conn, _write)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Upload audit logging failed for file_id=%s: %s", file_id, exc)


async def require_document_admin(
    user: dict = Depends(get_current_active_user),
    conn: sqlite3.Connection = Depends(get_db),
    evaluate: Callable = Depends(get_evaluate_policy),
) -> dict:
    """Gate for cross-vault document admin operations (e.g. batch delete).

    Allows application admins/superadmins, or any user who holds admin
    permission on at least one accessible vault. Per-file vault-admin checks
    inside the handler still apply — this is a coarse pre-filter so a caller
    with no admin capability anywhere is rejected before the request body is
    even parsed (returning 403 rather than leaking a 422 / empty result).
    """
    if UserRole.level(user.get("role", "")) >= UserRole.ADMIN:
        return user
    vault_ids = await get_user_accessible_vault_ids(user, conn)
    for vault_id in vault_ids:
        if await evaluate(user, "vault", vault_id, "admin"):
            return user
    raise HTTPException(status_code=403, detail="Admin access required")


@router.post("/admin/retry/{file_id}")
@limiter.limit(settings.admin_rate_limit)
async def retry_document(
    file_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_admin_role),
    csrf_token: str = Depends(csrf_protect),
    secret_manager: SecretManager = Depends(get_secret_manager),
    background_processor: BackgroundProcessor = Depends(get_background_processor),
    current_user: dict | None = Depends(_optional_current_user),
    _ingest_gate: VectorStore = Depends(require_ingest_ready),
) -> dict:
    principal = current_user if current_user and current_user.get("id") else user
    user_id = _user_id_str(principal)
    try:
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            "SELECT file_path, vault_id FROM files WHERE id = ?",
            (file_id,),
        )
        row = await to_thread_on_connection(conn, cursor.fetchone)
        if not row:
            raise HTTPException(status_code=404, detail="Document not found")
        # Ensure processor is running
        if not background_processor.is_running:
            await background_processor.start()
        # Issue #702 / P02-SK2-14: file-scoped dedupe — in lease mode the
        # durable row IS the queue entry, so a second retry call must see the
        # first call's non-terminal job and answer "already_in_progress"
        # instead of inserting a second jobs row for the same file.
        enqueued = await background_processor.enqueue(
            row["file_path"],
            vault_id=row["vault_id"],
            file_id=file_id,
            _dedupe_existing_job=True,
            attempt_metadata={
                "actor_id": user_id,
                "batch_id": None,
                "original_filename": row["file_path"].replace("\\", "/").rsplit("/", 1)[-1],
                "origin": "retry",
            } if user_id != "unknown" else None,
        )
        retry_status = "scheduled" if enqueued else "already_in_progress"
        await to_thread_on_connection(conn,
            _record_document_action,
            file_id,
            "retry",
            retry_status,
            user_id,
            secret_manager,
            conn,
        )
        await to_thread_on_connection(conn, conn.commit)
        return {"file_id": file_id, "status": retry_status}
    except HTTPException:
        raise
    except (sqlite3.Error, OSError, RuntimeError):
        logger.exception("Error reprocessing document %d", file_id)
        await to_thread_on_connection(conn,
            _record_document_action,
            file_id,
            "retry",
            "error",
            user_id,
            secret_manager,
            conn,
        )
        await to_thread_on_connection(conn, conn.commit)
        raise HTTPException(status_code=500, detail="Retry failed")


@router.post("/{file_id}/cancel")
@limiter.limit(settings.admin_rate_limit)
async def cancel_document_ingest(
    file_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
    background_processor: BackgroundProcessor = Depends(get_background_processor),
    db_pool: SQLiteConnectionPool = Depends(get_db_pool),
) -> dict:
    """Cancel a pending/processing document ingest (issue #783).

    Auth mirrors the delete route's per-file gate (vault admin on the file's
    vault). ``indexed``/``partial``/``error`` rows are terminal — 409 with
    data untouched (the retry route owns error recovery). A live cancel
    marks the worker's between-steps gates and cancels still-queued items
    (synchronous call — no await), then lands the new terminal status
    ``cancelled`` under a guarded UPDATE so a worker completing in the race
    window can never be overwritten; rowcount 0 re-reads and answers
    idempotently (200 when now cancelled — concurrent double-cancel) or
    refuses (409). The worker unwinds with no orphan atoms or vectors.
    """
    from app.services.document_progress import (
        PHASE_CANCELLED,
        clear_progress,
    )

    cursor = await to_thread_on_connection(conn,
        conn.execute,
        "SELECT status, vault_id FROM files WHERE id = ?",
        (file_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Document with id {file_id} not found"
        )

    file_vault_id = row["vault_id"]
    if not await evaluate(user, "vault", file_vault_id, "admin"):
        raise HTTPException(status_code=403, detail="Insufficient vault permissions")

    current_status = row["status"]
    if current_status in ("indexed", "partial", "error"):
        await _safe_record_action(
            file_id,
            "cancel",
            "refused-terminal",
            user,
            getattr(request.app.state, "secret_manager", None),
            conn,
        )
        raise HTTPException(
            status_code=409,
            detail="Ingest already finished; nothing to cancel",
        )
    if current_status == "cancelled":
        await _safe_record_action(
            file_id,
            "cancel",
            "already-cancelled",
            user,
            getattr(request.app.state, "secret_manager", None),
            conn,
        )
        await to_thread_on_connection(conn, conn.commit)
        return {"file_id": file_id, "status": "cancelled"}

    # pending / processing: registry + queued-item cancellation first
    # (synchronous by contract — see request_ingest_cancel), then the
    # guarded status flip.
    background_processor.request_ingest_cancel(file_id)
    landed = False
    reread_status = None
    try:
        update_cursor = await to_thread_on_connection(conn,
            conn.execute,
            "UPDATE files SET status = 'cancelled', processed_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND status IN ('pending', 'processing')",
            (file_id,),
        )
        landed = update_cursor.rowcount > 0
        if not landed:
            # Raced: the worker settled between the read and the flip. Decide
            # idempotently from the row's actual terminal state.
            recheck = await to_thread_on_connection(conn,
                conn.execute, "SELECT status FROM files WHERE id = ?", (file_id,)
            )
            reread_row = await to_thread_on_connection(conn, recheck.fetchone)
            reread_status = None if reread_row is None else reread_row["status"]
    except sqlite3.Error:
        # The registry/queued-item mutation already happened; a refused or
        # failed flip must not leave it behind (issue #783 review PRR-016).
        background_processor.clear_ingest_cancel(file_id)
        raise
    if not landed:
        if reread_status == "cancelled":
            return {"file_id": file_id, "status": "cancelled"}
        # Refused: undo the registry mark and the queued-item cancellation
        # intent so a refused request leaves no cancel state behind
        # (issue #783 review PRR-001-residue / Copilot EXT-001).
        background_processor.clear_ingest_cancel(file_id)
        await _safe_record_action(
            file_id,
            "cancel",
            "refused-completed",
            user,
            getattr(request.app.state, "secret_manager", None),
            conn,
        )
        raise HTTPException(
            status_code=409,
            detail="Ingest already finished; nothing to cancel",
        )
    await to_thread_on_connection(conn, conn.commit)
    # Land the truthful terminal phase with the counters cleared in the same
    # style as the worker unwind — a queued cancel never reaches the worker,
    # so the route owns this row's phase (issue #783 review PRR-005).
    await clear_progress(
        db_pool,
        file_id,
        phase=PHASE_CANCELLED,
        phase_message="Cancelled by user",
    )
    await _safe_record_action(
        file_id,
        "cancel",
        "success",
        user,
        getattr(request.app.state, "secret_manager", None),
        conn,
    )
    await to_thread_on_connection(conn, conn.commit)
    return {"file_id": file_id, "status": "cancelled"}


@router.post("/{file_id}/retry-chunks")
@limiter.limit(settings.admin_rate_limit)
async def retry_failed_chunks(
    file_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_admin_role),
    evaluate: Callable = Depends(get_evaluate_policy),
    csrf_token: str = Depends(csrf_protect),
    vector_store: VectorStore = Depends(get_vector_store),
    _ingest_gate: VectorStore = Depends(require_ingest_ready),
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    db_pool: SQLiteConnectionPool = Depends(get_db_pool),
    secret_manager: SecretManager = Depends(get_secret_manager),
    current_user: dict | None = Depends(_optional_current_user),
) -> dict:
    """Re-embed and re-index only the chunks that failed during ingest (Issue #396).

    Unlike the whole-document retry above, this targets only the chunks recorded
    in ``failed_chunks`` for a file whose status is ``indexed`` (partial-failure
    case). Returns 409 when the file is not in a retryable state.
    """
    # Verify the file exists and retryable; fetch vault_id for the per-file
    # admin authz check. require_admin_role is only a coarse pre-filter
    # ("admin of any vault") — a scoped vault admin must still be admin of the
    # vault that owns this file, matching toggle_file_enrichment / delete_document.
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        "SELECT status, vault_id FROM files WHERE id = ?",
        (file_id,),
    )
    file_row = await to_thread_on_connection(conn, cursor.fetchone)
    if file_row is None:
        raise HTTPException(status_code=404, detail="Document not found")

    if not await evaluate(user, "vault", file_row["vault_id"], "admin"):
        raise HTTPException(status_code=403, detail="Insufficient vault permissions")

    processor = DocumentProcessor(
        chunk_size_chars=settings.chunk_size_chars,
        chunk_overlap_chars=settings.chunk_overlap_chars,
        vector_store=vector_store,
        embedding_service=embedding_service,
        pool=db_pool,
    )

    user_id = (
        str(current_user["id"])
        if current_user and current_user.get("id")
        else user.get("id", "unknown")
    )
    try:
        result = await processor.retry_failed_chunks(file_id)
    except ValueError as exc:
        # Not retryable (status != 'indexed' or file missing) → 409.
        await to_thread_on_connection(conn,
            _record_document_action,
            file_id,
            "retry-chunks",
            "rejected",
            user_id,
            secret_manager,
            conn,
        )
        await to_thread_on_connection(conn, conn.commit)
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception:
        logger.exception("Error retrying failed chunks for document %d", file_id)
        await to_thread_on_connection(conn,
            _record_document_action,
            file_id,
            "retry-chunks",
            "error",
            user_id,
            secret_manager,
            conn,
        )
        await to_thread_on_connection(conn, conn.commit)
        raise HTTPException(status_code=500, detail="Retry-chunks failed")

    await to_thread_on_connection(conn,
        _record_document_action,
        file_id,
        "retry-chunks",
        "ok",
        user_id,
        secret_manager,
        conn,
    )
    await to_thread_on_connection(conn, conn.commit)
    return {"file_id": file_id, **result}


class DocumentResponse(BaseModel):
    """Response model for a document record - frontend compatible."""

    id: int
    file_name: str
    filename: str  # Frontend alias
    file_path: str
    vault_id: Optional[int] = None
    status: str
    chunk_count: int
    chunks_failed: int = 0  # Chunks dropped due to embedding failures (Issue #221)
    failed_chunks: int = 0  # Count of failed chunks eligible for retry (Issue #396)
    failed_chunk_ids: List[int] = Field(
        default_factory=list
    )  # Chunk indices (Issue #396)
    size: Optional[int] = None  # Frontend expects size
    created_at: Optional[str]
    processed_at: Optional[str]
    error_message: Optional[str] = None
    phase: Optional[str] = None
    phase_message: Optional[str] = None
    progress_percent: Optional[float] = None
    processed_units: Optional[int] = None
    total_units: Optional[int] = None
    unit_label: Optional[str] = None
    phase_started_at: Optional[str] = None
    processing_started_at: Optional[str] = None
    enrichment_status: Optional[str] = None
    enrichment_error: Optional[str] = None
    enrichment_enabled: Optional[bool] = (
        None  # Per-file override (null=inherit vault/global)
    )
    effective_enrichment_enabled: bool = False  # Resolved effective state
    # Advisory near-duplicate group (issue #513 W26): shared group_id when this
    # file's chunk-embedding centroid is near-identical to another file's in
    # the vault. Purely informational — null when no group was assigned.
    near_duplicate_group: Optional[str] = None
    # Truthful partial-success marker (issue #514 AC19): 1 when ingest
    # completed with at least one failed chunk while retrievable content
    # exists (mirrors files.partial_embeddings).
    partial_embeddings: Optional[int] = 0
    # Structured parse-quality diagnostics (issue #514 PRODUCT-ENH-06):
    # page coverage / low-content pages / OCR use / recovered structures.
    # None until a diagnostics-aware parse has run for the file.
    extraction_diagnostics: Optional[dict] = None
    metadata: Optional[dict] = None  # Frontend expects metadata
    tags: List[dict] = Field(default_factory=list)  # Assigned organization tags
    folder_id: Optional[int] = None  # Folder the document is filed in (null = unfiled)
    # Issue #1343 AC5: the older file this one supersedes (same vault). Once
    # this file is fully indexed, the older file is hidden from retrieval
    # unless explicitly selected. Populated by GET /documents, the
    # single-document read and the supersedes PUT.
    supersedes_file_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class DocumentListResponse(BaseModel):
    """Response model for listing documents - frontend compatible with total."""

    documents: List[DocumentResponse]
    total: int


class DocumentStatsResponse(BaseModel):
    """Response model for document statistics - frontend compatible."""

    total_documents: int  # Frontend expects this field
    total_chunks: int
    total_size_bytes: int = 0  # Frontend expects this field
    documents_by_status: dict = Field(
        default_factory=dict
    )  # Frontend expects this field
    total_files: int = 0  # Backward compatibility alias
    status: str = "success"


class UploadResponse(BaseModel):
    """Response model for file upload - frontend compatible."""

    file_id: int
    file_name: str
    id: int  # Frontend alias for file_id
    filename: str  # Frontend alias for file_name
    status: str
    message: str


class ScanResponse(BaseModel):
    """Response model for directory scan - frontend compatible."""

    files_enqueued: int
    status: str
    message: str
    added: int  # Frontend alias for files_enqueued
    scanned: int  # Frontend expects this field (total files scanned)
    errors: List[str] = Field(default_factory=list)  # Frontend expects this field


class DeleteResponse(BaseModel):
    """Response model for document deletion."""

    file_id: int
    status: str
    message: str


class BatchDeleteResponse(BaseModel):
    """Response model for batch document deletion."""

    deleted_count: int
    failed_ids: List[str]


class DeleteAllVaultResponse(BaseModel):
    """Response model for deleting all documents in a vault."""

    deleted_count: int
    vault_id: int


class ReindexRequest(BaseModel):
    """Request model for triggering a document reindex job."""

    vault_id: Optional[int] = None


class ReindexResponse(BaseModel):
    """Response model for a reindex job creation."""

    job_id: int
    status: str
    vault_id: Optional[int] = None


class ReindexJobStatusResponse(BaseModel):
    """Response model for reindex job status."""

    id: int
    vault_id: Optional[int] = None
    trigger_type: Optional[str] = None
    trigger_id: Optional[str] = None
    status: str
    error: Optional[str] = None
    result_json: Optional[str] = None
    input_json: Optional[str] = None
    retry_count: int = 0
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    # issue #1010: True for a RUNNING row whose progress watermark
    # (progress_at, falling back to started_at/created_at) is older than
    # jobs_stall_timeout_seconds — a machine-readable no-progress signal.
    # A dead worker's row ALSO reads stalled=1 until the janitor's
    # heartbeat-age arm flips it out of 'running'; the watchdog (not the
    # reader) is what distinguishes live-stalled from dead.
    stalled: bool = False


class ReindexJobListResponse(BaseModel):
    """Recent reindex jobs for the Activity tray's reindex family (#784)."""

    jobs: List[ReindexJobStatusResponse]


class SupersedesRequest(BaseModel):
    """Body of PUT /documents/{file_id}/supersedes (issue #1343 AC5).

    ``supersedes_file_id``: the older file in the same vault that this file
    replaces, or null to clear the link.
    """

    # Bounded to SQLite's INTEGER range: a larger id is a 422, not a 500.
    supersedes_file_id: Optional[int] = Field(..., ge=1, le=2**63 - 1)


class FileEnrichmentToggleRequest(BaseModel):
    """Request model for toggling per-file enrichment override.

    enabled: True  → file-level ON (overrides vault/global)
    enabled: False → file-level OFF (overrides vault/global)
    enabled: null  → clears override, falls back to vault/global
    """

    enabled: Optional[bool] = Field(
        None,
        description="True=enable for file, False=disable for file, null=inherit vault/global",
    )


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _allowed_document_roots(settings_dep: Settings, vault_id: int) -> list[Path]:
    return [
        settings_dep.vault_uploads_dir(vault_id),
        settings_dep.vault_documents_dir(vault_id),
        settings_dep.uploads_dir,
        settings_dep.documents_dir,
        settings_dep.library_dir,
    ]


_SORT_COLUMNS = {
    "created_at": "created_at",
    "file_name": "file_name COLLATE NOCASE",
    "file_size": "file_size",
    "status": "status",
}


def _build_order_clause(sort_by: str, sort_order: str) -> str:
    """Build a safe ORDER BY clause from whitelisted column + direction.

    Both inputs are validated against fixed allowlists, so the returned string
    never contains caller-controlled SQL. Unknown values fall back to the
    default (created_at DESC). A stable secondary key on id keeps pagination
    deterministic when the primary key has ties.
    """
    column = _SORT_COLUMNS.get(sort_by, _SORT_COLUMNS["created_at"])
    direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"
    return f"ORDER BY {column} {direction}, id {direction}"


def _near_duplicate_group_for(conn: sqlite3.Connection, file_id: int) -> Optional[str]:
    """Advisory near-duplicate group for a single document (issue #513 W26).

    Best-effort by construction: the field is pure metadata, so a missing
    ``document_near_dups`` table (pre-migration database) degrades to null
    rather than failing the read.
    """
    try:
        return get_near_duplicate_group(conn, file_id)
    except sqlite3.Error:
        return None


def _near_duplicate_groups_for(conn: sqlite3.Connection, file_ids: List[int]) -> dict:
    """Advisory near-duplicate groups for a page of documents in ONE query.

    Batched companion of ``_near_duplicate_group_for`` so list projections
    never pay an N+1 lookup per row. Returns ``{file_id: group_id}`` for the
    files that carry a group; best-effort like the single-file helper.
    """
    if not file_ids:
        return {}
    try:
        placeholders = ",".join("?" * len(file_ids))
        rows = conn.execute(
            "SELECT file_id, group_id FROM document_near_dups "
            f"WHERE file_id IN ({placeholders}) AND group_id IS NOT NULL",  # nosec B608 — placeholders is a fixed '?,?,...' literal, ids are bound
            tuple(file_ids),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {int(row[0]): str(row[1]) for row in rows}


def _clear_near_duplicate_centroid(conn: sqlite3.Connection, file_id: int) -> None:
    """Drop a file's advisory near-duplicate centroid row (issue #513 W26).

    Best-effort: advisory metadata must never block a document delete. Runs on
    the caller's connection/transaction so the centroid dies with its file.
    """
    try:
        clear_file_centroid(conn, file_id)
    except sqlite3.Error as exc:
        logger.warning(
            "Failed to clear near-duplicate centroid for file_id=%s: %s",
            file_id,
            exc,
        )


def _parse_extraction_diagnostics(raw: Optional[str]) -> Optional[dict]:
    """Parse ``files.extraction_diagnostics`` JSON into a dict.

    Degrades to None on a malformed or legacy (non-dict) value — diagnostics
    are advisory parse metadata and must never fail a status/list read.
    """
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _vault_relative_file_path(raw_file_path: str) -> str:
    """Project the stored upload path to a vault-relative path (issue #562).

    The API must not echo server-absolute filesystem paths. Stored values look
    like ``<data_dir>/vaults/<vault_id>/uploads/<name>``: the server prefix up
    to ``/vaults/`` is stripped, dot segments are collapsed, and the result
    (vault id first, e.g. ``7/uploads/name``) carries no server-absolute
    prefix. Stored values without the marker — including already-relative
    ones — fall back to the bare file name, so the response never grows a
    server prefix it did not already have.
    """
    normalized = raw_file_path.replace("\\", "/")
    marker = "/vaults/"
    start = normalized.find(marker)
    if start != -1:
        remainder = normalized[start + len(marker) :]
        if "/" in remainder:
            # Collapse '.'/'..' segments so a malformed stored row cannot
            # project server structure into the response.
            parts = [p for p in remainder.split("/") if p not in ("", ".")]
            while ".." in parts:
                idx = parts.index("..")
                if idx == 0:
                    parts.pop(0)
                else:
                    del parts[idx - 1 : idx + 1]
            if parts:
                return "/".join(parts)
    return normalized.rsplit("/", 1)[-1]


def _resolve_page_enrichment(
    conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]
) -> dict:
    """Effective enrichment for a page of rows in ONE query (issue #697).

    Batched companion of ``is_enrichment_enabled_for_file`` so page/list
    projections never pay a synchronous pooled checkout per row on the event
    loop (the same shape as ``_near_duplicate_groups_for``). Only rows that
    have a vault and NO file-level override need resolution; for those, the
    precedence is vault override else global — identical to the helpers'
    semantics. The map is pre-seeded with every distinct vault_id in scope
    (defaulting to the global setting, which also covers orphaned vault ids),
    then overlaid with the vaults query, so callers can resolve every row from
    the map without falling back to the per-file helper.
    """
    from app.config import settings

    def _needs_resolution(row: sqlite3.Row) -> bool:
        keys = row.keys()
        if "vault_id" not in keys or "id" not in keys:
            return False
        if row["vault_id"] is None:
            return False
        return (
            row["enrichment_enabled"] if "enrichment_enabled" in keys else None
        ) is None

    needed_vaults = {row["vault_id"] for row in rows if _needs_resolution(row)}
    if not needed_vaults:
        return {}
    vault_overrides: dict = {
        vid: settings.chunk_enrichment_enabled for vid in needed_vaults
    }
    try:
        placeholders = ",".join("?" * len(needed_vaults))
        override_rows = conn.execute(
            "SELECT id, enrichment_enabled FROM vaults "
            f"WHERE id IN ({placeholders}) AND enrichment_enabled IS NOT NULL",  # nosec B608 — placeholders is a fixed '?,?..' literal, ids are bound
            tuple(sorted(needed_vaults)),
        ).fetchall()
        vault_overrides.update({int(r[0]): bool(r[1]) for r in override_rows})
    except sqlite3.Error:
        # Vault lookup failed for the batch: the pre-seeded global defaults
        # stand for every vault id, matching the helpers' DB-error fallback —
        # logged, never silent, because an explicit vault opt-out may be
        # overridden here (issue #697 / T1-25-KR-17).
        logger.warning(
            "Batched vault enrichment override lookup failed for %d vault(s) "
            "(vault_ids=%s); falling back to the global "
            "chunk_enrichment_enabled setting",
            len(needed_vaults),
            sorted(needed_vaults),
            exc_info=True,
        )
    result: dict = {}
    for row in rows:
        if _needs_resolution(row):
            result[row["id"]] = vault_overrides[row["vault_id"]]
    return result


def _row_to_document_response(
    row: sqlite3.Row,
    *,
    enrichment_map: Optional[Mapping[int, bool]] = None,
) -> DocumentResponse:
    """Convert a database row to a DocumentResponse.

    ``enrichment_map`` (issue #697): precomputed effective-enrichment values
    keyed by file id, produced off the event loop by
    ``_resolve_page_enrichment``. Route handlers pass it so no per-row
    synchronous pooled checkout happens on the loop; the per-file helper
    fallback below remains only for standalone/direct use outside route
    handlers (it is unreachable from async frames in this module).
    """
    keys = row.keys()
    file_name = row["file_name"]
    chunk_count = row["chunk_count"] or 0
    chunks_failed = (row["chunks_failed"] if "chunks_failed" in keys else 0) or 0
    failed_chunks_count = row["failed_chunks"] if "failed_chunks" in keys else None
    failed_chunk_ids_raw = (
        row["failed_chunk_ids"] if "failed_chunk_ids" in keys else None
    )
    # Parse failed_chunk_ids: may come from json_group_array (JSON string like
    # "[0,3]" or sqlite json_group_array output "[0,3]"), or be None.
    failed_chunk_ids: List[int] = []
    if failed_chunk_ids_raw is not None:
        try:
            import json as _json

            parsed = _json.loads(failed_chunk_ids_raw)
            if isinstance(parsed, list):
                failed_chunk_ids = [int(x) for x in parsed]
        except (ValueError, TypeError):
            failed_chunk_ids = []
    # Fallback: count derived from ids list when the correlated subquery wasn't
    # included in the SELECT.
    if failed_chunks_count is None:
        failed_chunks_count = len(failed_chunk_ids)
    status = row["status"]
    error_message = row["error_message"] if "error_message" in keys else None
    phase = row["phase"] if "phase" in keys else None
    phase_message = row["phase_message"] if "phase_message" in keys else None
    progress_percent = row["progress_percent"] if "progress_percent" in keys else None
    processed_units = row["processed_units"] if "processed_units" in keys else None
    total_units = row["total_units"] if "total_units" in keys else None
    unit_label = row["unit_label"] if "unit_label" in keys else None
    phase_started_at = row["phase_started_at"] if "phase_started_at" in keys else None
    processing_started_at = (
        row["processing_started_at"] if "processing_started_at" in keys else None
    )
    enrichment_status = (
        row["enrichment_status"] if "enrichment_status" in keys else None
    )
    enrichment_error = row["enrichment_error"] if "enrichment_error" in keys else None
    folder_id = row["folder_id"] if "folder_id" in keys else None
    # Partial-success marker + parse-quality diagnostics (issues #514
    # AC19/PRODUCT-ENH-06). The diagnostics column holds the JSON the parse
    # stage persisted; a malformed/legacy value degrades to None rather than
    # failing the read.
    partial_embeddings = (
        int(row["partial_embeddings"] or 0) if "partial_embeddings" in keys else 0
    )
    extraction_diagnostics = _parse_extraction_diagnostics(
        row["extraction_diagnostics"] if "extraction_diagnostics" in keys else None
    )

    # Per-file enrichment override
    file_enrichment_raw = (
        row["enrichment_enabled"] if "enrichment_enabled" in keys else None
    )
    file_enrichment_override: Optional[bool] = None
    if file_enrichment_raw is not None:
        file_enrichment_override = bool(file_enrichment_raw)

    # Compute effective enrichment state: file > vault > global
    file_id = row["id"]
    vault_id = row["vault_id"] if "vault_id" in keys else None
    effective_enrichment = False
    if vault_id is not None:
        if file_enrichment_override is not None:
            effective_enrichment = file_enrichment_override
        elif enrichment_map is not None and file_id in enrichment_map:
            effective_enrichment = bool(enrichment_map[file_id])
        else:
            from app.services.document_processor import is_enrichment_enabled_for_file

            effective_enrichment = is_enrichment_enabled_for_file(file_id, vault_id)

    return DocumentResponse(
        id=row["id"],
        file_name=file_name,
        filename=file_name,  # Frontend alias
        file_path=_vault_relative_file_path(row["file_path"]),
        vault_id=row["vault_id"] if "vault_id" in keys else None,
        status=status,
        chunk_count=chunk_count,
        chunks_failed=chunks_failed,
        failed_chunks=failed_chunks_count,
        failed_chunk_ids=failed_chunk_ids,
        size=row["file_size"]
        if "file_size" in row.keys() and row["file_size"] is not None
        else None,
        created_at=row["created_at"],
        processed_at=row["processed_at"],
        error_message=error_message,
        phase=phase,
        phase_message=phase_message,
        progress_percent=progress_percent,
        processed_units=processed_units,
        total_units=total_units,
        unit_label=unit_label,
        phase_started_at=phase_started_at,
        processing_started_at=processing_started_at,
        enrichment_status=enrichment_status,
        enrichment_error=enrichment_error,
        enrichment_enabled=file_enrichment_override,
        effective_enrichment_enabled=effective_enrichment,
        partial_embeddings=partial_embeddings,
        extraction_diagnostics=extraction_diagnostics,
        folder_id=folder_id,
        supersedes_file_id=(
            row["supersedes_file_id"] if "supersedes_file_id" in keys else None
        ),
        metadata={
            "status": status,
            "chunk_count": chunk_count,
            "chunks": chunk_count,  # Backward compatibility
            "chunks_failed": chunks_failed,
            "failed_chunks": failed_chunks_count,
            "failed_chunk_ids": failed_chunk_ids,
            # Keep progress fields mirrored for legacy metadata-based clients.
            "error_message": error_message,
            "phase": phase,
            "phase_message": phase_message,
            "progress_percent": progress_percent,
            "processed_units": processed_units,
            "total_units": total_units,
            "unit_label": unit_label,
            "phase_started_at": phase_started_at,
            "processing_started_at": processing_started_at,
            "enrichment_status": enrichment_status,
            "enrichment_error": enrichment_error,
            "enrichment_enabled": file_enrichment_override,
            "effective_enrichment_enabled": effective_enrichment,
            "partial_embeddings": partial_embeddings,
            "extraction_diagnostics": extraction_diagnostics,
        },
    )


def _build_files_fts_query(raw_search: str) -> str:
    # Thin shim over the shared FTS5 tokenizer (issue #515 / C21): identical
    # ASCII behavior — hyphens become spaces (FTS5 reads ``-`` as column-filter
    # syntax and the unicode61 tokenizer already splits indexed text on
    # hyphens), underscore/alnum tokens gain a ``*`` prefix-match suffix, the
    # token count is capped at 8, and punctuation-only input yields ``""`` —
    # while the shared helper's Unicode ``\w+`` regex ADDITIONALLY keeps CJK
    # and accented tokens that the old ASCII-only regex silently discarded.
    # ``.lower()`` runs here rather than inside the helper's None-tolerant
    # normalization so a None argument still raises AttributeError, as pinned
    # by test_build_files_fts_query_adversarial.py::test_none_input.
    normalized = raw_search.lower()
    return build_fts_match_query(normalized)


def _escape_like_term(term: str) -> str:
    """Escape SQL LIKE wildcards in a user-supplied search term (issue #975).

    ``\\``, ``%`` and ``_`` become literal characters instead of wildcards.
    Every LIKE clause that binds the returned value must carry
    ``ESCAPE '\\'`` — the same recipe as the unified-search chat-title arm
    (issue #718 AC6) and the existing users/groups/search routes.
    """
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("", response_model=DocumentListResponse, include_in_schema=False)
@router.get("/", response_model=DocumentListResponse)
async def list_documents(
    vault_id: Optional[int] = Query(None, description="Filter by vault ID"),
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    per_page: int = Query(50, ge=1, le=1000, description="Items per page"),
    # Cap mirrors /search's q: the escaped LIKE pattern roughly doubles
    # special-dense terms, and past ~50k pattern chars SQLite raises
    # "LIKE or GLOB pattern too complex" → uncaught 500.
    search: Optional[str] = Query(
        None,
        max_length=200,
        description="Filter by document name or metadata fields (case-insensitive substring)",
    ),
    status: Optional[str] = Query(None, description="Filter by processing status"),
    tag_id: Optional[int] = Query(None, description="Filter by assigned tag ID"),
    folder_id: Optional[int] = Query(
        None, description="Filter to documents directly in this folder ID"
    ),
    sort_by: str = Query(
        "created_at",
        description="Sort column: created_at, file_name, file_size, status",
    ),
    sort_order: str = Query("desc", description="Sort direction: asc or desc"),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """
    List documents from the files table with pagination.

    Returns a list of files with their id, file_name, file_path, status,
    chunk_count, created_at, and processed_at fields.
    Optionally filter by vault_id, search (document name/metadata substring),
    status, or assigned tag. Supports pagination and sorting.
    """
    offset = (page - 1) * per_page

    # Whitelist sort column + direction so the dynamic ORDER BY can never carry
    # caller-controlled SQL. Anything off-whitelist falls back to the default.
    order_clause = _build_order_clause(sort_by, sort_order)

    # Build search/status filter clause additions
    extra_where: list[str] = []
    extra_params: list = []
    if search and search.strip():
        fts_query = _build_files_fts_query(search.strip())
        if fts_query:
            if vault_id is not None:
                # Vault-scoped content FTS: join back to files so the FTS
                # engine only returns rowids belonging to this vault.
                # Note: FTS5 alias form (alias MATCH ?) fails in this SQLite
                # build — must use the full virtual-table name in MATCH.
                extra_where.append(
                    """(
                        LOWER(file_name) LIKE ? ESCAPE '\\'
                        OR id IN (
                            SELECT rowid FROM files_search_fts
                            WHERE files_search_fts MATCH ?
                        )
                        OR id IN (
                            SELECT files_content_fts.rowid FROM files_content_fts
                            JOIN files _cf ON _cf.id = files_content_fts.rowid
                            WHERE files_content_fts MATCH ?
                            AND _cf.vault_id = ?
                        )
                    )"""
                )
                extra_params.append(f"%{_escape_like_term(search.strip().lower())}%")
                extra_params.append(fts_query)
                extra_params.append(fts_query)
                extra_params.append(vault_id)
            else:
                extra_where.append(
                    """(
                        LOWER(file_name) LIKE ? ESCAPE '\\'
                        OR id IN (
                            SELECT rowid FROM files_search_fts
                            WHERE files_search_fts MATCH ?
                        )
                        OR id IN (
                            SELECT rowid FROM files_content_fts
                            WHERE files_content_fts MATCH ?
                        )
                    )"""
                )
                extra_params.append(f"%{_escape_like_term(search.strip().lower())}%")
                extra_params.append(fts_query)
                extra_params.append(fts_query)
        else:
            extra_where.append("LOWER(file_name) LIKE ? ESCAPE '\\'")
            extra_params.append(f"%{_escape_like_term(search.strip().lower())}%")
    if status and status.strip():
        extra_where.append("status = ?")
        extra_params.append(status.strip())
    if tag_id is not None:
        extra_where.append(
            "id IN (SELECT dt.file_id FROM document_tags dt WHERE dt.tag_id = ?)"
        )
        extra_params.append(tag_id)
    if folder_id is not None:
        extra_where.append("folder_id = ?")
        extra_params.append(folder_id)

    def _extra_clause(prefix: str = "AND") -> str:
        if not extra_where:
            return ""
        return f" {prefix} " + " AND ".join(extra_where)

    # Check vault permissions
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="Access denied to vault")
        # Count total
        count_cursor = await to_thread_on_connection(conn,
            conn.execute,
            f"SELECT COUNT(*) FROM files WHERE vault_id = ?{_extra_clause()}",
            (vault_id, *extra_params),
        )
        total = (await to_thread_on_connection(conn, count_cursor.fetchone))[0]
        # Query with specific vault_id + pagination
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            f"""
            SELECT id, file_name, file_path, status, chunk_count, chunks_failed, file_size,
                   created_at, processed_at, error_message, phase, phase_message,
                   progress_percent, processed_units, total_units, unit_label,
                   phase_started_at, processing_started_at, enrichment_status,
                   enrichment_error, enrichment_enabled, vault_id, folder_id,
                   partial_embeddings, extraction_diagnostics, supersedes_file_id,
                   (SELECT COUNT(*) FROM failed_chunks WHERE file_id = files.id) AS failed_chunks,
                   (SELECT COALESCE(json_group_array(chunk_index), '[]')
                    FROM failed_chunks WHERE file_id = files.id) AS failed_chunk_ids
            FROM files
            WHERE vault_id = ?{_extra_clause()}
            {order_clause}
            LIMIT ? OFFSET ?
            """,
            (vault_id, *extra_params, per_page, offset),
        )
    else:
        # For non-admins without vault_id, get accessible vaults
        if user.get("role") not in ("admin", "superadmin"):
            accessible_vaults = await get_user_accessible_vault_ids(user, conn)
            if not accessible_vaults:
                return DocumentListResponse(documents=[], total=0)
            placeholders = ",".join("?" * len(accessible_vaults))
            # Count total
            count_cursor = await to_thread_on_connection(conn,
                conn.execute,
                f"SELECT COUNT(*) FROM files WHERE vault_id IN ({placeholders}){_extra_clause()}",
                (*accessible_vaults, *extra_params),
            )
            total = (await to_thread_on_connection(conn, count_cursor.fetchone))[0]
            # Query with vault_id IN clause + pagination
            cursor = await to_thread_on_connection(conn,
                conn.execute,
                f"""
                SELECT id, file_name, file_path, status, chunk_count, chunks_failed, file_size,
                       created_at, processed_at, error_message, phase, phase_message,
                       progress_percent, processed_units, total_units, unit_label,
                       phase_started_at, processing_started_at, enrichment_status,
                       enrichment_error, enrichment_enabled, vault_id, folder_id,
                   partial_embeddings, extraction_diagnostics, supersedes_file_id,
                       (SELECT COUNT(*) FROM failed_chunks WHERE file_id = files.id) AS failed_chunks,
                       (SELECT COALESCE(json_group_array(chunk_index), '[]')
                        FROM failed_chunks WHERE file_id = files.id) AS failed_chunk_ids
                FROM files
                WHERE vault_id IN ({placeholders}){_extra_clause()}
                {order_clause}
                LIMIT ? OFFSET ?
                """,
                (*accessible_vaults, *extra_params, per_page, offset),
            )
        else:
            # Admins can see all documents
            base_where = _extra_clause("WHERE")
            count_cursor = await to_thread_on_connection(conn,
                conn.execute,
                f"SELECT COUNT(*) FROM files{base_where}",
                extra_params,
            )
            total = (await to_thread_on_connection(conn, count_cursor.fetchone))[0]
            cursor = await to_thread_on_connection(conn,
                conn.execute,
                f"""
                SELECT id, file_name, file_path, status, chunk_count, chunks_failed, file_size,
                       created_at, processed_at, error_message, phase, phase_message,
                       progress_percent, processed_units, total_units, unit_label,
                       phase_started_at, processing_started_at, enrichment_status,
                       enrichment_error, enrichment_enabled, vault_id, folder_id,
                   partial_embeddings, extraction_diagnostics, supersedes_file_id,
                       (SELECT COUNT(*) FROM failed_chunks WHERE file_id = files.id) AS failed_chunks,
                       (SELECT COALESCE(json_group_array(chunk_index), '[]')
                        FROM failed_chunks WHERE file_id = files.id) AS failed_chunk_ids
                FROM files{base_where}
                {order_clause}
                LIMIT ? OFFSET ?
                """,
                (*extra_params, per_page, offset),
            )
    rows = await to_thread_on_connection(conn, cursor.fetchall)

    # Effective enrichment for the page in ONE off-loop query (issue #697) —
    # the builder consumes the map instead of doing a synchronous pooled
    # checkout per row on the event loop.
    page_enrichment = await to_thread_on_connection(conn, _resolve_page_enrichment, conn, rows)
    documents = [
        _row_to_document_response(row, enrichment_map=page_enrichment) for row in rows
    ]

    # Advisory near-duplicate groups for the page, in one batched query
    # (issue #513 W26 exposure — no per-row lookup).
    if documents:
        near_dup_groups = await to_thread_on_connection(conn,
            _near_duplicate_groups_for, conn, [doc.id for doc in documents]
        )
        for doc in documents:
            doc.near_duplicate_group = near_dup_groups.get(doc.id)

    # Attach organization tags in a single batch query (avoids N+1).
    file_ids = [doc.id for doc in documents]
    if file_ids:
        from app.services.tag_store import TagStore

        tags_by_file = await to_thread_on_connection(conn,
            TagStore(conn).get_tags_for_documents, file_ids
        )
        for doc in documents:
            doc.tags = [asdict(t) for t in tags_by_file.get(doc.id, [])]

    return DocumentListResponse(documents=documents, total=total)


class DocumentStatusResponse(BaseModel):
    """Phase-aware status response used by the upload UI to poll indexing.

    `status` stays in the canonical files.status enum
    ('pending','processing','indexed','partial','error','cancelled');
    upload/queued/parsing/chunking/embedding/writing-index detail lives in
    `phase` and friends.
    `wiki_status` is derived from the latest `wiki_compile_jobs` row for
    this file, or 'pending' when `files.wiki_pending=1` and no job row
    has appeared yet, or null when no wiki job has been requested.
    """

    id: int
    filename: str
    status: str
    chunk_count: int
    chunks_failed: int = 0  # Aggregate counter (Issue #221)
    failed_chunks: int = 0  # Count eligible for chunk-scoped retry (Issue #396)
    failed_chunk_ids: List[int] = Field(
        default_factory=list
    )  # Chunk indices (Issue #396)
    error_message: Optional[str] = None
    processed_at: Optional[str] = None
    # Phase-aware progress
    phase: Optional[str] = None
    phase_message: Optional[str] = None
    progress_percent: Optional[float] = None
    processed_units: Optional[int] = None
    total_units: Optional[int] = None
    unit_label: Optional[str] = None
    phase_started_at: Optional[str] = None
    processing_started_at: Optional[str] = None
    elapsed_seconds: Optional[float] = None
    # Truthful partial-success marker (issue #514 AC19): 1 when ingest
    # completed with at least one failed chunk while retrievable content
    # exists (mirrors files.partial_embeddings).
    partial_embeddings: Optional[int] = 0
    # Structured parse-quality diagnostics (issue #514 PRODUCT-ENH-06):
    # page coverage / low-content pages / OCR use / recovered structures.
    # None until a diagnostics-aware parse has run for the file.
    extraction_diagnostics: Optional[dict] = None
    # Wiki state (derived)
    wiki_status: Optional[str] = None
    wiki_phase: Optional[str] = None
    wiki_job_id: Optional[int] = None
    enrichment_status: Optional[str] = None
    enrichment_error: Optional[str] = None


class DocumentBatchedStatusEntry(BaseModel):
    """One per-id entry in the batched status response (issue #514 FU-008).

    Every requested id yields exactly one entry — unknown or unauthorized ids
    get an entry carrying ``error`` (never a global batch failure) — and each
    entry carries its ``id`` so clients can key results and tolerate
    out-of-order responses. Per-file fields stay null on error entries.
    """

    id: int
    status: Optional[str] = None
    filename: Optional[str] = None  # parity with the per-file status payload
    searchable: Optional[bool] = None  # True iff status == "indexed"
    chunk_count: int = 0
    phase: Optional[str] = None
    progress_percent: Optional[float] = None
    wiki_status: Optional[str] = None
    kms_status: Optional[str] = None
    partial_embeddings: Optional[int] = 0
    extraction_diagnostics: Optional[dict] = None
    error_message: Optional[str] = None
    error: Optional[str] = None


class DocumentBatchedStatusResponse(BaseModel):
    """Batched per-id status response (issue #514 FU-008).

    ``results`` carries one entry per requested id in request order; the
    per-id error entries are repeated under ``errors`` for clients that
    prefer a grouped view. The names match the batched entry list the frozen
    C18 contract accepts (``results``)."""

    results: List[DocumentBatchedStatusEntry] = Field(default_factory=list)
    errors: List[DocumentBatchedStatusEntry] = Field(default_factory=list)


# Documented cap for the batched status route: bounds the IN (...) fan-out and
# the per-request work so one polling client cannot request unbounded ids.
BATCHED_STATUS_MAX_IDS = 100


def _latest_compile_job_statuses(
    conn: sqlite3.Connection, source: str, file_ids: List[int]
) -> dict:
    """Latest per-file compile-job status keyed by int file id.

    Shared by the batched status route for the wiki and KMS compile queues
    (issue #559 stage 2: read from the unified ``jobs`` rows when the
    wiki/KMS lease switch is on, from the legacy ``*_compile_jobs`` tables
    otherwise). Both queues tag per-file ingest jobs with trigger_id
    ``file:<id>`` (see DocumentProcessor's ingest enqueue). Rows are read in
    ascending id order so the last job per file wins, matching the per-file
    route's ``ORDER BY id DESC LIMIT 1`` derivation.
    """
    if not file_ids:
        return {}
    triggers = [f"file:{fid}" for fid in file_ids]
    lease_on = bool(getattr(settings, "wiki_kms_job_lease_enabled", False))
    try:
        if lease_on:
            placeholders = ",".join("?" * len(triggers))
            lease_status_sql = (
                "SELECT json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_id') AS trigger_id,"
                " status FROM jobs WHERE queue = ? AND"
                " json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_id') IN ("
                + placeholders
                + ") ORDER BY id ASC"
            )  # nosec B608 — placeholders are '?' literals
            rows = conn.execute(lease_status_sql, [source, *triggers]).fetchall()
        else:
            placeholders = ",".join("?" * len(file_ids))
            table = f"{source}_compile_jobs"
            rows = conn.execute(
                f"SELECT trigger_id, status FROM {table} "  # nosec B608 — table is a fixed literal passed only from this module
                f"WHERE trigger_id IN ({placeholders}) ORDER BY id ASC",
                triggers,
            ).fetchall()
    except sqlite3.Error:
        # Compile-job tables may not exist on very old fixtures; treat as no job.
        return {}
    latest: dict[int, str] = {}
    for row in rows:
        trigger = str(row["trigger_id"])
        try:
            fid = int(trigger.split(":", 1)[1])
        except (IndexError, ValueError):
            continue
        latest[fid] = row["status"]
    return latest


@router.get("/status", response_model=DocumentBatchedStatusResponse)
async def get_documents_status_batched(
    ids: str = Query(..., description="Comma-separated file ids (max 100 per request)"),
    vault_id: Optional[int] = Query(
        None, description="Scope to a vault (same semantics as the list route)"
    ),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Batched per-id ingest status for the upload-monitoring poller (issue
    #514 FU-008): one round-trip replaces N per-file status requests while
    attachments are pending.

    Mirrors the per-file status route's dependency stack and derivations
    (searchable state, phase progress, wiki status incl. the wiki_pending
    window, kms status from kms_compile_jobs when a per-file job exists).
    Unknown or unauthorized ids yield per-id error entries — a bad id never
    fails the batch. This literal route MUST stay declared ABOVE the
    ``/{file_id}`` routes: FastAPI matches in declaration order, so a
    later-declared ``/status`` would fall through to ``/{file_id}`` and 422
    on the int parse.
    """
    tokens = [token.strip() for token in ids.split(",") if token.strip()]
    if not tokens:
        raise HTTPException(
            status_code=400,
            detail="At least one file id is required",
        )
    if len(tokens) > BATCHED_STATUS_MAX_IDS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"At most {BATCHED_STATUS_MAX_IDS} ids per request (got {len(tokens)})"
            ),
        )
    requested: List[int] = []
    for token in tokens:
        try:
            requested.append(int(token))
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"Invalid file id: {token!r}"
            ) from None
    # Dedupe preserving request order so one entry is emitted per id.
    deduped = list(dict.fromkeys(requested))

    if vault_id is not None and not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="Access denied to vault")

    placeholders = ",".join("?" * len(deduped))
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        f"""
        SELECT id, file_name AS filename, vault_id, status, chunk_count, phase,
               progress_percent, wiki_pending, error_message,
               partial_embeddings, extraction_diagnostics
        FROM files WHERE id IN ({placeholders})
        """,
        tuple(deduped),
    )
    rows = {row["id"]: row for row in await to_thread_on_connection(conn, cursor.fetchall)}

    # Vault read checks, one evaluation per distinct vault of the found files
    # (same per-file route semantics, batched).
    vault_read: dict = {}
    for vault in sorted({row["vault_id"] for row in rows.values()}):
        vault_read[vault] = await evaluate(user, "vault", vault, "read")

    wiki_statuses = await to_thread_on_connection(conn,
        _latest_compile_job_statuses, conn, "wiki", deduped
    )
    kms_statuses = await to_thread_on_connection(conn,
        _latest_compile_job_statuses, conn, "kms", deduped
    )

    results: List[DocumentBatchedStatusEntry] = []
    error_entries: List[DocumentBatchedStatusEntry] = []
    for fid in deduped:
        row = rows.get(fid)
        if row is None:
            entry = DocumentBatchedStatusEntry(id=fid, error="Document not found")
        elif vault_id is not None and row["vault_id"] != vault_id:
            # Explicit vault scope: an out-of-vault id reports as not found
            # rather than disclosing cross-vault existence.
            entry = DocumentBatchedStatusEntry(id=fid, error="Document not found")
        elif not vault_read.get(row["vault_id"], False):
            # Same uniform wording as "not found": the batch never reveals
            # whether an unreadable id exists (the one-at-a-time per-file route
            # keeps its pre-existing 404/403 split, so this batched endpoint
            # must not become a 100-at-a-time existence oracle).
            entry = DocumentBatchedStatusEntry(id=fid, error="Document not found")
        else:
            wiki_status = wiki_statuses.get(fid)
            if wiki_status is None and row["wiki_pending"]:
                # Processor signalled intent but no job row has appeared yet —
                # same pending window as the per-file route.
                wiki_status = "pending"
            entry = DocumentBatchedStatusEntry(
                id=fid,
                status=row["status"],
                filename=row["filename"],
                # ``searchable`` means fully indexed. A ``partial`` document is
                # not searchable in unscoped retrieval (Issue #13 atomic
                # visibility), but its embedded segments remain chat-eligible
                # when explicitly named in a document scope — see RAGEngine
                # query()'s scoped-partial admission in rag_engine.py.
                searchable=row["status"] == "indexed",
                chunk_count=row["chunk_count"] or 0,
                phase=row["phase"],
                progress_percent=row["progress_percent"],
                wiki_status=wiki_status,
                kms_status=kms_statuses.get(fid),
                partial_embeddings=int(row["partial_embeddings"] or 0),
                extraction_diagnostics=_parse_extraction_diagnostics(
                    row["extraction_diagnostics"]
                ),
                error_message=row["error_message"],
            )
        results.append(entry)
        if entry.error:
            error_entries.append(entry)

    return DocumentBatchedStatusResponse(results=results, errors=error_entries)


@router.get("/{file_id}/status", response_model=DocumentStatusResponse)
async def get_document_status(
    file_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Return the phase-aware ingest status of a single document.

    Used by the composer attachment tray and the Documents upload queue to
    poll progress. Returns 404 when the file doesn't exist and 403 when
    the user lacks read access to the file's vault.
    """
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        """
        SELECT id, vault_id, file_name, status, chunk_count, chunks_failed,
               error_message,
               processed_at, phase, phase_message, progress_percent,
               processed_units, total_units, unit_label, phase_started_at,
               processing_started_at, wiki_pending, enrichment_status,
               enrichment_error, partial_embeddings, extraction_diagnostics
        FROM files WHERE id = ?
        """,
        (file_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")

    if not await evaluate(user, "vault", row["vault_id"], "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")

    # Derive wiki state from the latest wiki_compile_jobs row for this file.
    # We look up by trigger_id="file:<id>" because that's how DocumentProcessor
    # tags ingest jobs (see services/document_processor.py).
    wiki_status: Optional[str] = None
    wiki_phase: Optional[str] = None
    wiki_job_id: Optional[int] = None
    try:
        if bool(getattr(settings, "wiki_kms_job_lease_enabled", False)):
            wiki_cursor = await to_thread_on_connection(conn,
                conn.execute,
                """
                SELECT id, status FROM jobs
                WHERE queue = 'wiki' AND json_extract(
                    CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_id'
                ) = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (f"file:{file_id}",),
            )
        else:
            wiki_cursor = await to_thread_on_connection(conn,
                conn.execute,
                """
                SELECT id, status FROM wiki_compile_jobs
                WHERE trigger_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (f"file:{file_id}",),
            )
        wiki_row = await to_thread_on_connection(conn, wiki_cursor.fetchone)
        if wiki_row is not None:
            wiki_job_id = int(wiki_row["id"])
            wiki_status = wiki_row["status"]
            wiki_phase = wiki_row["status"]
        elif _safe_get(row, "wiki_pending", 0):
            # Job hasn't appeared yet but processor has signalled intent.
            wiki_status = "pending"
            wiki_phase = "pending"
    except sqlite3.Error:
        # wiki_compile_jobs may not exist on very old test fixtures; treat as no wiki.
        pass

    # elapsed_seconds: from processing_started_at to now, when applicable.
    # We compute on the server so the frontend doesn't need clock-skew handling.
    elapsed_seconds: Optional[float] = None
    started = _safe_get(row, "processing_started_at")
    if started:
        try:
            from datetime import datetime, timezone

            # SQLite stores CURRENT_TIMESTAMP as 'YYYY-MM-DD HH:MM:SS' (UTC, no tz).
            started_dt = datetime.strptime(str(started), "%Y-%m-%d %H:%M:%S")
            started_dt = started_dt.replace(tzinfo=timezone.utc)
            elapsed_seconds = max(
                0.0,
                (datetime.now(timezone.utc) - started_dt).total_seconds(),
            )
        except (ValueError, TypeError):
            elapsed_seconds = None

    # Failed-chunk accounting for chunk-scoped retry (Issue #396).
    failed_chunk_ids: List[int] = []
    try:
        fc_cursor = await to_thread_on_connection(conn,
            conn.execute,
            "SELECT chunk_index FROM failed_chunks WHERE file_id = ? ORDER BY chunk_index",
            (file_id,),
        )
        fc_rows = await to_thread_on_connection(conn, fc_cursor.fetchall)
        failed_chunk_ids = [int(r["chunk_index"]) for r in fc_rows]
    except sqlite3.Error:
        # failed_chunks table may not exist on very old test fixtures.
        pass

    return DocumentStatusResponse(
        id=row["id"],
        filename=row["file_name"],
        status=row["status"],
        chunk_count=row["chunk_count"] or 0,
        chunks_failed=row["chunks_failed"] or 0,
        failed_chunks=len(failed_chunk_ids),
        failed_chunk_ids=failed_chunk_ids,
        error_message=_safe_get(row, "error_message"),
        processed_at=_safe_get(row, "processed_at"),
        phase=_safe_get(row, "phase"),
        phase_message=_safe_get(row, "phase_message"),
        progress_percent=_safe_get(row, "progress_percent"),
        processed_units=_safe_get(row, "processed_units"),
        total_units=_safe_get(row, "total_units"),
        unit_label=_safe_get(row, "unit_label"),
        phase_started_at=_safe_get(row, "phase_started_at"),
        processing_started_at=_safe_get(row, "processing_started_at"),
        elapsed_seconds=elapsed_seconds,
        partial_embeddings=int(_safe_get(row, "partial_embeddings", 0) or 0),
        extraction_diagnostics=_parse_extraction_diagnostics(
            _safe_get(row, "extraction_diagnostics")
        ),
        wiki_status=wiki_status,
        wiki_phase=wiki_phase,
        wiki_job_id=wiki_job_id,
        enrichment_status=_safe_get(row, "enrichment_status"),
        enrichment_error=_safe_get(row, "enrichment_error"),
    )


@router.get("/{file_id}/raw")
async def get_document_raw(
    file_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
    settings_dep: Settings = Depends(get_settings),
):
    """Stream original document bytes for authenticated users with vault read access."""
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        """
        SELECT id, vault_id, file_name, file_path
        FROM files
        WHERE id = ?
        """,
        (file_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    if row is None:
        raise HTTPException(status_code=404, detail="Document not found")

    vault_id = row["vault_id"]
    if not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")

    try:
        file_path = Path(row["file_path"]).resolve(strict=False)
    except (OSError, RuntimeError, TypeError, ValueError):
        raise HTTPException(status_code=404, detail="Document file not found")

    allowed_roots = [
        root.resolve(strict=False)
        for root in _allowed_document_roots(settings_dep, vault_id)
    ]
    if not any(_path_is_within(file_path, root) for root in allowed_roots):
        logger.warning(
            "Refusing to serve document %s outside configured document roots"
            " (path_len=%d)",
            file_id,
            len(str(file_path)),
        )
        logger.debug(
            "Refused document serve path (id=%s): %s", file_id, file_path
        )
        raise HTTPException(status_code=404, detail="Document file not found")

    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Document file not found")

    await _safe_record_action(
        file_id,
        "read",
        "success",
        user,
        getattr(request.app.state, "secret_manager", None),
        conn,
    )

    media_type = mimetypes.guess_type(row["file_name"])[0] or "application/octet-stream"
    is_pdf = media_type == "application/pdf" or row["file_name"].lower().endswith(
        ".pdf"
    )
    response = FileResponse(
        path=file_path,
        media_type=media_type,
        filename=row["file_name"],
        content_disposition_type="inline" if is_pdf else "attachment",
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@router.get("/artifacts/{artifact_id}/raw")
async def get_artifact_raw(
    artifact_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
    settings_dep: Settings = Depends(get_settings),
):
    """Serve a safe raster artifact asset by opaque id (issue #462).

    Authorization-before-byte-open (V3). Looks up the artifact -> parent file ->
    vault in scoped queries, requires current vault ``read`` permission, resolves the
    persisted relative path only beneath the confined per-vault artifact root (rejects
    traversal / symlink / wrong-parent / out-of-root), serves only the safe raster MIME
    allowlist, and never accepts a storage path from the caller. Missing vault read
    permission returns 403 (mirrors ``get_document_raw``; this necessarily discloses to an
    otherwise-authorized caller that the artifact exists — the same existence oracle the
    sibling raw-file endpoint already exposes on a sequential ``file_id``). Missing IDs and
    unavailable assets return a nondisclosing 404. No path / base64 / data-URL is ever emitted.
    """
    # (1) Joined artifact -> file -> vault membership by opaque atom id.
    atom = await to_thread_on_connection(conn,
        conn.execute,
        """
        SELECT atom_id, file_id, asset_id, kind
        FROM document_atoms
        WHERE atom_id = ?
        """,
        (artifact_id,),
    )
    atom_row = await to_thread_on_connection(conn, atom.fetchone)
    if atom_row is None or not atom_row["asset_id"]:
        raise HTTPException(status_code=404, detail="Artifact not found")
    file_row = await to_thread_on_connection(conn,
        conn.execute,
        "SELECT id, vault_id FROM files WHERE id = ?",
        (atom_row["file_id"],),
    )
    f = await to_thread_on_connection(conn, file_row.fetchone)
    if f is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    vault_id = int(f["vault_id"])

    # (2) Vault read authorization.
    if not await evaluate(user, "vault", vault_id, "read"):
        raise HTTPException(status_code=403, detail="No read access to this vault")

    # (3) Asset record under the same parent file (scoped) for generation/path/hash.
    asset = await to_thread_on_connection(conn,
        conn.execute,
        """
        SELECT asset_id, generation_hash, rel_path, sha256, byte_size
        FROM document_assets
        WHERE asset_id = ? AND file_id = ?
        """,
        (atom_row["asset_id"], atom_row["file_id"]),
    )
    asset_row = await to_thread_on_connection(conn, asset.fetchone)
    if asset_row is None:
        raise HTTPException(status_code=404, detail="Artifact not found")

    # (4) Confined root containment — reject traversal / symlink / out-of-root.
    confined = resolve_confined(asset_row["rel_path"], vault_id)
    if confined is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    # Defense-in-depth: the persisted path must equal the server-derived path.
    if str(asset_row["rel_path"]) != compute_asset_rel_path(
        atom_row["file_id"], asset_row["generation_hash"], asset_row["asset_id"]
    ):
        raise HTTPException(status_code=404, detail="Artifact not found")
    if not confined.exists() or not confined.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")

    # Bound the read by the stored size and the global per-asset cap.
    cap = int(asset_row["byte_size"] or 0)
    if cap <= 0 or cap > int(settings_dep.multimodal_max_asset_bytes):
        raise HTTPException(status_code=404, detail="Artifact not found")
    try:
        if confined.stat().st_size != cap:
            raise HTTPException(status_code=404, detail="Artifact not found")
        # Bound the read to `cap` + 1: a file swapped/grown between the stat and the
        # read must not trigger an unbounded read (F-01) — a length mismatch rejects.
        with confined.open("rb") as fh:
            data = fh.read(cap + 1)
    except OSError:
        raise HTTPException(status_code=404, detail="Artifact not found")
    if len(data) != cap:
        raise HTTPException(status_code=404, detail="Artifact not found")

    # (5) Header-derived safe MIME allowlist (ignore stored mime_type as authoritative).
    mime = sniff_raster_mime(data)
    if mime not in RASTER_MIME_ALLOWLIST:
        raise HTTPException(status_code=404, detail="Artifact not found")

    # (6) Safe response: no path/base64 headers; nosniff; ETag = asset hash; private cache.
    etag = f'"{asset_row["sha256"]}"'
    response = Response(content=data, media_type=mime)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Disposition"] = "inline; filename=artifact"
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "private, no-store"

    # Audit access using ids/hash/outcome only (never paths/bytes/base64).
    try:
        from app.services.security_audit import record_security_event

        record_security_event(
            conn,
            event_type="artifact_bytes_served",
            metadata={
                "artifact_id": atom_row["atom_id"],
                "file_id": atom_row["file_id"],
                "vault_id": vault_id,
                "asset_sha256": asset_row["sha256"],
                "outcome": "ok",
            },
        )
    except Exception:  # noqa: BLE001 — audit must never break asset serving
        logger.warning(
            "artifact_bytes_served audit failed (suppressed)", exc_info=False
        )
    return response


def _safe_get(row, key: str, default=None):
    """sqlite3.Row.get-like helper: returns default when key is missing.

    sqlite3.Row supports indexing by name but raises IndexError on missing
    keys; in tests with hand-crafted dicts this avoids surprises.
    """
    try:
        if hasattr(row, "keys"):
            return row[key] if key in row.keys() else default
        return row[key]  # tuple/dict
    except (KeyError, IndexError, TypeError):
        return default


class SnippetSegment(BaseModel):
    """A text fragment whose highlight state is separate from document data."""

    text: str
    highlighted: bool = False


def _snippet_segments(
    marked_text: Optional[str],
    marker_start: str,
    marker_end: str,
    fallback_text: str,
) -> List[SnippetSegment]:
    """Parse the query-unique FTS markers into typed text segments."""
    if not marked_text:
        return [SnippetSegment(text=fallback_text)] if fallback_text else []
    if not marker_start or not marker_end:
        return [SnippetSegment(text=fallback_text)] if fallback_text else []

    segments: List[SnippetSegment] = []
    cursor = 0
    while cursor < len(marked_text):
        start = marked_text.find(marker_start, cursor)
        end = marked_text.find(marker_end, cursor)
        if start < 0 and end < 0:
            segments.append(SnippetSegment(text=marked_text[cursor:]))
            break
        next_start = marked_text.find(marker_start, start + len(marker_start)) if start >= 0 else -1
        if start < 0 or end < 0 or end < start or (0 <= next_start < end):
            return [SnippetSegment(text=fallback_text)] if fallback_text else []
        if start > cursor:
            segments.append(SnippetSegment(text=marked_text[cursor:start]))
        content_start = start + len(marker_start)
        segments.append(
            SnippetSegment(
                text=marked_text[content_start:end],
                highlighted=True,
            )
        )
        cursor = end + len(marker_end)
    return segments


def _truncate_snippet_segments(
    segments: List[SnippetSegment], max_legacy_chars: int
) -> List[SnippetSegment]:
    """Keep typed and legacy excerpts within the existing serialized cap."""
    remaining = max_legacy_chars
    truncated: List[SnippetSegment] = []
    for segment in segments:
        overhead = 13 if segment.highlighted else 0  # <mark> + </mark>
        text_limit = remaining - overhead
        if text_limit <= 0:
            break
        text = segment.text[:text_limit]
        if text:
            truncated.append(
                SnippetSegment(text=text, highlighted=segment.highlighted)
            )
            remaining -= len(text) + overhead
        if len(text) < len(segment.text):
            break
    return truncated


def _legacy_excerpt(segments: List[SnippetSegment]) -> str:
    """Serialize the legacy text field with its original highlight delimiters."""
    return "".join(
        "".join(("<mark>", segment.text, "</mark>")) if segment.highlighted else segment.text
        for segment in segments
    )


class DocumentSearchResult(BaseModel):
    """A single ranked document-search hit (Issue #396)."""

    id: int
    file_name: str
    vault_id: int
    status: str
    score: float  # Normalized bm25 relevance (lower bm25 = better; negated for display)
    excerpt: str  # Legacy marked snippet; new clients should render excerpt_segments.
    excerpt_segments: List[SnippetSegment] = Field(default_factory=list)
    match_type: str  # "body" | "metadata" | "filename"


class DocumentSearchResponse(BaseModel):
    """Ranked document-search response with excerpts (Issue #396)."""

    results: List[DocumentSearchResult]
    total: int
    query: str


@router.get("/search", response_model=DocumentSearchResponse)
async def search_documents(
    q: str = Query(..., min_length=1, max_length=200, description="Search query"),
    vault_id: Optional[int] = Query(None, description="Restrict to a vault"),
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Ranked document search returning matching excerpts (Issue #396).

    Ranks by ``bm25()`` over ``files_content_fts`` (document body) and
    ``files_search_fts`` (metadata), with a filename LIKE fallback. Returns one
    row per document (de-duplicated in SQL before pagination) with a highlighted
    excerpt. Authz mirrors ``GET /documents``: vault read check when
    ``vault_id`` is given, accessible-vault filter for non-admins without one.
    """
    query_text = q.strip()
    if not query_text:
        raise HTTPException(status_code=400, detail="Query must not be empty")

    fts_query = _build_files_fts_query(query_text)
    if not fts_query:
        raise HTTPException(status_code=400, detail="Query has no searchable tokens")
    like_query = f"%{_escape_like_term(query_text.lower())}%"

    # Resolve the vault scope (mirrors list_documents).
    accessible_vaults: Optional[List[int]] = None
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="Access denied to vault")
        scope_vaults: List[int] = [vault_id]
    else:
        if user.get("role") not in ("admin", "superadmin"):
            accessible_vaults = await get_user_accessible_vault_ids(user, conn)
            if not accessible_vaults:
                return DocumentSearchResponse(results=[], total=0, query=q)
            scope_vaults = accessible_vaults
        else:
            scope_vaults = []  # admin: no vault restriction

    if scope_vaults:
        placeholders = ",".join("?" * len(scope_vaults))
        vault_clause_body = f"f.vault_id IN ({placeholders})"
        vault_clause_meta = vault_clause_body
        vault_clause_name = vault_clause_body
        vault_params = list(scope_vaults)
    else:
        vault_clause_body = "1=1"
        vault_clause_meta = "1=1"
        vault_clause_name = "1=1"
        vault_params = []

    # CTE + ROW_NUMBER dedup: keep one row per doc (body > metadata > filename).
    # bm25() returns negative values (more negative = better); ORDER BY rank ASC.
    # A single statement computes both the page and the total over the
    # de-duplicated set: a full-count CTE (no LIMIT) is joined to the paginated
    # page, so the non-sargable filename LIKE runs once, not twice (NF3).
    #
    # C22 (SEARCH-001, issue #515): excerpts are match-centered. ``snippet()``
    # windows the column text around the best match (unlike ``highlight()``,
    # which returns the whole column), so a term late in a long body or in a
    # low-priority metadata column still appears — with its ``<mark>``
    # highlight — inside the excerpt.
    #
    # Issue #1002: snippet() over an unbounded parsed_text is a worker-thread
    # wedge (super-linear in column size AND match density), so the content-arm
    # call sits behind a lazily-evaluated CASE guard over BYTE length —
    # length(CAST(col AS BLOB)) — since plain length() stops at the first NUL
    # and would let a NUL-prefixed body bypass the guard (review F-001).
    # Over-ceiling files fall back to the bounded parsed_text window below.
    # The CTE also never materializes more than the 600-char head of
    # parsed_text — the downstream fallback reads only ``[:200]``.
    _SNIPPET_TOKENS = 24

    # Issue #1005: FTS columns 4/5 (email_subject/email_sender) are stored
    # uncapped from mail headers, so only their snippets carry the
    # length(CAST(col AS BLOB)) NUL-proof guard; the remaining metadata
    # columns are bounded at write/validation time. The guard expressions
    # are kept as literals (not f-string placeholders) so the k7 snippet
    # census can bind each guard to its column.
    _META_SNIPPET_LENGTH_GUARDS: dict[int, str] = {
        4: "length(CAST(f.email_subject AS BLOB))",
        5: "length(CAST(f.email_sender AS BLOB))",
    }

    marker_nonce = uuid.uuid4().hex
    marker_start = f"[[ZCODE_HL_{marker_nonce}_START]]"
    marker_end = f"[[ZCODE_HL_{marker_nonce}_END]]"

    def _meta_snippet(col: int) -> str:
        call = f"snippet(files_search_fts, {col}, ?1, ?2, '…', {_SNIPPET_TOKENS})"
        guard = _META_SNIPPET_LENGTH_GUARDS.get(col)
        if guard is None:
            return call
        return (
            f"CASE WHEN {guard} <= {int(FTS_SNIPPET_MAX_COLUMN_BYTES)} THEN {call} END"
        )

    _meta_protocol_snippets = [
        _meta_snippet(col)
        for col in (4, 5, 1, 3, 6, 0)
    ]
    _meta_protocol_expr = (
        "COALESCE(\n"
        + ",\n".join(
            [
                f"NULLIF({snippet}, replace({snippet}, ?1, ''))"
                for snippet in _meta_protocol_snippets
            ]
            + [f"NULLIF({snippet}, '')" for snippet in _meta_protocol_snippets]
        )
        + ")"
    )

    ranked_sql = f"""
    WITH raw_matches AS (
        SELECT f.id, f.file_name, f.vault_id, f.status,
               substr(f.parsed_text, 1, 600) AS parsed_text,
               bm25(files_content_fts) AS rank,
               CASE WHEN length(CAST(f.parsed_text AS BLOB)) <= {int(FTS_SNIPPET_MAX_COLUMN_BYTES)}
                    THEN snippet(files_content_fts, 0, ?1, ?2, '…',
                                 {_SNIPPET_TOKENS})
               END AS excerpt_structured_raw,
               1 AS type_priority
        FROM files_content_fts
        JOIN files f ON f.id = files_content_fts.rowid
        WHERE files_content_fts MATCH ?
          AND {vault_clause_body}
        UNION ALL
        SELECT f.id, f.file_name, f.vault_id, f.status,
               substr(f.parsed_text, 1, 600) AS parsed_text,
               bm25(files_search_fts) AS rank,
               {_meta_protocol_expr} AS excerpt_structured_raw,
               2 AS type_priority
        FROM files_search_fts
        JOIN files f ON f.id = files_search_fts.rowid
        WHERE files_search_fts MATCH ?
          AND {vault_clause_meta}
        UNION ALL
        SELECT f.id, f.file_name, f.vault_id, f.status,
               substr(f.parsed_text, 1, 600) AS parsed_text,
               0.0 AS rank,
               NULL AS excerpt_structured_raw,
               3 AS type_priority
        FROM files f
        WHERE LOWER(f.file_name) LIKE ? ESCAPE '\\'
          AND {vault_clause_name}
    ),
    ranked AS (
        SELECT id, file_name, vault_id, status, rank,
               excerpt_structured_raw, parsed_text, type_priority,
               ROW_NUMBER() OVER (PARTITION BY id ORDER BY type_priority ASC, rank ASC) AS rn
        FROM raw_matches
    ),
    deduped AS (
        SELECT id, file_name, vault_id, status, rank,
               excerpt_structured_raw, parsed_text, type_priority
        FROM ranked WHERE rn = 1
    ),
    full_count AS (
        SELECT COUNT(*) AS n FROM deduped
    )
    SELECT d.id, d.file_name, d.vault_id, d.status, d.rank,
           d.excerpt_structured_raw,
           d.parsed_text, d.type_priority, fc.n AS total_count
    FROM deduped d, full_count fc
    ORDER BY d.type_priority ASC, d.rank ASC
    LIMIT ? OFFSET ?
    """

    count_params = [
        fts_query,
        *vault_params,
        fts_query,
        *vault_params,
        like_query,
        *vault_params,
    ]
    base_params = [marker_start, marker_end, *count_params]
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        ranked_sql,
        [*base_params, limit, offset],
    )
    rows = await to_thread_on_connection(conn, cursor.fetchall)

    # total_count comes from the cross-joined full_count CTE; it is identical
    # on every row, so read it from the first row (or 0 when the page is empty
    # but matches exist — handle the empty-page case below).
    total = int(rows[0]["total_count"]) if rows else 0
    if total == 0 and offset > 0:
        # Page beyond the result set: re-derive total without pagination so the
        # caller still gets an accurate count (the LIMIT returned nothing but
        # matches exist). Single cheap count over the deduped CTE.
        count_only_sql = f"""
        WITH raw_matches AS (
            SELECT f.id FROM files_content_fts
            JOIN files f ON f.id = files_content_fts.rowid
            WHERE files_content_fts MATCH ? AND {vault_clause_body}
            UNION
            SELECT f.id FROM files_search_fts
            JOIN files f ON f.id = files_search_fts.rowid
            WHERE files_search_fts MATCH ? AND {vault_clause_meta}
            UNION
            SELECT f.id FROM files f
            WHERE LOWER(f.file_name) LIKE ? ESCAPE '\\' AND {vault_clause_name}
        )
        SELECT COUNT(*) FROM raw_matches
        """
        count_cursor = await to_thread_on_connection(conn,
            conn.execute, count_only_sql, count_params
        )
        total = int((await to_thread_on_connection(conn, count_cursor.fetchone))[0])

    results: List[DocumentSearchResult] = []
    for row in rows:
        match_type = {1: "body", 2: "metadata", 3: "filename"}.get(
            int(row["type_priority"]), "body"
        )
        if row["parsed_text"]:
            excerpt_fallback = str(row["parsed_text"])[:200]
        else:
            excerpt_fallback = row["file_name"]
        structured_raw = row["excerpt_structured_raw"]
        excerpt_segments = _snippet_segments(
            structured_raw if isinstance(structured_raw, str) else None,
            marker_start,
            marker_end,
            excerpt_fallback,
        )
        excerpt_segments = _truncate_snippet_segments(excerpt_segments, 300)
        excerpt = _legacy_excerpt(excerpt_segments)
        # Normalize score: negate bm25 so higher = better for display.
        score = -float(row["rank"]) if row["rank"] is not None else 0.0
        results.append(
            DocumentSearchResult(
                id=int(row["id"]),
                file_name=row["file_name"],
                vault_id=int(row["vault_id"]),
                status=row["status"],
                score=score,
                excerpt=excerpt,
                excerpt_segments=excerpt_segments,
                match_type=match_type,
            )
        )

    return DocumentSearchResponse(results=results, total=int(total), query=q)


@router.get("/stats", response_model=DocumentStatsResponse)
async def get_document_stats(
    vault_id: Optional[int] = Query(None, description="Filter by vault ID"),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """
    Get counts of files and chunks.

    Returns total number of files in the database, total chunks,
    total size in bytes, and documents grouped by status.
    Optionally filter by vault_id.
    """
    # Determine vault filter for queries
    vault_filter_sql = ""
    vault_filter_params: tuple = ()

    # Check vault permissions
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="Access denied to vault")
        vault_filter_sql = "WHERE vault_id = ?"
        vault_filter_params = (vault_id,)
    else:
        # For non-admins without vault_id, get accessible vaults
        if user.get("role") not in ("admin", "superadmin"):
            accessible_vaults = await get_user_accessible_vault_ids(user, conn)
            if not accessible_vaults:
                return DocumentStatsResponse(
                    total_documents=0,
                    total_chunks=0,
                    total_size_bytes=0,
                    documents_by_status={},
                    total_files=0,
                )
            placeholders = ",".join("?" * len(accessible_vaults))
            vault_filter_sql = f"WHERE vault_id IN ({placeholders})"
            vault_filter_params = tuple(accessible_vaults)

    # Get total files count
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        f"SELECT COUNT(*) as total_files FROM files {vault_filter_sql}".strip(),
        vault_filter_params,
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    total_files = row["total_files"]

    # Get total chunks count
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        f"SELECT COALESCE(SUM(chunk_count), 0) as total_chunks FROM files {vault_filter_sql}".strip(),
        vault_filter_params,
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    total_chunks = row["total_chunks"]

    # Get total size (sum of file_size if column exists, otherwise 0)
    try:
        cursor = await to_thread_on_connection(conn,
            conn.execute,
            f"SELECT COALESCE(SUM(file_size), 0) as total_size FROM files {vault_filter_sql}".strip(),
            vault_filter_params,
        )
        row = await to_thread_on_connection(conn, cursor.fetchone)
        total_size_bytes = row["total_size"] or 0
    except sqlite3.OperationalError:
        total_size_bytes = 0

    # Get documents grouped by status
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        f"SELECT status, COUNT(*) as count FROM files {vault_filter_sql} GROUP BY status".strip(),
        vault_filter_params,
    )
    rows = await to_thread_on_connection(conn, cursor.fetchall)
    documents_by_status = {row["status"]: row["count"] for row in rows}

    return DocumentStatsResponse(
        total_documents=total_files,  # Frontend field
        total_chunks=total_chunks,
        total_size_bytes=total_size_bytes,
        documents_by_status=documents_by_status,
        total_files=total_files,  # Backward compatibility
    )


class DocumentUploader(BaseModel):
    """Who uploaded a document (issue #1166 X3): display fields only."""

    username: str
    full_name: str = ""


class DocumentDetailResponse(DocumentResponse):
    """Single-document detail (issue #1166 X3): adds the document's vault name
    and its uploader, for a caller already authorized to read that vault."""

    vault_name: Optional[str] = None
    uploaded_by: Optional[DocumentUploader] = None


@router.get("/{file_id}", response_model=DocumentDetailResponse)
async def get_document(
    file_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Fetch a single document with its assigned tags.

    Registered after the static ``/stats`` route so the int path param does not
    shadow it.
    """
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        """
        SELECT id, file_name, file_path, status, chunk_count, chunks_failed, file_size, vault_id,
               created_at, processed_at, error_message, phase, phase_message,
               progress_percent, processed_units, total_units, unit_label,
               phase_started_at, processing_started_at, enrichment_status,
               enrichment_error, enrichment_enabled, partial_embeddings,
               extraction_diagnostics, supersedes_file_id,
               (SELECT COUNT(*) FROM failed_chunks WHERE file_id = files.id) AS failed_chunks,
               (SELECT COALESCE(json_group_array(chunk_index), '[]')
                FROM failed_chunks WHERE file_id = files.id) AS failed_chunk_ids
        FROM files WHERE id = ?
        """,
        (file_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Document with id {file_id} not found"
        )
    if not await evaluate(user, "vault", row["vault_id"], "read"):
        raise HTTPException(status_code=403, detail="Access denied to vault")

    row_enrichment = await to_thread_on_connection(conn, _resolve_page_enrichment, conn, [row])
    document = _row_to_document_response(row, enrichment_map=row_enrichment)
    # Advisory near-duplicate group (issue #513 W26 exposure).
    document.near_duplicate_group = await to_thread_on_connection(conn,
        _near_duplicate_group_for, conn, file_id
    )
    from app.services.tag_store import TagStore

    tags = await to_thread_on_connection(conn, TagStore(conn).get_tags_for_document, file_id)
    document.tags = [asdict(t) for t in tags]
    # Issue #1166 X3 — read only AFTER the vault read check above.
    vault_name, uploaded_by = await to_thread_on_connection(conn,
        _vault_name_and_uploader, conn, file_id, row["vault_id"]
    )
    return DocumentDetailResponse(
        **document.model_dump(), vault_name=vault_name, uploaded_by=uploaded_by
    )


def _vault_name_and_uploader(
    conn: sqlite3.Connection, file_id: int, vault_id: int
) -> tuple[Optional[str], Optional[DocumentUploader]]:
    """The document's vault name and uploader (issue #1166 X3).

    The uploader is the user on the FIRST successful upload audit row
    (``document_actions``, written by ``_record_upload_audit``). Files carry
    no uploader column, so a file ingested without that row (scan/sync, audit
    unavailable) has no uploader. Only an all-digit ``user_id`` is matched to
    ``users.id``: a service account is recorded as ``sa:<id>`` and must never
    be attributed to the user that happens to share its number.
    """
    vault_row = conn.execute("SELECT name FROM vaults WHERE id = ?", (vault_id,)).fetchone()
    uploader_row = conn.execute(
        """
        SELECT u.username, u.full_name
        FROM document_actions da
        JOIN users u ON u.id = CAST(da.user_id AS INTEGER)
        WHERE da.file_id = ? AND da.action = 'upload' AND da.status = 'success'
          AND da.user_id <> '' AND da.user_id NOT GLOB '*[^0-9]*'
        ORDER BY da.id ASC
        LIMIT 1
        """,
        (file_id,),
    ).fetchone()
    vault_name = vault_row[0] if vault_row is not None else None
    uploader = (
        DocumentUploader(username=uploader_row[0], full_name=uploader_row[1] or "")
        if uploader_row is not None
        else None
    )
    return vault_name, uploader


@router.put("/{file_id}/enrichment-toggle", response_model=DocumentResponse)
async def toggle_file_enrichment(
    file_id: int,
    request: FileEnrichmentToggleRequest,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """Set or clear the per-file enrichment override.

    Requires admin permission on the vault.
    - enabled=true  → file-level ON (overrides vault/global)
    - enabled=false → file-level OFF (overrides vault/global)
    - enabled=null → clears override, falls back to vault/global

    Returns the updated file with effective_enrichment_enabled computed.
    """
    # Check file exists and get vault_id for authz
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        "SELECT id, vault_id FROM files WHERE id = ?",
        (file_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Document with id {file_id} not found"
        )

    file_vault_id = row["vault_id"]

    # Admin check on the vault
    if not await evaluate(user, "vault", file_vault_id, "admin"):
        raise HTTPException(status_code=403, detail="Insufficient vault permissions")

    # Apply the override (NULL to clear, 1 to enable, 0 to disable)
    if request.enabled is None:
        new_value: Optional[int] = None
    else:
        new_value = 1 if request.enabled else 0

    await to_thread_on_connection(conn,
        conn.execute,
        "UPDATE files SET enrichment_enabled = ? WHERE id = ?",
        (new_value, file_id),
    )
    await to_thread_on_connection(conn, conn.commit)

    # Fetch the updated file row with enrichment_enabled
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        """
        SELECT id, file_name, file_path, status, chunk_count, chunks_failed, file_size, vault_id,
               created_at, processed_at, error_message, phase, phase_message,
               progress_percent, processed_units, total_units, unit_label,
               phase_started_at, processing_started_at, enrichment_status,
               enrichment_error, enrichment_enabled, supersedes_file_id
        FROM files WHERE id = ?
        """,
        (file_id,),
    )
    updated_row = await to_thread_on_connection(conn, cursor.fetchone)
    updated_enrichment = await to_thread_on_connection(conn,
        _resolve_page_enrichment, conn, [updated_row]
    )
    document = _row_to_document_response(updated_row, enrichment_map=updated_enrichment)
    document.near_duplicate_group = await to_thread_on_connection(conn,
        _near_duplicate_group_for, conn, file_id
    )

    from app.services.tag_store import TagStore

    tags = await to_thread_on_connection(conn, TagStore(conn).get_tags_for_document, file_id)
    document.tags = [asdict(t) for t in tags]
    return document


def _supersession_cycle(conn: sqlite3.Connection, file_id: int, target_id: int) -> bool:
    """True when ``target_id`` already (transitively) supersedes ``file_id``."""
    row = conn.execute(
        """
        WITH RECURSIVE chain(id) AS (
            SELECT supersedes_file_id FROM files WHERE id = ?
            UNION
            SELECT f.supersedes_file_id FROM files f JOIN chain c ON f.id = c.id
        )
        SELECT 1 FROM chain WHERE id = ? LIMIT 1
        """,
        (target_id, file_id),
    ).fetchone()
    return row is not None


def _write_supersedes_link(
    conn: sqlite3.Connection, file_id: int, target_id: Optional[int]
) -> bool:
    """Check for a cycle and write the link in ONE write transaction.

    Under ``BEGIN IMMEDIATE`` two concurrent PUTs (2->3 and 3->2) serialize,
    so the second sees the first's link and is refused. Returns False (and
    writes nothing) when the link would create a cycle.
    """
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if target_id is not None and _supersession_cycle(conn, file_id, target_id):
            conn.rollback()
            return False
        conn.execute(
            "UPDATE files SET supersedes_file_id = ? WHERE id = ?", (target_id, file_id)
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


@router.put("/{file_id}/supersedes", response_model=DocumentResponse)
async def set_document_supersedes(
    file_id: int,
    body: SupersedesRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """Record (or clear) which older file this document supersedes (issue #1343).

    Requires admin permission on the document's vault. The target must be a
    different file in the same vault, and the link must not form a cycle.
    A missing target and any target outside the document's vault (readable
    or not) return the same 404; the document itself or a cycle return 400.
    Once this document is fully indexed, retrieval hides the superseded file
    (unless a request explicitly selects it).
    """
    cursor = await to_thread_on_connection(conn,
        conn.execute, "SELECT id, vault_id FROM files WHERE id = ?", (file_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Document with id {file_id} not found")
    file_vault_id = row["vault_id"]
    if not await evaluate(user, "vault", file_vault_id, "admin"):
        raise HTTPException(status_code=403, detail="Insufficient vault permissions")

    target_id = body.supersedes_file_id
    if target_id is not None:
        if target_id == file_id:
            raise HTTPException(status_code=400, detail="A document cannot supersede itself")
        target_cursor = await to_thread_on_connection(conn,
            conn.execute, "SELECT id, vault_id FROM files WHERE id = ?", (target_id,),
        )
        target = await to_thread_on_connection(conn, target_cursor.fetchone)
        if target is None or target["vault_id"] != file_vault_id:
            # One 404 for every target outside this vault: never confirm that
            # a file in another vault exists.
            raise HTTPException(status_code=404, detail="Superseded document not found")

    if not await to_thread_on_connection(
        conn, _write_supersedes_link, conn, file_id, target_id
    ):
        raise HTTPException(
            status_code=400, detail="This link would create a supersession cycle"
        )
    await _safe_record_action(
        file_id,
        "supersedes_set" if target_id is not None else "supersedes_clear",
        "success",
        user,
        getattr(request.app.state, "secret_manager", None),
        conn,
    )

    cursor = await to_thread_on_connection(conn,
        conn.execute,
        """
        SELECT id, file_name, file_path, status, chunk_count, chunks_failed, file_size, vault_id,
               created_at, processed_at, error_message, phase, phase_message,
               progress_percent, processed_units, total_units, unit_label,
               phase_started_at, processing_started_at, enrichment_status,
               enrichment_error, enrichment_enabled, partial_embeddings,
               extraction_diagnostics, supersedes_file_id
        FROM files WHERE id = ?
        """,
        (file_id,),
    )
    updated_row = await to_thread_on_connection(conn, cursor.fetchone)
    updated_enrichment = await to_thread_on_connection(conn,
        _resolve_page_enrichment, conn, [updated_row]
    )
    document = _row_to_document_response(updated_row, enrichment_map=updated_enrichment)
    document.near_duplicate_group = await to_thread_on_connection(conn,
        _near_duplicate_group_for, conn, file_id
    )
    from app.services.tag_store import TagStore

    tags = await to_thread_on_connection(conn, TagStore(conn).get_tags_for_document, file_id)
    document.tags = [asdict(t) for t in tags]
    return document


@router.post("", response_model=UploadResponse, include_in_schema=False)
@router.post("/", response_model=UploadResponse)
async def upload_document_root(
    request: Request,
    file: Optional[UploadFile] = None,
    vault_id: int = Query(..., description="Target vault ID (required — no default)"),
    settings_dep: Settings = Depends(get_settings),
    vector_store: VectorStore = Depends(get_vector_store),
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    db_pool: SQLiteConnectionPool = Depends(get_db_pool),
    background_processor: BackgroundProcessor = Depends(get_background_processor),
    user: dict = Depends(require_vault_permission("write")),
    _csrf_token: str = Depends(csrf_protect),
    _ingest_gate: VectorStore = Depends(require_ingest_ready),
    db: sqlite3.Connection = Depends(get_db),
    *,
    batch_id: Annotated[str | None, Form(max_length=36)] = None,
):
    """
    Upload endpoint at root /documents for frontend compatibility.
    Delegates to the main upload handler.

    Returns promptly after the file is durably saved and a `files` row exists
    with status='pending' / phase='queued'. Actual parsing/chunking/embedding
    runs in the background processor; clients poll
    ``GET /documents/{file_id}/status`` for progress.
    """
    response = await _do_upload(
        request,
        file,
        settings_dep,
        vector_store,
        embedding_service,
        db_pool,
        background_processor,
        vault_id,
        user,
        db=db,
        batch_id=batch_id,
    )
    await _record_upload_audit(
        response.file_id,
        user,
        getattr(request.app.state, "secret_manager", None),
        db,
    )
    return response


@router.post("/upload", response_model=UploadResponse)
async def upload_document(
    request: Request,
    file: Optional[UploadFile] = None,
    vault_id: int = Query(..., description="Target vault ID (required — no default)"),
    settings_dep: Settings = Depends(get_settings),
    vector_store: VectorStore = Depends(get_vector_store),
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    db_pool: SQLiteConnectionPool = Depends(get_db_pool),
    background_processor: BackgroundProcessor = Depends(get_background_processor),
    user: dict = Depends(require_vault_permission("write")),
    _csrf_token: str = Depends(csrf_protect),
    _ingest_gate: VectorStore = Depends(require_ingest_ready),
    db: sqlite3.Connection = Depends(get_db),
    *,
    batch_id: Annotated[str | None, Form(max_length=36)] = None,
):
    """
    Upload a file with strict security controls and queue it for indexing.

    Validates filename, extension, and file size before saving. Saves the
    uploaded file to settings.uploads_dir using aiofiles, registers a `files`
    row with status='pending' / phase='queued', and enqueues the row for the
    background processor. Returns immediately so the client can poll
    ``GET /documents/{file_id}/status`` for phase-aware progress.
    """
    response = await _do_upload(
        request,
        file,
        settings_dep,
        vector_store,
        embedding_service,
        db_pool,
        background_processor,
        vault_id,
        user,
        db=db,
        batch_id=batch_id,
    )
    await _record_upload_audit(
        response.file_id,
        user,
        getattr(request.app.state, "secret_manager", None),
        db,
    )
    return response


def _best_effort_unlink(path: Path) -> None:
    """Unlink a file, swallowing OSError so cleanup never masks the real error."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Failed to unlink uploaded file (path_len=%d, exc=%s)",
            len(str(path)),
            type(exc).__name__,
        )
        logger.debug("Failed to unlink uploaded file %s: %s", path, exc)


async def _compensate_failed_registration(
    conn: sqlite3.Connection,
    file_path: Path,
    file_id: Optional[int],
    row_created_by_request: bool,
) -> None:
    """Keep the files-row ↔ on-disk-file pairing coherent when an upload fails
    after the row was committed (enqueue or queueing failure; issue #513 W19,
    frozen check C14 / RC-15).

    - Row CREATED by this request: nothing derived from the row exists yet
      (the task never reached the queue), so the row is deleted in a single
      transaction and the uploaded bytes are unlinked. The request leaves no
      duplicate-blocking 'pending' orphan behind — after maintenance ends the
      client can simply re-upload instead of waiting for a recovery sweep.
    - Row that PRE-EXISTED (matched by file_path and refreshed to 'pending'
      by ``_insert_or_get_file_record``): the prior registration must survive,
      and that row points at exactly this request's bytes, so both sides of
      the pair are RETAINED as a coherent retryable unit. (Unlinking the
      bytes here would recreate the C14 orphan: a pending row pointing at a
      missing file.)
    - Failure before any row was touched (file_id is None): remove only this
      request's bytes, as the route has always done.

    ``conn`` is the request-scoped ``Depends(get_db)`` connection the upload
    handler already holds (issue #1217) — no second pooled checkout.
    """
    if row_created_by_request and file_id is not None:

        def _delete_row(connection: sqlite3.Connection) -> None:
            # Clear any implicit transaction left by the failed attempt
            # (e.g. a commit that raised) before opening our own.
            if connection.in_transaction:
                connection.rollback()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DELETE FROM files WHERE id = ?", (file_id,))
                connection.commit()
            except sqlite3.Error:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                raise

        try:
            await to_thread_on_connection(conn, _delete_row, conn)
        except sqlite3.Error as exc:
            # Row delete failed: keep the bytes so the pair stays coherent
            # (the recovery sweep will settle the pending row).
            logger.warning(
                "Upload compensation failed to delete files row %s; "
                "retaining row+file as a coherent pair: %s",
                file_id,
                exc,
            )
            return
        _best_effort_unlink(file_path)
        return

    if file_id is not None:
        logger.info(
            "Upload failed after refreshing existing files row %s; row and "
            "file retained as a coherent retryable pair",
            file_id,
        )
        return

    # No files row was touched by this request — remove only its bytes.
    _best_effort_unlink(file_path)


async def _discard_upload_artifacts(file_path: Path, temp_file_path: Path) -> None:
    """Remove the reserved final-path placeholder and the temp sibling.

    Both artifacts get a SYNCHRONOUS best-effort unlink first, so neither is
    left behind when a cancellation lands on the first ``await`` below: the
    retry separator is an await point, and a task already inside a cancelled
    scope raises there immediately (issue #786 review PRR-001). After that,
    each artifact is retried across the loop with short sleeps — on
    cancellation mid-stream the aiofiles executor close of the temp file may
    still be in flight on Windows. A leftover canonical ``.part`` is skipped
    by ``FileWatcher``, so a failed unlink is logged, never raised.
    """
    artifacts = (temp_file_path, file_path)
    for artifact in artifacts:
        try:
            artifact.unlink(missing_ok=True)
        except OSError:
            pass  # Retried below, across an await point.
    for artifact in artifacts:
        for attempt in range(5):
            try:
                artifact.unlink(missing_ok=True)
                break
            except OSError:
                if attempt == 4:
                    logger.warning(
                        "could not remove upload artifact (path_len=%d); a "
                        "canonical .part leftover is watcher-skipped",
                        len(str(artifact)),
                    )
                    logger.debug(
                        "could not remove upload artifact %s", artifact
                    )
                else:
                    await asyncio.sleep(0.05)


def _log_upload_rejection(
    reason: str, filename: Optional[str], vault_id: int, user: dict | None
) -> None:
    """Emit the single server-side trace for a rejected upload (issue #1041).

    One WARNING line naming the rejection reason, the submitted filename
    (where present), the vault id, and the requesting user id, so batch
    400-rejected uploads are diagnosable from logs alone instead of only
    from the HTTP response body. Carries filenames/metadata only — never
    file contents (#287/#730 default-log redaction contract).
    """
    logger.warning(
        "Upload rejected: %s; filename=%r vault_id=%s user_id=%s",
        reason,
        filename,
        vault_id,
        _user_id_str(user),
    )


def _debug_upload_detail(reason: str, value: object) -> None:
    """DEBUG-only companion to the bounded upload logging (issue #982).

    Default-level upload lines carry only length-bounded forms of
    user-derived values (filenames, paths); the full value is observable
    here, at DEBUG, in the same module. Lives at module level so
    ``_do_upload`` keeps its pinned logger-call count (#1041 AC2).
    """
    logger.debug("Upload detail (%s): %r", reason, value)


async def _do_upload(
    request: Request,
    file: Optional[UploadFile],
    settings_dep: Settings,
    vector_store: VectorStore,
    embedding_service: EmbeddingService,
    db_pool: SQLiteConnectionPool,
    background_processor: BackgroundProcessor,
    vault_id: int,
    user: dict | None = None,
    db: Optional[sqlite3.Connection] = None,
    batch_id: str | None = None,
) -> UploadResponse:
    # ``db`` is the request-scoped ``Depends(get_db)`` connection the upload
    # handlers already hold through their auth chain (issue #1217): every
    # registration-phase write (duplicate check + row insert, queued phase,
    # maintenance check, durable job row, compensation) runs on it instead of
    # checking out a second pooled connection. It is Optional only so the
    # pre-registration validation paths (400/413 rejections, which never touch
    # the DB) can be exercised without one; REGISTRATION REQUIRES IT and
    # raises RuntimeError when it is missing.
    if batch_id is not None:
        try:
            canonical_batch = str(uuid.UUID(batch_id))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid upload batch ID") from exc
        if batch_id != canonical_batch:
            raise HTTPException(status_code=422, detail="Invalid upload batch ID")

    # Validate file is provided
    if file is None:
        _log_upload_rejection("No file provided", None, vault_id, user)
        raise HTTPException(status_code=400, detail="No file provided")

    # Validate filename is not empty
    if not file.filename:
        _log_upload_rejection(
            "Filename cannot be empty", file.filename, vault_id, user
        )
        raise HTTPException(status_code=400, detail="Filename cannot be empty")

    # Ensure uploads directory exists
    provider = UploadPathProvider()
    upload_dir = provider.get_upload_dir(vault_id)
    upload_dir.mkdir(parents=True, exist_ok=True)

    # Sanitize filename
    file_name = secure_filename(file.filename or "unnamed_file")
    if not file_name:
        file_name = "unnamed_file.txt"

    # Ensure file has an extension for validation
    if not Path(file_name).suffix:
        file_name = f"{file_name}.txt"

    # Validate file extension
    file_suffix = Path(file_name).suffix.lower()
    if file_suffix not in settings_dep.allowed_extensions:
        _log_upload_rejection(
            f"File extension '{file_suffix}' not allowed",
            file.filename,
            vault_id,
            user,
        )
        raise HTTPException(
            status_code=400,
            detail=f"File extension '{file_suffix}' not allowed. Allowed: {settings_dep.allowed_extensions}",
        )

    # Validate file size from content-length header
    max_size_bytes = settings_dep.max_file_size_mb * 1024 * 1024
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_size_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"File too large. Max size: {settings_dep.max_file_size_mb} MB",
                )
        except ValueError:
            pass  # Invalid content-length header, will check during streaming

    # Generate safe file path
    file_path = upload_dir / file_name

    # Handle duplicate file names atomically (avoid TOCTTOU race)
    counter = 0
    original_path = file_path
    while True:
        try:
            # O_EXCL ensures atomic create — fails if file exists. No write
            # flag: the fd only reserves the name; bytes land via a temp
            # sibling and os.replace (issue #786).
            fd = os.open(str(file_path), os.O_CREAT | os.O_EXCL)
            os.close(fd)
            break
        except FileExistsError:
            counter += 1
            file_path = (
                upload_dir / f"{original_path.stem}_{counter}{original_path.suffix}"
            )

    # Path safety: ensure file_path is within upload_dir
    # Clean up the atomically-created file if the safety check fails
    try:
        resolved_path = file_path.resolve()
        resolved_upload_dir = upload_dir.resolve()
        if not str(resolved_path).startswith(str(resolved_upload_dir)):
            file_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="Invalid file path")
    except HTTPException:
        raise
    except (OSError, ValueError):
        file_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Invalid file path")

    temp_file_path = None
    try:
        # Read first 8 bytes for magic byte validation before streaming the rest.
        header_bytes = await file.read(8)
        if not header_bytes:
            file_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="File is empty")
        if not _check_magic_bytes(file_suffix, header_bytes):
            file_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=400,
                detail=f"File content does not match the declared extension '{file_suffix}'",
            )
        # Early polyglot screen for raster images (issue #460): reject an image
        # whose 8-byte header does not match any signature for its extension
        # before streaming the rest. The authoritative decode happens later.
        if file_suffix in _IMAGE_MAGIC_BYTES and not _check_image_magic(
            file_suffix, header_bytes
        ):
            file_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Image header does not match the declared extension "
                    f"'{file_suffix}'"
                ),
            )

        # Save file using aiofiles with chunked reading and size validation.
        # Bytes stream to a canonical temp SIBLING of the final path and are
        # os.replace'd onto the reserved placeholder only after every
        # validation passes, so a kill mid-write leaves a FileWatcher-skipped
        # .part artifact instead of a truncated document at the watched path
        # (issue #786).
        total_bytes = len(header_bytes)
        temp_file_path = temp_sibling(file_path)
        try:
            async with aiofiles.open(temp_file_path, "wb") as f:
                await f.write(header_bytes)
                while chunk := await file.read(1024 * 1024):  # Read 1MB chunks
                    total_bytes += len(chunk)
                    if total_bytes > max_size_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"File too large. Max size: {settings_dep.max_file_size_mb} MB",
                        )
                    await f.write(chunk)

            # OOXML structural validation (B3-1): the upload-time 8-byte check only
            # proves the file is *a* ZIP. Now that the full file is on disk, verify
            # a .docx/.xlsx/.pptx actually contains its format-specific member
            # (word/document.xml | xl/workbook.xml | ppt/presentation.xml) so a
            # non-OOXML ZIP or a cross-typed OOXML is rejected before ingestion.
            required_member = _OOXML_REQUIRED_MEMBERS.get(file_suffix)
            if required_member is not None:
                if not _validate_ooxml_member(temp_file_path, required_member):
                    raise HTTPException(
                        status_code=400,
                        detail=f"File is not a valid {file_suffix} archive (missing {required_member}).",
                    )

            # Raster image content verification (issue #460): suffix acceptance alone
            # is insufficient. Actually decode the image and enforce decompression /
            # frame bounds; on any failure the partial upload is removed. SVG/HTML and
            # corrupt/spoofed payloads are rejected here rather than reaching OCR.
            if file_suffix in _IMAGE_MAGIC_BYTES:
                image_ok, image_code = validate_image_content(temp_file_path)
                if not image_ok:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"File is not a valid {file_suffix} image"
                            + (f" ({image_code})" if image_code else "")
                        ),
                    )

            # Bytes are complete and validated: place them at the final path
            # atomically (replacing the empty O_EXCL placeholder).
            os.replace(temp_file_path, file_path)
        except BaseException:
            # Any failure on the write/validate/place path — including the
            # CancelledError a client disconnect delivers mid-stream, which
            # bypasses `except Exception` below — removes both the reserved
            # placeholder and the temp sibling (best-effort; a leftover
            # canonical .part is watcher-skipped).
            from app.services.shutdown_gate import critical_shutdown_work

            async with critical_shutdown_work("document-upload-artifact-cleanup"):
                await _discard_upload_artifacts(file_path, temp_file_path)
            raise

        # Async ingestion: register the file row synchronously (so duplicate
        # detection still happens at the request, not in the worker), then
        # enqueue the existing row for background processing. The route
        # returns immediately with status='pending' / phase='queued' and the
        # client polls GET /documents/{file_id}/status for phase progress.
        from app.services.document_progress import (
            PHASE_QUEUED,
            set_phase,
        )
        from app.utils.file_utils import compute_file_hash

        processor = DocumentProcessor(
            chunk_size_chars=settings_dep.chunk_size_chars,
            chunk_overlap_chars=settings_dep.chunk_overlap_chars,
            vector_store=vector_store,
            embedding_service=embedding_service,
            pool=db_pool,
        )

        # W19 (C14 / RC-15): track whether THIS request created the files row,
        # so the failure handlers below can compensate coherently.
        file_id: Optional[int] = None
        row_created_by_request = False
        try:
            file_hash = compute_file_hash(str(file_path))

            # Phase 1: route-side duplicate check + row insert. Worker will
            # NOT re-run these because we pass file_id on the queue task.
            #
            # The check uses ``_check_duplicate_in_flight`` (matches pending /
            # processing / indexed) rather than the legacy ``_check_duplicate``
            # (indexed only) so two concurrent uploads of the same file
            # collapse to a single ingestion instead of both racing through
            # to the partial unique index ``idx_files_hash_vault_indexed``,
            # which would surface as a generic IntegrityError on the loser.
            if db is None:
                raise RuntimeError(
                    "_do_upload registration requires the request-scoped "
                    "connection (db=)"
                )
            conn = db
            # Start from a clean transaction state on the shared request
            # connection, matching the fresh pooled checkout this used to be.
            if conn.in_transaction:
                conn.rollback()
            try:
                duplicate = processor._check_duplicate_in_flight(
                    file_hash, conn, vault_id
                )
                if duplicate:
                    # Don't leak the existing file's storage path in the 409
                    # detail (info disclosure). file_id + status + hash are
                    # enough for the client to reconcile against /documents.
                    file_path.unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"File with hash {file_hash} already exists in "
                            f"this vault (status={duplicate['status']}, "
                            f"file_id={duplicate['id']}). Uploaded copy was "
                            f"cleaned up."
                        ),
                    )

                # _insert_or_get_file_record itself can raise DuplicateFileError
                # if the partial unique index trips (race window between the
                # in-flight check and the INSERT/UPDATE). Translate to 409.
                #
                # W19 (C14): the method refreshes a pre-existing row when one
                # matches this file_path; mirror that predicate so the
                # failure handlers know whether this request created the row
                # (and may delete it) or only updated an existing one.
                preexisting_row = conn.execute(
                    "SELECT id FROM files WHERE file_path = ?", (str(file_path),)
                ).fetchone()
                try:
                    file_id = processor._insert_or_get_file_record(
                        str(file_path),
                        file_hash,
                        conn,
                        vault_id,
                        "upload",
                        None,
                        None,
                    )
                except DuplicateFileError as e:
                    # DuplicateFileError's text carries the duplicate's stored
                    # server path — keep it out of the default-level log and
                    # the wire (#562, #982). Only the exception type at
                    # WARNING; the full text at DEBUG.
                    file_path.unlink(missing_ok=True)
                    logger.warning(
                        "Upload rejected as duplicate (%s) (file cleaned up)",
                        type(e).__name__,
                    )
                    _debug_upload_detail("duplicate rejection", e)
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "A file with this content already exists in this"
                            " vault (uploaded file was cleaned up)"
                        ),
                    )
                row_created_by_request = preexisting_row is None
                conn.commit()
            except BaseException:
                # The old dedicated checkout's release rolled back whatever a
                # failure left open; the request connection lives on, so roll
                # back here instead.
                if conn.in_transaction:
                    conn.rollback()
                raise

            # Mark queued phase; status stays 'pending' until the worker
            # transitions it to 'processing'. mark_processing_started=False
            # because actual processing has not started yet — only queueing.
            await set_phase(
                db_pool,
                file_id,
                phase=PHASE_QUEUED,
                message="Queued for processing",
                conn=db,
            )

            # W8 (AC30 / RC-21d): the route already computed file_hash above;
            # pass it to the worker so the content hash is computed exactly
            # once per upload instead of route-then-worker duplicating it.
            await background_processor.enqueue(
                file_path=str(file_path),
                source="upload",
                vault_id=vault_id,
                file_id=file_id,
                file_hash=file_hash,
                conn=db,
                attempt_metadata={
                    "actor_id": _user_id_str(user),
                    "batch_id": batch_id,
                    "original_filename": file_name,
                    "origin": "upload",
                } if user and user.get("id") else None,
            )

            return UploadResponse(
                file_id=file_id,
                file_name=file_name,
                id=file_id,
                filename=file_name,
                status="pending",
                message=(
                    f"File '{file_name}' uploaded and queued for processing. "
                    f"Poll GET /documents/{file_id}/status for progress."
                ),
            )
        except HTTPException:
            # Clean up partial file only if it still exists; duplicate path
            # already removed it. Don't unconditionally unlink — the file is
            # legitimately on disk for accepted uploads.
            raise
        except DocumentProcessingError as e:
            # W19 (C14): an enqueue blocked by maintenance mode must leave no
            # 'pending' row pointing at a missing file — compensate the
            # row/file pair, then answer with an operational status the
            # client can retry against.
            from app.services.shutdown_gate import critical_shutdown_work

            async with critical_shutdown_work("document-upload-compensation"):
                await _compensate_failed_registration(
                    db, file_path, file_id, row_created_by_request
                )
            logger.exception(
                "Document processing error for file (name_len=%d)", len(file_name)
            )
            _debug_upload_detail("processing error filename", file_name)
            if "maintenance mode" in str(e).lower():
                raise HTTPException(status_code=503, detail="Processing error")
            raise HTTPException(status_code=500, detail="Processing error")
        except Exception:
            # W19 (C14): same compensation for any other post-registration
            # failure (enqueue failure, queueing error, ...).
            from app.services.shutdown_gate import critical_shutdown_work

            async with critical_shutdown_work("document-upload-compensation"):
                await _compensate_failed_registration(
                    db, file_path, file_id, row_created_by_request
                )
            logger.exception(
                "Unexpected error registering file (name_len=%d)", len(file_name)
            )
            _debug_upload_detail("registration error filename", file_name)
            raise HTTPException(status_code=500, detail="Server error")
    except HTTPException:
        # Validation / size-limit errors already cleaned up partial files inline.
        raise
    except Exception:
        logger.exception("Error uploading file (name_len=%d)", len(file_name))
        _debug_upload_detail("upload error filename", file_name)
        if temp_file_path is not None:
            # Remove both the temp sibling and the reserved placeholder /
            # placed bytes — matching the pre-#786 single-path cleanup, where
            # temp and final were the same path.
            from app.services.shutdown_gate import critical_shutdown_work

            async with critical_shutdown_work("document-upload-artifact-cleanup"):
                await _discard_upload_artifacts(file_path, temp_file_path)
        else:
            file_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Upload failed")


@router.post("/scan", response_model=ScanResponse)
async def scan_directories(
    request: Request,
    background_processor: BackgroundProcessor = Depends(get_background_processor),
    db_pool: SQLiteConnectionPool = Depends(get_db_pool),
    user: dict = Depends(require_admin_role),
    _csrf_token: str = Depends(csrf_protect),
    _ingest_gate: VectorStore = Depends(require_ingest_ready),
):
    """
    Trigger a scan of configured directories for new files.

    Calls FileWatcher.scan_once() to find and enqueue new files
    from uploads_dir and library_dir that are not in the database.

    Uses the singleton BackgroundProcessor that runs continuously in the background.
    """
    from app.services.file_watcher import FileWatcher

    # Ensure processor is running (it should be from lifespan, but double-check)
    if not background_processor.is_running:
        await background_processor.start()

    try:
        watcher = FileWatcher(background_processor, pool=db_pool)

        # Perform scan
        scan_result = await watcher.scan_once()
        files_enqueued = scan_result.files_enqueued

        if files_enqueued > 0:
            message = (
                f"Scan complete: {files_enqueued} new files enqueued for processing"
            )
        else:
            message = "Scan complete: no new files found"

        return ScanResponse(
            files_enqueued=files_enqueued,
            status="success",
            message=message,
            added=files_enqueued,  # Frontend alias
            scanned=scan_result.files_examined,  # Files examined, not the enqueued count (issue #767 AC6)
            errors=scan_result.errors,  # Per-directory failures from the scan
        )
    except Exception:
        logger.exception("Error during directory scan")
        raise HTTPException(status_code=500, detail="Scan failed")
    # Note: No finally block to stop processor - it runs continuously


@router.post("/reindex", response_model=ReindexResponse)
@limiter.limit(settings.admin_rate_limit)
async def reindex_documents(
    request: Request,
    payload: ReindexRequest,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_admin_role),
    csrf_token: str = Depends(csrf_protect),
    background_processor: BackgroundProcessor = Depends(get_background_processor),
) -> ReindexResponse:
    """Trigger a reindex job for documents, optionally scoped to a vault.

    Creates a reindex job (in the unified ``jobs`` table when the reindex
    lease switch is on, in ``document_reindex_jobs`` otherwise) and returns
    immediately with the job_id and status.
    """
    vault_id = payload.vault_id
    lease_on = bool(getattr(settings, "reindex_job_lease_enabled", False))

    def _create_job() -> int:
        if lease_on:
            from app.services.job_lease import JobLease, ensure_jobs_schema

            ensure_jobs_schema(conn)
            return JobLease(
                conn,
                reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
                max_attempts=settings.jobs_max_attempts,
            ).enqueue(
                "reindex",
                {
                    "vault_id": vault_id,
                    "trigger_type": "api",
                    "trigger_id": str(user.get("id", "")),
                    "input_json": json.dumps({"vault_id": vault_id}),
                },
            )
        cur = conn.execute(
            "INSERT INTO document_reindex_jobs (vault_id, trigger_type, trigger_id, status, input_json) VALUES (?, ?, ?, ?, ?)",
            (
                vault_id,
                "api",
                str(user.get("id", "")),
                "pending",
                json.dumps({"vault_id": vault_id}),
            ),
        )
        conn.commit()
        return cur.lastrowid

    try:
        job_id = await to_thread_on_connection(conn, _create_job)
    except sqlite3.Error:
        logger.exception("Failed to create reindex job for vault %s", vault_id)
        raise HTTPException(status_code=500, detail="Failed to create reindex job")

    if not background_processor.is_running:
        await background_processor.start()
    await background_processor.enqueue_reindex(job_id)

    return ReindexResponse(job_id=job_id, status="pending", vault_id=vault_id)


def _mask_reindex_row(row: dict) -> dict:
    """Mask pre-redaction raw exception text on a reindex job row.

    Issue #953/#957 review fix (PRR-007): the #957 write-side fix stops NEW
    raw ``str(exc)`` reaching the legacy ``details`` list, but rows written
    before it (and rows the boot sync copied forward) still carry raw text
    there. The ``details`` payload is therefore masked at read time — the
    same discipline the wiki/KMS job readers get.

    The ``error`` column is deliberately NOT masked on this surface: it
    carries operator constants ("Interrupted by process restart",
    ``ReindexOperatorGuidance`` texts with dynamic counts) that no
    stable-code vocabulary can enumerate without drift, and these routes
    are admin-gated. The wiki/KMS job readers mask their ``error`` column
    because that vocabulary IS closed.
    """
    row["result_json"] = redact_legacy_result_json(row.get("result_json"))
    return row


def _reindex_stall_cutoff() -> str:
    """SQLite modifier for the stalled-signal cutoff (issue #1010).

    MagicMock-safe numeric read (the frozen #494-style harness patches
    Mock objects over settings); falls back to the shipped default.
    """
    value = getattr(settings, "jobs_stall_timeout_seconds", 900.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        value = 900.0
    return f"-{float(value)} seconds"


@router.get("/reindex/jobs/{job_id}", response_model=ReindexJobStatusResponse)
@limiter.limit(settings.admin_rate_limit)
async def get_reindex_job_status(
    request: Request,
    job_id: int,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_admin_role),
) -> ReindexJobStatusResponse:
    """Return the full status of a reindex job by ID."""

    lease_on = bool(getattr(settings, "reindex_job_lease_enabled", False))

    def _fetch_job():
        if lease_on:
            # Unified store (issue #559 stage 3): the jobs row carries the
            # domain fields in payload_json and the durable attempts counter.
            # The legacy terminal ``interrupted`` status is mapped away — the
            # unified vocabulary never emits it (migrated rows are stored as
            # failed already; this catch-all also covers rows created before
            # the mapping existed).
            row = conn.execute(
                """
                SELECT id,
                       json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.vault_id') AS vault_id,
                       COALESCE(json_extract(
                           CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_type'
                       ), 'api') AS trigger_type,
                       json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_id') AS trigger_id,
                       CASE WHEN status = 'interrupted' THEN 'failed' ELSE status END AS status,
                       error, result_json,
                       json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.input_json') AS input_json,
                       attempts AS retry_count,
                       created_at, started_at, completed_at,
                       CASE WHEN status = 'running'
                                 AND COALESCE(progress_at, started_at, created_at)
                                     < strftime('%Y-%m-%d %H:%M:%f', 'now', ?)
                            THEN 1 ELSE 0 END AS stalled
                FROM jobs WHERE id = ? AND queue = 'reindex'
                     AND CASE WHEN json_valid(payload_json)
                              THEN json_type(payload_json) END = 'object'
                """,
                (
                    _reindex_stall_cutoff(),
                    job_id,
                ),
            ).fetchone()
            if row is not None:
                row = dict(row)
                row["input_json"] = row.get("input_json") or "{}"
            return row
        row = conn.execute(
            "SELECT id, vault_id, trigger_type, trigger_id, status, error, "
            "result_json, input_json, retry_count, created_at, started_at, "
            "completed_at, 0 AS stalled "
            "FROM document_reindex_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        return row

    row = await to_thread_on_connection(conn, _fetch_job)
    if row is None:
        raise HTTPException(status_code=404, detail="Reindex job not found")

    row_dict = _mask_reindex_row(dict(row))
    return ReindexJobStatusResponse(**row_dict)


@router.get("/reindex/jobs", response_model=ReindexJobListResponse)
async def list_reindex_jobs(
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_admin_role),
) -> ReindexJobListResponse:
    """List recent reindex jobs, newest first (Activity tray, issue #784).

    Deliberate deviations from the per-job sibling route above:
    - no ``csrf_protect``: the SPA's CSRF interceptor only arms on mutating
      methods, and the guard has no safe-method exemption, so a CSRF-gated
      GET is uncallable from the frontend;
    - no rate-limit decorator: the tray polls this route (~every 8s), which
      the admin rate limit ("10/minute", IP-keyed) cannot sustain — read
      routes like ``GET /documents`` set this repo's unlimited-read
      precedent.
    The legacy terminal ``interrupted`` status maps to ``failed`` in BOTH
    store branches (the sibling maps it only on the unified path).
    """

    lease_on = bool(getattr(settings, "reindex_job_lease_enabled", False))

    def _fetch_jobs():
        if lease_on:
            rows = conn.execute(
                """
                SELECT id,
                       json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.vault_id') AS vault_id,
                       COALESCE(json_extract(
                           CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_type'
                       ), 'api') AS trigger_type,
                       json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.trigger_id') AS trigger_id,
                       CASE WHEN status = 'interrupted' THEN 'failed' ELSE status END AS status,
                       error, result_json,
                       json_extract(CASE WHEN json_valid(payload_json) THEN payload_json END, '$.input_json') AS input_json,
                       attempts AS retry_count,
                       created_at, started_at, completed_at,
                       CASE WHEN status = 'running'
                                 AND COALESCE(progress_at, started_at, created_at)
                                     < strftime('%Y-%m-%d %H:%M:%f', 'now', ?)
                            THEN 1 ELSE 0 END AS stalled
                FROM jobs WHERE queue = 'reindex'
                     AND CASE WHEN json_valid(payload_json)
                              THEN json_type(payload_json) END = 'object'
                ORDER BY created_at DESC, id DESC
                LIMIT 20
                """,
                (_reindex_stall_cutoff(),),
            ).fetchall()
            out = []
            for row in rows:
                row_dict = _mask_reindex_row(dict(row))
                row_dict["input_json"] = row_dict.get("input_json") or "{}"
                out.append(row_dict)
            return out
        rows = conn.execute(
            """
            SELECT id, vault_id, trigger_type, trigger_id,
                   CASE WHEN status = 'interrupted' THEN 'failed' ELSE status END AS status,
                   error, result_json, input_json,
                   COALESCE(retry_count, 0) AS retry_count,
                   created_at, started_at, completed_at,
                   0 AS stalled
            FROM document_reindex_jobs
            ORDER BY created_at DESC, id DESC
            LIMIT 20
            """
        ).fetchall()
        return [_mask_reindex_row(dict(row)) for row in rows]

    jobs = await to_thread_on_connection(conn, _fetch_jobs)
    return ReindexJobListResponse(
        jobs=[ReindexJobStatusResponse(**job) for job in jobs]
    )


def _unlink_document_file(stored_path: str, vault_id: int) -> None:
    """Best-effort delete of an on-disk document, confined to the vault's roots.

    Prevents orphaned files accumulating after a record is deleted (DD-C003).
    Path containment is enforced so a tampered DB row can never cause deletion
    outside the configured document roots.
    """
    try:
        file_path = Path(stored_path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError, TypeError):
        return
    roots = [
        root.resolve(strict=False)
        for root in _allowed_document_roots(settings, vault_id)
    ]
    if not any(_path_is_within(file_path, root) for root in roots):
        logger.warning(
            "Refusing to unlink document outside configured roots (path_len=%d)",
            len(str(file_path)),
        )
        logger.debug("Refused document unlink path: %s", file_path)
        return
    try:
        file_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Failed to unlink document file (path_len=%d, exc=%s)",
            len(str(file_path)),
            type(exc).__name__,
        )
        logger.debug("Failed to unlink document file %s: %s", file_path, exc)


def _record_pending_vector_delete(
    conn: sqlite3.Connection, file_id: int, vault_id: int
) -> None:
    """Best-effort durable record of a failed vector-store chunk delete.

    Inserted on the caller's connection (no commit) so it lands in the same
    transaction as the files-row delete: either both are committed or neither.
    A background sweep retries these rows so orphaned chunks never stay
    silently searchable after the file record is gone (Issue #219).
    """
    try:
        conn.execute(
            "INSERT INTO vector_delete_pending (file_id, vault_id) VALUES (?, ?)",
            (file_id, vault_id),
        )
    except sqlite3.Error as exc:
        logger.warning(
            "Failed to record pending vector delete for file_id=%s: %s",
            file_id,
            exc,
        )


async def _purge_file_vectors(vector_store: VectorStore, file_id: int) -> bool:
    """Return whether vector cleanup failed and should be retried."""
    try:
        db = vector_store.db
        if db is not None and "chunks" in await _list_table_names(db):
            vector_store.table = await db.open_table("chunks")
            deleted_chunks = await vector_store.delete_by_file(str(file_id))
            logger.info(
                "Deleted %d chunks from vector store for file_id %s",
                deleted_chunks,
                file_id,
            )
        else:
            logger.debug(
                "Chunks table not found, skipping vector store deletion for file_id %s",
                file_id,
            )
    except Exception as exc:
        # LanceDB exceptions can include storage paths and raw upstream details.
        logger.warning(
            "Error deleting chunks from vector store for file_id=%d (error=%s)",
            file_id,
            type(exc).__name__,
        )
        logger.debug("Vector cleanup traceback for file_id=%d", file_id, exc_info=True)
        return True
    return False


async def _purge_file_derived_data(
    conn: sqlite3.Connection,
    vector_store: VectorStore,
    file_id: int,
    vault_id: int,
) -> tuple[Optional[str], bool]:
    """Best-effort cleanup of a file's derived data, without deleting its row.

    Removes vector chunks and marks dependent wiki claims stale (both external
    to the files-table transaction and best-effort), then returns the resolved
    on-disk path so the caller can GC it after the row is gone, plus whether
    the vector-store chunk deletion failed (so the caller can durably record
    the failure for retry). Does NOT delete the files row and does NOT commit.
    """
    stored_path: Optional[str] = None
    try:
        path_cursor = await to_thread_on_connection(conn,
            conn.execute, "SELECT file_path FROM files WHERE id = ?", (file_id,)
        )
        path_row = await to_thread_on_connection(conn, path_cursor.fetchone)
        if path_row is not None:
            stored_path = path_row["file_path"]
    except sqlite3.Error:
        stored_path = None

    vector_delete_failed = await _purge_file_vectors(vector_store, file_id)

    try:
        from app.services.wiki_store import WikiStore as _WikiStore

        await to_thread_on_connection(conn,
            lambda: _WikiStore(conn).mark_claims_stale_by_file(file_id, vault_id)
        )
    except Exception as e:
        logger.warning("mark_claims_stale_by_file(%d) failed: %s", file_id, e)

    return stored_path, vector_delete_failed


async def _delete_file_record(
    conn: sqlite3.Connection,
    vector_store: VectorStore,
    file_id: int,
    file_name: str,
    vault_id: int,
) -> None:
    """Delete one file and its derived data with consistent cleanup."""
    from app.services import artifact_store
    from app.services.draft_evidence_freshness import on_document_changed
    from app.services.task_drain import drain_await, drained_unit
    from app.services.wiki_store import WikiStore

    def _delete_with_cleanup_intent() -> tuple[str | None, int]:
        if conn.in_transaction:
            # A failed best-effort audit on an earlier batch item may leave
            # an uncommitted statement on this request connection.
            conn.rollback()
        try:
            conn.execute("BEGIN IMMEDIATE")
            WikiStore(conn).mark_claims_stale_by_file(file_id, vault_id)

            asset_paths = artifact_store.collect_asset_rel_paths_for_file(conn, file_id)
            if asset_paths:
                artifact_store.enqueue_asset_cleanup(
                    conn,
                    file_id=file_id,
                    vault_id=vault_id,
                    rel_paths=asset_paths,
                    generation_hash=None,
                )

            deleted = conn.execute(
                "DELETE FROM files WHERE id = ? RETURNING file_path", (file_id,)
            ).fetchone()
            _clear_near_duplicate_centroid(conn, file_id)
            on_document_changed(conn, file_id=file_id, new_content_sha256=None)

            # Commit the retry intent before touching LanceDB. Besides
            # surviving cancellation, this avoids taking its write lock
            # while holding the SQLite writer lock.
            pending_id = conn.execute(
                "INSERT INTO vector_delete_pending (file_id, vault_id) "
                "VALUES (?, ?) RETURNING id",
                (file_id, vault_id),
            ).fetchone()[0]
            conn.commit()
            return (deleted[0] if deleted is not None else None), pending_id
        except Exception:
            conn.rollback()
            raise

    delete_task = asyncio.create_task(to_thread_on_connection(conn, _delete_with_cleanup_intent))
    cancelled, error = await drain_await(delete_task)
    if cancelled:
        raise asyncio.CancelledError
    if error is not None:
        raise error
    stored_path, pending_id = delete_task.result()
    logger.info("Deleted document (id: %d, name_len=%d)", file_id, len(file_name))
    logger.debug("Deleted document name (id: %d): %r", file_id, file_name)

    if stored_path:
        await asyncio.to_thread(_unlink_document_file, stored_path, vault_id)
    if vector_store.db is None or await _purge_file_vectors(vector_store, file_id):
        return

    def _clear_completed_vector_delete() -> None:
        try:
            conn.execute("DELETE FROM vector_delete_pending WHERE id = ?", (pending_id,))
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            logger.warning(
                "Failed to clear completed vector delete for file_id=%s", file_id,
                exc_info=True,
            )

    await drained_unit(to_thread_on_connection(conn, _clear_completed_vector_delete))


@router.delete("/{file_id}", response_model=DeleteResponse)
async def delete_document(
    file_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_active_user),
    vector_store: VectorStore = Depends(get_vector_store),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Delete a document by ID.

    Deletes the file record from the database and removes all associated
    chunks from the vector store. Returns 404 if the file is not found.
    """
    # Check if file exists and get vault_id for permission check
    cursor = await to_thread_on_connection(conn,
        conn.execute,
        "SELECT id, file_name, vault_id FROM files WHERE id = ?",
        (file_id,),
    )
    row = await to_thread_on_connection(conn, cursor.fetchone)

    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Document with id {file_id} not found"
        )

    file_name = row["file_name"]
    file_vault_id = row["vault_id"]

    # Check vault admin permission
    if not await evaluate(user, "vault", file_vault_id, "admin"):
        raise HTTPException(status_code=403, detail="Insufficient vault permissions")

    try:
        await _delete_file_record(
            conn,
            vector_store,
            file_id,
            file_name,
            file_vault_id,
        )

        await _safe_record_action(
            file_id,
            "delete",
            "success",
            user,
            getattr(request.app.state, "secret_manager", None),
            conn,
        )

        return DeleteResponse(
            file_id=file_id,
            status="success",
            message=f"Document '{file_name}' (id: {file_id}) deleted successfully",
        )
    except HTTPException:
        raise
    except Exception:
        await to_thread_on_connection(conn, conn.rollback)
        logger.exception("Error deleting document %d", file_id)
        raise HTTPException(status_code=500, detail="Delete failed")


@router.post("/batch", response_model=BatchDeleteResponse)
async def batch_delete_documents(
    request: Request,
    file_ids: List[str] = Body(
        ..., embed=True, description="List of file IDs to delete"
    ),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_document_admin),
    vector_store: VectorStore = Depends(get_vector_store),
    evaluate: Callable = Depends(get_evaluate_policy),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Batch delete documents by IDs.

    Deletes multiple documents from the database and removes all associated
    chunks from the vector store. Returns count of successfully deleted
    documents and any failed IDs.
    """
    deleted_count = 0
    failed_ids: List[str] = []

    for file_id in file_ids:
        try:
            try:
                normalized_file_id = int(file_id)
            except (TypeError, ValueError):
                failed_ids.append(file_id)
                continue

            # Check if file exists
            cursor = await to_thread_on_connection(conn,
                conn.execute,
                "SELECT id, file_name, vault_id FROM files WHERE id = ?",
                (normalized_file_id,),
            )
            row = await to_thread_on_connection(conn, cursor.fetchone)

            if row is None:
                failed_ids.append(file_id)
                continue

            file_name = row["file_name"]
            file_vault_id = row["vault_id"]

            if not await evaluate(user, "vault", file_vault_id, "admin"):
                failed_ids.append(file_id)
                continue

            await _delete_file_record(
                conn,
                vector_store,
                normalized_file_id,
                file_name,
                file_vault_id,
            )
            await _safe_record_action(
                normalized_file_id,
                "delete",
                "success",
                user,
                getattr(request.app.state, "secret_manager", None),
                conn,
            )
            deleted_count += 1

        except Exception:
            logger.exception("Error deleting document %s", file_id)
            failed_ids.append(file_id)

    return BatchDeleteResponse(
        deleted_count=deleted_count,
        failed_ids=failed_ids,
    )


@router.delete("/vault/{vault_id}/all", response_model=DeleteAllVaultResponse)
async def delete_all_vault_documents(
    vault_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_vault_permission("admin")),
    vector_store: VectorStore = Depends(get_vector_store),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Delete all documents in a vault.

    Deletes all file records from the database and removes all associated
    chunks from the vector store for the specified vault.
    """
    # Get all file IDs in the vault
    cursor = await to_thread_on_connection(conn,
        conn.execute, "SELECT id, file_name FROM files WHERE vault_id = ?", (vault_id,)
    )
    rows = await to_thread_on_connection(conn, cursor.fetchall)
    file_ids = [row["id"] for row in rows]

    if not file_ids:
        return DeleteAllVaultResponse(deleted_count=0, vault_id=vault_id)

    # Purge derived data (vector chunks, wiki claims) per file first. These are
    # external to the files-table transaction and best-effort by design.
    stored_paths: list[str] = []
    vector_delete_failed_ids: list[int] = []
    for file_id in file_ids:
        try:
            path, vector_delete_failed = await _purge_file_derived_data(
                conn, vector_store, file_id, vault_id
            )
            if path:
                stored_paths.append(path)
            if vector_delete_failed:
                vector_delete_failed_ids.append(file_id)
        except Exception:
            logger.exception(
                "Error purging derived data for document %d in vault %d",
                file_id,
                vault_id,
            )
            vector_delete_failed_ids.append(file_id)

    # Delete every files row for the vault atomically: either all rows are
    # removed or none are, so a mid-batch failure can no longer leave the vault
    # partially deleted (DD-C011). Audit rows are written in the same
    # transaction so the log matches what was actually committed.
    secret_manager = getattr(request.app.state, "secret_manager", None)

    def _atomic_delete() -> int:
        # A best-effort purge above (e.g. mark_claims_stale_by_file) may have
        # raised after issuing DML but before its own commit, leaving an open
        # implicit transaction. Clear it so BEGIN IMMEDIATE cannot fail with
        # "cannot start a transaction within a transaction" (F-006).
        if conn.in_transaction:
            conn.rollback()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if secret_manager is not None:
                for file_id in file_ids:
                    try:
                        _record_document_action(
                            file_id,
                            "delete",
                            "success",
                            _user_id_str(user),
                            secret_manager,
                            conn,
                        )
                    except Exception as exc:  # noqa: BLE001 — audit must not abort delete
                        logger.warning(
                            "Audit logging failed (delete/success) for file_id=%s: %s",
                            file_id,
                            exc,
                        )
            # Record failed chunk deletes in the same transaction as the row
            # deletes so the background sweep can retry them (Issue #219).
            for failed_file_id in vector_delete_failed_ids:
                _record_pending_vector_delete(conn, failed_file_id, vault_id)
            # W26: advisory near-duplicate centroid rows die with their files,
            # inside the same transaction. (This must happen here rather than
            # in the purge loop above: any uncommitted purge-loop DML is
            # rolled back by the in_transaction guard at the top of this
            # function, which would silently undo the centroid deletes.)
            for collected_id in file_ids:
                _clear_near_duplicate_centroid(conn, collected_id)
            # WIKI-002 (#515): wiki claim invalidation must commit ATOMICALLY
            # with the files delete. The purge loop above already ran
            # mark_claims_stale_by_file, but that write deliberately does not
            # commit and is discarded by the in_transaction guard at the top
            # of this function — so redo it INSIDE this transaction: one
            # commit persists both the superseded-status writes and the row
            # deletes (a fresh connection sees the file gone AND its
            # sole-source claims superseded). The call issues no commit of
            # its own, so it joins this transaction; an exception propagates
            # to the rollback below, keeping the delete and the invalidation
            # all-or-nothing.
            from app.services.wiki_store import WikiStore as _WikiStoreTx

            _tx_store = _WikiStoreTx(conn)
            for collected_id in file_ids:
                _tx_store.mark_claims_stale_by_file(collected_id, vault_id)
            # Tombstone every asset path within the vault in the same
            # transaction so the artifact sweep collects them after commit
            # (issue #460); rows cascade from the files-row delete.
            from app.services import artifact_store as _artifact_store

            vault_assets = _artifact_store.devault_asset_rel_paths(conn, vault_id)
            if vault_assets:
                _artifact_store.enqueue_asset_cleanup(
                    conn,
                    file_id=0,
                    vault_id=vault_id,
                    rel_paths=vault_assets,
                    generation_hash=None,
                )
            # W20 (C23 / RC-16): delete exactly the collected ids — NOT
            # `WHERE vault_id = ?` — so a file inserted after the collection
            # phase (concurrent upload) keeps BOTH its row and its on-disk
            # upload file. Ids already deleted concurrently simply match
            # nothing here; the BEGIN IMMEDIATE transaction above preserves
            # the all-or-nothing atomicity over the collected set.
            id_placeholders = ",".join("?" * len(file_ids))
            cur = conn.execute(
                f"DELETE FROM files WHERE id IN ({id_placeholders})",  # nosec B608 — placeholders is a fixed '?,?,...' literal, ids are bound
                tuple(file_ids),
            )
            # Draft Room evidence freshness (SPEC section 12.6, issue #516
            # DRAFT-001): every bulk-deleted document invalidates the evidence
            # rows citing it — the same hook, with the same same-transaction
            # semantics, the single-delete path in _delete_file_record uses.
            # Runs after the DELETE and before the commit so an all-or-nothing
            # rollback also rolls the invalidation back. Best effort: the hook
            # is wrapped so it cannot raise into this path.
            from app.services.draft_evidence_freshness import on_document_changed

            for deleted_file_id in file_ids:
                on_document_changed(
                    conn, file_id=deleted_file_id, new_content_sha256=None
                )
            conn.commit()
            return cur.rowcount
        except Exception:
            conn.rollback()
            raise

    try:
        deleted_count = await to_thread_on_connection(conn, _atomic_delete)
    except Exception:
        logger.exception("Atomic delete of vault %d documents failed", vault_id)
        raise HTTPException(status_code=500, detail="Delete failed")

    # GC on-disk files after the rows are committed.
    for path in stored_paths:
        await asyncio.to_thread(_unlink_document_file, path, vault_id)

    logger.info("Deleted %d documents from vault %d", deleted_count, vault_id)

    return DeleteAllVaultResponse(
        deleted_count=deleted_count,
        vault_id=vault_id,
    )


# Exception handler for validation errors (e.g., empty filename)
# This is registered at the app level in main.py
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Convert validation errors to 400 for empty filename cases only."""
    errors = exc.errors()
    for error in errors:
        if (
            error.get("loc") == ("body", "file")
            and "filename" in str(error.get("input", "")).lower()
        ):
            raise HTTPException(status_code=400, detail="Filename cannot be empty")
    # For all other validation errors, return standard 422
    # Convert errors to dict format for JSON serialization
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    error_dicts = []
    write_only_secret_fields = {
        "api_key",
        "chat_api_key",
        "instant_api_key",
        "editorial_api_key",
        "donsetch_api_key",
        # A malformed embedded endpoint may contain userinfo credentials.
        "donsetch_url",
    }
    for error in errors:
        entry = {
            "loc": error.get("loc"),
            "msg": error.get("msg"),
            "type": error.get("type"),
        }
        location = error.get("loc") or ()
        input_value = error.get("input")
        contains_write_only_secret = (
            isinstance(location, (tuple, list))
            and bool(location)
            and location[0] == "body"
            and (
                location[-1] in write_only_secret_fields
                or (
                    isinstance(input_value, dict)
                    and any(name in input_value for name in write_only_secret_fields)
                )
            )
        )
        if not contains_write_only_secret:
            try:
                # Issue #494 (API-001): the raw error 'input' can be non-JSON
                # (e.g. bytes when a text/plain body hits a JSON endpoint);
                # encode it safely instead of letting JSONResponse serialization
                # fail inside the handler and surface a 500 to the client.
                entry["input"] = jsonable_encoder(input_value)
            except Exception as exc:
                # Still unencodable: omit the echo rather than break the
                # documented {"detail": [{loc, msg, type}]} envelope.
                logger.debug(
                    "omitting unencodable validation 'input' from 422 detail: %s", exc
                )
        error_dicts.append(entry)
    return JSONResponse(status_code=422, content={"detail": error_dicts})
