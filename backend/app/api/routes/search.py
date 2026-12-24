"""
Search API routes.

Semantic (vector) search for document chunks, chunk context expansion, and
the unified cross-entity discovery endpoint (Issue #515 / PRODUCT-ENH-11).
"""

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.deps import (
    get_current_user_or_service_account,
    get_db,
    get_embedding_service,
    get_evaluate_policy,
    get_user_accessible_vault_ids,
    get_vector_store,
    require_model_ready,
)
from app.api.routes.documents import (
    SnippetSegment,
    _build_files_fts_query,
    search_documents,
)
from app.config import settings
from app.limiter import limiter
from app.models.db_lease import (
    to_thread_on_connection,
)
from app.services.admission import (
    AdmissionClass,
    AdmissionRejected,
    bounded_embedding_deadline,
    get_admission_controller,
    mark_embedding_admission,
)
from app.services.document_retrieval import (
    _strip_reupload_hash,
    exclude_superseded,
    indexed_file_ids_for,
    sanitize_wire_filename,
    superseded_file_ids_for,
    whitelist_metadata_for_wire,
)
from app.services.embeddings import EmbeddingError, EmbeddingService
from app.services.evidence_trace import EvidenceLedger, bind_ledger
from app.services.kms_store import KMSStore
from app.services.vector_store import (
    SearchSemaphoreTimeoutError,
    VectorStore,
    VectorStoreError,
)
from app.services.wiki_store import WikiStore

router = APIRouter()
logger = logging.getLogger(__name__)


class SearchRequest(BaseModel):
    """Request model for semantic search endpoint."""

    query: str = Field(..., min_length=1, max_length=1000)
    limit: int = Field(10, ge=1, le=100)
    vault_id: Optional[int] = None


class SearchResult(BaseModel):
    """Model for a single search result."""

    id: str
    text: str
    file_id: str
    chunk_index: int
    metadata: Dict[str, Any]
    score: float
    score_type: str = "distance"


class SearchResponse(BaseModel):
    """Response model for search endpoint.

    ``search_type`` is always ``"diagnostic"`` — this endpoint performs simple
    vector similarity search and does NOT use the full RAG retrieval pipeline
    (no reranking, no hybrid fusion, no citation generation). Use ``/chat``
    for production RAG answers.
    """

    results: List[SearchResult]
    search_type: str = "diagnostic"
    # Issue #1343: ``{"evidence": <ledger>}`` (the same serialized ledger as
    # the chat trace), present only when ``rag_trace_in_response`` is on AND
    # the caller is an admin; null otherwise.
    trace: Optional[Dict[str, Any]] = None


class ChunkContextResponse(BaseModel):
    """Expanded context for a retrieved chunk.

    Backward-compatible: ``context_text``/``context_source`` remain the opaque
    window used by existing clients. New structured fields (Issue #396):
    ``matched_text`` is the chunk itself; ``before``/``after`` are ordered lists
    of neighbor chunk texts selected by the ``context_before``/``context_after``
    query params (empty when the params are 0, the default).
    """

    id: str
    file_id: str
    filename: str
    chunk_index: int | str
    chunk_text: str
    context_text: str
    context_source: str
    matched_text: str = ""
    before: List[str] = []
    after: List[str] = []


def _record_get(record: Any, key: str, default: Any = None) -> Any:
    if isinstance(record, dict):
        return record.get(key, default)
    return getattr(record, key, default)


def _parse_metadata(record: Any) -> Dict[str, Any]:
    metadata = _record_get(record, "metadata", {})
    if isinstance(metadata, dict):
        return metadata
    if isinstance(metadata, str):
        try:
            parsed = json.loads(metadata)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            return {}
    return {}


def _coerce_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _apply_retrieval_visibility(
    db: Any,
    rows: List[Any],
    vault_id: Optional[int],
    ledger: Optional[EvidenceLedger] = None,
) -> List[Any]:
    """Chat's retrieval visibility on POST /search results (issue #1343).

    Rows of files that are not ``indexed`` (pending, processing, deleted
    with leftover vectors) and of files superseded by a fully indexed
    successor are dropped, through the same helpers query() uses. Fail-open:
    when the lookup fails the rows are returned unfiltered, as chat does.
    Both lookups share one try, so a failure of either disables both
    filters (all-or-nothing).

    ``ledger`` (issue #1343) records the ``supersession`` and ``visibility``
    stages and the vault's indexed-file snapshot.
    """
    dict_rows = [row for row in rows if isinstance(row, dict)]
    if not dict_rows:
        return rows
    try:
        indexed = await to_thread_on_connection(db, indexed_file_ids_for, db, vault_id)
        superseded = await to_thread_on_connection(
            db, superseded_file_ids_for, db, vault_id
        )
    except Exception as exc:  # noqa: BLE001 — fail-open like the chat path
        logger.warning("Search visibility lookup failed (filter disabled): %s", exc)
        return rows
    with bind_ledger(ledger):
        visible = exclude_superseded(dict_rows, superseded)
    visible = [
        row for row in visible
        if not row.get("file_id") or str(row.get("file_id")) in indexed
    ]
    if ledger is not None:
        ledger.indexed_file_ids = set(indexed)
        ledger.record("visibility", visible)
    return visible


@router.post("/search", response_model=SearchResponse)
@limiter.limit(settings.search_rate_limit)
async def search(
    request: Request,
    body: SearchRequest,
    user: dict = Depends(get_current_user_or_service_account),
    db=Depends(get_db),
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    vector_store: VectorStore = Depends(get_vector_store),
    evaluate: Callable = Depends(get_evaluate_policy),
    _=Depends(require_model_ready),
):
    """
    Semantic search endpoint for document chunks.

    Embeds the query text and searches the vector store for similar chunks.

    Args:
        request: SearchRequest containing query text and optional limit

    Returns:
        SearchResponse with list of matching chunks and distance scores
        (score = LanceDB _distance, lower is closer; score_type declares it)

    Raises:
        HTTPException: 500 if embedding or search operation fails
    """
    # Early check for whitespace-only query
    if not body.query or not body.query.strip():
        raise HTTPException(
            status_code=400, detail="Query cannot be empty or whitespace only"
        )

    # Vault permission scoping
    if body.vault_id is not None:
        # Specific vault requested — check read access
        if not await evaluate(user, "vault", body.vault_id, "read"):
            raise HTTPException(status_code=403, detail="No read access to this vault")
    else:
        # No vault specified — non-admins must specify a vault
        if user.get("role") not in ("superadmin", "admin"):
            raise HTTPException(
                status_code=400, detail="vault_id is required for non-admin users"
            )

    try:
        # Generate embedding for the query
        async with get_admission_controller().admit(
            AdmissionClass.EMBEDDING,
            deadline=bounded_embedding_deadline(
                settings.admission_deadline_seconds
            ),
        ) as lease:
            with mark_embedding_admission(lease):
                query_embedding = await embedding_service.embed_single(body.query)

        # Initialize vector store table only when it is not already open
        # (issue #718): init_table unconditionally acquires the store write
        # lock that add_chunks holds across ingest+optimize+index build, so a
        # per-request call made every /search wait on ingestion. getattr keeps
        # test fakes without a `table` attribute on the old cold-start path.
        embedding_dim = len(query_embedding)
        if getattr(vector_store, "table", None) is None:
            await vector_store.init_table(embedding_dim)

        # Perform semantic search
        vault_id_str = str(body.vault_id) if body.vault_id is not None else None
        raw_results = await vector_store.search(
            embedding=query_embedding, limit=body.limit, vault_id=vault_id_str
        )
        # Issue #1343: the evidence ledger is emitted only to admins, and
        # only with rag_trace_in_response on (the chat trace's rule).
        ledger: Optional[EvidenceLedger] = None
        if settings.rag_trace_in_response and user.get("role") in ("superadmin", "admin"):
            ledger = EvidenceLedger()
            ledger.record("search", [r for r in raw_results if isinstance(r, dict)])
        raw_results = await _apply_retrieval_visibility(
            db, raw_results, body.vault_id, ledger
        )

        # Transform results to response model
        results = []
        for record in raw_results:
            # Parse metadata JSON string if present
            metadata = _parse_metadata(record)

            # Get similarity score (_distance is returned by LanceDB)
            score = (
                record.get("_distance", 0.0)
                if isinstance(record, dict)
                else getattr(record, "_distance", 0.0)
            )

            # Safe extraction from records with defaults when None
            results.append(
                SearchResult(
                    id=record.get("id", "")
                    if isinstance(record, dict)
                    else getattr(record, "id", ""),
                    text=record.get("text", "")
                    if isinstance(record, dict)
                    else getattr(record, "text", ""),
                    file_id=record.get("file_id", "")
                    if isinstance(record, dict)
                    else getattr(record, "file_id", ""),
                    chunk_index=record.get("chunk_index", 0)
                    if isinstance(record, dict)
                    else getattr(record, "chunk_index", 0),
                    # Issue #480 (A1) / PR #481 (PRR-001): apply the same wire
                    # metadata whitelist as to_source_metadata so server-absolute
                    # paths (file_path/source_file) and internal ids do not leak
                    # via the /search results either.
                    metadata=whitelist_metadata_for_wire(metadata),
                    score=score,
                    # Issue #718: declare the ordering — `score` is LanceDB's
                    # _distance (lower = closer), which the docstring called a
                    # similarity score. The declared contract keeps consumers
                    # from sorting on the wrong direction.
                    score_type="distance",
                )
            )

        if ledger is None:
            return SearchResponse(results=results)
        return SearchResponse(results=results, trace={"evidence": ledger.to_dict()})

    except (SearchSemaphoreTimeoutError, AdmissionRejected):
        raise HTTPException(status_code=503, detail="Search temporarily unavailable")
    except EmbeddingError as e:
        # Log the underlying error server-side; return a generic message so
        # internal exception text is not echoed to the caller.
        logger.error("Search embedding error: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Embedding service error")
    except VectorStoreError as e:
        logger.error("Search vector store error: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Vector store error")
    except Exception as e:
        # Catch-all: never echo raw internal exception text into the response.
        logger.error("Search operation failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error during search")


@dataclass(frozen=True)
class ReadableChunk:
    """A chunk the caller may read, resolved by :func:`resolve_readable_chunk`."""

    chunk: Any
    metadata: Dict[str, Any]
    file_id: str
    filename: str
    vault_id: int


async def resolve_readable_chunk(
    chunk_id: str,
    *,
    user: dict,
    db: Any,
    vector_store: Any,
    evaluate: Callable,
) -> Optional[ReadableChunk]:
    """Look up one chunk by id and enforce vault read (GET .../context logic).

    Shared by GET /search/chunks/{chunk_id}/context and the MCP retrieval
    ``open`` argument (issue #1348). Returns None for every not-readable
    outcome — unknown id, no ``files`` row, no vault, or a vault-read denial —
    so callers can answer missing and denied identically. A vector-store
    failure propagates as :class:`VectorStoreError` (unavailability, not
    absence).
    """
    # Exact-match lookup first (preserves precedence for current ids).
    chunks = await vector_store.get_chunks_by_uid([chunk_id])
    if not chunks:
        # PRR-010: a caller (e.g. a persisted chat source captured before
        # a reprocess) may hold an id whose hash segment no longer
        # matches the stored uid. Retry once with the reupload hash
        # segment stripped so those legacy-format counterparts resolve
        # instead of 404ing. Ids without a hash segment are unchanged by
        # the strip, so the retry is skipped entirely for them.
        normalized_id = _strip_reupload_hash(chunk_id)
        if normalized_id != chunk_id:
            chunks = await vector_store.get_chunks_by_uid([normalized_id])
    if not chunks:
        return None

    chunk = chunks[0]
    metadata = _parse_metadata(chunk)
    file_id = str(_record_get(chunk, "file_id", metadata.get("file_id", "")) or "")
    filename = (
        metadata.get("source_file")
        or metadata.get("filename")
        or metadata.get("section_title")
        or "Unknown document"
    )

    file_id_int = _coerce_int(file_id)
    if file_id_int is None:
        return None

    cursor = await to_thread_on_connection(db,
        db.execute,
        "SELECT file_name, vault_id FROM files WHERE id = ?",
        (file_id_int,),
    )
    row = await to_thread_on_connection(db, cursor.fetchone)
    if not row:
        return None

    # PR #481 (PRR-001): prefer the DB file_name; if it's NULL/empty, fall back to
    # the metadata-derived name but SANITIZE it so a stored server-absolute
    # ``source_file`` never reaches the wire filename field.
    filename = row["file_name"] or sanitize_wire_filename(filename)
    vault_id = _coerce_int(row["vault_id"])
    if vault_id is None:
        return None

    if not await evaluate(user, "vault", vault_id, "read"):
        return None
    return ReadableChunk(
        chunk=chunk,
        metadata=metadata,
        file_id=file_id,
        filename=str(filename),
        vault_id=vault_id,
    )


@router.get("/search/chunks/{chunk_id}/context", response_model=ChunkContextResponse)
async def get_chunk_context(
    chunk_id: str,
    context_before: int = Query(0, ge=0, le=10, description="Neighbor chunks before the match"),
    context_after: int = Query(0, ge=0, le=10, description="Neighbor chunks after the match"),
    user: dict = Depends(get_current_user_or_service_account),
    db: sqlite3.Connection = Depends(get_db),
    vector_store: VectorStore = Depends(get_vector_store),
    evaluate: Callable = Depends(get_evaluate_policy),
    _=Depends(require_model_ready),
):
    """
    Fetch a retrieved chunk plus stored parent-window context for lazy previews.

    The endpoint is intentionally point-look-up only: it does not run semantic
    search or scan the corpus, so expanding a source preview does not change
    query performance characteristics.
    """
    try:
        resolved = await resolve_readable_chunk(
            chunk_id, user=user, db=db, vector_store=vector_store, evaluate=evaluate
        )
    except VectorStoreError:
        # Issue #718: a store failure is unavailability, not absence — 503
        # with a fixed generic detail (no exception text; the old branch was
        # unreachable dead code that would have echoed raw exception text).
        logger.error(
            "Chunk context lookup failed: vector store unavailable", exc_info=True
        )
        raise HTTPException(status_code=503, detail="vector store unavailable")
    if resolved is None:
        raise HTTPException(status_code=404, detail="Chunk not found")
    chunk, metadata, file_id, filename = (
        resolved.chunk,
        resolved.metadata,
        resolved.file_id,
        resolved.filename,
    )

    chunk_text = str(_record_get(chunk, "text", "") or "")
    parent_window_text = metadata.get("parent_window_text")
    raw_text = metadata.get("raw_text")
    if isinstance(parent_window_text, str) and parent_window_text.strip():
        context_text = parent_window_text
        context_source = "parent_window"
    elif isinstance(raw_text, str) and raw_text.strip():
        context_text = raw_text
        context_source = "raw_text"
    else:
        context_text = chunk_text
        context_source = "chunk"

    # Configurable neighbor context (Issue #396). Fetch chunks before/after by
    # file_id + chunk_index range and split into ordered before/after lists.
    before_texts: List[str] = []
    after_texts: List[str] = []
    if context_before > 0 or context_after > 0:
        center_idx = _record_get(chunk, "chunk_index", metadata.get("chunk_index", 0))
        try:
            center_idx_int = int(center_idx)
        except (TypeError, ValueError):
            center_idx_int = 0
        # Issue #718 review F-018: multi-scale indexing numbers every scale
        # from 0, so the window MUST filter by the center chunk's scale or it
        # mixes scales and returns wrong-region rows.
        center_scale = _record_get(
            chunk, "chunk_scale", metadata.get("chunk_scale")
        )
        get_range = getattr(vector_store, "get_chunks_by_file_range", None)
        if get_range is not None:
            # Only pass the scale filter when the center chunk carries one:
            # duck-typed stores (and single-scale tables) keep the legacy
            # unfiltered call shape.
            range_kwargs: Dict[str, Any] = {}
            if center_scale:
                range_kwargs["chunk_scale"] = str(center_scale)
            try:
                neighbors = await get_range(
                    file_id,
                    center_idx_int,
                    context_before,
                    context_after,
                    **range_kwargs,
                )
            except (OSError, RuntimeError, ValueError):
                neighbors = []
            for nbr in neighbors:
                nbr_idx = _record_get(nbr, "chunk_index", None)
                nbr_text = str(_record_get(nbr, "text", "") or "")
                try:
                    nbr_idx_int = int(nbr_idx) if nbr_idx is not None else None
                except (TypeError, ValueError):
                    continue
                if nbr_idx_int is None or nbr_idx_int == center_idx_int:
                    continue
                if nbr_idx_int < center_idx_int:
                    before_texts.append(nbr_text)
                else:
                    after_texts.append(nbr_text)

    return ChunkContextResponse(
        id=str(_record_get(chunk, "id", chunk_id) or chunk_id),
        file_id=file_id,
        filename=str(filename),
        chunk_index=_record_get(chunk, "chunk_index", metadata.get("chunk_index", 0)),
        chunk_text=chunk_text,
        context_text=context_text,
        context_source=context_source,
        matched_text=chunk_text,
        before=before_texts,
        after=after_texts,
    )


# ---------------------------------------------------------------------------
# Unified cross-entity discovery search (Issue #515 / PRODUCT-ENH-11)
# ---------------------------------------------------------------------------

class UnifiedSearchRepresentation(BaseModel):
    """A visible search hit grouped with another representation of its source."""

    type: str
    id: int
    title: str
    snippet: str
    snippet_segments: Optional[List[SnippetSegment]] = None
    vault_id: int
    url_hint: str
    score: float


class UnifiedSearchResult(UnifiedSearchRepresentation):
    """One cross-entity discovery hit (Issue #515).

    ``type`` discriminates the entity kind so clients can pick a renderer;
    ``url_hint`` is the frontend path that opens the entity; ``score`` is
    bm25-derived for documents and a deterministic title > summary > body
    tier proxy for the FTS-backed stores whose public search APIs do not
    expose a rank.
    """

    representations: List[UnifiedSearchRepresentation] = Field(default_factory=list)


class UnifiedSearchResponse(BaseModel):
    """Aggregated response for GET /search/unified (Issue #515)."""

    results: List[UnifiedSearchResult]


_UNIFIED_TYPES = ("document", "wiki", "kms", "chat")
_UNIFIED_TYPE_ORDER = {name: idx for idx, name in enumerate(_UNIFIED_TYPES)}


def _parse_unified_types(raw: Optional[str]) -> List[str]:
    """Parse the ``types`` query parameter into a validated entity-type list.

    Unknown values are rejected with 422: the parameter is a machine contract
    (frontend type-filter checkboxes), not free-text search input. An absent
    or blank parameter means "search every entity type".
    """
    if raw is None or not raw.strip():
        return list(_UNIFIED_TYPES)
    requested = [part.strip().lower() for part in raw.split(",") if part.strip()]
    invalid = sorted({part for part in requested if part not in _UNIFIED_TYPE_ORDER})
    if not requested or invalid:
        raise HTTPException(
            status_code=422,
            detail=(
                "types must be a comma-separated subset of "
                f"{list(_UNIFIED_TYPES)}; invalid: {invalid or ['<empty>']}"
            ),
        )
    deduped: List[str] = []
    for entity_type in requested:
        if entity_type not in deduped:
            deduped.append(entity_type)
    return deduped


def _unified_snippet(primary: Optional[str], fallback: Optional[str]) -> str:
    """Prefer the entity's summary field, fall back to its body, clipped."""
    text = (primary or "").strip() or (fallback or "").strip()
    return text[:200]


def _tiered_score(
    query_lower: str, title: Optional[str], summary: Optional[str]
) -> float:
    """Deterministic relevance proxy for stores without a bm25 rank:
    title containment scores 3.0, summary containment 2.0, body-only FTS
    match 1.0. ``query_lower`` is non-empty at every call site."""
    if query_lower in (title or "").lower():
        return 3.0
    if query_lower in (summary or "").lower():
        return 2.0
    return 1.0


@router.get("/search/unified", response_model=UnifiedSearchResponse)
async def unified_search(
    q: str = Query(..., min_length=1, max_length=200, description="Search query"),
    vault_id: Optional[int] = Query(
        None, ge=1, le=2**63 - 1, description="Restrict to a vault"
    ),
    types: Optional[str] = Query(
        None,
        description="Comma-separated subset of document,wiki,kms,chat (default: all)",
    ),
    limit: int = Query(20, ge=1, le=50, description="Maximum results per entity type"),
    db: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(get_current_user_or_service_account),
    evaluate: Callable = Depends(get_evaluate_policy),
):
    """Unified discovery search across documents, wiki pages, KMS entries and
    chat session titles (Issue #515, PRODUCT-ENH-11).

    SQL/FTS-only — no vector store involvement. Each arm reuses the existing
    per-entity search logic rather than a new retrieval stack: documents call
    the ranked ``GET /documents/search`` handler (bm25 + highlighted
    excerpts + per-document dedup), wiki pages go through ``WikiStore.search``,
    KMS entries through ``KMSStore.list_entries`` and chat sessions are
    matched on title the way ``GET /chat/sessions`` scopes them. Every arm
    applies its own ``LIMIT``. Authz mirrors the sibling per-entity routes:
    vault read check when ``vault_id`` is given, accessible-vault scoping for
    non-admins without one.
    """
    query_text = q.strip()
    if not query_text:
        raise HTTPException(status_code=400, detail="Query must not be empty")
    requested_types = _parse_unified_types(types)
    query_lower = query_text.lower()

    # Vault scoping (mirrors GET /documents/search). WikiStore.search and
    # KMSStore.list_entries take a single vault_id, so a multi-vault scope
    # iterates the vault list per vault with `limit` each, then merges and
    # truncates the per-type pool to `limit` total (PRR-003, #531).
    if vault_id is not None:
        if not await evaluate(user, "vault", vault_id, "read"):
            raise HTTPException(status_code=403, detail="Access denied to vault")
        scope_vaults: List[int] = [vault_id]
    elif user.get("role") in ("admin", "superadmin"):
        cursor = await to_thread_on_connection(db, db.execute, "SELECT id FROM vaults ORDER BY id")
        scope_vaults = [int(row[0]) for row in await to_thread_on_connection(db, cursor.fetchall)]
    else:
        scope_vaults = await get_user_accessible_vault_ids(user, db)
        if not scope_vaults:
            return UnifiedSearchResponse(results=[])

    # Sanitize once into a safe FTS5 prefix query: raw user input containing
    # hyphens/punctuation would otherwise be interpreted as FTS5 MATCH syntax
    # by the wiki store's pass-through MATCH.
    fts_query = _build_files_fts_query(query_text)

    results: List[UnifiedSearchResult] = []
    # Identity is tracked only for already-authorized, matching result rows.
    # Wiki attachments are resolved after the per-type limit has been applied.
    source_files: Dict[tuple[str, int, int], int] = {}

    if "document" in requested_types and fts_query:
        # Direct reuse of the ranked documents search — it re-applies the same
        # vault scoping rules (evaluate check above already ran for the
        # vault_id case) and returns deduplicated, excerpt-bearing hits.
        # PRR-015 (#531): the conn/user/evaluate wiring below manually mirrors
        # the DI signature of documents.search_documents; if that handler
        # gains new dependencies, this call site must be updated in step.
        doc_response = await search_documents(
            q=q,
            vault_id=vault_id,
            limit=limit,
            offset=0,
            conn=db,
            user=user,
            evaluate=evaluate,
        )
        for hit in doc_response.results:
            source_files[("document", hit.vault_id, hit.id)] = hit.id
            results.append(
                UnifiedSearchResult(
                    type="document",
                    id=hit.id,
                    title=hit.file_name,
                    snippet=hit.excerpt,
                    snippet_segments=hit.excerpt_segments,
                    vault_id=hit.vault_id,
                    url_hint=f"/documents/{hit.id}",
                    score=float(hit.score),
                )
            )

    if "wiki" in requested_types and fts_query and scope_vaults:
        wiki_store = WikiStore(db)
        # PRR-003 (#531): accumulate across the scoped vaults, then cap at
        # `limit` TOTAL wiki hits (not limit per vault) — sort by score
        # descending with id ascending as the deterministic tie-break.
        wiki_typed: List[UnifiedSearchResult] = []
        for scope_vault in scope_vaults:
            wiki_hits = wiki_store.search(scope_vault, fts_query, limit=limit, current_only=True)
            for page in wiki_hits["pages"]:
                wiki_typed.append(
                    UnifiedSearchResult(
                        type="wiki",
                        id=page.id,
                        title=page.title or page.slug,
                        snippet=_unified_snippet(page.summary, page.markdown),
                        vault_id=page.vault_id,
                        url_hint=f"/wiki?page={page.id}",
                        score=_tiered_score(query_lower, page.title, page.summary),
                    )
                )
        wiki_typed.sort(key=lambda r: (-r.score, r.id))
        results.extend(wiki_typed[:limit])

    if "kms" in requested_types and fts_query and scope_vaults:
        kms_store = KMSStore(db)
        # Let KMS sanitize the original query so it can remove stop words
        # before capping content terms and preserve literal acronyms.
        kms_typed: List[UnifiedSearchResult] = []
        for scope_vault in scope_vaults:
            for entry in kms_store.list_entries(
                scope_vault, search=query_text, page=1, per_page=limit, current_only=True
            ):
                if entry.file_id is not None and entry.source_type == "document":
                    source_files[("kms", entry.vault_id, entry.id)] = entry.file_id
                kms_typed.append(
                    UnifiedSearchResult(
                        type="kms",
                        id=entry.id,
                        title=entry.title,
                        snippet=_unified_snippet(entry.summary, entry.body),
                        vault_id=entry.vault_id,
                        url_hint=f"/kms/{entry.id}",
                        score=_tiered_score(query_lower, entry.title, entry.summary),
                    )
                )
        kms_typed.sort(key=lambda r: (-r.score, r.id))
        results.extend(kms_typed[:limit])

    if "chat" in requested_types:
        # Title substring match with the same visibility rules as
        # GET /chat/sessions: admins see the vault's sessions, non-admins
        # only their own (plus unowned) ones.
        chat_sql = (
            "SELECT id, vault_id, title FROM chat_sessions "
            "WHERE LOWER(title) LIKE ? ESCAPE '\\'"
        )
        # Issue #718: escape LIKE wildcards so a user query of % or _
        # matches literally instead of every title.
        escaped_query = (
            query_lower.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        chat_params: List[Any] = [f"%{escaped_query}%"]
        if scope_vaults:
            placeholders = ",".join("?" * len(scope_vaults))
            chat_sql += f" AND vault_id IN ({placeholders})"
            chat_params.extend(scope_vaults)
        if user.get("is_service_account"):
            # Service accounts are minted role="superadmin"
            # (deps.py get_current_user_or_service_account), but their
            # scope vocabulary (documents:read) never includes chat, and
            # chat titles are the first 50 chars of a user's message
            # (chat.py title seeding) — an unscoped read here would leak
            # other users' message content through unified search.
            chat_sql += " AND user_id IS NULL"
        elif user.get("role") not in ("admin", "superadmin"):
            chat_sql += " AND (user_id = ? OR user_id IS NULL)"
            chat_params.append(user.get("id"))
        chat_sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        chat_params.append(limit)
        cursor = await to_thread_on_connection(db, db.execute, chat_sql, chat_params)
        for row in await to_thread_on_connection(db, cursor.fetchall):
            # A NULL title can never satisfy the LIKE, so matched rows
            # always carry a non-empty title.
            results.append(
                UnifiedSearchResult(
                    type="chat",
                    id=int(row["id"]),
                    title=str(row["title"]),
                    snippet=str(row["title"]),
                    vault_id=int(row["vault_id"]),
                    url_hint=f"/chat/{row['id']}",
                    score=_tiered_score(query_lower, row["title"], None),
                )
            )

    # Deterministic ordering: entity type, then score descending, then id.
    results.sort(key=lambda r: (_UNIFIED_TYPE_ORDER[r.type], -r.score, r.id))

    # A page attached to more than one file represents an ambiguous association
    # and must stay independent. Query associations only for visible wiki hits.
    wiki_ids = [result.id for result in results if result.type == "wiki"]
    if wiki_ids:
        placeholders = ",".join("?" for _ in wiki_ids)
        cursor = await to_thread_on_connection(
            db,
            db.execute,
            f"SELECT page_id, vault_id, file_id FROM wiki_page_files WHERE page_id IN ({placeholders})",  # nosec B608
            wiki_ids,
        )
        associations: Dict[tuple[int, int], List[int]] = {}
        for row in await to_thread_on_connection(db, cursor.fetchall):
            associations.setdefault((int(row[0]), int(row[1])), []).append(int(row[2]))
        for result in results:
            if result.type == "wiki":
                file_ids = associations.get((result.id, result.vault_id), [])
                if len(file_ids) == 1:
                    source_files[("wiki", result.vault_id, result.id)] = file_ids[0]

    grouped: List[UnifiedSearchResult] = []
    by_source: Dict[tuple[int, int], UnifiedSearchResult] = {}
    for result in results:
        file_id = source_files.get((result.type, result.vault_id, result.id))
        key = (result.vault_id, file_id) if file_id is not None else None
        if key is None or key not in by_source:
            grouped.append(result)
            if key is not None:
                by_source[key] = result
        else:
            by_source[key].representations.append(
                UnifiedSearchRepresentation(**result.model_dump(exclude={"representations"}))
            )
    return UnifiedSearchResponse(results=grouped)
