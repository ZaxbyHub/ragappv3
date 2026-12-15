"""Read-only MCP-style tool adapter for service-account principals (#805).

Exposes the two allowlisted read-only tools (``retrieval`` and
``wiki_read``) over a small HTTP surface:

- ``GET /api/mcp/tools`` lists the allowlisted tools with JSON-schema
  input descriptions.
- ``POST /api/mcp/tools/call`` invokes one tool with a validated argument
  envelope.

Every route authenticates through
:func:`app.api.deps.get_current_user_or_service_account` (human JWTs
first, then scoped ``sak_`` service-account keys). The ``retrieval``
tool is gated on the vault-read policy by the adapter BEFORE anything
executes; ``wiki_read`` is gated inside the tool, after the (read-only,
off-loop) page lookup that yields the vault id, and reports denial
through the same failure envelope as a missing page. The surface is
read-only: no route writes to the database, and the tool allowlist
deliberately excludes the generative synthesis tool.

The adapter neither reads nor gates on ``settings.agentic_rag_enabled``
(it is independent of the agentic RAG feature flag). It DOES honor
``settings.wiki_enabled`` for ``wiki_read``, matching the wiki router's
master switch.
"""

import bisect
import inspect
import logging
import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import (
    get_current_user_or_service_account,
    get_db,
    get_embedding_service,
    get_evaluate_policy,
    get_vector_store,
)
from app.config import settings
from app.limiter import limiter
from app.services.admission import (
    AdmissionClass,
    bounded_embedding_deadline,
    embedding_admission_held,
    get_admission_controller,
    mark_embedding_admission,
)
from app.services.agentic_tools import (
    OMISSION_REASONS,
    ToolResult,
    WikiReadTool,
    clip_rendered,
    decode_cursor,
    encode_cursor,
    evidence_accounting,
    query_binding,
    rendered_prefix_sizes,
    snapshot_digest,
    stamp_file_hashes,
)
from app.services.document_retrieval import exclude_superseded
from app.services.evidence_trace import EvidenceLedger, bind_ledger, chunk_hash8
from app.services.rag_engine import load_retrieval_visibility

logger = logging.getLogger(__name__)

TOOL_ALLOWLIST = frozenset({"retrieval", "wiki_read"})

_RETRIEVAL_REQUIRED_KEYS = frozenset({"query", "vault_id"})
# Issue #1348: optional page controls. ``top_k`` stays rejected (the engine's
# operator-configured retrieval_top_k governs).
_RETRIEVAL_ARGUMENT_KEYS = _RETRIEVAL_REQUIRED_KEYS | {"max_bytes", "cursor", "open"}
_WIKI_READ_ARGUMENT_KEYS = frozenset({"page_id"})

# Issue #1348 (PC-13: a module constant, not a Setting): the hard ceiling and
# default for the rendered retrieval response body, in bytes.
MCP_MAX_RESPONSE_BYTES = 16384
# Standard preview size per row (rendered JSON bytes); the budget may clip the
# first row of a page further.
PREVIEW_MAX_BYTES = 600
# Bounded wire fields (rendered JSON bytes). Ids are never clipped; the floor
# below assumes ids up to _ID_FLOOR_BYTES.
_FILENAME_MAX_BYTES = 160
_SECTION_MAX_BYTES = 160
_ID_FLOOR_BYTES = 128
_FILE_ID_FLOOR_BYTES = 32
_FILE_HASH_MAX_LENGTH = 64
# ``positional``: a window-expanded neighbour, included by position; its
# score is a 1.0 placeholder, not a distance (document_retrieval.expand_window).
_SCORE_TYPES = frozenset({"distance", "rerank", "fts", "positional"})
_CURSOR_MAX_LENGTH = 512
_OPEN_MAX_LENGTH = 256

# SQLite binds 64-bit signed integers; anything at or above 2**63 raises
# OverflowError at execute() time and would surface as a 500. Ids are
# validated against this ceiling so an oversized id is a 400 instead.
_MAX_SQLITE_INT = 2**63 - 1

# Strict wire whitelist for fallback-path source dicts. Anything a search
# row carries beyond these keys (metadata blobs, internal ``_``-prefixed
# fields) is dropped at this boundary.
_FALLBACK_SOURCE_KEYS = (
    "source_label",
    "id",
    "file_id",
    "filename",
    "section",
    "page_number",
    "score",
    "score_type",
    "vault_id",
)

_RETRIEVAL_INPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
            "description": "Natural-language search query (1-1000 chars; must be "
            "non-blank after trimming, which the schema cannot express).",
        },
        "vault_id": {
            "type": "integer",
            "minimum": 1,
            "maximum": 2**63 - 1,
            "description": "Vault to search (required; the adapter never "
            "retrieves unscoped). JSON integer without a fractional part - "
            "a decoded float such as 1.0 is rejected by the validator.",
        },
        "max_bytes": {
            "type": "integer",
            "minimum": 0,  # replaced by the computed envelope floor below
            "maximum": MCP_MAX_RESPONSE_BYTES,
            "description": "Byte budget for the whole rendered response body "
            f"(default and ceiling {MCP_MAX_RESPONSE_BYTES}). Rows that do not "
            "fit continue on the next page; previews are clipped by bytes.",
        },
        "cursor": {
            "type": "string",
            "minLength": 1,
            "maxLength": _CURSOR_MAX_LENGTH,
            "description": "Continuation cursor from a previous page "
            "(result.metadata.cursor) for the same query and vault_id. With "
            "open, a page cursor (result.metadata.page_cursor) recovers the "
            "match's source label.",
        },
        "open": {
            "type": "string",
            "minLength": 1,
            "maxLength": _OPEN_MAX_LENGTH,
            "description": "Chunk id of a match to open: returns its bounded "
            "supporting span, source label and revision instead of a page.",
        },
    },
    "required": ["query", "vault_id"],
    "additionalProperties": False,
}

_WIKI_READ_INPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "page_id": {
            "type": "integer",
            "minimum": 1,
            "maximum": 2**63 - 1,
            "description": "Id of the wiki page to read. JSON integer without a "
            "fractional part - a decoded float such as 1.0 is rejected by the "
            "validator.",
        },
    },
    "required": ["page_id"],
    "additionalProperties": False,
}

_TOOL_DESCRIPTIONS = {
    "retrieval": (
        "Semantic document retrieval scoped to one vault. Arguments: "
        "query (str, required), vault_id (int, required), max_bytes (int, "
        "optional response byte budget), cursor (str, optional continuation), "
        "open (str, optional chunk id to open). Returns S-labelled sources "
        "with byte-bounded previews and result.metadata: status "
        "(complete|empty|incomplete|clipped|stale), considered, "
        "unique_documents, omitted per reason, remaining, next_action "
        "(continue|open_match|narrow_query|restart|none) and cursor. "
        "A success=false result names its error and may carry no metadata; "
        "check success first. Read-only."
    ),
    "wiki_read": (
        "Read one wiki page by id. Arguments: page_id (int, required). "
        "Returns the page markdown and a W-labelled source entry. "
        "Read-only."
    ),
}


class ToolCallRequest(BaseModel):
    """Envelope for POST /api/mcp/tools/call."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1)
    arguments: Dict[str, Any] = Field(default_factory=dict)


router = APIRouter()


def register_mcp_routes(app) -> None:
    """Mount the adapter surface on the application under /api.

    The module-level ``router`` carries the ``@router`` decorators that the
    frozen AC10 introspection check reads (``app.services.mcp_server`` must
    expose an ``APIRouter`` named ``router``), while this registrar attaches
    the SAME endpoint functions directly to the app with the /api prefix.
    Direct registration (the register_metrics_route pattern from
    app/services/telemetry.py) keeps the routes materialized in
    ``app.routes`` at import time. ``include_router`` mounts can be
    deferred behind lazy ``_IncludedRouter`` wrappers — observed on the
    FastAPI 0.139.0 installed in the dev environment; the pinned lock
    (0.163.0) was not probed here, so direct registration is the
    version-independent choice.
    """
    app.add_api_route(
        "/api/mcp/tools",
        endpoint=list_mcp_tools,
        methods=["GET"],
        name="list_mcp_tools",
    )
    app.add_api_route(
        "/api/mcp/tools/call",
        endpoint=call_mcp_tool,
        methods=["POST"],
        name="call_mcp_tool",
    )



def build_result_payload(tool_name: str, tool_result: ToolResult) -> Dict[str, Any]:
    """Serialize a ToolResult into the public ``{"result": ...}`` body.

    Private ``_``-prefixed keys are stripped from every source, and each
    surviving ``source_label`` is embedded in the output string as
    ``[S#]``/``[W#]`` so the labels round-trip through
    :func:`app.services.citation_validator.parse_citations` and
    :func:`app.services.citation_validator.parse_wiki_citations`.
    """
    sources = []
    labels = []
    for src in tool_result.sources or []:
        clean = {k: v for k, v in src.items() if not str(k).startswith("_")}
        label = clean.get("source_label") or ""
        if label:
            labels.append(f"[{label}]")
        sources.append(clean)
    output = tool_result.output or ""
    if labels:
        output = f"{output} {' '.join(labels)}".strip()
    error = tool_result.error if not tool_result.success else None
    return {
        "output": output,
        "sources": sources,
        "success": bool(tool_result.success),
        "error": error,
        # Issue #1348: additive page accounting / continuation guidance.
        "metadata": dict(tool_result.metadata or {}),
    }


def render_result_body(tool_name: str, tool_result: ToolResult) -> bytes:
    """The exact response body the adapter sends for ``tool_result``."""
    return JSONResponse({"result": build_result_payload(tool_name, tool_result)}).body


async def _resolve_embedding_service(request: Request):
    """Resolve the embedding service honoring DI overrides first.

    The adapter deliberately does not declare
    ``Depends(get_embedding_service)`` on its routes (the dependency reads
    ``app.state.embedding_service``, which only exists after lifespan
    startup); instead this seam checks the FastAPI dependency-override
    table first (awaiting an async override if necessary), then falls back
    to optional app state, and finally returns None.
    """
    override = request.app.dependency_overrides.get(get_embedding_service)
    if override is not None:
        resolved = override()
        if inspect.isawaitable(resolved):
            resolved = await resolved
        return resolved
    return getattr(request.app.state, "embedding_service", None)


@dataclass(frozen=True)
class RetrievalArguments:
    """Validated ``retrieval`` arguments."""

    query: str
    vault_id: int
    max_bytes: int
    cursor: Optional[Tuple[int, str]] = None  # (offset, snapshot digest)
    open: Optional[str] = None


def _is_utf8(text: str) -> bool:
    """False for strings JSON can decode but UTF-8 cannot encode (lone
    surrogates such as ``"\\ud800"``); hashing or rendering them would raise."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _retrieval_argument_error(message: str) -> HTTPException:
    return HTTPException(
        status_code=400, detail=f"invalid arguments for tool retrieval: {message}"
    )


def _validate_retrieval_arguments(arguments: Dict[str, Any]) -> RetrievalArguments:
    """Strict retrieval argument validation: required ⊆ given ⊆ allowed, typed."""
    keys = set(arguments)
    if not _RETRIEVAL_REQUIRED_KEYS <= keys <= _RETRIEVAL_ARGUMENT_KEYS:
        missing = sorted(_RETRIEVAL_REQUIRED_KEYS - keys)
        unknown = sorted(keys - _RETRIEVAL_ARGUMENT_KEYS)
        raise HTTPException(
            status_code=400,
            detail=(
                "invalid arguments for tool retrieval: "
                f"missing={missing} unexpected={unknown}; "
                "required ['query', 'vault_id'], optional "
                "['cursor', 'max_bytes', 'open']"
            ),
        )
    query = arguments["query"]
    if not isinstance(query, str):
        raise _retrieval_argument_error("query must be a string")
    if not _is_utf8(query):
        raise _retrieval_argument_error("query must be valid UTF-8 text")
    # Length is checked on the RAW string so the advertised schema
    # (minLength/maxLength) and this validator agree exactly; the blank
    # check then runs on the trimmed value (the only intentional
    # divergence: the schema admits whitespace-only, the validator does not).
    if not 1 <= len(query) <= 1000:
        raise _retrieval_argument_error("query must be 1-1000 non-blank characters")
    query = query.strip()
    if not query:
        raise _retrieval_argument_error("query must be 1-1000 non-blank characters")
    vault_id = arguments["vault_id"]
    if (
        isinstance(vault_id, bool)
        or not isinstance(vault_id, int)
        or not 0 < vault_id <= _MAX_SQLITE_INT
    ):
        raise _retrieval_argument_error(
            "vault_id must be a positive integer within the SQLite integer range"
        )
    max_bytes = arguments.get("max_bytes", MCP_MAX_RESPONSE_BYTES)
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or not ENVELOPE_FLOOR_BYTES <= max_bytes <= MCP_MAX_RESPONSE_BYTES
    ):
        raise _retrieval_argument_error(
            f"max_bytes must be an integer from {ENVELOPE_FLOOR_BYTES} "
            f"(the envelope floor) to {MCP_MAX_RESPONSE_BYTES}"
        )
    cursor = None
    if "cursor" in arguments:
        raw_cursor = arguments["cursor"]
        if not isinstance(raw_cursor, str) or not 1 <= len(raw_cursor) <= _CURSOR_MAX_LENGTH:
            raise _retrieval_argument_error("cursor must be a non-empty string")
        if not _is_utf8(raw_cursor):
            raise _retrieval_argument_error("cursor is malformed")
        try:
            binding, offset, digest = decode_cursor(raw_cursor)
        except ValueError:
            raise _retrieval_argument_error("cursor is malformed")
        if binding != query_binding(query, vault_id):
            raise _retrieval_argument_error(
                "cursor was issued for a different query or vault_id"
            )
        cursor = (offset, digest)
    open_id = None
    if "open" in arguments:
        open_id = arguments["open"]
        if not isinstance(open_id, str) or not 1 <= len(open_id) <= _OPEN_MAX_LENGTH:
            raise _retrieval_argument_error(
                f"open must be a chunk id of 1-{_OPEN_MAX_LENGTH} characters"
            )
        if not _is_utf8(open_id):
            raise _retrieval_argument_error("open must be valid UTF-8 text")
    return RetrievalArguments(
        query=query, vault_id=vault_id, max_bytes=max_bytes, cursor=cursor, open=open_id
    )


def _validate_wiki_read_arguments(arguments: Dict[str, Any]) -> int:
    """Strict wiki_read argument validation (exact key set, typed)."""
    keys = set(arguments)
    if keys != _WIKI_READ_ARGUMENT_KEYS:
        missing = sorted(_WIKI_READ_ARGUMENT_KEYS - keys)
        unknown = sorted(keys - _WIKI_READ_ARGUMENT_KEYS)
        raise HTTPException(
            status_code=400,
            detail=(
                "invalid arguments for tool wiki_read: "
                f"missing={missing} unexpected={unknown}; "
                "expected exactly ['page_id']"
            ),
        )
    page_id = arguments["page_id"]
    if (
        isinstance(page_id, bool)
        or not isinstance(page_id, int)
        or not 0 < page_id <= _MAX_SQLITE_INT
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "invalid arguments for tool wiki_read: page_id must be a "
                "positive integer within the SQLite integer range"
            ),
        )
    return page_id


@dataclass
class _Evidence:
    """One retrieval run's eligible rows plus its accounting (issue #1348)."""

    rows: List[Dict[str, Any]]  # wire rows in snapshot order, "_text" attached
    considered: int
    unique_documents: int
    omitted: Dict[str, int]
    degraded: List[str]
    params: Dict[str, Any]


def _wire_row(
    *,
    chunk_id: str,
    file_id: Any,
    filename: Any,
    section: Any,
    page_number: Any,
    score: Any,
    score_type: Any,
    file_hash: Optional[str],
    text: str,
    vault_id: int,
) -> Dict[str, Any]:
    """Bounded wire row; ``_text`` (stripped at the boundary) feeds the preview."""
    file_id_str = "" if file_id is None else str(file_id)
    return {
        "source_label": "",
        "id": chunk_id,
        "file_id": file_id_str,
        # Every row is scoped to the requested vault (search and open both
        # enforce it), so the requested id is reported.
        "vault_id": vault_id,
        "filename": clip_rendered(str(filename or ""), _FILENAME_MAX_BYTES)[0],
        "section": clip_rendered(str(section or ""), _SECTION_MAX_BYTES)[0],
        "page_number": (
            page_number
            if isinstance(page_number, int)
            and not isinstance(page_number, bool)
            and abs(page_number) <= _MAX_SQLITE_INT
            else None
        ),
        "score": (
            float(score)
            if isinstance(score, (int, float))
            and not isinstance(score, bool)
            and math.isfinite(score)
            else None
        ),
        "score_type": (
            score_type if isinstance(score_type, str) and score_type in _SCORE_TYPES else None
        ),
        "revision": {
            "file_hash": (
                file_hash
                if isinstance(file_hash, str) and len(file_hash) <= _FILE_HASH_MAX_LENGTH
                else None
            ),
            "chunk_hash8": chunk_hash8(chunk_id, file_id_str),
        },
        "_text": text or "",
    }


def _fallback_source_dict(row: Dict[str, Any], vault_id: int) -> Dict[str, Any]:
    """Strictly whitelisted wire row for a no-engine search row."""
    source = {key: row.get(key) for key in _FALLBACK_SOURCE_KEYS}
    return _wire_row(
        chunk_id=str(source["id"] or ""),
        file_id=source["file_id"],
        filename=source["filename"],
        section=source["section"],
        page_number=source["page_number"],
        score=source["score"],
        score_type=source["score_type"],
        file_hash=None,
        text=str(row.get("text") or ""),
        vault_id=vault_id,
    )


async def _collect_evidence(
    request: Request, vector_store, query: str, vault_id: int
) -> Optional[_Evidence]:
    """Run retrieval and account for every considered row.

    Engine-present path (production): mirrors RetrievalTool.execute
    without persisting any engine state — the engine's
    operator-configured ``retrieval_top_k`` governs (RetrievalTool passes
    its own ``top_k`` as a per-call override and never mutates the shared
    engine, issue #1343), the same visibility as chat applies (indexed
    files only, superseded files hidden; fail-open, issue #1343),
    rerank status is propagated into ``filter_relevant`` exactly as the
    agentic path does, the answer-time ``file_hash`` is stamped as
    RetrievalTool does, and no private ``_chunk_text`` channel is attached
    (this is a wire boundary). The one in-memory touch is
    ``engine._sync_document_retrieval_settings()``, which refreshes the
    engine's own retrieval sub-service settings from live config (the
    same call RetrievalTool makes); it writes no database or on-disk
    state. A request-local evidence ledger attributes each considered row
    that is not eligible to the stage that dropped it.

    No-engine path (pre-lifespan or DI-override fixtures): embed via the
    DI-honoring embedding seam, then a typed ``vector_store.search`` with
    the configured limit, string vault scope, and raw query text. Every row
    the search returns is eligible (no visibility, threshold or file-hash
    stage runs there), so nothing is reported as omitted and the result is
    never ``incomplete``. Returns None when no embedding service is
    resolvable (typed unavailability).
    """
    engine = getattr(request.app.state, "rag_engine", None)
    if engine is not None:
        embedding_service = getattr(engine, "embedding_service", None)
        if embedding_service is None:
            return None
        if embedding_admission_held():
            embedding = await embedding_service.embed_single(query)
        else:
            async with get_admission_controller().admit(
                AdmissionClass.EMBEDDING,
                deadline=bounded_embedding_deadline(
                    settings.admission_deadline_seconds
                ),
            ) as lease:
                with mark_embedding_admission(lease):
                    embedding = await embedding_service.embed_single(query)
        ledger = EvidenceLedger()
        with bind_ledger(ledger):
            (
                vector_results,
                _relevance_hint,
                _eval_result,
                rerank_success,
                score_type,
                hybrid_status,
                fts_exceptions,
                rerank_status,
                variants_dropped,
                _exact_match_promoted,
                _token_pack_stats,
            ) = await engine._execute_retrieval(
                [("original", embedding)],
                query,
                vault_id,
            )
        indexed_file_ids, superseded_ids = await load_retrieval_visibility(
            engine, vault_id
        )
        engine._sync_document_retrieval_settings()
        with bind_ledger(ledger):
            vector_results = exclude_superseded(vector_results, superseded_ids)
            relevant_chunks = await engine.document_retrieval.filter_relevant(
                vector_results,
                reranked=rerank_success if rerank_success is not None else False,
                indexed_file_ids=indexed_file_ids,
            )
        await stamp_file_hashes(relevant_chunks)
        rows = []
        seen = set()
        for chunk in relevant_chunks:
            meta = engine.document_retrieval.to_source_metadata(chunk)
            if meta["id"] in seen:
                continue
            seen.add(meta["id"])
            rows.append(
                _wire_row(
                    chunk_id=str(meta["id"]),
                    file_id=meta.get("file_id"),
                    filename=meta.get("filename"),
                    section=meta.get("section"),
                    page_number=meta.get("page_number"),
                    score=meta.get("score"),
                    # Per-source kind when it diverges, else the run's.
                    score_type=meta.get("score_type") or score_type,
                    file_hash=meta.get("file_hash"),
                    text=chunk.metadata.get("raw_text") or chunk.text,
                    vault_id=vault_id,
                )
            )
        # A search-phase gate (``search_error``) discards every searched row,
        # so nothing counts as considered, as for gates that fire before search.
        considered, unique_documents, omitted = evidence_accounting(
            {} if ledger.gate else ledger.stages,
            [(row["id"], row["file_id"]) for row in rows],
            ledger.first_omission,
        )
        degraded = []
        if ledger.gate == "search_error":
            degraded.append("search_error")
        if fts_exceptions:
            degraded.append("lexical_search_failed")
        if variants_dropped:
            degraded.append("variant_dropped")
        params = {
            "path": "engine",
            "top_k": getattr(engine, "retrieval_top_k", None),
            "threshold": getattr(engine.document_retrieval, "max_distance_threshold", None),
            "rerank_status": rerank_status,
            "hybrid_status": hybrid_status,
        }
        return _Evidence(rows, considered, unique_documents, omitted, degraded, params)

    embedding_service = await _resolve_embedding_service(request)
    if embedding_service is None:
        return None
    if embedding_admission_held():
        embedding = await embedding_service.embed_single(query)
    else:
        async with get_admission_controller().admit(
            AdmissionClass.EMBEDDING,
            deadline=bounded_embedding_deadline(
                settings.admission_deadline_seconds
            ),
        ) as lease:
            with mark_embedding_admission(lease):
                embedding = await embedding_service.embed_single(query)
    results = await vector_store.search(
        embedding,
        limit=settings.retrieval_top_k,
        vault_id=str(vault_id),
        query_text=query,
    )
    if not isinstance(results, list):
        results = []
    rows = []
    seen = set()
    for result in results:
        if not isinstance(result, dict):
            continue
        row = _fallback_source_dict(result, vault_id)
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        rows.append(row)
    unique_documents = len({row["file_id"] for row in rows if row["file_id"]})
    params = {"path": "fallback", "top_k": settings.retrieval_top_k}
    return _Evidence(rows, len(rows), unique_documents, {}, [], params)


def _next_action(status: str, returned: int, remaining: int, omitted: Dict[str, int]) -> str:
    if status == "stale":
        return "restart"
    if remaining:
        return "continue"
    if returned and omitted.get("rank_cap"):
        # More rows matched than the engine's result cap admits.
        return "narrow_query"
    if returned:
        return "open_match"
    return "none"


def _page_result(
    evidence: _Evidence,
    *,
    offset: int,
    page: List[Dict[str, Any]],
    budget_skipped: int,
    budget_clipped: bool,
    binding: str,
    digest: str,
    max_bytes: int,
) -> ToolResult:
    eligible = len(evidence.rows)
    remaining = max(0, eligible - offset - len(page) - budget_skipped)
    omitted = dict(evidence.omitted)
    if budget_skipped:
        omitted["budget"] = omitted.get("budget", 0) + budget_skipped
    if evidence.degraded:
        status = "incomplete"
    elif budget_clipped or remaining or budget_skipped:
        status = "clipped"
    elif eligible == 0:
        status = "empty"
    else:
        status = "complete"
    next_offset = offset + len(page) + budget_skipped
    metadata = {
        "status": status,
        "next_action": _next_action(status, len(page), remaining, omitted),
        "considered": evidence.considered,
        "unique_documents": evidence.unique_documents,
        "eligible": eligible,
        "offset": offset,
        "returned": len(page),
        "remaining": remaining,
        "omitted": {reason: omitted[reason] for reason in OMISSION_REASONS if omitted.get(reason)},
        "degraded": list(evidence.degraded),
        "max_bytes": max_bytes,
        "cursor": encode_cursor(binding, next_offset, digest) if remaining else None,
        "page_cursor": encode_cursor(binding, offset, digest),
    }
    output = (
        f"Returned {len(page)} of {eligible} eligible sources "
        f"(status {status}; next action {metadata['next_action']})."
    )
    return ToolResult(output=output, sources=page, success=True, metadata=metadata)


def _with_preview(row: Dict[str, Any], label: str, preview_bytes: int) -> Dict[str, Any]:
    out = {key: value for key, value in row.items() if not key.startswith("_")}
    out["source_label"] = label
    preview, clipped = clip_rendered(row["_text"], preview_bytes)
    out["preview"] = preview
    out["preview_clipped"] = clipped
    return out


def _largest_fitting(fits: Callable[[int], bool], high: int) -> Optional[int]:
    """Largest n in [0, high] with fits(n) (fits is monotone), else None."""
    if not fits(0):
        return None
    low = 0
    while low < high:
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    return low


def _build_page(
    evidence: _Evidence, *, offset: int, max_bytes: int, binding: str, digest: str
) -> ToolResult:
    """Fill a page from ``offset`` while the RENDERED body fits ``max_bytes``.

    Each row joins with its standard preview while the whole response body
    (``render_result_body``) stays within the budget; the first row of a page
    is clipped further to fit instead of being withheld. A row that cannot fit
    even with an empty preview is skipped and counted as ``omitted.budget``
    (only possible for ids beyond the floor's assumptions). The page stops at
    the first later row that does not fit; it continues on the next page.
    """
    page: List[Dict[str, Any]] = []
    budget_skipped = 0
    budget_clipped = False

    def build(rows: List[Dict[str, Any]], skipped: int, clipped: bool) -> ToolResult:
        return _page_result(
            evidence,
            offset=offset,
            page=rows,
            budget_skipped=skipped,
            budget_clipped=clipped,
            binding=binding,
            digest=digest,
            max_bytes=max_bytes,
        )

    def size(result: ToolResult) -> int:
        return len(render_result_body("retrieval", result))

    position = offset
    while position < len(evidence.rows):
        row = evidence.rows[position]
        label = f"S{position + 1}"
        candidate = _with_preview(row, label, PREVIEW_MAX_BYTES)
        if size(build(page + [candidate], budget_skipped, budget_clipped)) <= max_bytes:
            page.append(candidate)
            position += 1
            continue
        if page:
            break  # continues on the next page
        best = _largest_fitting(
            lambda n: size(
                build([_with_preview(row, label, n)], budget_skipped, True)
            )
            <= max_bytes,
            PREVIEW_MAX_BYTES,
        )
        if best is None:
            budget_skipped += 1
            position += 1
            continue
        page.append(_with_preview(row, label, best))
        budget_clipped = True
        position += 1
    return build(page, budget_skipped, budget_clipped)


def _stale_result() -> ToolResult:
    metadata = {
        "status": "stale",
        "next_action": "restart",
        "returned": 0,
        "cursor": None,
    }
    return ToolResult(
        output="The result set changed since this cursor was issued; "
        "restart without a cursor (status stale; next action restart).",
        sources=[],
        success=True,
        metadata=metadata,
    )


def _snapshot(evidence: _Evidence) -> str:
    return snapshot_digest([row["id"] for row in evidence.rows], evidence.params)


_UNAVAILABLE = "retrieval unavailable"
_NOT_FOUND = "match not found"
_OVER_BUDGET = "match exceeds max_bytes"
_MALFORMED_CURSOR = "invalid arguments for tool retrieval: cursor is malformed"


async def _run_retrieval(
    request: Request,
    vector_store,
    query: str,
    vault_id: int,
    *,
    max_bytes: int = MCP_MAX_RESPONSE_BYTES,
    cursor: Optional[Tuple[int, str]] = None,
) -> ToolResult:
    """One bounded page of evidence (issue #1348); see ``_collect_evidence``.

    Without ``cursor`` the page starts at the first eligible row. With a
    cursor the retrieval is re-run and its snapshot digest compared with the
    cursor's: a different digest returns ``status: stale`` with no rows and
    ``next_action: restart``; otherwise the page continues from the cursor's
    offset, so a walk over one snapshot returns every eligible row exactly
    once. Source labels are positional over the snapshot (page 2 continues
    the S numbering).
    """
    try:
        evidence = await _collect_evidence(request, vector_store, query, vault_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[mcp_server] retrieval failed: %s", exc, exc_info=True)
        evidence = None
    if evidence is None:
        return ToolResult(output="", sources=[], success=False, error=_UNAVAILABLE)
    digest = _snapshot(evidence)
    offset = 0
    if cursor is not None:
        offset, cursor_digest = cursor
        if cursor_digest != digest:
            return _stale_result()
        if offset > len(evidence.rows):
            # Same snapshot, so no cursor this server issued points past its
            # end: the offset was forged or corrupted (a client error, not a
            # changed corpus, so 400 rather than ``stale``).
            raise HTTPException(status_code=400, detail=_MALFORMED_CURSOR)
    return _build_page(
        evidence,
        offset=offset,
        max_bytes=max_bytes,
        binding=query_binding(query, vault_id),
        digest=digest,
    )


def _not_found_result() -> ToolResult:
    """The one envelope for a missing, other-vault, denied or hidden ``open``."""
    return ToolResult(output="", sources=[], success=False, error=_NOT_FOUND)


def _over_budget_result() -> ToolResult:
    """Fixed envelope for a readable match that cannot fit ``max_bytes``."""
    return ToolResult(
        output="",
        sources=[],
        success=False,
        error=_OVER_BUDGET,
        metadata={"status": "clipped", "next_action": "none", "returned": 0, "cursor": None},
    )


async def _open_match(
    request: Request,
    *,
    user: dict,
    db,
    evaluate,
    vector_store,
    args: RetrievalArguments,
) -> ToolResult:
    """Open one match: its bounded supporting span, label and revision.

    Reuses the GET /search/chunks/{chunk_id}/context lookup and vault-read
    check (:func:`app.api.routes.search.resolve_readable_chunk`); a chunk
    outside the requested vault, and (engine path) a chunk of a file the search
    page hides (not indexed, or superseded), are treated exactly like a
    missing or denied one. The source label is recovered from a page cursor: the retrieval is
    re-run, a changed snapshot answers ``stale``, and the label is the
    match's position in the snapshot ranking (None without a cursor or when
    the chunk is not a match of that page's query). The revision is the
    answer-time ``file_hash`` (stamped like the search page) plus the
    chunk-id hash8.
    """
    from app.api.routes.search import resolve_readable_chunk
    from app.models.db_lease import to_thread_on_connection
    from app.services.document_retrieval import attach_file_hashes
    from app.services.vector_store import VectorStoreError

    try:
        resolved = await resolve_readable_chunk(
            args.open, user=user, db=db, vector_store=vector_store, evaluate=evaluate
        )
    except VectorStoreError:
        logger.warning("[mcp_server] open failed: vector store unavailable", exc_info=True)
        return ToolResult(output="", sources=[], success=False, error=_UNAVAILABLE)
    except Exception:  # noqa: BLE001
        # A vault-policy evaluator fault is not a denial we can prove: fail
        # closed through the unavailable envelope, as the adapter gate does.
        logger.warning("[mcp_server] open failed: chunk lookup or policy check", exc_info=True)
        return ToolResult(output="", sources=[], success=False, error=_UNAVAILABLE)
    if resolved is None or resolved.vault_id != args.vault_id:
        return _not_found_result()
    engine = getattr(request.app.state, "rag_engine", None)
    if engine is not None:
        # The search page's visibility (indexed files only, superseded files
        # hidden; fail-open per half): a hidden file's chunk answers exactly
        # like a missing one. The no-engine fallback page has no visibility
        # stage, so neither does its open.
        indexed_file_ids, superseded_ids = await load_retrieval_visibility(
            engine, args.vault_id
        )
        file_id = str(resolved.file_id)
        if (indexed_file_ids is not None and file_id not in indexed_file_ids) or not (
            exclude_superseded([{"file_id": file_id}], superseded_ids)
        ):
            return _not_found_result()

    chunk_id = str(
        resolved.chunk.get("id") if isinstance(resolved.chunk, dict) else args.open
    ) or args.open
    label = None
    if args.cursor is not None:
        try:
            evidence = await _collect_evidence(request, vector_store, args.query, args.vault_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[mcp_server] retrieval failed: %s", exc, exc_info=True)
            evidence = None
        if evidence is None:
            return ToolResult(output="", sources=[], success=False, error=_UNAVAILABLE)
        if _snapshot(evidence) != args.cursor[1]:
            return _stale_result()
        if args.cursor[0] > len(evidence.rows):
            raise HTTPException(status_code=400, detail=_MALFORMED_CURSOR)
        positions = {row["id"]: index for index, row in enumerate(evidence.rows)}
        if chunk_id in positions:
            label = f"S{positions[chunk_id] + 1}"

    stub = _HashStub(resolved.file_id, chunk_id)
    try:
        await to_thread_on_connection(db, attach_file_hashes, [stub], db)
    except Exception as exc:  # noqa: BLE001 — enrichment never breaks the read
        logger.debug("open file-hash enrichment skipped: %s", exc)
    metadata = resolved.metadata
    chunk = resolved.chunk
    text = metadata.get("raw_text") or (
        chunk.get("text") if isinstance(chunk, dict) else getattr(chunk, "text", "")
    )
    row = _wire_row(
        chunk_id=chunk_id,
        file_id=resolved.file_id,
        filename=resolved.filename,
        section=metadata.get("section_title") or metadata.get("heading") or "",
        page_number=metadata.get("page_number"),
        score=None,
        score_type=None,
        file_hash=stub.metadata.get("_file_hash"),
        text=str(text or ""),
        vault_id=resolved.vault_id,
    )
    wire = {key: value for key, value in row.items() if not key.startswith("_")}
    wire["source_label"] = label or ""

    text = row["_text"]
    # Rendered sizes of every prefix, computed once (O(n)); the fit below
    # searches over character counts and never re-renders per character.
    prefix_sizes = rendered_prefix_sizes(text)

    def build(chars: int) -> ToolResult:
        clipped = chars < len(text)
        status = "clipped" if clipped else "complete"
        return ToolResult(
            output=f"Opened 1 match (status {status}; next action none).",
            sources=[dict(wire, span=text[:chars], span_clipped=clipped)],
            success=True,
            metadata={"status": status, "next_action": "none", "returned": 1, "cursor": None},
        )

    # No span longer than the whole budget can fit: bound the search there.
    high = bisect.bisect_right(prefix_sizes, args.max_bytes) - 1
    best = _largest_fitting(
        lambda n: len(render_result_body("retrieval", build(n))) <= args.max_bytes,
        high,
    )
    if best is None:
        # Even an empty span does not fit (an abnormally long or
        # escape-heavy stored id or file id): a fixed small envelope instead
        # of an oversized body. Only a caller who may read the chunk reaches
        # this branch, so it reveals nothing that missing/denied hide.
        return _over_budget_result()
    return build(best)


class _HashStub:
    """Minimal chunk shape for :func:`attach_file_hashes`."""

    def __init__(self, file_id: str, chunk_id: str) -> None:
        self.file_id = file_id
        self.metadata: Dict[str, Any] = {"_chunk_id": chunk_id}


def _envelope_floor_bytes() -> int:
    """Smallest accepted ``max_bytes`` (PC-9 floor formula).

    The rendered body of a worst-case page: one row whose bounded fields take
    their maximum rendered sizes (filename, section; ids at the floor's id
    assumption), the longest status/next action, every omission reason and
    degradation flag at six-digit counts, full-length cursors, and an EMPTY
    preview — the first row of a page is clipped down to that, never withheld
    — and at least every fixed envelope (stale, not found, over budget,
    unavailable), so no response the adapter builds can exceed an accepted
    budget.
    """
    big = 10**6 - 1
    row = {
        "source_label": f"S{big}",
        "id": "x" * _ID_FLOOR_BYTES,
        "file_id": "x" * _FILE_ID_FLOOR_BYTES,
        "vault_id": _MAX_SQLITE_INT,
        "filename": "x" * _FILENAME_MAX_BYTES,
        "section": "x" * _SECTION_MAX_BYTES,
        "page_number": -_MAX_SQLITE_INT,  # longest admissible (sign + 19 digits)
        "score": -2.2250738585072014e-308,  # longest float repr
        "score_type": max(_SCORE_TYPES, key=len),
        "revision": {"file_hash": "x" * _FILE_HASH_MAX_LENGTH, "chunk_hash8": "x" * 8},
        "preview": "",
        "preview_clipped": True,
    }
    worst_cursor = encode_cursor("x" * 16, big, "x" * 32)
    metadata = {
        "status": max(("complete", "empty", "incomplete", "clipped"), key=len),
        "next_action": max(("continue", "open_match", "narrow_query", "none"), key=len),
        "considered": big,
        "unique_documents": big,
        "eligible": big,
        "offset": big,
        "returned": big,
        "remaining": big,
        "omitted": {reason: big for reason in OMISSION_REASONS},
        "degraded": ["search_error", "lexical_search_failed", "variant_dropped"],
        "max_bytes": MCP_MAX_RESPONSE_BYTES,
        "cursor": worst_cursor,
        "page_cursor": worst_cursor,
    }
    output = (
        f"Returned {big} of {big} eligible sources "
        f"(status {metadata['status']}; next action {metadata['next_action']})."
    )
    worst = ToolResult(output=output, sources=[row], success=True, metadata=metadata)
    # Every fixed envelope must fit any accepted budget too.
    fixed = (
        _stale_result(),
        _not_found_result(),
        _over_budget_result(),
        ToolResult(output="", sources=[], success=False, error=_UNAVAILABLE),
    )
    return max(len(render_result_body("retrieval", r)) for r in (worst,) + fixed)


ENVELOPE_FLOOR_BYTES = _envelope_floor_bytes()
_RETRIEVAL_INPUT_SCHEMA["properties"]["max_bytes"]["minimum"] = ENVELOPE_FLOOR_BYTES


@router.get("/mcp/tools")
@limiter.limit(settings.search_rate_limit)
async def list_mcp_tools(
    request: Request,
    user: dict = Depends(get_current_user_or_service_account),
):
    """List the allowlisted read-only tools with JSON-schema inputs.

    Deliberately independent of ``settings.agentic_rag_enabled``: the
    adapter surface exists whether or not agentic RAG is enabled.
    """
    return {
        "tools": [
            {
                "name": name,
                "description": _TOOL_DESCRIPTIONS[name],
                "input_schema": (
                    _RETRIEVAL_INPUT_SCHEMA
                    if name == "retrieval"
                    else _WIKI_READ_INPUT_SCHEMA
                ),
            }
            for name in sorted(TOOL_ALLOWLIST)
        ]
    }


@router.post("/mcp/tools/call")
@limiter.limit(settings.search_rate_limit)
async def call_mcp_tool(
    request: Request,
    body: ToolCallRequest,
    user: dict = Depends(get_current_user_or_service_account),
    db=Depends(get_db),
    evaluate=Depends(get_evaluate_policy),
    vector_store=Depends(get_vector_store),
):
    """Invoke one allowlisted read-only tool, authorizing per tool.

    ``retrieval`` is gated by the adapter BEFORE anything executes;
    ``wiki_read`` is gated inside the tool, after the read-only page
    lookup that yields the vault id (no content leaves the tool before
    the policy call).

    Response matrix: 422 malformed envelope (FastAPI; unknown top-level
    keys are rejected too); 404 unknown tool; 400 invalid per-tool
    arguments (including ids outside the SQLite integer range, a
    ``max_bytes`` outside [envelope floor, ceiling] and a malformed or
    foreign ``cursor``); 503 when
    ``wiki_read`` is called while the wiki subsystem is disabled; 403
    vault-read denial on the adapter-owned retrieval gate (nothing
    executed); 200 with the ``{"result": ...}`` payload otherwise —
    tool-level failures, including a vault-policy evaluator fault, surface
    as ``success=False`` inside the envelope with empty output/sources.
    A ``retrieval`` result body is rendered once and sent as measured, so
    it never exceeds the call's byte budget (issue #1348).
    """
    if body.name not in TOOL_ALLOWLIST:
        raise HTTPException(status_code=404, detail=f"Unknown tool: {body.name}")

    if body.name == "retrieval":
        args = _validate_retrieval_arguments(body.arguments)
        vault_id = args.vault_id
        try:
            allowed = await evaluate(user, "vault", vault_id, "read")
        except Exception as exc:  # noqa: BLE001
            # A policy-evaluator fault is not a denial we can prove, so it
            # fails closed through the same envelope as any other tool
            # failure instead of escaping as an unhandled 500.
            logger.warning(
                "[mcp_server] vault policy check failed for vault_id=%s: %s",
                vault_id,
                exc,
                exc_info=True,
            )
            tool_result = ToolResult(
                output="", sources=[], success=False, error="retrieval unavailable"
            )
            return {"result": build_result_payload(body.name, tool_result)}
        if not allowed:
            raise HTTPException(status_code=403, detail="No read access to vault")
        if args.open is not None:
            tool_result = await _open_match(
                request,
                user=user,
                db=db,
                evaluate=evaluate,
                vector_store=vector_store,
                args=args,
            )
        else:
            tool_result = await _run_retrieval(
                request,
                vector_store,
                args.query,
                vault_id,
                max_bytes=args.max_bytes,
                cursor=args.cursor,
            )
        # Issue #1348: the body is rendered once and sent as measured, so the
        # byte budget holds for the bytes on the wire.
        return Response(
            content=render_result_body(body.name, tool_result),
            media_type="application/json",
        )
    else:
        page_id = _validate_wiki_read_arguments(body.arguments)
        if not settings.wiki_enabled:
            # Match require_wiki_enabled on the wiki router: with the wiki
            # subsystem disabled, no wiki content leaves the system.
            raise HTTPException(status_code=503, detail="Wiki subsystem is disabled")
        # The pooled connection is opened with check_same_thread=False, so the
        # tool's synchronous store read can run off the event loop.
        tool = WikiReadTool(db, evaluate, user, offload_store_read=True)
        tool_result = await tool.execute(page_id=page_id)

    return {"result": build_result_payload(body.name, tool_result)}
