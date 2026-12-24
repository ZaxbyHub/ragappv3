"""Retrieval-augmented generation engine orchestration."""

import asyncio
import hashlib
import html
import logging
import re
import sqlite3
import time
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    FrozenSet,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
)

from app.config import settings
from app.models.chat_mode import ChatMode
from app.services.admission import (
    AdmissionClass,
    AdmissionRejected,
    chat_gate_held,
    get_admission_controller,
    mark_embedding_admission,
)
from app.services.answer_contract import build_answer_contract
from app.services.citation_validator import (
    parse_citations,
    parse_kms_citations,
    parse_wiki_citations,
    repair_against_sources_and_memories,
    score_citations,
)
from app.services.context_distiller import ContextDistiller, SentenceProvenance
from app.services.document_retrieval import (
    DocumentRetrievalService,
    RAGSource,
    artifact_fields_from_metadata,
    attach_file_hashes,
    exclude_superseded,
    source_dedup_key,
    superseded_file_ids_for,
)
from app.services.embeddings import EmbeddingError, EmbeddingService
from app.services.eval_adapter import (
    STAGE_DRAFTING,
    STAGE_READING,
    STAGE_SEARCHING,
    RetrievalOutcome,
)
from app.services.evidence_trace import (
    EvidenceLedger,
    active_ledger,
    bind_ledger,
    chunk_hash8,
    record_stage,
)
from app.services.feedback_reranker import FeedbackReranker
from app.services.llm_client import (
    LLMClient,
    LLMError,
    ReasoningDelta,
    instant_endpoint_configured,
    thinking_endpoint_configured,
)
from app.services.memory_store import MemoryStore
from app.services.model_provider_policy import ProviderPolicyError
from app.services.prompt_builder import (
    CHAT_HISTORY_WINDOW,
    PromptBuilderService,
    calculate_primary_count,
)
from app.services.query_transformer import QueryPlanner, QueryTransformer
from app.services.rag_trace import RAGTrace
from app.services.retrieval_evaluator import RetrievalEvaluator
from app.services.telemetry import _status_to_outcome, current_turn_id, get_telemetry
from app.services.token_accounting import chat_prompt_token_count
from app.services.vector_store import (
    SearchSemaphoreTimeoutError,
    VectorStore,
    end_request_fts_attribution,
    start_request_fts_attribution,
)
from app.services.vision_evidence import (
    VisionRunContext,
    apply_vision_to_sources,
)
from app.services.wiki_citation_helpers import (
    cited_memory_labels as _grouped_cited_memory_labels,
)
from app.utils.fusion import rrf_fuse


def cited_memory_labels(response: str) -> Set[str]:
    """Every ``[M#]`` label the response cites, grouped blocks included.

    PR #1300: parse_citations (shared with the trace, the abstention
    decision and citation repair) matches single-bracket ``[M#]`` only, so a
    memory cited only in a grouped block such as ``[M1, M2]`` / ``[S1, M1]``
    would be missing from ``memories_used`` — and session reads could then
    not tell that the sentence citing a personal memory must be hidden.
    Grouped blocks are parsed with the grammar the session redaction drops
    by (``wiki_citation_helpers.cited_memory_labels``: ``,``/``;``
    separators, S/M/W/K/D labels such as ``[K1, M1]``).
    """
    _sources, single = parse_citations(response)
    return set(single) | _grouped_cited_memory_labels(response)


# Agentic tools are imported lazily behind the agentic_rag_enabled flag
# (rag_engine is never imported by agentic_tools at module level, so this
# is safe from circular-import issues).
try:
    from app.services.agentic_planner import AgenticPlanner
    from app.services.agentic_tools import ToolRegistry
except ImportError:  # pragma: no cover — defensive; raised if flag enabled without wiring
    ToolRegistry = None  # type: ignore[assignment]
    AgenticPlanner = None  # type: ignore[assignment]

# RRF constant for sub-query fusion (standard value).
_SUB_QUERY_RRF_K = 60

# Request-local generation state (OBS-002, issue #518).
#
# ``RAGEngine`` is a process-wide singleton shared by every concurrent chat
# request on one event loop, so request-scoped values must NEVER live only on
# instance attributes: a request that fails before a successful LLM attempt
# would read the previous request's values (the OBS-002 stale-metrics defect).
# These contextvars are bound per request at the top of ``query()``; helpers
# below write BOTH the request-local value (used to build the terminal ``done``
# payload) and, on success only, the legacy ``self._last_llm_metrics`` mirror
# kept for backwards compatibility with direct-call consumers (pinned by
# test_issue_249_runtime_contracts.py).
_request_llm_metrics: ContextVar[dict] = ContextVar(
    "_request_llm_metrics", default={}
)


def _set_request_llm_metrics(metrics: Dict[str, Any]) -> None:
    """Replace the request-local generation metrics (success or failure)."""
    _request_llm_metrics.set(dict(metrics or {}))


def _merge_request_llm_failure(metrics: Dict[str, Any]) -> None:
    """Record a failing attempt's metrics for the current request.

    Used before an error chunk/error raise so the terminal ``done`` payload
    identifies THIS request's failure instead of a previous success.
    """
    _request_llm_metrics.set(dict(metrics or {"status": "error"}))


# Sentinel marking "no per-instance override set" for live-settings properties.
# Used so a value of ``None`` can be an intentional override (e.g. for
# ``max_distance_threshold = None`` meaning "no threshold") rather than a
# fallback to the live settings read.
_UNSET = object()


def _get_pool():
    """Deferred import to avoid circular dependency."""
    from app.models.database import get_pool

    return get_pool(str(settings.sqlite_path))


def _finalize_ledger(
    ledger: EvidenceLedger, sources: List[Dict[str, Any]], answer: str
) -> None:
    """Record labels, cited revisions and the ``cited`` stage (issue #1343).

    ``sources`` are the done-payload source dicts (``id`` = chunk id,
    ``source_label`` = S#, ``file_hash`` = answer-time file revision).
    """
    from app.services.citation_validator import _CITATION_RE

    cited_labels = {f"{kind}{num}" for kind, num in _CITATION_RE.findall(answer or "")}
    cited: List[Dict[str, Any]] = []
    for src in sources:
        chunk_id = str(src.get("id") or "")
        label = str(src.get("source_label") or "")
        if label:
            ledger.labels[label] = chunk_id
        if chunk_id:
            ledger.revisions[chunk_id] = {
                "hash8": chunk_hash8(chunk_id, str(src.get("file_id") or "")),
                "file_hash": src.get("file_hash"),
            }
        if label and label in cited_labels:
            cited.append(src)
    ledger.record("cited", cited)


async def load_retrieval_visibility(
    engine: Any, vault_id: Optional[int]
) -> Tuple[Optional[Set[str]], Set[str]]:
    """Return ``(indexed_file_ids, superseded_file_ids)`` for one retrieval.

    Issue #1343: the one visibility lookup shared by the agentic
    RetrievalTool, MCP retrieval and the eval/source helpers. Each half fails
    open independently (``None`` = no indexed filter, empty = nothing hidden),
    matching query()'s Issue #13 behaviour.
    """
    indexed: Optional[Set[str]] = None
    superseded: Set[str] = set()
    try:
        indexed = await asyncio.to_thread(engine._get_indexed_file_ids, vault_id)
    except Exception as exc:
        logger.warning("Indexed-set lookup failed (visibility filter disabled): %s", exc)
    try:
        superseded = set(
            await asyncio.to_thread(engine._get_superseded_file_ids, vault_id) or ()
        )
    except Exception as exc:
        logger.warning("Superseded-set lookup failed (nothing hidden): %s", exc)
    return indexed, superseded


logger = logging.getLogger(__name__)


# Approximate chars-per-token ratio used by the token-budget packer
# (_pack_context_by_token_budget) to estimate chunk sizes without a tokenizer.
# Centralized so the estimate can be tuned in one place (QUAL-2).
_CHARS_PER_TOKEN_ESTIMATE = 3.5


def _estimate_tokens(text: str) -> int:
    """Estimate the token count of ``text`` from its length (QUAL-2)."""
    return max(1, int(len(text) / _CHARS_PER_TOKEN_ESTIMATE))


class RAGEngineError(Exception):
    """Raised when the RAG engine cannot complete a query."""


# ---------------------------------------------------------------------------
# Public multi-kind retrieval seam (SPEC §4.4, Draft Room issue #436).
#
# NAMING NOTE: SPEC §4.4 calls the discriminated union ``RAGSource``. That name
# is already taken by ``document_retrieval.RAGSource`` (the document-chunk
# dataclass used ~15x throughout this module and by context_distiller.py), so
# reusing it here would break chat retrieval. The union below is therefore
# named ``RetrievedSource`` — everything else in §4.4 is implemented verbatim.
# ---------------------------------------------------------------------------

RAGSourceKind = Literal["document", "wiki", "kms"]

def _published_kms_in_context(
    evidence: list, rendered_labels: Optional[set[str]]
) -> Optional[bool]:
    """Report published KMS evidence actually included in the final prompt."""
    if rendered_labels is None:
        return None
    return any(
        item.status == "published" and item.label_placeholder in rendered_labels
        for item in evidence
    )


_ALL_RAG_SOURCE_KINDS: FrozenSet[RAGSourceKind] = frozenset({"document", "wiki", "kms"})


def _sha256_text(text: str) -> str:
    """Hex SHA-256 digest of ``text``.

    Deliberately duplicated (not imported) from ``draft_store.sha256_text`` —
    ``rag_engine`` must not import ``draft_store`` (layering inversion).
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RetrievedSource:
    """A single piece of retrieved evidence from ``retrieve_sources``.

    Discriminated by ``kind``; exactly one identity family is populated:
    ``document`` -> ``file_id`` + ``chunk_uid``; ``wiki`` -> ``wiki_page_id``
    (+ optional ``wiki_claim_id``); ``kms`` -> ``kms_entry_id``.
    """

    kind: RAGSourceKind
    title: str
    passage: str  # exact retrieved text — never truncated/summarized
    score: float  # retrieval score — NOT a support/confidence signal
    content_sha256: str
    updated_at: Optional[str]
    # Typed score semantic (issue #1149): names the scale ``score`` is on so
    # the Draft evidence gate can normalize per kind instead of guessing a
    # polarity. "fts" is raw BM25 (higher-better, unbounded), distance kinds
    # are lower-better, bounded kinds are [0,1] higher-better; "unknown"
    # (the default, preserved for direct constructions in tests) is never
    # gated by the Draft evidence minimum.
    score_kind: str = "unknown"
    file_id: Optional[int] = None
    chunk_uid: Optional[str] = None
    wiki_page_id: Optional[int] = None
    wiki_claim_id: Optional[int] = None
    kms_entry_id: Optional[int] = None
    # --- Multi-modal artifact identity (issue #462) — for the eval adapter so it
    # can distinguish multiple artifacts in one file and report artifact metrics.
    artifact_id: Optional[str] = None  # canonical opaque atom_id
    modality: Optional[str] = None  # image|chart|table|equation|code|...
    asset_id: Optional[str] = None


@dataclass(frozen=True)
class RAGRetrievalResult:
    """Result of a multi-kind ``retrieve_sources`` call."""

    status: Literal["ok", "partial", "unavailable"]
    sources: Tuple[RetrievedSource, ...]
    requested_kinds: FrozenSet[RAGSourceKind]
    successful_kinds: FrozenSet[RAGSourceKind]
    failed_kinds: FrozenSet[RAGSourceKind]
    source_only: bool  # True ONLY when every requested kind succeeded AND zero sources


_ENTITY_LOOKUP_PATTERNS = re.compile(
    r"^(?:who|what)\b|(?:^|\s)(?:who|what)\s+is\b",
    re.IGNORECASE,
)
_PROCEDURAL_PATTERNS = re.compile(
    r"\b(?:how\s+to|trouble|can't|cannot|error|issue|problem|unable\s+to|"
    r"failing|doesn't\s+work|fix|resolve|logging\s+in|login\s+problem)\b",
    re.IGNORECASE,
)
_SUMMARY_PATTERNS = re.compile(
    r"\b(?:summarize|overview|list\s+all|what\s+are\s+all|describe\s+all)\b",
    re.IGNORECASE,
)
_DOC_SPECIFIC_PATTERNS = re.compile(
    r"\b(?:in\s+the\s+document|according\s+to|per\s+the|based\s+on\s+the\s+doc)\b",
    re.IGNORECASE,
)
_MEMORY_PATTERNS = re.compile(
    r"\b(?:my\s+preference|i\s+said|remember\s+when|you\s+told\s+me|i\s+mentioned)\b",
    re.IGNORECASE,
)


def _classify_query(query: str) -> str:
    """Classify query intent with deterministic keyword heuristics."""
    if _MEMORY_PATTERNS.search(query):
        return "memory_specific"
    if _DOC_SPECIFIC_PATTERNS.search(query):
        return "document_specific"
    if _PROCEDURAL_PATTERNS.search(query):
        return "procedural"
    if _SUMMARY_PATTERNS.search(query):
        return "summary"
    if _ENTITY_LOOKUP_PATTERNS.search(query):
        return "entity_lookup"
    return "general"


_WIKI_FRESHNESS_MAX_AGE_DAYS = 7


def _is_fresh(freshness_str: Optional[str], max_age_days: int = _WIKI_FRESHNESS_MAX_AGE_DAYS) -> bool:
    """Return True if the freshness timestamp is within max_age_days of now."""
    if not freshness_str:
        return False
    try:
        compiled_at = datetime.fromisoformat(freshness_str)
        return (datetime.utcnow() - compiled_at).days <= max_age_days
    except (ValueError, TypeError):
        return False


def _raw_rag_required(query_type: str, wiki_evidence: List[Any]) -> bool:
    """Return True if raw document RAG is needed given query type and wiki results."""
    if not wiki_evidence:
        return True
    if query_type == "document_specific":
        return True
    if query_type == "entity_lookup":
        # Skip raw RAG only when a high-confidence, non-stale, fresh claim directly answers
        high_conf = [
            ev for ev in wiki_evidence
            if ev.claim_id is not None
            and (ev.claim_status or "") in ("active", "verified")
            and (ev.page_status or "") not in ("stale", "archived", "draft")
            and ev.confidence >= 0.75
            and _is_fresh(ev.freshness)
        ]
        return len(high_conf) == 0
    # For all other query types, keep raw RAG as supplement
    return True


def _document_scope_filter_expr(document_ids: List[int]) -> str:
    """LanceDB filter expression restricting retrieval to the given file ids.

    Companion of the metadata_filter resolution (issue #514 PRODUCT-ENH-05):
    chunk ``file_id`` values are stored as strings, so the ids are quoted the
    same way ``metadata_filter`` quotes its resolved set. Callers must pass a
    non-empty scope — ``query()`` gates on ``if document_ids:``, so an empty
    list means "no scope requested" (whole-vault retrieval), never a filter.
    """
    quoted = ", ".join(f"'{int(file_id)}'" for file_id in document_ids)
    return f"file_id IN ({quoted})"


class RAGEngine:
    """Coordinates embeddings, vector search, memory search, and LLM responses."""

    def __init__(
        self,
        embedding_service: Optional[EmbeddingService] = None,
        vector_store: Optional[Any] = None,
        memory_store: Optional[MemoryStore] = None,
        llm_client: Optional[LLMClient] = None,
        reranking_service: Optional[Any] = None,
        document_retrieval_service: Optional[DocumentRetrievalService] = None,
        prompt_builder_service: Optional[PromptBuilderService] = None,
        wiki_retrieval: Optional[Any] = None,
        kms_retrieval: Optional[Any] = None,
        thinking_client: Optional[LLMClient] = None,
        instant_client: Optional[LLMClient] = None,
        db_path: Optional[str] = None,
    ) -> None:
        self.embedding_service = embedding_service or EmbeddingService()
        self.vector_store = vector_store or None
        self.memory_store = memory_store or MemoryStore()
        # llm_client may legitimately be None: the system ships no chat-model
        # defaults (issue #570), so an unconfigured boot passes None here and
        # the per-mode properties below read as None until an operator
        # configures endpoints (route guards turn that into a 409).
        self.llm_client = llm_client
        # Per-mode client overrides. When None, the ``thinking_client`` /
        # ``instant_client`` properties fall back to ``self.llm_client`` so
        # tests that mutate ``engine.llm_client`` post-construction continue
        # to flow through both modes.
        self._thinking_client_override = thinking_client
        self._instant_client_override = instant_client
        self._last_llm_metrics: Dict[str, Any] = {}
        self.reranking_service = reranking_service
        # db_path enables per-query org-aware prompt resolution without storing
        # a long-lived connection on the engine (connection is acquired per-query).
        self._db_path = db_path or str(settings.sqlite_path)
        # Cache for supersedes_file_id column existence to avoid repeated PRAGMA probes
        self._supersedes_column_exists: Optional[bool] = None

        # Log warnings for missing dependencies (indicates non-DI usage)
        if embedding_service is None:
            logger.warning(
                "RAGEngine created without injected embedding_service - using default instance"
            )
        if vector_store is None:
            logger.warning(
                "RAGEngine created without injected vector_store - using default instance"
            )
        if memory_store is None:
            logger.warning(
                "RAGEngine created without injected memory_store - using default instance"
            )
        if llm_client is None:
            # Designed unconfigured-chat state (issue #570), not a DI mistake.
            logger.info(
                "RAGEngine created without an llm_client (chat not configured yet)"
            )

        # Initialize vector store if not provided
        if self.vector_store is None:
            self.vector_store = VectorStore()

        # Retrieval/chunking/reranking/hybrid config is exposed via @property
        # below — each reads ``settings.X`` live so admin Settings UI changes
        # take effect on the next query without restarting. Per-instance
        # assignment (e.g. ``engine.retrieval_top_k = 5`` in tests) sets an
        # override that shadows the live read for that instance only.

        # Legacy vector_top_k consistency warning (read live)
        if (
            settings.vector_top_k is not None
            and settings.vector_top_k != settings.retrieval_top_k
        ):
            logger.warning(
                "vector_top_k (%s) is deprecated and differs from retrieval_top_k (%s). "
                "Using retrieval_top_k. Please update your settings.",
                settings.vector_top_k,
                settings.retrieval_top_k,
            )

        # Initialize extracted services (lazy initialization if not provided).
        # DocumentRetrievalService receives current values at construction; the
        # engine syncs live values back to it before each filter_relevant call
        # (see ``_filter_relevant``).
        if document_retrieval_service:
            self.document_retrieval = document_retrieval_service
        else:
            self.document_retrieval = DocumentRetrievalService(
                vector_store=self.vector_store,
                max_distance_threshold=self.max_distance_threshold,
                retrieval_top_k=self.retrieval_top_k,
                retrieval_window=self.retrieval_window,
            )

        if prompt_builder_service:
            self.prompt_builder = prompt_builder_service
        else:
            self.prompt_builder = PromptBuilderService()

        # Sentence-level provenance from the last distillation call. Task 2.3
        # (citation confidence) and task 4.6 (UI span highlighting) consume this.
        # Stored per-engine-instance so callers can read it after query() returns.
        self._last_distillation_provenance: List[SentenceProvenance] = []

        # Query transformer instances (lazy-loaded per active LLM client) so the
        # in-process LRU cache persists across requests. Keyed by id(client),
        # mirroring ``_retrieval_evaluators`` below. A single shared instance would
        # be incorrect: QueryTransformer binds to one client and bakes that model's
        # identity into its cache keys, so Thinking/Instant must not share one.
        self._query_transformers: Dict[int, QueryTransformer] = {}

        # Query planner instances (lazy-loaded per active LLM client), mirroring
        # the per-client caching pattern used for QueryTransformer.
        self._query_planners: Dict[int, QueryPlanner] = {}

        # Retrieval evaluator instances (lazy-loaded per active LLM client).
        self._retrieval_evaluators: Dict[int, RetrievalEvaluator] = {}

        # Wiki retrieval service (optional — injected at startup)
        self._wiki_retrieval = wiki_retrieval

        # KMS retrieval service (optional — injected at startup)
        self._kms_retrieval = kms_retrieval

        # Feedback reranker (lazy-loaded on first use; shared across queries)
        self._feedback_reranker: Optional[FeedbackReranker] = None

    def _get_feedback_reranker(self) -> FeedbackReranker:
        """Return the shared FeedbackReranker instance (lazy, thread-safe)."""
        if self._feedback_reranker is None:
            self._feedback_reranker = FeedbackReranker(db_path=self._db_path)
        return self._feedback_reranker

    @property
    def thinking_client(self) -> LLMClient:
        """LLM client for Thinking mode. Falls back to ``self.llm_client`` when no explicit override was passed at construction.

        An override whose endpoint pair a settings save has cleared (the
        client is parked, issue #1246) is skipped; the pair is read live.
        In production lifespan makes ``self.llm_client`` the same object as
        the Thinking override, so this check changes the result only when a
        distinct Thinking override exists; it never returns a configured
        lane in place of a cleared Thinking lane.
        """
        override = self._thinking_client_override
        if override is not None and thinking_endpoint_configured(settings):
            return override
        return self.llm_client

    @property
    def instant_client(self) -> LLMClient:
        """LLM client for Instant mode. Falls back to ``self.llm_client`` when no explicit override was passed at construction.

        Never returns a client whose lane is unconfigured (issue #1246): an
        override whose pair a settings save cleared is skipped, and the
        ``self.llm_client`` fallback (the Thinking lane's client) is used
        only while the Thinking pair is configured.

        Raises:
            LLMError: no configured chat lane remains.
        """
        override = self._instant_client_override
        if override is not None and instant_endpoint_configured(settings):
            return override
        if thinking_endpoint_configured(settings):
            return self.llm_client
        raise LLMError("no configured chat lane")

    @property
    def aux_llm_client(self) -> LLMClient:
        """LLM client for the auxiliary retrieval-quality services (query
        transformation/planning and the retrieval evaluator).

        These are short, machine-shaped calls (one rewrite, one one-word
        verdict) that must return non-empty, parseable text. A Thinking-lane
        model reasons by default, so at a small token budget the whole
        allowance can be spent reasoning and the call returns empty content,
        silently degrading the service to a no-op (issue #712's starvation
        failure). The Instant client carries its model's no-think template
        control by default (in unified topology: the same hybrid model with
        reasoning switched off), so it answers deterministically; the aux
        callers also pass ``no_think_call_kwargs`` for the fallback case.

        Routing the aux services to the instant lane keeps the thinking lane
        fully intact for user-facing answers; the aux calls are not the
        answer the user reads.
        """
        return self.instant_client


    def rebind_clients(
        self,
        *,
        thinking_client: Optional[LLMClient] = None,
        instant_client: Optional[LLMClient] = None,
        llm_client: Optional[LLMClient] = None,
    ) -> None:
        """Wire late-activated LLM clients into the running engine.

        The per-mode properties above are read-only, so runtime activation
        (an operator completing a previously-unconfigured endpoint pair via
        Settings, issue #570) rebinds through the override attributes this
        method owns. Only the arguments passed are changed; None arguments
        leave the current wiring untouched.
        """
        if thinking_client is not None:
            self._thinking_client_override = thinking_client
        if instant_client is not None:
            self._instant_client_override = instant_client
        if llm_client is not None:
            self.llm_client = llm_client

    def _get_query_transformer(self, client: LLMClient) -> QueryTransformer:
        """Return a per-client cached ``QueryTransformer``.

        Caching per ``id(client)`` lets the transformer's in-process LRU cache
        persist across requests (a fresh instance per request made it dead
        weight). Thinking and Instant resolve to different clients and thus
        different cached transformers, so a cache key — which encodes model
        identity — never crosses models. When no client overrides are configured,
        both modes resolve to ``self.llm_client`` (same id → one shared instance).
        """
        key = id(client)
        transformer = self._query_transformers.get(key)
        if transformer is None:
            transformer = QueryTransformer(client)
            self._query_transformers[key] = transformer
        return transformer

    def _get_query_planner(self, client: LLMClient) -> QueryPlanner:
        """Return a per-client cached ``QueryPlanner``.

        Mirrors the per-client caching pattern of :meth:`_get_query_transformer`:
        :class:`QueryPlanner` bakes the client's live model id into its cache
        keys (``_cache_model``), so each client keeps its own instance.
        """
        key = id(client)
        planner = self._query_planners.get(key)
        if planner is None:
            planner = QueryPlanner(client)
            self._query_planners[key] = planner
        return planner

    def _resolve_effective_prompt_sync(self, vault_id: Optional[int]) -> Tuple[Optional[str], Optional[str]]:
        """Resolve the effective system-prompt content and version label for a query.

        Resolution order on the standard pipeline (issue #708): the vault's
        org override, else the global active version, else None (the caller
        falls back to the builder's built-in default). Vaults without an org
        (``org_id`` NULL — e.g. the built-in Default vault), unknown vault
        ids, and All-Vaults queries (``vault_id`` None) resolve the global
        active version directly.

        Called per-query so the effective prompt is always current and is not
        cached on the long-lived engine instance.

        Returns:
            Tuple of (prompt_content, prompt_version_label).
            prompt_content is None when neither an org override nor a global
            active version exists.
            prompt_version_label is the version string (e.g. 'v3.5') or None.
        """
        try:
            conn = sqlite3.connect(self._db_path)
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.row_factory = sqlite3.Row
                org_id: Optional[int] = None
                if vault_id is not None:
                    # Look up org_id for the vault
                    row = conn.execute(
                        "SELECT org_id FROM vaults WHERE id = ?",
                        (vault_id,),
                    ).fetchone()
                    if row is not None:
                        org_id = row["org_id"]
                # Resolve effective version via store
                from app.services.prompt_store import PromptVersionStore

                store = PromptVersionStore(conn)
                if org_id is not None:
                    effective = store.resolve_for_org(org_id)
                else:
                    # Org-less vault, unknown vault, or All-Vaults query:
                    # serve the global active version (issue #708).
                    effective = store.get_active()
                if effective is not None:
                    return effective.content, effective.version
                return None, None
            finally:
                conn.close()
        except Exception as exc:
            # Prompt resolution failures should not crash queries; fall through
            # to normal builder resolution.
            logger.warning(
                "Could not resolve effective prompt for vault_id=%s: %s", vault_id, exc
            )
            return None, None

    def _resolve_prompt_with_ab_sync(
        self,
        vault_id: Optional[int],
        user_id: Optional[int],
    ) -> Tuple[Optional[str], Optional[int], Optional[str], Optional[str]]:
        """Resolve the effective prompt with A/B experiment layering (FR-007 part 3).

        Resolution order (standard pipeline):
          1. 3.5 effective version: org override (if set for this vault's
             org), else the global active version — org-less vaults, unknown
             vault ids, and All-Vaults queries resolve the global active
             version directly (issue #708)
          2. A/B experiment override (if an active global experiment exists)

        A/B layering is additional to the 3.5 effective version: when an
        active experiment exists, its assigned variant takes precedence over
        the 3.5 effective version for this query.  This lets experiments run
        across all orgs uniformly (global experiment scope for v1 simplicity).

        Exposure is recorded idempotently (INSERT OR IGNORE) so re-exposure of
        the same subject_key to the same experiment does not double-count.

        Args:
            vault_id: Vault ID to look up org_id from (for 3.5 resolution).
                None, an unknown id, or a vault with no org all resolve the
                global active version (issue #708).
            user_id: User ID for per-user sticky A/B assignment (SC-017).
                If None and vault_id is available, org_id is derived from
                vault_id for an org-scoped fallback subject_key.

        Returns:
            Tuple of (prompt_content, ab_experiment_id, ab_variant, prompt_version).
            ab_experiment_id and ab_variant are None when no active experiment
            applies.  prompt_content may still be None (caller falls back to
            built-in default).  prompt_version is the version label string
            (e.g. 'v1', 'challenger', 'v3.5') or None.
        """
        # Step 1: 3.5 effective version (org override > global active)
        effective_content, effective_version = self._resolve_effective_prompt_sync(vault_id)
        prompt_version: Optional[str] = effective_version

        # Step 2: Derive subject_key for A/B assignment (FR-007 part 3).
        # Per-user sticky assignment when user_id is available (SC-017).
        # Falls back to org-based key only when user_id is not available.
        subject_key: Optional[str] = None
        if user_id is not None:
            subject_key = f"user:{user_id}"
        # Note: org_id fallback is resolved inside the connection block below
        # (the connection is opened once for both org lookup and A/B experiment).

        # Step 3: A/B experiment — only when subject_key is available
        ab_experiment_id: Optional[int] = None
        ab_variant: Optional[str] = None
        ab_content: Optional[str] = None

        if subject_key is not None or vault_id is not None:
            # Open one connection for both org_id lookup (if needed) and A/B experiment.
            try:
                conn = sqlite3.connect(self._db_path)
                try:
                    conn.execute("PRAGMA foreign_keys = ON")
                    conn.row_factory = sqlite3.Row

                    # Derive org-based subject_key if user_id was not available
                    if subject_key is None and vault_id is not None:
                        _row = conn.execute(
                            "SELECT org_id FROM vaults WHERE id = ?",
                            (vault_id,),
                        ).fetchone()
                        if _row is not None and _row["org_id"] is not None:
                            subject_key = f"org:{_row['org_id']}"

                    if subject_key is not None:
                        from app.services.ab_testing import ABTestingService

                        ab_service = ABTestingService(conn)
                        active = ab_service.get_active_experiment()
                        if active is not None:
                            variant = ABTestingService.assign(active, subject_key)
                            # Pick the prompt content from the assigned variant
                            if variant == "challenger":
                                ab_content = active.challenger_version
                            else:
                                ab_content = active.control_version
                            # Record the assignment BEFORE any write or lookup:
                            # a failure in exposure telemetry or content
                            # retrieval must never silently drop the variant
                            # the subject was assigned (issue #709 / T1-02-S2-06).
                            ab_experiment_id = active.id
                            ab_variant = variant
                            prompt_version = ab_content  # A/B version label
                            # Record exposure idempotently. Exposure logging is
                            # telemetry — a failed write (e.g. sqlite
                            # writer-lock timeout) logs and continues while the
                            # assigned variant above is still served.
                            try:
                                ab_service.record_exposure(
                                    active.id, subject_key, variant
                                )
                            except Exception as exc:
                                logger.warning(
                                    "A/B exposure recording failed for "
                                    "experiment=%s subject=%s (serving "
                                    "assigned variant anyway): %s",
                                    active.id,
                                    subject_key,
                                    exc,
                                )
                            # ab_content is a VERSION STRING — look up its
                            # content. Best-effort: on failure keep the 3.5
                            # effective content (same semantic as a missing
                            # version directly below) while retaining the
                            # assigned-variant metadata.
                            from app.services.prompt_store import PromptVersionStore

                            try:
                                store = PromptVersionStore(conn)
                                pv = store.get_version(ab_content)
                            except Exception as exc:
                                logger.warning(
                                    "A/B variant content lookup failed for "
                                    "version=%s (serving 3.5 effective "
                                    "content; assignment attribution "
                                    "retained): %s",
                                    ab_content,
                                    exc,
                                )
                                pv = None
                                # prompt_version labels what SERVED: the
                                # variant content did not load, so report the
                                # 3.5 effective version while ab_variant keeps
                                # the assignment truth (review finding).
                                prompt_version = effective_version
                            if pv is not None:
                                effective_content = pv.content
                            else:
                                # Missing version row (get_version -> None):
                                # same honesty rule as the exception path —
                                # prompt_version labels what SERVED.
                                prompt_version = effective_version
                finally:
                    conn.close()
            except Exception as exc:
                # A/B failures should not crash queries; fall through with
                # the 3.5 effective version and no A/B metadata.
                logger.warning(
                    "A/B experiment resolution failed for vault_id=%s: %s",
                    vault_id,
                    exc,
                )

        return effective_content, ab_experiment_id, ab_variant, prompt_version

    # ------------------------------------------------------------------
    # Live settings properties
    #
    # Each property reads ``settings.X`` so admin Settings UI changes take
    # effect on the next query without restart. Assigning via the setter
    # (e.g. ``engine.retrieval_top_k = 5``) stores a per-instance override
    # in ``__dict__`` that shadows the live read — used by tests and by any
    # caller that wants to pin a value without mutating global settings.
    # ------------------------------------------------------------------

    def _live(self, key: str, setting_name: str) -> Any:
        override = self.__dict__.get(key, _UNSET)
        if override is _UNSET:
            return getattr(settings, setting_name)
        return override

    @property
    def chunk_size_chars(self) -> int:
        return self._live("_chunk_size_chars", "chunk_size_chars")

    @chunk_size_chars.setter
    def chunk_size_chars(self, value: int) -> None:
        self.__dict__["_chunk_size_chars"] = value

    @property
    def chunk_overlap_chars(self) -> int:
        return self._live("_chunk_overlap_chars", "chunk_overlap_chars")

    @chunk_overlap_chars.setter
    def chunk_overlap_chars(self, value: int) -> None:
        self.__dict__["_chunk_overlap_chars"] = value

    @property
    def retrieval_top_k(self) -> int:
        return self._live("_retrieval_top_k", "retrieval_top_k")

    @retrieval_top_k.setter
    def retrieval_top_k(self, value: int) -> None:
        self.__dict__["_retrieval_top_k"] = value

    @property
    def vector_metric(self) -> str:
        return self._live("_vector_metric", "vector_metric")

    @vector_metric.setter
    def vector_metric(self, value: str) -> None:
        self.__dict__["_vector_metric"] = value

    @property
    def max_distance_threshold(self) -> Optional[float]:
        return self._live("_max_distance_threshold", "max_distance_threshold")

    @max_distance_threshold.setter
    def max_distance_threshold(self, value: Optional[float]) -> None:
        self.__dict__["_max_distance_threshold"] = value

    @property
    def embedding_doc_prefix(self) -> str:
        return self._live("_embedding_doc_prefix", "embedding_doc_prefix")

    @embedding_doc_prefix.setter
    def embedding_doc_prefix(self, value: str) -> None:
        self.__dict__["_embedding_doc_prefix"] = value

    @property
    def embedding_query_prefix(self) -> str:
        return self._live("_embedding_query_prefix", "embedding_query_prefix")

    @embedding_query_prefix.setter
    def embedding_query_prefix(self, value: str) -> None:
        self.__dict__["_embedding_query_prefix"] = value

    @property
    def retrieval_window(self) -> int:
        return self._live("_retrieval_window", "retrieval_window")

    @retrieval_window.setter
    def retrieval_window(self, value: int) -> None:
        self.__dict__["_retrieval_window"] = value

    @property
    def reranking_enabled(self) -> bool:
        return self._live("_reranking_enabled", "reranking_enabled")

    @reranking_enabled.setter
    def reranking_enabled(self, value: bool) -> None:
        self.__dict__["_reranking_enabled"] = value

    @property
    def reranker_top_n(self) -> int:
        return self._live("_reranker_top_n", "reranker_top_n")

    @reranker_top_n.setter
    def reranker_top_n(self, value: int) -> None:
        self.__dict__["_reranker_top_n"] = value

    @property
    def initial_retrieval_top_k(self) -> int:
        return self._live("_initial_retrieval_top_k", "initial_retrieval_top_k")

    @initial_retrieval_top_k.setter
    def initial_retrieval_top_k(self, value: int) -> None:
        self.__dict__["_initial_retrieval_top_k"] = value

    @property
    def hybrid_search_enabled(self) -> bool:
        return self._live("_hybrid_search_enabled", "hybrid_search_enabled")

    @hybrid_search_enabled.setter
    def hybrid_search_enabled(self, value: bool) -> None:
        self.__dict__["_hybrid_search_enabled"] = value

    @property
    def hybrid_alpha(self) -> float:
        return self._live("_hybrid_alpha", "hybrid_alpha")

    @hybrid_alpha.setter
    def hybrid_alpha(self, value: float) -> None:
        self.__dict__["_hybrid_alpha"] = value

    @property
    def relevance_threshold(self) -> Optional[float]:
        return self._live("_relevance_threshold", "rag_relevance_threshold")

    @relevance_threshold.setter
    def relevance_threshold(self, value: Optional[float]) -> None:
        self.__dict__["_relevance_threshold"] = value

    @property
    def top_k(self) -> Optional[int]:
        """Legacy/deprecated; reads ``settings.vector_top_k`` for back-compat."""
        return self._live("_top_k", "vector_top_k")

    @top_k.setter
    def top_k(self, value: Optional[int]) -> None:
        self.__dict__["_top_k"] = value

    @property
    def maintenance_mode(self) -> bool:
        return self._live("_maintenance_mode", "maintenance_mode")

    @maintenance_mode.setter
    def maintenance_mode(self, value: bool) -> None:
        self.__dict__["_maintenance_mode"] = value


    async def query(
        self,
        user_input: str,
        chat_history: List[Dict[str, Any]],
        stream: bool = False,
        vault_id: Optional[int] = None,
        mode: Optional[ChatMode] = None,
        require_vault: bool = False,
        user_id: Optional[int] = None,
        temperature: Optional[float] = None,
        retrieval_mode: Optional[str] = None,
        citation_mode: Optional[str] = None,
        metadata_filter: Optional[Dict[str, Any]] = None,
        include_global: bool = False,
        can_write_memory: bool = False,
        vision_context: Optional[VisionRunContext] = None,
        document_ids: Optional[List[int]] = None,
        *,
        stream_provider: bool = False,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Execute a RAG query: embed, search, build prompt, call LLM.

        Args:
            stream_provider: Read the provider stream while buffering a complete
                answer when the caller requested a non-streaming response.
            require_vault: When True, raise ValueError if vault_id is None.
                Callers that serve authenticated user contexts should set this
                to prevent cross-vault data leakage via an unscoped query.
            user_id: Authenticated user ID for per-user A/B subject_key derivation.
                When provided, used as the A/B sticky subject instead of org_id.
            include_global: When True, global (``vault_id IS NULL``) memories
                are eligible for retrieval alongside vault-scoped ones. Defaults
                to ``False`` (fail-closed) so a caller that forgets the flag
                cannot leak global memories into a non-admin's prompt (issue
                #404, MEDIUM-11). Admin code paths pass ``True`` explicitly.
                Has no effect when ``vault_id is None``.
            can_write_memory: When False (default — fail-closed), a detected
                "remember ..." memory-store directive is NOT persisted; the
                user gets a feedback chunk instead. Callers MUST verify the
                user has write access to ``vault_id`` (or is an admin when
                ``vault_id is None``) before passing True (issue #404).
            document_ids: Optional document scope ("ask about this document",
                issue #514 PRODUCT-ENH-05). Restricts retrieval to the named
                file ids by ANDing a ``file_id IN (...)`` expression into the
                same filter the metadata_filter resolves to. Never widens
                access: vector_store.search applies the vault scope
                independently, so a scope naming ids outside the vault simply
                retrieves nothing for them (fail-closed).
        """
        if require_vault and vault_id is None:
            raise ValueError(
                "vault_id is required when require_vault=True"
            )
        # Issue #1343: request-scoped evidence ledger and stage timings, both
        # measured from query() entry. The ledger is a LOCAL object; it is
        # bound to the contextvar only around non-yielding awaits.
        _query_started = time.perf_counter()
        ledger = EvidenceLedger()
        timings: Dict[str, float] = {}

        def _mark(name: str) -> None:
            if name not in timings:
                timings[name] = round((time.perf_counter() - _query_started) * 1000.0, 3)

        # Issue #1343 AC4: a clarification marker echoed on the previous
        # assistant message (untrusted client input), then stripped so it never
        # reaches the prompt builder (which copies history entry dicts).
        pending_clarification: Optional[Dict[str, Any]] = None
        if chat_history:
            # The marker applies only to the immediately following user reply:
            # it counts only when it sits on the last history entry, an
            # assistant message (no user turn in between).
            _last = chat_history[-1]
            if isinstance(_last, dict) and _last.get("role") == "assistant":
                _marker = _last.get("clarification")
                pending_clarification = _marker if isinstance(_marker, dict) else None
            chat_history = [
                {k: v for k, v in entry.items() if k != "clarification"}
                if isinstance(entry, dict)
                else entry
                for entry in chat_history
            ]
        logger.info(
            "[query] START: user_input_len=%d, vault_id=%s, stream=%s",
            len(user_input),
            vault_id,
            stream,
        )
        # OBS-002 (issue #518): bind request-local generation state so this
        # request's terminal ``done`` payload can never carry a previous
        # request's metrics or distillation provenance. The instance
        # attributes are reset too (legacy mirrors; direct-call consumers
        # read them) but every response-facing read below uses the
        # request-local values.
        _set_request_llm_metrics({})
        distillation_provenance: list = []
        # E3 stage durations (#518): measured per-phase wall time for this
        # turn — planning (query understanding up to the Searching signal),
        # searching (retrieval/embedding), reading (context assembly), and
        # the existing generation recording. Function-local timers only:
        # the engine singleton is shared across concurrent query() calls.
        _planning_started = time.perf_counter()
        self._last_llm_metrics = {}
        self._last_distillation_provenance = []
        # Per-query controls (issue #510): retrieval_mode / citation_mode are
        # implemented controls now — resolve once into LOCAL variables and
        # thread explicitly through every retrieval call inside this query
        # (single, fused sub-queries, agentic RetrievalTool) so each request's
        # controls stay isolated even with concurrent query() calls on the
        # shared engine singleton (PR #523 review PRR-001: instance state
        # raced across requests). metadata_filter resolves to a vault-scoped
        # filter_expr (never silently ignored; zero-match yields the sentinel
        # expression).
        active_retrieval_mode = retrieval_mode
        active_citation_mode = citation_mode
        try:
            from app.services.metadata_filter import (
                metadata_file_ids_to_expr,
                resolve_metadata_file_ids,
            )

            # Resolve once off-loop: the typed IDs drive derived evidence,
            # while the established expression continues to drive raw chunks.
            if metadata_filter is None:
                metadata_file_ids = None
            else:
                metadata_file_ids = await asyncio.to_thread(
                    resolve_metadata_file_ids, metadata_filter, vault_id
                )
            active_filter_expr = (
                metadata_file_ids_to_expr(metadata_file_ids)
                if metadata_file_ids is not None
                else None
            )
        except Exception as exc:  # noqa: BLE001 — pydantic validation AND resolver programming errors surface here
            logger.warning("[query] metadata_filter resolution failed: %s", exc)
            raise
        # Document scope (issue #514 PRODUCT-ENH-05): resolved into the SAME
        # local filter expression so every retrieval seam below — the agentic
        # RetrievalTool, multi-sub-query orchestration, and the standard
        # single-query path — inherits the restriction without any per-seam
        # threading. Local by the same PRR-001 rule as the controls above.
        effective_file_ids: Optional[Set[str]] = metadata_file_ids
        explicit_selected_file_ids: Optional[Set[str]] = None
        if document_ids:
            document_file_ids = {str(doc_id) for doc_id in document_ids}
            effective_file_ids = (
                document_file_ids
                if effective_file_ids is None
                else effective_file_ids & document_file_ids
            )
            # Only explicitly selected files that survive metadata intersection
            # may bypass supersession or partial-index visibility.
            explicit_selected_file_ids = set(effective_file_ids)
            ledger.scope_file_ids = set(effective_file_ids)
            scope_expr = _document_scope_filter_expr(document_ids)
            active_filter_expr = (
                f"{active_filter_expr} AND {scope_expr}"
                if active_filter_expr is not None
                else scope_expr
            )
            logger.info(
                "[query] document scope applied (%d ids)",
                len(document_ids),
            )
        elif effective_file_ids is not None:
            ledger.scope_file_ids = set(effective_file_ids)
        if retrieval_mode is not None:
            logger.info("[query] retrieval_mode=%s", retrieval_mode)
        if citation_mode is not None:
            logger.info("[query] citation_mode=%s", citation_mode)
        if active_filter_expr is not None:
            logger.info(
                "[query] metadata_filter applied (expr len=%d)",
                len(active_filter_expr),
            )

        # ------------------------------------------------------------------
        # FR-008: Agentic RAG — route through AgenticPlanner when enabled
        #
        # NOTE: When agentic_rag_enabled is True, this branch yields a
        # simplified response directly from AgenticPlanner and returns
        # early (line 672). The early return skips:
        #   - answer_contract enforcement (no structured JSON contract)
        #   - citation repair (no citation normalization/repair pass)
        #   - full trace assembly (issue #1343: the agentic trace carries only
        #     final sources, evidence ledger, timings and reference; no
        #     citation-level fields)
        # Use the standard pipeline below for those features.
        # ------------------------------------------------------------------
        # PRR-003 (#715 feedback): under maintenance the agentic path would
        # swallow the choke-point raise (RetrievalTool converts it to a
        # failed ToolResult) and synthesize an ungrounded answer with zero
        # degraded signal. Fall through to the standard pipeline, whose
        # maintenance gates produce the fallback notice and the
        # "unavailable" abstention basis.
        # Resolve the effective chat mode once, before the agentic branch, so
        # the agentic path answers on the selected mode's client too.
        from app.models.chat_mode import ChatMode  # local to avoid cycles
        if mode is None:
            try:
                mode = ChatMode(settings.default_chat_mode)
            except ValueError:
                mode = ChatMode.THINKING

        # Issue #1343 AC4: person-pronoun reference analysis, before the
        # agentic branch and before any retrieval ("Ask, never guess"). A reply
        # that selects one candidate of a pending clarification resolves it:
        # the selected name is rendered into the pending question, which then
        # drives retrieval and the answer. Otherwise an ambiguous pronoun after
        # a topic change returns a short clarification question instead of an
        # answer; any other classification ("unambiguous" included) is a
        # trace label only and the question is searched as asked.
        from app.services.query_transformer import (
            analyze_pronoun_reference,
            clarification_marker_digest,
            clarification_prompt,
            resolve_pending_clarification,
        )

        reference = resolve_pending_clarification(
            user_input, pending_clarification, user_id=user_id
        )
        memory_directive = False
        if reference is None:
            # Only the turns the prompt builder sends can be the antecedent.
            reference = analyze_pronoun_reference(
                user_input, (chat_history or [])[-CHAT_HISTORY_WINDOW:]
            )
            if reference is not None and reference["status"] == "needs_clarification":
                # A "remember ..." directive is stored, not answered: it must
                # not be swallowed by a clarification.
                try:
                    memory_directive = bool(self.memory_store.detect_memory_intent(user_input))
                except Exception:  # noqa: BLE001 — memory intent detection below decides
                    memory_directive = False
        if (
            reference is not None
            and reference["status"] == "needs_clarification"
            and not memory_directive
        ):
            clarification_text = clarification_prompt(
                reference["pronouns"][0], reference["candidates"]
            )
            clarification_trace = RAGTrace(
                original_query=user_input, answer_source_mode="clarification"
            )
            clarification_trace.reference = dict(reference, applied_to_retrieval=False)
            _mark("first_text_ms")
            yield {"type": "content", "content": clarification_text}
            clarification_done: Dict[str, Any] = {
                "type": "done",
                "sources": [],
                "memories_used": [],
                "answer_source_mode": "clarification",
                "clarification": {
                    "candidates": list(reference["candidates"]),
                    "pending_question": user_input,
                    "pending_question_hash": clarification_marker_digest(
                        user_id, user_input, reference["candidates"]
                    ),
                },
                # Not an answer: the contract records an abstention and no
                # citation enforcement applies to this turn.
                "answer_contract": build_answer_contract(
                    clarification_text,
                    sources=[],
                    memories_used=[],
                    wiki_used=[],
                    kms_used=[],
                    abstention_decision=True,
                ),
            }
            _mark("completion_ms")
            clarification_trace.timings = dict(timings)
            clarification_trace.log()
            if settings.rag_trace_in_response:
                clarification_done["trace"] = clarification_trace.to_dict()
            yield clarification_done
            return
        # Only a user-selected name (a resolved clarification) changes the
        # question. ``applied_to_retrieval`` turns true where that question
        # is handed to retrieval below.
        reference_query: Optional[str] = None
        if reference is not None:
            if reference["status"] == "clarification_resolved":
                reference_query = reference.get("rewritten_query")
            reference = dict(reference, applied_to_retrieval=False)
        effective_input = reference_query or user_input

        agentic_active = settings.agentic_rag_enabled and not self.maintenance_mode
        if agentic_active:
            logger.info("[query] Agentic RAG enabled — routing through AgenticPlanner")
            # DEFENSE-IN-DEPTH NOTE (zaxbysauce review, Z-1): this early return
            # bypasses the include_global / can_write_memory gates below because
            # the agentic path does NOT retrieve or persist memories today
            # (memories_used is hardcoded to [] at the done chunk). If a future
            # AgenticTool ever adds memory retrieval or "remember ..." handling,
            # it MUST thread include_global and can_write_memory from this
            # query() call into the tool — global memories are admin-only and
            # chat writes require vault write access (issue #404). Do not add a
            # memory-touching tool here without wiring those flags through.
            try:
                from app.services.agentic_tools import RetrievalTool, SynthesisTool

                # Resolve the effective prompt per-query through the SAME
                # A/B-aware entrypoint the standard pipeline uses (org
                # override > global active > built-in; A/B variant above
                # both) so an admin-activated version is served on the
                # agentic path too (#884). Resolution failures degrade to
                # None (the tool's built-in tier), exactly like the
                # standard path's fallback.
                (
                    agentic_prompt_override,
                    agentic_ab_eid,
                    agentic_ab_var,
                    agentic_p_version,
                ) = await asyncio.to_thread(
                    self._resolve_prompt_with_ab_sync, vault_id, user_id
                )

                registry = ToolRegistry()
                retrieval_tool = RetrievalTool(
                    retrieval_top_k=self.retrieval_top_k,
                    engine=self,
                    retrieval_mode=active_retrieval_mode,
                    filter_expr=active_filter_expr,
                    selected_file_ids=explicit_selected_file_ids,
                )
                agentic_client = (
                    self.instant_client
                    if mode == ChatMode.INSTANT
                    else self.thinking_client
                )
                synthesis_tool = SynthesisTool(
                    llm_client=agentic_client,
                    citation_mode=active_citation_mode,
                    system_prompt=agentic_prompt_override,
                )
                registry.register(retrieval_tool)
                registry.register(synthesis_tool)
                planner = AgenticPlanner(registry, llm_client=self.aux_llm_client)
                # Issue #1343: RetrievalTool records into the bound ledger.
                # plan_and_execute is a single non-yielding await.
                if reference_query:
                    reference["applied_to_retrieval"] = True
                with bind_ledger(ledger):
                    result = await planner.plan_and_execute(
                        effective_input, vault_id=vault_id
                    )
                # #715 TQ-instruction-batch-4-07: the planner's source dicts
                # carried a private _chunk_text evidence channel for
                # SynthesisTool. Strip it in place BEFORE any yield — both
                # wire boundaries below (agentic_done["sources"] and the
                # evidence_candidates event) share these dicts, and neither
                # may ship full chunk text to the client.
                for _agentic_src in result.all_sources:
                    _agentic_src.pop("_chunk_text", None)
                _mark("first_text_ms")
                yield {"type": "content", "content": result.output}
                agentic_done: Dict[str, Any] = {
                    "sources": result.all_sources,
                    "total": len(result.all_sources),
                    "memories_used": [],
                    "answer_source_mode": "agentic",
                }
                # Parity metadata (#884): surface the same prompt-version /
                # A-B fields the standard pipeline's done event carries, so
                # clients can see WHICH effective prompt served the answer.
                if agentic_p_version is not None:
                    agentic_done["prompt_version"] = agentic_p_version
                if agentic_ab_eid is not None:
                    agentic_done["ab_experiment_id"] = agentic_ab_eid
                    agentic_done["ab_variant"] = agentic_ab_var
                # Honesty-field parity on the agentic path (issue #510
                # UI-004/AC-17, reviewer finding): currency warnings and
                # citation enforcement surface here exactly like the standard
                # pipeline's done message.
                if result.all_sources:
                    agentic_file_ids = [
                        str(src.get("file_id"))
                        for src in result.all_sources
                        if src.get("file_id")
                    ]
                    agentic_supersession = await self._check_supersession_file_ids(
                        sorted(set(agentic_file_ids))
                    )
                    if agentic_supersession:
                        agentic_done["currency_warnings"] = [agentic_supersession]
                if active_citation_mode == "required":
                    from app.services.citation_validator import _CITATION_RE

                    # Same semantics as the standard path: a label is a valid
                    # citation only if it names an actually-provided source
                    # (label-set membership, not mere regex presence).
                    available_labels = {
                        str(src.get("source_label"))
                        for src in result.all_sources
                        if src.get("source_label")
                    }
                    # _CITATION_RE has TWO capture groups (kind, number), so
                    # findall yields tuples like ("S", "1") — not bare label
                    # strings. Normalize each match back to its label ("S1")
                    # before the membership check, otherwise the intersection
                    # below never matches and real citations are flagged
                    # missing_citations.
                    extracted_labels = {
                        f"{kind}{num}"
                        for kind, num in _CITATION_RE.findall(result.output or "")
                    }
                    cited_labels = extracted_labels & available_labels
                    if cited_labels or not result.all_sources:
                        agentic_done["citation_enforcement"] = {
                            "mode": "required",
                            "status": "satisfied",
                        }
                    else:
                        agentic_done["citation_enforcement"] = {
                            "mode": "required",
                            "status": "missing_citations",
                            "detail": (
                                "Citations were required but the answer contains "
                                "no valid citation labels."
                            ),
                        }
                # PRR-012: emit the same versioned retrieval-candidate event
                # the standard pipeline emits, built from the agentic
                # result's accumulated sources, so clients receive evidence
                # candidates on this path too. Only when sources exist — an
                # empty candidate list carries no signal here (the agentic
                # path is only reached after planner execution).
                if result.all_sources:
                    yield {
                        "type": "evidence_candidates",
                        "version": 1,
                        "candidates": list(result.all_sources),
                    }
                # Issue #1343 (PC-17): the agentic path is traced too.
                _finalize_ledger(ledger, result.all_sources, result.output or "")
                _mark("completion_ms")
                agentic_trace = RAGTrace(
                    original_query=user_input, answer_source_mode="agentic"
                )
                agentic_trace.final_sources = [
                    str(src.get("id", "")) for src in result.all_sources
                ]
                agentic_trace.evidence = ledger.to_dict()
                agentic_trace.timings = dict(timings)
                agentic_trace.reference = reference
                agentic_trace.log()
                if settings.rag_trace_in_response:
                    agentic_done["trace"] = agentic_trace.to_dict()
                yield {"type": "done", **agentic_done}
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[query] Agentic RAG failed (%s): %s — falling back to standard pipeline",
                    type(exc).__name__,
                    exc,
                )
                # Fall through to standard pipeline with a fresh ledger.
                ledger.reset()

        # Per-mode retrieval budget (mode resolved above, before the agentic
        # branch, so both paths honor the selected mode).
        if mode == ChatMode.INSTANT:
            effective_initial_top_k = settings.instant_initial_retrieval_top_k
            effective_reranker_top_n = settings.instant_reranker_top_n
            effective_memory_top_k = settings.instant_memory_context_top_k
            effective_max_tokens = settings.instant_max_tokens
            try:
                active_client = self.instant_client
            except LLMError as exc:
                # Both chat lanes were cleared after the route's 409 guard
                # (issue #1246): fail like a generation with no lane left.
                if stream:
                    _merge_request_llm_failure(
                        {"status": "error", "error": str(exc), "stream": True}
                    )
                    yield {"type": "error", "message": str(exc), "code": "LLM_ERROR"}
                    return
                raise RAGEngineError(f"LLM chat failed: {exc}") from exc
        else:
            effective_initial_top_k = self.initial_retrieval_top_k
            effective_reranker_top_n = self.reranker_top_n
            effective_memory_top_k = settings.memory_context_top_k
            effective_max_tokens = settings.thinking_max_tokens
            active_client = self.thinking_client

        logger.debug(
            "RAGEngine.query mode=%s client=%s",
            mode.value,
            getattr(active_client, "base_url", "<unknown>"),
        )
        # Per-query observability accumulator. Always built; emitted into
        # the done message only when ``rag_trace_in_response`` is on.
        trace = RAGTrace(original_query=user_input)
        trace.distance_threshold = self.max_distance_threshold
        trace.reference = reference
        # Memory intent detection
        memory_content: Optional[str] = None
        try:
            memory_content = self.memory_store.detect_memory_intent(user_input)
            if memory_content:
                # Authorization gate (issue #404): a "remember ..." directive
                # must not persist unless the caller has write access to the
                # target vault (or is an admin writing a global memory when
                # vault_id is None). The route layer resolves can_write_memory
                # BEFORE entering this generator (the engine cannot call the
                # policy DI directly because the streaming path has already
                # released its DB connection). When blocked, give the user
                # explicit feedback rather than silently dropping the memory —
                # but do NOT raise; a "remember" directive is best-effort and
                # should not fail the entire chat turn.
                if not can_write_memory:
                    logger.info(
                        "[query] Memory-store directive ignored: caller lacks write access "
                        "to vault_id=%s (can_write_memory=False)",
                        vault_id,
                    )
                    yield {
                        "type": "content",
                        "content": "I can't save memories to this vault.",
                    }
                    yield {"type": "done"}
                    return
                # Issue #688 idempotency: the directive persists at most one
                # memory per (content, source, vault) key. A turn cancelled
                # after the INSERT committed but before the confirmation was
                # consumed leaves the memory stored-but-unconfirmed; re-sending
                # the same directive must confirm the existing row, not insert
                # a duplicate. (A unique index would be stronger but joins the
                # epic's deferred schema lane.)
                memory = await asyncio.to_thread(
                    self.memory_store.find_memory_by_content,
                    memory_content,
                    "chat",
                    vault_id,
                )
                if memory is None:
                    # Authorship (issue #1168): the directive writes a vault
                    # (or, vault-less admin chat, global) memory and records
                    # the asking user as its author. The kwarg is only sent
                    # when a user id is known (an int: a service-account
                    # principal has no author identity) so store doubles
                    # that predate authorship keep their signature.
                    add_kwargs: Dict[str, Any] = {
                        "source": "chat",
                        "vault_id": vault_id,
                    }
                    if isinstance(user_id, int) and not isinstance(user_id, bool):
                        add_kwargs["created_by"] = user_id
                    memory = await asyncio.to_thread(
                        self.memory_store.add_memory,
                        memory_content,
                        **add_kwargs,
                    )
                    # Embed on THIS loop right after the insert (issue #712):
                    # add_memory no longer bridges into the embedding service
                    # synchronously. A failure leaves the row FTS-only; the
                    # healing paths are the startup backfill task, the
                    # periodic embed-heal task (issue #937), and the
                    # superadmin backfill route.
                    if (
                        getattr(self.memory_store, "embedding_service", None)
                        is not None
                    ):
                        try:
                            outcome = await self.memory_store.embed_and_store(
                                memory.id, memory_content
                            )
                            if outcome != "stored":
                                logger.warning(
                                    "Memory stored without embedding (id=%s, "
                                    "outcome=%s); dense recall degraded to "
                                    "FTS-only for this row (healed by the "
                                    "startup backfill task, the periodic "
                                    "embed-heal task, or the superadmin "
                                    "backfill route)",
                                    memory.id,
                                    outcome,
                                )
                        except Exception as exc:  # noqa: BLE001 — chat hot path
                            logger.warning(
                                "Memory embedding after remember-directive "
                                "failed (id=%s); dense recall degraded to "
                                "FTS-only for this row (healed by the startup "
                                "backfill task, the periodic embed-heal task, "
                                "or the superadmin backfill route): %s",
                                memory.id,
                                exc,
                            )
                elif (
                    getattr(self.memory_store, "embedding_service", None)
                    is not None
                ):
                    # Issue #937: a re-sent directive that finds an EXISTING
                    # row whose embedding is NULL re-attempts the embed —
                    # the directive's content equals the stored content, so
                    # the revision guard accepts and a recovered provider
                    # heals the row here without waiting for a heal tick.
                    # Non-NULL rows are left alone (no redundant embed). The
                    # status read AND the embed both sit inside the try
                    # (final-critic finding 6): a DB hiccup in the status
                    # read must degrade to this WARNING, not fall to the
                    # outer handler that would tell the user the memory
                    # failed to save (the row IS stored).
                    try:
                        if await self.memory_store.memory_embedding_is_null(
                            memory.id
                        ):
                            # Admitted + budgeted (r2 review F-004): bound
                            # admission and provider work on the chat SSE path.
                            from app.config import settings as _settings

                            try:
                                async with asyncio.timeout(
                                    _settings.memory_embed_budget_seconds
                                ):
                                    async with get_admission_controller().admit(
                                        AdmissionClass.EMBEDDING
                                    ) as lease:
                                        with mark_embedding_admission(lease):
                                            outcome = await (
                                                self.memory_store.embed_and_store(
                                                    memory.id, memory_content
                                                )
                                            )
                            except asyncio.TimeoutError:
                                # The write may have committed before lease
                                # cleanup exhausted the remaining budget.
                                outcome = (
                                    "deferred:budget"
                                    if await self.memory_store.memory_embedding_is_null(
                                        memory.id
                                    )
                                    else "stored"
                                )
                            except AdmissionRejected:
                                outcome = "deferred:admission"
                            if outcome != "stored":
                                logger.warning(
                                    "Memory re-sent without embedding (id=%s, "
                                    "outcome=%s); dense recall stays FTS-only "
                                    "for this row (healed by the startup "
                                    "backfill task, the periodic embed-heal "
                                    "task, or the superadmin backfill route)",
                                    memory.id,
                                    outcome,
                                )
                    except Exception as exc:  # noqa: BLE001 — chat hot path
                        logger.warning(
                            "Memory re-embed after re-sent remember-directive "
                            "failed (id=%s); dense recall stays FTS-only for "
                            "this row (healed by the startup backfill task, "
                            "the periodic embed-heal task, or the superadmin "
                            "backfill route): %s",
                            memory.id,
                            exc,
                        )
                yield {
                    "type": "content",
                    "content": f"Memory stored: {memory.content}",
                }
                yield {"type": "done"}
                return
        except Exception as exc:
            # A failure here is either intent-detection or add_memory. The deny
            # path (can_write_memory=False above) gives explicit feedback; match
            # that UX when a "remember ..." directive was detected (memory_content
            # truthy) but the store failed, so the user isn't silently dropped to
            # retrieval after explicitly asking to remember something (PRR-007).
            # If intent detection itself failed (memory_content still None), just
            # fall through — there was no directive to act on. Best-effort: never
            # raise on the chat hot path.
            logger.error("Memory intent detection/add failed (%s): %s", type(exc).__name__, exc)
            if memory_content:
                yield {
                    "type": "content",
                    "content": "I couldn't save that memory — please try again later.",
                }
                yield {"type": "done"}
                return

        # Follow-up rewriting: when the latest user message is a short or
        # referential follow-up ("try again", "continue", "expand on that"),
        # retrieve against a self-contained rewrite of the question so the
        # retrieval signal isn't lost. ``effective_input`` (the question as
        # asked, or the pending question with a user-selected name on a
        # resolved clarification) is threaded into ``build_messages`` below,
        # not this rewrite, so the conversation flow stays natural in the prompt.
        retrieval_query = user_input
        from app.services.query_transformer import has_person_pronoun, is_followup_query
        skip_followup_rewrite = (
            mode == ChatMode.INSTANT and settings.instant_skip_followup_rewrite
        )
        if reference_query:
            # Issue #1343 AC4: the user-selected name already makes the
            # question standalone; the LLM follow-up rewrite is not needed.
            retrieval_query = reference_query
            reference["applied_to_retrieval"] = True
        elif (
            chat_history
            and active_client is not None
            and not skip_followup_rewrite
            and is_followup_query(user_input)
            # Issue #1343 AC4 ("Ask, never guess"): a person pronoun is never
            # resolved by inference, so the auxiliary rewrite must not put a
            # name into retrieval either ("What about her limit?").
            and not has_person_pronoun(user_input)
        ):
            try:
                followup_transformer = self._get_query_transformer(self.aux_llm_client)
                rewritten = await followup_transformer.rewrite_followup(
                    user_input, chat_history
                )
                if rewritten and rewritten.lower().strip() != user_input.lower().strip():
                    # Raw user/query text is logged at DEBUG only — it must not
                    # land in default (INFO) logs as routine chat traffic.
                    logger.debug(
                        "Follow-up rewrite: '%s' -> '%s'",
                        user_input[:80],
                        rewritten[:120],
                    )
                    logger.info("Follow-up rewrite applied")
                    retrieval_query = rewritten
                    trace.followup_rewrite = rewritten
            except ProviderPolicyError:
                raise
            except Exception as exc:  # noqa: BLE001 — defensive
                logger.warning("Follow-up rewrite skipped: %s", exc)

        # Query transformation for broader retrieval (if enabled).
        # Rewrites run on the auxiliary (Instant-lane, no-think) client so
        # neither mode pays Thinking latency or reasoning starvation on them.
        transformed_queries: List[Tuple[str, str]] = [('original', retrieval_query)]
        skip_query_transformation = (
            mode == ChatMode.INSTANT and settings.instant_skip_query_transformation
        )
        if (
            settings.query_transformation_enabled
            and active_client is not None
            and not skip_query_transformation
        ):
            try:
                query_transformer = self._get_query_transformer(self.aux_llm_client)
                transformed_queries = await query_transformer.transform(
                    retrieval_query
                )
                # transformed_queries is now List[Tuple[str, str]] like [('original', '...'), ('step_back', '...'), ('hyde', '...')]
                if len(transformed_queries) > 1:
                    # Raw query text at DEBUG only; emit a count at INFO so the
                    # default logs show that transformation ran without leaking
                    # the user's question text.
                    logger.debug(
                        "Query transformation: original='%s', step_back='%s'",
                        transformed_queries[0][1],
                        transformed_queries[1][1],
                    )
                    logger.info(
                        "Query transformation produced %d variant(s)",
                        len(transformed_queries),
                    )
                trace.transformed_queries = [t[1] for t in transformed_queries]
            except ProviderPolicyError:
                raise
            except Exception as e:
                logger.warning(
                    "Query transformation failed (%s): %s, using original query only", type(e).__name__, e
                )
                transformed_queries = [('original', retrieval_query)]

        logger.debug("[query] transformed_queries=%s", transformed_queries)

        # ------------------------------------------------------------------
        # FR-002 part 1: Query planning — decompose complex questions into
        # semantically distinct sub-queries for downstream orchestration.
        # The plan is stored on trace.query_plan and consumed by task 3.2.
        # ------------------------------------------------------------------
        plan: List[str] = []  # Default: empty (used if planner is unavailable)
        if active_client is not None and not skip_query_transformation:
            try:
                query_planner = self._get_query_planner(self.aux_llm_client)
                plan = await query_planner.plan(retrieval_query)
                trace.query_plan = plan
                if len(plan) > 1:
                    logger.info(
                        "Query planner produced %d sub-queries",
                        len(plan),
                    )
                    logger.debug(
                        "Query plan: %s",
                        plan,
                    )
            except ProviderPolicyError:
                raise
            except Exception as e:
                logger.warning(
                    "Query planner failed (%s): %s, query_plan left empty",
                    type(e).__name__,
                    e,
                )
                trace.query_plan = []
                plan = []

        effective_alpha = self.hybrid_alpha

        # Launch memory retrieval concurrently with the document pipeline.
        # Memory search (FTS + dense + RRF over SQLite) is independent of document
        # retrieval, so we start it here — past the embedding-failure early return
        # above — and await it just before prompt building. The inner coroutine
        # swallows all errors (→ []), so awaiting it never raises. This overlaps
        # memory latency with the expensive vector search + rerank + CRAG phase
        # instead of paying it sequentially afterward.
        memory_task: Optional[asyncio.Task] = None
        kms_task: Optional[asyncio.Task] = None

        def _cancel_overlap_tasks() -> None:
            """Cancel in-flight overlap tasks on early exits (RAG-DEEP-03).

            Both the memory task and the KMS task swallow errors internally
            and their results are not needed on an error exit; cancelling
            keeps the early return non-blocking and avoids orphaned pending
            tasks (a cancelled task never reports an unretrieved
            exception). Hoisted above task creation (#939): the try/finally
            backstop below calls it on generator close or any in-between
            exception, so it must exist before either task is created.
            """
            for overlap_task in (memory_task, kms_task):
                if overlap_task is not None and not overlap_task.done():
                    overlap_task.cancel()

        if settings.memory_retrieval_enabled:

            async def _memory_retrieve() -> List[Any]:
                try:
                    # Precompute the query embedding ON THIS LOOP (issue #712):
                    # awaiting the embedding service here and passing the
                    # result down means search_memories never spins a fresh
                    # event loop against the main-loop-bound httpx client.
                    # Own try/except so ANY precompute failure (service error
                    # or a store double without an awaitable embed_query)
                    # degrades to WARNING + FTS-only instead of aborting the
                    # memory search; the kwarg is still PASSED (as None) so
                    # the store's never-attempted WARNING cannot misfire.
                    # Store doubles without an embedding_service attribute
                    # (plain test stubs) get no kwarg at all.
                    has_embedder = (
                        getattr(self.memory_store, "embedding_service", None)
                        is not None
                    )
                    query_embedding: Optional[List[float]] = None
                    if has_embedder and user_input and user_input.strip():
                        try:
                            # One total budget covers BOTH the EMBEDDING
                            # admission acquire and the embed await (#939):
                            # with no default admission deadline the acquire
                            # itself can wait unboundedly, so the per-turn
                            # bound must wrap it too. asyncio.timeout cancels
                            # at THIS task's await points (no wrapper task),
                            # so the coroutine name stays _memory_retrieve.
                            # (Provider errors do NOT reach these handlers:
                            # MemoryStore.embed_query swallows them and logs
                            # its own degrade WARNING — these arms see
                            # budget/admission/other non-provider failures.)
                            async with asyncio.timeout(
                                settings.memory_embed_budget_seconds
                            ):
                                async with get_admission_controller().admit(
                                    AdmissionClass.EMBEDDING
                                ) as lease:
                                    with mark_embedding_admission(lease):
                                        query_embedding = (
                                            await self.memory_store.embed_query(
                                                effective_input
                                            )
                                        )
                        except asyncio.TimeoutError:
                            # asyncio.timeout's TimeoutError carries no
                            # message (str() is empty), so name the budget
                            # explicitly — this arm is the only operator
                            # signal that distinguishes BUDGET expiry from
                            # admission saturation (swarm-review F-003).
                            logger.warning(
                                "Memory query embedding precompute exceeded "
                                "the %.1fs memory_embed_budget_seconds "
                                "budget; continuing FTS-only",
                                settings.memory_embed_budget_seconds,
                            )
                            query_embedding = None
                        except AdmissionRejected as exc:
                            logger.warning(
                                "Memory query embedding admission rejected "
                                "(%s); continuing FTS-only",
                                exc,
                            )
                            query_embedding = None
                        except Exception as exc:  # noqa: BLE001 — degrade, not abort
                            logger.warning(
                                "Memory query embedding precompute failed; "
                                "continuing FTS-only: %s",
                                exc,
                            )
                            query_embedding = None
                    search_kwargs: Dict[str, Any] = {
                        "vault_id": vault_id,
                        "include_global": include_global,
                    }
                    if has_embedder:
                        search_kwargs["query_embedding"] = query_embedding
                    # Personal memories (issue #1168) are eligible only for
                    # their author: thread the asking user. Omitted when no
                    # user is known, which the store reads as "no personal
                    # memories" (fail-closed).
                    if user_id is not None:
                        search_kwargs["user_id"] = user_id
                    candidates = await asyncio.to_thread(
                        self.memory_store.search_memories,
                        effective_input,
                        settings.memory_retrieval_top_k,
                        **search_kwargs,
                    )
                    # Apply context_top_k cap so prompt context stays bounded
                    # even when memory_retrieval_top_k is large.
                    capped = candidates[:effective_memory_top_k]
                    logger.info(
                        "[query] Memory: %d candidates → %d after context_top_k cap",
                        len(candidates),
                        len(capped),
                    )
                    return capped
                except Exception as exc:
                    logger.error("Memory search failed: %s", exc)
                    return []

            memory_task = asyncio.create_task(_memory_retrieve())

        # Overlap-task lifecycle backstop (#939 AC3): every yield,
        # exception, or return between task creation and the two overlap
        # awaits above/below can orphan an in-flight memory or KMS task —
        # generator close throws GeneratorExit at the CURRENT yield
        # point, so only a finally over this whole window guarantees
        # cancellation. Past the two awaits the tasks are done and the
        # tail of the stream needs no backstop (the helper no-ops on
        # completed tasks).
        try:

            # Wiki + KMS retrieval. Wiki is awaited BEFORE the raw-RAG gate
            # below — its evidence decides whether raw document RAG runs at all
            # (real precedence). KMS evidence is only consumed at prompt
            # building and gates nothing, so when ``retrieval_kms_overlap`` is
            # enabled (RAG-DEEP-03, issue #511 B2) its retrieval runs as a task
            # launched alongside the memory task and is awaited only where its
            # evidence is consumed, overlapping the document pipeline instead
            # of serializing ahead of it. With the flag off, the legacy
            # wiki+KMS gather is preserved exactly.
            async def _wiki_retrieve() -> List[Any]:
                if self._wiki_retrieval is None or vault_id is None:
                    return []
                try:
                    if effective_file_ids is None:
                        result = await asyncio.to_thread(
                            self._wiki_retrieval.retrieve, retrieval_query, vault_id
                        )
                    else:
                        result = await asyncio.to_thread(
                            self._wiki_retrieval.retrieve,
                            retrieval_query,
                            vault_id,
                            allowed_file_ids=effective_file_ids,
                        )
                    logger.info("[query] Wiki retrieval: %d candidates", len(result))
                    return result
                except Exception as exc:
                    logger.warning("Wiki retrieval failed: %s", exc)
                    return []

            async def _kms_retrieve() -> List[Any]:
                if (
                    self._kms_retrieval is None
                    or vault_id is None
                    or not settings.kms_enabled
                ):
                    return []
                try:
                    if effective_file_ids is None:
                        result = await asyncio.to_thread(
                            self._kms_retrieval.retrieve, retrieval_query, vault_id
                        )
                    else:
                        result = await asyncio.to_thread(
                            self._kms_retrieval.retrieve,
                            retrieval_query,
                            vault_id,
                            allowed_file_ids=effective_file_ids,
                        )
                    logger.info("[query] KMS retrieval: %d candidates", len(result))
                    return result
                except Exception as exc:
                    logger.warning("KMS retrieval failed: %s", exc)
                    return []

            kms_evidence: List[Any] = []
            if settings.retrieval_kms_overlap:
                # The inner coroutine swallows all errors (→ []), so awaiting
                # this task never raises — the same contract as the memory
                # task above.
                kms_task = asyncio.create_task(_kms_retrieve())
                wiki_evidence = await _wiki_retrieve()
            else:
                wiki_evidence, kms_evidence = await asyncio.gather(
                    _wiki_retrieve(), _kms_retrieve()
                )

            # Update trace with wiki results
            query_type = _classify_query(retrieval_query)
            trace.wiki_query = retrieval_query
            trace.wiki_candidates_total = len(wiki_evidence)
            trace.wiki_injected = len(wiki_evidence)
            trace.wiki_filtered = [
                f"{ev.label_placeholder}:{ev.filtered_reason}"
                for ev in wiki_evidence
                if ev.filtered_reason
            ]

            # Decide whether raw document RAG is needed
            raw_rag_needed = (
                effective_file_ids is not None
                or _raw_rag_required(query_type, wiki_evidence)
            )

            # FR-015: Signal "Searching" stage to the SSE stream so the user sees
            # feedback before the first content token arrives.
            get_telemetry().record_stage(
                current_turn_id() or "",
                "planning",
                time.perf_counter() - _planning_started,
            )
            _searching_started = time.perf_counter()
            _mark("first_progress_ms")
            yield {"type": "stage", "stage": STAGE_SEARCHING}

            # ------------------------------------------------------------------
            # RAG-DEEP-01 (issue #511 B2): lazy variant embeddings. The embed
            # block runs AFTER the wiki gather + raw-RAG decision so that:
            #   - a wiki-answerable query computes NO embeddings at all;
            #   - the decomposition route (len(plan) > 1) embeds ONLY the
            #     original retrieval query — the multi-sub-query orchestration
            #     embeds each sub-query itself and never consumes the
            #     step_back/hyde variants;
            #   - the standard route embeds all variants exactly as before.
            # The embedding-failure guards below therefore fire only when raw
            # RAG will actually run, with the same user-visible error behavior.
            # ------------------------------------------------------------------
            query_embeddings: List[Tuple[str, List[float]]] = []
            variants_dropped: List[str] = []

            async def _embed_one(vtype: str, text: str) -> List[float]:
                if vtype == 'hyde':
                    return await self.embedding_service.embed_passage(text)
                return await self.embedding_service.embed_single(text)

            # Set when the original retrieval query was embedded; handed to the
            # sub-query orchestration so a sub-query with the same text reuses
            # it instead of embedding the same string twice.
            original_query_text: Optional[str] = None
            original_query_embedding: Optional[List[float]] = None

            if raw_rag_needed:
                variants_to_embed = transformed_queries
                if len(plan) > 1:
                    variants_to_embed = [
                        (vt, text)
                        for vt, text in transformed_queries
                        if vt == 'original'
                    ] or [('original', retrieval_query)]
                # E3 admission (issue #518): the embedding device budget is shared
                # process-wide (and cross-process via ADMISSION_STORE_URL). The
                # variant coroutines are built INSIDE the admitted context so a
                # rejected admission never leaves un-awaited coroutines behind.
                try:
                    async with get_admission_controller().admit(
                        AdmissionClass.EMBEDDING
                    ):
                        embed_tasks = [_embed_one(vt, t) for vt, t in variants_to_embed]
                        raw_embeddings = await asyncio.gather(
                            *embed_tasks, return_exceptions=True
                        )
                except AdmissionRejected as exc:
                    _cancel_overlap_tasks()
                    if stream:
                        _merge_request_llm_failure(
                            {"status": "admission_rejected", "detail": str(exc)}
                        )
                        yield {
                            "type": "error",
                            "message": f"Embedding admission rejected: {exc}",
                            "code": "ADMISSION_REJECTED",
                        }
                        return
                    raise RAGEngineError(f"Embedding admission rejected: {exc}")

                for (variant_label, _), result in zip(variants_to_embed, raw_embeddings):
                    if isinstance(result, EmbeddingError):
                        if variant_label == 'original':
                            logger.error(
                                "Query embedding failure for original query: %s", result
                            )
                            _cancel_overlap_tasks()
                            if stream:
                                _merge_request_llm_failure(
                                    {"status": "embedding_error", "error_code": "EMBEDDING_ERROR"}
                                )
                                yield {
                                    "type": "error",
                                    "message": f"Original query embedding failed: {result}",
                                    "code": "EMBEDDING_ERROR",
                                }
                                return
                            raise RAGEngineError(f"Original query embedding failed: {result}")
                        logger.warning(
                            "Query embedding failure for variant '%s': %s", variant_label, result
                        )
                        variants_dropped.append(variant_label)
                    elif isinstance(result, BaseException):
                        if variant_label == 'original':
                            logger.error("Query embedding failure for original query: %s", result)
                            _cancel_overlap_tasks()
                            if stream:
                                _merge_request_llm_failure(
                                    {"status": "embedding_error", "error_code": "EMBEDDING_ERROR"}
                                )
                                yield {
                                    "type": "error",
                                    "message": f"Original query embedding failed: {result}",
                                    "code": "EMBEDDING_ERROR",
                                }
                                return
                            raise RAGEngineError(f"Original query embedding failed: {result}")
                        variants_dropped.append(variant_label)
                    else:
                        query_embeddings.append((variant_label, result))

                if not query_embeddings:
                    error_msg = "Unable to encode any query variants"
                    logger.error(
                        "[query] No query embeddings produced — all embedding attempts failed"
                    )
                    _cancel_overlap_tasks()
                    _merge_request_llm_failure(
                        {"status": "embedding_error", "error_code": "EMBEDDING_ERROR"}
                    )
                    if stream:
                        yield {"type": "error", "message": error_msg, "code": "EMBEDDING_ERROR"}
                        return
                    raise RAGEngineError(error_msg)

                for variant_type, text in variants_to_embed:
                    if variant_type == 'original':
                        original_query_text = text
                        break
                original_query_embedding = next(
                    (emb for vt, emb in query_embeddings if vt == 'original'), None
                )

                logger.info(
                    "[query] query_embeddings: count=%d, dim=%s",
                    len(query_embeddings),
                    len(query_embeddings[0][1]) if query_embeddings else "N/A",
                )

            # Execute retrieval and evaluation
            fallback_reason: Optional[str] = None
            vector_results: List[Dict[str, Any]] = []
            relevance_hint: Optional[str] = None

            logger.debug(
                "RAG query: retrieval_top_k=%d, vault_id=%s, vector_store_connected=%s",
                self.retrieval_top_k,
                vault_id,
                getattr(self.vector_store, "is_connected", lambda: "unknown")(),
            )

            eval_result = "CONFIDENT"
            rerank_success: Optional[bool] = None
            # Initialize variables that will be set by _execute_retrieval (or fallback values)
            score_type = "distance"
            hybrid_status = "disabled"
            fts_exceptions = 0
            rerank_status = "disabled"
            exact_match_promoted = False
            token_pack_stats: Dict[str, int] = {
                "token_pack_included": 0,
                "token_pack_skipped": 0,
                "token_pack_truncated": 0,
            }
            # ------------------------------------------------------------------
            # FR-002 part 2: Multi-sub-query orchestration — fan out independent
            # retrievals for each sub-query and RRF-fuse the results before
            # feeding the fused, deduplicated set into distillation.
            # ------------------------------------------------------------------
            # Flag to skip standard retrieval when multi-sub-query succeeded.
            # Set to True when len(plan) > 1 and orchestration produces results.
            _skip_standard_retrieval = False
            _multi_sub_query_results: Optional[List[Dict[str, Any]]] = None
            _multi_sub_score_type = "distance"
            _multi_sub_relevance_hint: Optional[str] = None
            _multi_sub_sub_queries_failed: List[str] = []
            _multi_sub_rerank_success: Optional[bool] = None
            _multi_sub_hybrid_status: str = "disabled"
            _multi_sub_rerank_status: str = "disabled"
            # OPS-005 (issue #494): maintenance mode must gate the multi-sub-query
            # branch too. When set, skip orchestration entirely so the flow falls
            # through to the single-query maintenance gate below (inside
            # ``elif not _skip_standard_retrieval:``), producing the identical
            # maintenance indication (fallback_reason="RAG index is under
            # maintenance", vector_results=[]) with zero retrieval calls.
            if raw_rag_needed and len(plan) > 1 and not self.maintenance_mode:
                try:
                    (
                        vector_results,
                        fusion_applied,
                        sub_queries_failed,
                        score_type,
                        relevance_hint,
                        rerank_success,
                        hybrid_status,
                        rerank_status,
                    ) = await self._bound(ledger, self._orchestrate_sub_query_retrieval(
                        plan=plan,
                        vault_id=vault_id,
                        user_input=retrieval_query,
                        effective_alpha=effective_alpha,
                        variants_dropped=[],
                        effective_initial_top_k=effective_initial_top_k,
                        effective_reranker_top_n=effective_reranker_top_n,
                        active_client=active_client,
                        mode=mode,
                        retrieval_mode=active_retrieval_mode,
                        filter_expr=active_filter_expr,
                        original_query_text=original_query_text,
                        original_query_embedding=original_query_embedding,
                    ))
                    _skip_standard_retrieval = True
                    _multi_sub_query_results = vector_results
                    _multi_sub_score_type = score_type
                    _multi_sub_relevance_hint = relevance_hint
                    _multi_sub_sub_queries_failed = sub_queries_failed or []
                    _multi_sub_rerank_success = rerank_success
                    _multi_sub_hybrid_status = hybrid_status
                    _multi_sub_rerank_status = rerank_status
                    trace.fusion_used = fusion_applied
                    if sub_queries_failed:
                        # Sub-query text is user-derived — count-only at INFO,
                        # full (truncated) text at DEBUG only (#287/#710).
                        logger.info(
                            "[query] %d sub-queries failed (degraded fusion)",
                            len(sub_queries_failed),
                        )
                        logger.debug(
                            "[query] failed sub-queries (degraded fusion): %s",
                            [sq[:40] for sq in sub_queries_failed],
                        )
                except SearchSemaphoreTimeoutError:
                    _cancel_overlap_tasks()
                    raise
                except Exception as exc:
                    logger.warning(
                        "[query] Multi-sub-query orchestration failed (%s): %s, "
                        "falling back to single-query retrieval",
                        type(exc).__name__,
                        exc,
                    )
                    _skip_standard_retrieval = False
                    # The fallback retrieval starts a fresh evidence ledger.
                    ledger.reset()

            if _skip_standard_retrieval and _multi_sub_query_results is not None:
                # Use multi-sub-query results; skip standard retrieval.
                trace.fused_hits = len(_multi_sub_query_results)
                trace.fts_status = "disabled"
                trace.fts_exceptions = 0
                trace.rerank_status = _multi_sub_rerank_status
                trace.variants_dropped = list(_multi_sub_sub_queries_failed)
                trace.exact_match_promoted = False
                trace.token_pack_included = 0
                trace.token_pack_skipped = 0
                trace.token_pack_truncated = 0
                vector_results = _multi_sub_query_results
                score_type = _multi_sub_score_type
                relevance_hint = _multi_sub_relevance_hint
                # Run the retrieval evaluator on the fused/deduped set so a real
                # eval_result is computed (A7-3). Previously this was hardcoded to
                # "CONFIDENT", which meant NO_MATCH distillation synthesis could
                # never fire for decomposed multi-facet queries even when the fused
                # evidence was genuinely irrelevant. Default to CONFIDENT on
                # evaluator outage (fail-open, matching the single-query path).
                eval_result = "CONFIDENT"
                # Mode-specific evaluation skip (issue #510 RAG-005): Instant mode
                # with instant_skip_retrieval_evaluation must skip the evaluator on
                # the FUSED path too, exactly like the single-query path does.
                skip_fused_evaluation = (
                    mode == ChatMode.INSTANT
                    and settings.instant_skip_retrieval_evaluation
                )
                if (
                    settings.retrieval_evaluation_enabled
                    and active_client is not None
                    and vector_results
                    and not skip_fused_evaluation
                ):
                    try:
                        # Read once: a concurrent save can change which lane
                        # the accessor returns (issue #1246).
                        aux = self.aux_llm_client
                        evaluator_key = id(aux)
                        if evaluator_key not in self._retrieval_evaluators:
                            self._retrieval_evaluators[evaluator_key] = RetrievalEvaluator(
                                aux
                            )
                        _fusion_evaluator = self._retrieval_evaluators[evaluator_key]
                        eval_result = await _fusion_evaluator.evaluate(
                            retrieval_query, vector_results
                        )
                        if eval_result == "NO_MATCH":
                            relevance_hint = "Note: The retrieved documents may not be directly relevant to your query."
                            if logger.isEnabledFor(logging.DEBUG):
                                logger.debug(
                                    "Multi-sub-query fusion evaluation: NO_MATCH for query (len=%d)",
                                    len(retrieval_query),
                                )
                        elif eval_result == "AMBIGUOUS" and logger.isEnabledFor(logging.DEBUG):
                            logger.debug(
                                "Multi-sub-query fusion evaluation: AMBIGUOUS for query (len=%d)",
                                len(retrieval_query),
                            )
                    except Exception as _fusion_eval_exc:
                        logger.warning(
                            "Multi-sub-query fusion evaluation failed (defaulting to CONFIDENT): %s",
                            _fusion_eval_exc,
                        )
                rerank_success = _multi_sub_rerank_success
                hybrid_status = _multi_sub_hybrid_status
                fts_exceptions = 0
                exact_match_promoted = False
                token_pack_stats = {
                    "token_pack_included": 0,
                    "token_pack_skipped": 0,
                    "token_pack_truncated": 0,
                }
            elif not _skip_standard_retrieval:
                # Standard single-query (or fallback) retrieval path.
                if self.maintenance_mode:
                    fallback_reason = "RAG index is under maintenance"
                    vector_results = []
                    ledger.gate = "maintenance"
                elif not raw_rag_needed:
                    logger.info("[query] Skipping raw RAG: wiki evidence directly answers (query_type=%s)", query_type)
                    vector_results = []
                    ledger.gate = "wiki_gate"
                else:
                    try:
                        vector_results, relevance_hint, eval_result, rerank_success, score_type, hybrid_status, fts_exceptions, rerank_status, variants_dropped, exact_match_promoted, token_pack_stats = await self._bound(ledger, self._execute_retrieval(
                            query_embeddings,
                            retrieval_query,
                            vault_id,
                            effective_alpha=effective_alpha,
                            variants_dropped=variants_dropped,
                            override_initial_top_k=effective_initial_top_k,
                            override_reranker_top_n=effective_reranker_top_n,
                            active_client=active_client,
                            mode=mode,
                            retrieval_mode=active_retrieval_mode,
                            filter_expr=active_filter_expr,
                        ))
                        logger.info(
                            "[query] _execute_retrieval returned: result_count=%d, first_3_distances=%s",
                            len(vector_results),
                            [r.get("_distance") for r in vector_results[:3]]
                            if vector_results
                            else "N/A",
                        )
                    except SearchSemaphoreTimeoutError:
                        _cancel_overlap_tasks()
                        raise
                    except Exception as exc:
                        fallback_reason = str(exc)
                        vector_results = []
                        ledger.gate = "search_error"
                        rerank_success = None  # Default for fallback case
                        rerank_status = "disabled"  # Default for fallback
                        score_type = "distance"  # Default for fallback
                        hybrid_status = "disabled"  # Default for fallback
                        fts_exceptions = 0  # Default for fallback
                        variants_dropped = []  # Safety net: reset on exception
                        exact_match_promoted = False  # Default for fallback
                        token_pack_stats = {
                            "token_pack_included": 0,
                            "token_pack_skipped": 0,
                            "token_pack_truncated": 0,
                        }

            # Fetch indexed file IDs for atomic visibility filter (Issue #13)
            # Only chunks from fully-indexed files are returned — pending/processing files are hidden.
            indexed_file_ids: Optional[Set[str]] = None
            try:
                indexed_file_ids = await asyncio.to_thread(
                    self._get_indexed_file_ids, vault_id
                )
            except Exception as _exc:
                logger.warning(
                    "Failed to fetch indexed_file_ids (visibility filter disabled): %s", _exc
                )

            # Explicit document scope: a partially-indexed scoped document still has
            # its succeeded chunks in the vector store and the detail page offers
            # "Ask about this document" for it, so admit those ids into the
            # visibility set — otherwise filter_relevant would strip every hit and
            # the scoped question would come back ungrounded. Unscoped retrieval is
            # unchanged (partial files stay hidden, Issue #13 semantics).
            if document_ids and indexed_file_ids is not None:
                try:
                    scoped_partial = await asyncio.to_thread(
                        self._get_scoped_partial_file_ids, document_ids, vault_id
                    )
                    indexed_file_ids = set(indexed_file_ids) | scoped_partial
                except Exception as _exc:
                    logger.warning(
                        "Failed to admit partial scoped files (filter unchanged): %s", _exc
                    )

            # Capture retrieval-phase trace stats before filtering.
            trace.fused_hits = len(vector_results)
            trace.fts_status = hybrid_status
            trace.fts_exceptions = fts_exceptions
            trace.rerank_status = rerank_status
            trace.variants_dropped = list(variants_dropped or [])
            trace.exact_match_promoted = exact_match_promoted
            trace.token_pack_included = token_pack_stats.get("token_pack_included", 0)
            trace.token_pack_skipped = token_pack_stats.get("token_pack_skipped", 0)
            trace.token_pack_truncated = token_pack_stats.get("token_pack_truncated", 0)
            ledger.indexed_file_ids = (
                set(indexed_file_ids) if indexed_file_ids is not None else None
            )

            # Issue #1343 AC5: hide files superseded by a fully indexed
            # successor (shared helper; explicitly selected files are kept).
            if vector_results:
                superseded_ids: Set[str] = set()
                try:
                    superseded_ids = await asyncio.to_thread(
                        self._get_superseded_file_ids, vault_id
                    )
                except Exception as _exc:
                    logger.warning("Superseded-set lookup failed (nothing hidden): %s", _exc)
                with bind_ledger(ledger):
                    vector_results = exclude_superseded(
                        vector_results,
                        superseded_ids,
                        keep_file_ids=explicit_selected_file_ids,
                    )

            # Filter relevant chunks using document retrieval service.
            # Push live settings to the service before each call so admin Settings
            # UI changes (and per-instance test overrides) take effect immediately.
            self._sync_document_retrieval_settings()
            relevant_chunks = await self._bound(ledger, self.document_retrieval.filter_relevant(
                vector_results,
                reranked=rerank_success if rerank_success is not None else False,
                indexed_file_ids=indexed_file_ids,
            ))
            logger.info(
                "[query] After filter_relevant: relevant_chunk_count=%d",
                len(relevant_chunks),
            )
            trace.filtered_hits = len(relevant_chunks)

            # FR-010: feedback-driven reranking — apply historical user feedback
            # to adjust retrieval ranking before distillation. Documents with positive
            # net feedback receive a bounded additive bonus; negative feedback
            # receives a bounded malus; documents with no feedback are unchanged.
            if vault_id is not None and relevant_chunks and score_type == "rerank":
                try:
                    fb_reranker = self._get_feedback_reranker()
                    relevant_chunks = await fb_reranker.rerank_async(relevant_chunks, vault_id)
                    ledger.record("feedback_rerank", relevant_chunks)
                    logger.info(
                        "[query] Feedback reranking applied: vault_id=%s, chunk_count=%d",
                        vault_id,
                        len(relevant_chunks),
                    )
                except Exception as exc:
                    logger.warning(
                        "Feedback reranking failed (%s): %s — continuing without adjustment",
                        type(exc).__name__,
                        exc,
                    )

            # Context distillation: deduplicate overlapping chunks and optionally synthesize
            if settings.context_distillation_enabled and relevant_chunks:
                try:
                    # Synthesis is gated by (a) the global flag and (b) Instant-mode
                    # skip. Defense-in-depth: Instant skips CRAG eval so eval_result
                    # stays CONFIDENT and synthesis would not fire anyway, but we also
                    # withhold the client so it is structurally impossible in Instant.
                    synthesis_client = (
                        self.aux_llm_client
                        if (
                            settings.context_distillation_synthesis_enabled
                            and not (
                                mode == ChatMode.INSTANT
                                and settings.instant_skip_distillation_synthesis
                            )
                        )
                        else None
                    )
                    distiller = ContextDistiller(
                        self.embedding_service,
                        synthesis_client,
                    )
                    trace.distillation_before = len(relevant_chunks)
                    distill_result = await distiller.distill(
                        retrieval_query, relevant_chunks, eval_result
                    )
                    relevant_chunks = distill_result.sources
                    sentence_provenance = distill_result.sentence_provenance
                    # OBS-002 sibling: request-local only. The legacy
                    # ``self._last_distillation_provenance`` mirror is written on
                    # GENERATION success (see the success paths in
                    # _stream_llm_response/_get_llm_response) so a failed turn
                    # never leaves provenance state behind for the next request.
                    distillation_provenance = list(sentence_provenance or [])
                    logger.info(
                        "[query] Context distillation: kept %d sentences with provenance",
                        len(sentence_provenance),
                    )
                    trace.distillation_after = len(relevant_chunks)
                    logger.info(
                        "[query] After context distillation: chunk_count=%d",
                        len(relevant_chunks),
                    )
                    # Re-pack against the token budget: distillation can APPEND a
                    # synthesized summary after the pre-distillation token packing in
                    # _execute_retrieval, which would otherwise let the final prompt
                    # exceed context_max_tokens by one passage. The synthesized source
                    # is appended last (never in the reserved top-N), so re-packing
                    # keeps all real evidence prioritized and includes the summary
                    # only if it fits the budget.
                    if settings.context_max_tokens > 0 and relevant_chunks:
                        relevant_chunks, repack_stats = self._pack_context_by_token_budget(
                            relevant_chunks, settings.context_max_tokens
                        )
                        # Reflect the post-distillation pack in the trace so the
                        # final included/skipped counts (e.g. a synthesized summary
                        # dropped for budget) are observable, not the stale
                        # pre-distillation pack stats from _execute_retrieval.
                        trace.token_pack_included = repack_stats.get(
                            "token_pack_included", trace.token_pack_included
                        )
                        trace.token_pack_skipped = repack_stats.get(
                            "token_pack_skipped", trace.token_pack_skipped
                        )
                        trace.token_pack_truncated = repack_stats.get(
                            "token_pack_truncated", trace.token_pack_truncated
                        )
                    ledger.record("distill", relevant_chunks)
                except SearchSemaphoreTimeoutError:
                    _cancel_overlap_tasks()
                    raise
                except Exception as exc:
                    logger.warning("Context distillation failed, continuing: %s", exc)

            # Parent window expansion: deliver parent context to LLM (Issue #12)
            # Reads pre-computed parent_window_text from chunk metadata and assigns it to
            # source.parent_window_text; prompt_builder renders it with [[MATCH:]] markers.
            if settings.parent_retrieval_enabled and relevant_chunks:
                relevant_chunks = self._expand_parent_windows(relevant_chunks)
                ledger.record("parent_expand", relevant_chunks)
                trace.parent_windows_expanded = sum(
                    1 for c in relevant_chunks if getattr(c, "parent_window_text", None)
                )

            # Check if distance filtering removed all results (no_match)
            if not relevant_chunks and self.document_retrieval.no_match:
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug("Distance filtering: NO_MATCH for query '%s'", user_input)
                relevance_hint = "Note: The retrieved documents may not be directly relevant to your query. The system found no chunks within the relevance threshold."

            # Supersession check: warn if retrieved files have newer versions
            currency_warnings: List[str] = []
            if relevant_chunks:
                supersession_warning = await self._check_supersession(relevant_chunks)
                if supersession_warning:
                    currency_warnings.append(supersession_warning)
                    if relevance_hint:
                        relevance_hint = supersession_warning + "\n" + relevance_hint
                    else:
                        relevance_hint = supersession_warning

            if fallback_reason:
                logger.warning("Vector search fallback triggered: %s", fallback_reason)
                logger.debug("[query] Yielding 'fallback' chunk")
                yield {
                    "type": "fallback",
                    "reason": fallback_reason,
                    "results": [],
                    "total": 0,
                    "fallback": True,
                    # #715 T1-32-K-01: every chunk consumer reads `content` — a
                    # degraded-retrieval notice here makes the outage visible in
                    # the transcript instead of rendering as an empty turn that
                    # looks like a legitimate abstention. FIXED generic text:
                    # fallback_reason is str(exc) on the generic error path, and
                    # exception detail belongs in the server-side WARNING (and
                    # the `reason` field), never in client-visible content
                    # (A04/#562 leak hygiene). The trailing "\n\n" keeps the
                    # notice a separate block from the answer in both route
                    # collectors.
                    "content": (
                        "Retrieval is degraded, so this answer is not grounded "
                        "in retrieved documents.\n\n"
                    ),
                }

            # Collect memories from the task launched concurrently above (hybrid:
            # FTS + dense + RRF). The inner coroutine already applied the
            # context_top_k cap and swallowed errors, so awaiting here never raises
            # and yields [] on any failure or when memory retrieval is disabled.
            memories: List[Any] = []
            if memory_task is not None:
                memories = await memory_task

            # FR-015: Signal "Reading" stage — retrieval + distillation are complete;
            # the LLM now reads the assembled context.
            get_telemetry().record_stage(
                current_turn_id() or "",
                "searching",
                time.perf_counter() - _searching_started,
            )
            _reading_started = time.perf_counter()
            _mark("first_progress_ms")
            yield {"type": "stage", "stage": STAGE_READING}

            # Issue #462 — retrieval-first vision evidence (LATE FUSION). Runs ONLY
            # when a vision context was supplied (standard stream/non-stream chat) and
            # eligible artifact sources exist, AFTER final distillation/packing/parent
            # expansion and BEFORE prompt construction + source serialization (V1/V5).
            # Per-source failures degrade to the stored proxy; this never changes rank
            # or the [S#] labels. Cancelled on generator close (it is awaited here).
            trace.artifact_sources_retrieved = sum(
                1 for c in relevant_chunks if getattr(c, "artifact_id", None)
            )
            if vision_context is not None and relevant_chunks:
                if any(
                    getattr(c, "artifact_id", None) and getattr(c, "modality", None)
                    for c in relevant_chunks
                ):
                    try:
                        # E3 admission (issue #518): vision-device budget; an
                        # AdmissionRejected degrades to the stored proxy via the
                        # per-source failure handler below (never fails the turn).
                        async with get_admission_controller().admit(
                            AdmissionClass.VISION
                        ):
                            vision_result = await vision_context.service.run(
                                query=effective_input,
                                sources=relevant_chunks,
                                vault_id=vault_id,
                                user=vision_context.user,
                                evaluate=vision_context.evaluate,
                            )
                        apply_vision_to_sources(vision_result, relevant_chunks)
                        trace.vision_eligible = vision_result.eligible
                        trace.vision_selected = vision_result.selected
                        trace.vision_deduped = vision_result.deduped
                        trace.vision_capped = vision_result.capped
                        trace.vision_used = vision_result.vlm_used
                        trace.vision_proxy_only = vision_result.proxy_only
                        trace.vision_policy_blocked = vision_result.policy_blocked
                        trace.vision_asset_missing = vision_result.asset_missing
                        trace.vision_provider_unavailable = vision_result.provider_unavailable
                        trace.vision_empty_response = vision_result.empty_response
                        trace.vision_latency_ms = vision_result.latency_ms
                        trace.vision_payload_bytes = vision_result.payload_bytes
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # Never let a vision failure break the answer path; fall back to
                        # the stored proxies with no statuses (V1/V5).
                        logger.warning(
                            "Query-time vision failed, continuing with proxies: %s", exc
                        )

            # Versioned retrieval-candidate event: emitted after vision enrichment
            # so candidates serialize identically to done.sources (minus the
            # done-time evidence_type assignment). Emitted even when the list is
            # empty — this point is reached only on the standard retrieval
            # pipeline; the agentic early-return path above bypasses it.
            yield {
                "type": "evidence_candidates",
                "version": 1,
                "candidates": await asyncio.to_thread(
                    self._serialize_source_candidates, relevant_chunks
                ),
            }

            # Build messages using prompt builder service.
            # Resolve the effective prompt per-query (org override, else the global
            # active version; org-less/All-Vaults queries get the global active one)
            # so different orgs always get their own version, and an activated
            # version is served everywhere, without stale caching on the builder.
            # FR-007 part 3: A/B experiment layering — if an active global experiment
            # exists, its assigned variant takes precedence over the 3.5 effective version.
            effective_prompt_override, ab_eid, ab_var, p_version = await asyncio.to_thread(
                self._resolve_prompt_with_ab_sync, vault_id, user_id
            )
            if ab_eid is not None:
                trace.ab_experiment_id = ab_eid
                trace.ab_variant = ab_var
            if p_version is not None:
                trace.prompt_version = p_version
            # RAG-DEEP-03: KMS evidence is consumed here (prompt building) —
            # the overlap task launched before the wiki gate is awaited at
            # this point, after the retrieval phase has had the whole document
            # pipeline to run concurrently with it. The inner coroutine
            # swallows all errors, so awaiting never raises.
            if kms_task is not None:
                kms_evidence = await kms_task
        finally:
            # Synchronous cancel only: never await during GeneratorExit.
            _cancel_overlap_tasks()

        offered_by_prompt: Dict[int, set[str]] = {}

        def build_chat_prompt(candidate: LLMClient) -> List[Dict[str, str]]:
            context_limit = self._candidate_context_limit(candidate)
            budget_kwargs = {}
            if context_limit is not None:
                requested = self._requested_candidate_output(
                    candidate, active_client, effective_max_tokens
                )
                reserve = self._candidate_output_reserve(context_limit, requested)
                budget_kwargs["max_prompt_tokens"] = context_limit - reserve
            label_capture: Dict[str, set[str]] = {}
            # Issue #1343 AC4: on a resolved clarification the answer model
            # gets the effective question, not the bare reply ("Rowan").
            prompt = self.prompt_builder.build_messages(
                effective_input, chat_history, relevant_chunks, memories, relevance_hint,
                wiki_evidence=wiki_evidence if wiki_evidence else None,
                kms_evidence=kms_evidence if kms_evidence else None,
                system_prompt_override=effective_prompt_override,
                citation_mode=active_citation_mode,
                offered_label_capture=label_capture,
                **budget_kwargs,
            )
            if "labels" in label_capture:
                offered_by_prompt[id(prompt)] = label_capture["labels"]
            return prompt

        messages = build_chat_prompt(active_client)

        # Stream or non-stream LLM response. Capture the assembled
        # content so citation labels can be parsed for the trace.
        assembled_response: List[str] = []
        # PRR-004 (PR #528 review): the LLM helpers snapshot finish_reason
        # synchronously at stream completion into this per-call dict, so the
        # post-yield read cannot observe a concurrent request's metrics on
        # the shared client singleton.
        llm_finish_reason_capture: Dict[str, Any] = {}

        # FR-015: Signal "Drafting" stage — the LLM is now generating tokens.
        get_telemetry().record_stage(
            current_turn_id() or "",
            "reading",
            time.perf_counter() - _reading_started,
        )
        # Issue #1343: first progress is whichever stage event comes first
        # (the searching stage is skipped on some paths).
        _mark("first_progress_ms")
        yield {"type": "stage", "stage": STAGE_DRAFTING}
        _generation_started = time.perf_counter()

        # Issue #1343 AC2: first model text, and first text carrying a
        # citation label the prompt actually offered (supported text).
        _label_tail = ""

        def _note_content(text: str) -> None:
            nonlocal _label_tail
            if not text:
                return
            _mark("first_text_ms")
            if "first_supported_text_ms" in timings:
                return
            window = _label_tail + text
            offered = set().union(*offered_by_prompt.values()) if offered_by_prompt else set()
            if any(
                f"{kind}{num}" in offered
                for kind, num in re.findall(r"\[(S|M|W|K|D)(\d+)\]", window)
            ):
                _mark("first_supported_text_ms")
            _label_tail = window[-16:]

        # E3 admission (issue #518): generation-phase budget, shared by every
        # chat/instant consumer. When the chat route already holds the
        # route-level CHAT gate for this request (chat_gate_held), the engine
        # skips its own acquire — route+engine never double-acquire the same
        # key (explicit no-nesting contract; see app/services/admission.py).
        generation_admission_class = (
            AdmissionClass.INSTANT if mode == ChatMode.INSTANT else AdmissionClass.CHAT
        )
        generation_gate = AsyncExitStack()
        if not chat_gate_held():
            try:
                await generation_gate.enter_async_context(
                    get_admission_controller().admit(generation_admission_class)
                )
            except AdmissionRejected as exc:
                _merge_request_llm_failure(
                    {"status": "admission_rejected", "detail": str(exc)}
                )
                yield {
                    "type": "error",
                    "message": f"Generation admission rejected: {exc}",
                    "code": "ADMISSION_REJECTED",
                }
                return
        try:
            async with generation_gate:
                if stream:
                    async for chunk in self._stream_llm_response(
                        messages, client=active_client, max_tokens=effective_max_tokens,
                        temperature=temperature,
                        finish_reason_capture=llm_finish_reason_capture,
                        distillation_provenance=distillation_provenance,
                        rebuild_prompt=build_chat_prompt,
                    ):
                        chunk_type = chunk.get("type", "unknown")
                        logger.debug("[query] Yielding '%s' chunk (stream)", chunk_type)
                        if chunk_type == "content":
                            assembled_response.append(chunk.get("content", ""))
                            _note_content(chunk.get("content", ""))
                        yield chunk
                else:
                    async for chunk in self._get_llm_response(
                        messages, client=active_client, max_tokens=effective_max_tokens,
                        temperature=temperature,
                        stream_provider=stream_provider,
                        finish_reason_capture=llm_finish_reason_capture,
                        distillation_provenance=distillation_provenance,
                        rebuild_prompt=build_chat_prompt,
                    ):
                        chunk_type = chunk.get("type", "unknown")
                        logger.debug("[query] Yielding '%s' chunk (non-stream)", chunk_type)
                        if chunk_type == "content":
                            assembled_response.append(chunk.get("content", ""))
                            _note_content(chunk.get("content", ""))
                        yield chunk
        except AdmissionRejected as exc:
            _merge_request_llm_failure(
                {"status": "admission_rejected", "detail": str(exc)}
            )
            yield {
                "type": "error",
                "message": f"Generation admission rejected: {exc}",
                "code": "ADMISSION_REJECTED",
            }
            return
        # E3 telemetry (issue #518): measured generation stage duration and
        # the provider outcome for this turn (ok/partial/unavailable/empty).
        get_telemetry().record_stage(
            current_turn_id() or "",
            "generation",
            time.perf_counter() - _generation_started,
        )
        _final_status = (_request_llm_metrics.get() or {}).get("status")
        try:
            get_telemetry().record_provider_call(
                "llm", _status_to_outcome(_final_status)
            )
        except ValueError:  # pragma: no cover — closed outcome set
            logger.debug("unmapped provider status %r", _final_status)

        # FULL-ENH-01 (issue #511 B2): surface the provider-reported
        # finish_reason (e.g. "length" — the answer was cut by the output
        # token budget) from the active client's metrics: log it at INFO
        # (value only, no content) and record it on the trace. No new SSE
        # event types — trace/log surfacing only.
        llm_finish_reason = llm_finish_reason_capture.get(
            "finish_reason"
        )
        if llm_finish_reason is None:
            # Fallback for mocked clients that bypass the helper capture.
            llm_finish_reason = (
                getattr(active_client, "last_metrics", None) or {}
            ).get("finish_reason")
        if llm_finish_reason:
            logger.info("LLM finish_reason=%s", llm_finish_reason)
            trace.finish_reason = llm_finish_reason

        # Citation parsing for the trace (does not modify content; the
        # chat route does the user-visible repair).
        full_response = "".join(assembled_response)
        cited_sources, cited_memories = parse_citations(full_response)
        cited_wikis = parse_wiki_citations(full_response)
        cited_kms = parse_kms_citations(full_response)
        trace.cited_sources = cited_sources
        trace.cited_memories = cited_memories
        trace.wiki_cited = cited_wikis

        # Determine answer source mode for trace
        if cited_wikis and not cited_sources:
            trace.answer_source_mode = "wiki" if not cited_memories else "mixed"
        elif cited_memories and not cited_sources and not cited_wikis:
            trace.answer_source_mode = "memory"
        elif cited_sources and not cited_wikis:
            trace.answer_source_mode = "documents"
        elif cited_wikis or cited_sources or cited_memories:
            trace.answer_source_mode = "mixed"
        else:
            trace.answer_source_mode = "abstain"

        # Yield done message with sources. Pass cited_labels so that
        # memories_used contains only memories the assistant actually cited.
        # _build_done_message (and the file-hash SELECT it runs) is sync, so it
        # is dispatched off the event loop — review F-04.
        rendered_labels = offered_by_prompt.get(llm_finish_reason_capture.get("prompt_id"))

        def only_rendered(labels: set[str]) -> set[str]:
            return labels if rendered_labels is None else labels & rendered_labels

        done_msg = await asyncio.to_thread(
            self._build_done_message,
            relevant_chunks,
            memories,
            score_type,
            hybrid_status,
            fts_exceptions,
            rerank_status,
            variants_dropped,
            exact_match_promoted,
            token_pack_stats,
            cited_labels=only_rendered(cited_memory_labels(full_response)),
            wiki_candidates=wiki_evidence,
            cited_wiki_labels=only_rendered(set(cited_wikis)),
            kms_candidates=kms_evidence,
            cited_kms_labels=only_rendered(set(cited_kms)),
        )
        done_msg["published_kms_in_context"] = _published_kms_in_context(
            kms_evidence or [], rendered_labels
        )
        if rendered_labels is not None:
            done_msg["sources"] = [
                source for source in done_msg["sources"]
                if source.get("source_label") in rendered_labels
            ]
        # Issue #1343: the sources of the prompt actually sent, then the
        # label->chunk mapping, cited revisions and the ``cited`` stage.
        ledger.record("prompt_shed", done_msg.get("sources") or [])
        _finalize_ledger(ledger, done_msg.get("sources") or [], full_response)
        # Abstention decision (issue #510 RAG-007) — explicit and structural,
        # never a substring guess over the prose: a true abstention is an
        # answer with NO citations AND no citable evidence; any citation
        # means the model answered from evidence; anything else is
        # "unavailable" (flag not meaningful) rather than guessed.
        if cited_sources or cited_memories or cited_wikis or cited_kms:
            abstention_decision: Optional[bool] = False
        elif not done_msg.get("sources") and not done_msg.get("memories_used") \
                and not done_msg.get("wiki_used") and not done_msg.get("kms_used"):
            # #715 T1-32-K-01: a retrieval-degraded turn (fallback_reason set)
            # never offered the model evidence to decide over — that is
            # "unavailable", not a legitimate "nothing relevant" decision.
            # Cited answers keep the explicit False above: citing
            # memories/wiki/kms during document degradation is a real decision.
            abstention_decision = None if fallback_reason else True
        else:
            abstention_decision = None
        done_msg["answer_contract"] = build_answer_contract(
            full_response,
            sources=done_msg.get("sources", []),
            memories_used=done_msg.get("memories_used", []),
            wiki_used=done_msg.get("wiki_used", []),
            kms_used=done_msg.get("kms_used", []),
            abstention_decision=abstention_decision,
        )
        # Currency warnings surface in the serialized answer payload (issue
        # #510 AC-17) so freshness is user-visible, not only a prompt hint.
        if currency_warnings:
            done_msg["currency_warnings"] = list(currency_warnings)
        # Citation-mode enforcement (issue #510 UI-004): "required" must not
        # silently return an ordinary uncited answer — emit an explicit
        # enforcement status consumers can display.
        if active_citation_mode == "required":
            # Label-set membership for EVERY citation family (issue #709 /
            # T1-32-K-03): a label is a valid citation only if it names an
            # actually-provided item of its own family. Parsed labels that do
            # not resolve — a phantom [M9] with no memories offered, [W4] past
            # the wiki evidence count, [S99] past the source count — must not
            # count toward "satisfied". (The agentic path enforces S-family
            # membership only; extending phantom checks there is tracked
            # separately — do not read parity into this comment.)
            from app.services.citation_validator import _CITATION_RE

            offered_labels = {
                "S": {
                    s.get("source_label")
                    for s in done_msg.get("sources", [])
                    if s.get("source_label")
                },
                "M": {f"M{i + 1}" for i in range(len(memories))},
                "W": {
                    ev.label_placeholder
                    for ev in (wiki_evidence or [])
                },
                "K": {
                    ev.label_placeholder
                    for ev in (kms_evidence or [])
                },
            }
            offered_labels = {
                kind: only_rendered(labels) for kind, labels in offered_labels.items()
            }
            parsed_by_kind: Dict[str, set] = {
                "S": set(),
                "M": set(),
                "W": set(),
                "K": set(),
            }
            for kind, num in _CITATION_RE.findall(full_response or ""):
                if kind in parsed_by_kind:
                    parsed_by_kind[kind].add(f"{kind}{num}")
            phantom_labels = {
                label
                for kind, offered in offered_labels.items()
                for label in parsed_by_kind.get(kind, set()) - offered
            }
            has_valid_citation = any(
                parsed_by_kind[kind] & offered_labels[kind]
                for kind in parsed_by_kind
            )
            # Citations can only be required when citable evidence was
            # offered at all — documents, memories, wiki, or KMS.
            any_citable_evidence = any(offered_labels.values())
            if any_citable_evidence and (
                not has_valid_citation or phantom_labels
            ):
                if phantom_labels:
                    detail = (
                        "Citations were required but the answer cites labels "
                        "that were not offered: "
                        + ", ".join(sorted(phantom_labels))
                        + "."
                    )
                else:
                    detail = (
                        "Citations were required but the answer contains no "
                        "valid citation labels."
                    )
                done_msg["citation_enforcement"] = {
                    "mode": "required",
                    "status": "missing_citations",
                    "detail": detail,
                }
            else:
                done_msg["citation_enforcement"] = {
                    "mode": "required",
                    "status": "satisfied",
                }
        done_msg["llm_metrics"] = dict(_request_llm_metrics.get() or {})
        # Populate final-source labels on the trace for evaluation tooling.
        trace.final_sources = [
            s.get("source_label", "") for s in done_msg.get("sources", []) if s.get("source_label")
        ]
        trace.final_memories = [
            m.get("memory_label", "") for m in done_msg.get("memories_used", []) if m.get("memory_label")
        ]
        # Run citation validation against the assembled response.
        try:
            validation = repair_against_sources_and_memories(
                full_response,
                done_msg.get("sources", []),
                done_msg.get("memories_used", []),
                wiki_evidence=done_msg.get("wiki_used", []),
                kms_evidence=done_msg.get("kms_used", []),
            )
            trace.invalid_citations = list(validation.invalid_citations)
            trace.answer_supported = (
                validation.has_any_citation or not validation.has_evidence
            ) and not validation.uncited_factual_warning
        except Exception:  # pragma: no cover — defensive
            trace.invalid_citations = []
            trace.answer_supported = None

        # Citation confidence scoring and unverifiable-claims (FR-004).
        # Build an INTERNAL support-text registry from the authoritative
        # relevant_chunks (raw/proxy evidence + offline description + validated
        # query observation). Wire-facing source metadata does not carry a `text`
        # key; scoring must use this internal registry (issue #462). Lexical/Jaccard
        # overlap here is support-scoring only — never pixel-level entailment.
        #
        # Issue #714: a SECOND registry maps every cited non-document label
        # (M#/W#/K#) to the evidence BODY the prompt rendered for it — memory
        # `content` (rendered inline by PromptBuilderService.build_messages),
        # wiki `claim_text or excerpt` (prompt_builder.format_wiki_evidence),
        # KMS `excerpt or summary` (prompt_builder.format_kms_evidence).
        # Bodies only, by necessity: EVERY family's rendered block embeds the
        # label token itself — "[W1] Title…", "[K1] Title…", "[M1] <memory>…"
        # — and _tokenize strips punctuation, so scoring the full rendered
        # block would put token "w1"/"m1" in both the claim and evidence sets
        # and force Jaccard > 0 for every citation, breaking the zero-overlap
        # contract. The registries hold only offered-and-cited
        # evidence (memories_used/wiki_used/kms_used are built by intersecting
        # candidates with cited labels), so phantom labels never reach scoring —
        # the same label-membership base as repair_against_sources_and_memories.
        # Empty bodies score a natural 0.0 (flagged, not omitted). #716 ships
        # the ESCAPING half of rendered-evidence parity: every registry body
        # is normalized with html.unescape() on the model side so entity
        # encoding cancels regardless of whether the model echoed the
        # escaped prompt fragments or emitted natural characters (PRR-003
        # feedback: escaping the evidence side instead INVERTED the score
        # for natural-character answers — 0.875 became 0.4545 on the probe
        # pair). Sources stay RAW (wiki_curator's keep-source-raw pattern).
        # The S#-arm SOURCE divergence (raw_text vs distilled text) stays
        # with PR 9's disclosed limitation.
        try:
            support_texts: List[str] = []
            for index, chunk in enumerate(relevant_chunks, start=1):
                if rendered_labels is not None and f"S{index}" not in rendered_labels:
                    support_texts.append("")  # Preserve positional labels after shedding.
                    continue
                parts: List[str] = []
                raw = chunk.metadata.get("raw_text") or chunk.text
                if raw:
                    parts.append(raw)
                if getattr(chunk, "description", None):
                    parts.append(chunk.description)
                if getattr(chunk, "vision_observation", None):
                    parts.append(chunk.vision_observation)
                support_texts.append("\n".join(parts))
            support_by_label: Dict[str, str] = {}
            for mem in done_msg.get("memories_used", []) or []:
                label = mem.get("memory_label")
                if label:
                    support_by_label[label] = mem.get("content") or ""
            for ev in done_msg.get("wiki_used", []) or []:
                label = ev.get("wiki_label")
                if label:
                    support_by_label[label] = (
                        ev.get("claim_text") or ev.get("excerpt") or ""
                    )
            for ev in done_msg.get("kms_used", []) or []:
                label = ev.get("kms_label")
                if label:
                    support_by_label[label] = (
                        ev.get("excerpt") or ev.get("summary") or ""
                    )
            confidence_result = score_citations(
                html.unescape(full_response),
                support_texts,
                sentence_provenance=distillation_provenance,
                support_texts_by_label=support_by_label,
            )
            trace.citation_confidence = confidence_result.citation_confidence
            trace.unverifiable_claims = list(confidence_result.unverifiable_claims)
        except Exception:  # pragma: no cover — defensive
            trace.citation_confidence = {}
            trace.unverifiable_claims = []

        # Issue #1343: evidence ledger + stage timings on the trace.
        _mark("completion_ms")
        trace.evidence = ledger.to_dict()
        trace.timings = dict(timings)

        # Always log the trace; embed in done payload only when the operator
        # opts in via ``settings.rag_trace_in_response``.
        trace.log()
        if settings.rag_trace_in_response:
            done_msg["trace"] = trace.to_dict()

        # SC-015/SC-017: expose A/B experiment metadata at top level of done
        # message so chat.py can read it regardless of rag_trace_in_response.
        done_msg["prompt_version"] = trace.prompt_version
        done_msg["ab_experiment_id"] = trace.ab_experiment_id
        done_msg["ab_variant"] = trace.ab_variant

        # SC-009: expose citation confidence + unverifiable claims at top level
        # so chat.py's SSE done payload carries them to the frontend.
        done_msg["citation_confidence"] = trace.citation_confidence
        done_msg["unverifiable_claims"] = list(trace.unverifiable_claims)
        done_msg["fusion_used"] = trace.fusion_used

        logger.info(
            "[query] Yielding 'done': sources_count=%d, memories_used=%d",
            len(done_msg.get("sources", [])),
            len(done_msg.get("memories_used", [])),
        )
        yield done_msg

    # ------------------------------------------------------------------
    # FR-002 part 2: Multi-sub-query orchestration + RRF fusion
    # ------------------------------------------------------------------

    async def _orchestrate_sub_query_retrieval(
        self,
        plan: List[str],
        vault_id: Optional[int],
        user_input: str,
        effective_alpha: float,
        variants_dropped: List[str],
        effective_initial_top_k: int,
        effective_reranker_top_n: int,
        active_client: Optional[Any],
        mode: Optional[Any],
        retrieval_mode: Optional[str] = None,
        filter_expr: Optional[str] = None,
        original_query_text: Optional[str] = None,
        original_query_embedding: Optional[List[float]] = None,
    ) -> Tuple[List[Dict[str, Any]], bool, List[str], str, Optional[str], Optional[bool], str, str]:
        """Dispatch independent retrieval for each sub-query and fuse via RRF.

        Called when ``len(plan) > 1`` after query planning (FR-002 part 1).
        Each sub-query is embedded and retrieved independently; results are
        fused using Reciprocal Rank Fusion (RRF, k=60) and deduplicated by
        identity (``source_dedup_key``) before being returned for downstream
        distillation.

        RAG-DEEP-02 (issue #511 B2): identical plan strings are deduplicated
        before fan-out (order preserved), and when
        ``settings.retrieval_consolidated_rerank`` is enabled the fan-out
        retrievals run with ``defer_rerank=True`` so that ONE consolidated
        rerank call runs after fusion + identity dedup + the top-k cap
        instead of N per-sub-query rerank calls against the same user
        question.

        Args:
            plan: List of sub-query strings from QueryPlanner.plan().
            vault_id: Vault scope for retrieval.
            user_input: The retrieval query text for this fan-out — the
                follow-up rewrite threaded from query() (the raw input when
                no rewrite fired). Drives every seam inside: the per-sub-query
                BM25/FTS ``query_text``, the consolidated rerank ``query``,
                the fusion CRAG evaluator, and the all-failed fallback
                single-query retrieval (including the reuse check against
                ``original_query_text``).
            effective_alpha: Hybrid search alpha weight.
            variants_dropped: Accumulated list of variant types that failed.
            effective_initial_top_k: Initial retrieval top-k.
            effective_reranker_top_n: Reranker top-n.
            active_client: LLM client for reranking/CRAG evaluation.
            mode: Chat mode.
            original_query_text: Text of the original retrieval query as
                embedded by query() (RAG-DEEP-01); used to detect reuse.
            original_query_embedding: Embedding of ``original_query_text``
                computed by query(); a sub-query with the same text reuses
                it instead of embedding the same string twice.

        Returns:
            Tuple of (fused_vector_results, fusion_applied, failed_sub_queries,
            score_type, relevance_hint, rerank_success, hybrid_status,
            rerank_status). ``fusion_applied`` is True when RRF was applied;
            False when falling back to single-query retrieval.
            ``failed_sub_queries`` lists sub-query strings that failed.
            ``rerank_success`` reflects the single consolidated rerank call
            when consolidation is enabled (True/False from that call, None
            when unattempted/disabled); otherwise True if any sub-query had
            rerank_success=True.
            ``hybrid_status`` is the most-enabled hybrid status across sub-queries.
            ``rerank_status`` is "ok" if any sub-query had "ok", else "fallback"
            if any had "fallback", else "disabled".
        """
        # Deduplicate identical plan strings before fan-out, preserving
        # order: string-identical sub-queries produce identical embeddings,
        # searches and (without consolidation) rerank calls — pure repeated
        # provider work with no additional evidence (RAG-DEEP-02).
        unique_plan: List[str] = []
        seen_plan: Set[str] = set()
        for sq in plan:
            if sq in seen_plan:
                continue
            seen_plan.add(sq)
            unique_plan.append(sq)
        if len(unique_plan) < len(plan):
            logger.info(
                "[_orchestrate_sub_query_retrieval] %d sub-queries → %d after "
                "deduplicating identical plan strings",
                len(plan),
                len(unique_plan),
            )

        consolidated_rerank = bool(settings.retrieval_consolidated_rerank)

        logger.info(
            "[_orchestrate_sub_query_retrieval] %d sub-queries to orchestrate",
            len(unique_plan),
        )

        # Phase 1: Embed each sub-query independently.
        async def _embed_sub_query(sq: str) -> Tuple[str, Optional[List[float]], Optional[str]]:
            if (
                original_query_embedding is not None
                and original_query_text is not None
                and sq == original_query_text
            ):
                # RAG-DEEP-01: the original retrieval query was already
                # embedded by query() — reuse that embedding instead of
                # embedding the same string a second time.
                return sq, original_query_embedding, None
            try:
                emb = await self.embedding_service.embed_single(sq)
                return sq, emb, None
            except Exception as exc:
                # Sub-query text is user-derived — keep it out of default
                # (WARNING) logs; DEBUG carries the truncated text (#710).
                logger.warning(
                    "[_orchestrate_sub_query_retrieval] sub-query embedding failed (%s)",
                    exc,
                )
                logger.debug(
                    "[_orchestrate_sub_query_retrieval] failed sub-query text: %s",
                    sq[:60],
                )
                return sq, None, str(exc)

        # E3 admission (issue #518): sub-query embeds share the process-wide
        # embedding budget; the coroutines are built inside the admitted
        # context so a rejection never leaves un-awaited coroutines behind.
        async with get_admission_controller().admit(AdmissionClass.EMBEDDING):
            embed_tasks = [_embed_sub_query(sq) for sq in unique_plan]
            embed_results = await asyncio.gather(
                *embed_tasks, return_exceptions=True
            )

        # Collect successful embeddings; track failures.
        sub_query_embeddings: List[Tuple[str, List[float]]] = []
        failed_sub_queries: List[str] = []
        for i, result in enumerate(embed_results):
            if isinstance(result, BaseException):
                sq = unique_plan[i] if i < len(unique_plan) else f"<sub_query_{i}>"
                failed_sub_queries.append(sq)
                logger.warning(
                    "[_orchestrate_sub_query_retrieval] embed task %d raised: %s",
                    i,
                    result,
                )
                logger.debug(
                    "[_orchestrate_sub_query_retrieval] failed sub-query text (task %d): %s",
                    i,
                    sq[:60],
                )
            else:
                sq, emb, exc = result
                if emb is None:
                    failed_sub_queries.append(sq)
                    if exc:
                        logger.warning(
                            "[_orchestrate_sub_query_retrieval] sub-query embedding failed: %s",
                            exc,
                        )
                        logger.debug(
                            "[_orchestrate_sub_query_retrieval] failed sub-query text: %s",
                            sq[:60],
                        )
                else:
                    sub_query_embeddings.append((sq, emb))

        # Fallback embedding of the retrieval query for the two all-failed
        # paths below — reuse the query()-level original embedding when the
        # text matches (RAG-DEEP-01). With a follow-up rewrite active,
        # original_query_text IS the rewrite, so the reuse check keys on the
        # rewrite, not the raw user input.
        async def _fallback_embedding() -> List[float]:
            if (
                original_query_embedding is not None
                and original_query_text is not None
                and user_input == original_query_text
            ):
                return original_query_embedding
            async with get_admission_controller().admit(
                AdmissionClass.EMBEDDING
            ):
                return await self.embedding_service.embed_single(user_input)

        # If ALL sub-query embeddings failed, fall back to single-query retrieval.
        if not sub_query_embeddings:
            if self.maintenance_mode:
                # OPS-005 (issue #494) defense-in-depth: never fall back to
                # document retrieval while the RAG index is under maintenance —
                # mirror the single-query maintenance gate's empty indication.
                return (
                    [],
                    False,
                    failed_sub_queries,
                    "distance",
                    None,
                    None,
                    "disabled",
                    "disabled",
                )
            logger.warning(
                "[_orchestrate_sub_query_retrieval] all sub-query embeddings failed, "
                "falling back to single-query retrieval",
            )
            single_emb = await _fallback_embedding()
            (
                vector_results,
                relevance_hint,
                eval_result,
                rerank_success,
                score_type,
                hybrid_status,
                fts_exceptions,
                rerank_status,
                variants_dropped_out,
                exact_match_promoted,
                token_pack_stats,
            ) = await self._execute_retrieval(
                [("original", single_emb)],
                user_input,
                vault_id,
                effective_alpha=effective_alpha,
                variants_dropped=variants_dropped,
                override_initial_top_k=effective_initial_top_k,
                override_reranker_top_n=effective_reranker_top_n,
                active_client=active_client,
                mode=mode,
                retrieval_mode=retrieval_mode,
                filter_expr=filter_expr,
            )
            return vector_results, False, failed_sub_queries, score_type, relevance_hint, rerank_success, hybrid_status, rerank_status

        # Phase 2: Run retrieval for each sub-query independently.
        # RAG-DEEP-02: with consolidation enabled, the fan-out skips the
        # per-sub-query rerank (defer_rerank=True) — ONE consolidated rerank
        # runs after fusion (Phase 4 below) instead.
        retrieval_tasks: List[Tuple[str, asyncio.Task]] = []
        # Issue #1343: one child ledger per sub-query (no shared mutation
        # under gather); each task binds its own child in its copied context.
        parent_ledger = active_ledger()
        child_ledgers: List[Optional[EvidenceLedger]] = []

        async def _with_child_ledger(child: Optional[EvidenceLedger], coro):
            with bind_ledger(child):
                return await coro

        for sq_index, (sq, emb) in enumerate(sub_query_embeddings):
            child_ledger = (
                parent_ledger.child(f"subquery_{sq_index}")
                if parent_ledger is not None
                else None
            )
            child_ledgers.append(child_ledger)
            task = asyncio.create_task(_with_child_ledger(child_ledger,
                self._execute_retrieval(
                    [(sq, emb)],
                    user_input,
                    vault_id,
                    effective_alpha=effective_alpha,
                    variants_dropped=list(variants_dropped),
                    override_initial_top_k=effective_initial_top_k,
                    override_reranker_top_n=effective_reranker_top_n,
                    active_client=active_client,
                    mode=mode,
                    skip_evaluation=True,
                    defer_rerank=consolidated_rerank,
                    retrieval_mode=retrieval_mode,
                    filter_expr=filter_expr,
                )
            ))
            retrieval_tasks.append((sq, task))

        gathered = await asyncio.gather(
            *[task for _, task in retrieval_tasks], return_exceptions=True
        )

        per_sub_results: List[List[Dict[str, Any]]] = []
        for i, result in enumerate(gathered):
            sq = retrieval_tasks[i][0] if i < len(retrieval_tasks) else f"<sub_query_{i}>"
            if isinstance(result, SearchSemaphoreTimeoutError):
                # OPS-006 (issue #494/#715 T1-32-S2-01): a search-capacity
                # timeout on ANY sub-query is a server-busy signal for the
                # whole turn — propagate it before fusion (and before the
                # all-failed fallback re-contends the same saturated
                # semaphore a second time) so the outer handlers surface the
                # documented 503 contract.
                raise result
            if isinstance(result, BaseException):
                failed_sub_queries.append(sq)
                logger.warning(
                    "[_orchestrate_sub_query_retrieval] sub-query retrieval failed: %s",
                    result,
                )
                logger.debug(
                    "[_orchestrate_sub_query_retrieval] failed sub-query text: %s",
                    sq[:60],
                )
                per_sub_results.append([])
            else:
                # Unpack the 12-element tuple; vector_results is at index 0.
                vr = result[0] if result else []
                per_sub_results.append(vr)

        successful_results = [r for r in per_sub_results if r]
        if not successful_results:
            if self.maintenance_mode:
                # OPS-005 (issue #494) defense-in-depth: never fall back to
                # document retrieval while the RAG index is under maintenance —
                # mirror the single-query maintenance gate's empty indication.
                return (
                    [],
                    False,
                    failed_sub_queries,
                    "distance",
                    None,
                    None,
                    "disabled",
                    "disabled",
                )
            logger.warning(
                "[_orchestrate_sub_query_retrieval] all sub-query retrievals failed, "
                "falling back to single-query retrieval",
            )
            single_emb = await _fallback_embedding()
            (
                vector_results,
                relevance_hint,
                eval_result,
                rerank_success,
                score_type,
                hybrid_status,
                fts_exceptions,
                rerank_status,
                variants_dropped_out,
                exact_match_promoted,
                token_pack_stats,
            ) = await self._execute_retrieval(
                [("original", single_emb)],
                user_input,
                vault_id,
                effective_alpha=effective_alpha,
                variants_dropped=variants_dropped,
                override_initial_top_k=effective_initial_top_k,
                override_reranker_top_n=effective_reranker_top_n,
                active_client=active_client,
                mode=mode,
                retrieval_mode=retrieval_mode,
                filter_expr=filter_expr,
            )
            return vector_results, False, failed_sub_queries, score_type, relevance_hint, rerank_success, hybrid_status, rerank_status

        # Phase 3: RRF fusion of per-sub-query results (k=60, uniform weights).
        # Deduplicate by (file_id, text) after fusion.
        fused = rrf_fuse(
            successful_results,
            k=_SUB_QUERY_RRF_K,
            limit=None,
        )
        # Issue #1343 ledger: the parent's ``search`` is the union of every
        # sub-query's search; drops inside a sub-query resolve via children.
        for child_ledger in child_ledgers:
            if child_ledger is not None:
                record_stage("search", child_ledger.stages.get("search", []))
        record_stage("subquery_fuse", fused)

        # Deduplicate preserving RRF rank order (first-seen wins). Identity-aware
        # key (issue #462): artifact proxids with identical proxy text but distinct
        # artifact ids must NOT collapse.
        seen: Set[tuple] = set()
        deduped: List[Dict[str, Any]] = []
        for record in fused:
            key = source_dedup_key(
                record.get("file_id", ""), record.get("text", ""), record.get("metadata")
            )
            if key not in seen:
                seen.add(key)
                deduped.append(record)
        record_stage("identity_dedup", deduped)

        # Cap to effective_initial_top_k to match standard retrieval path sizing.
        deduped = deduped[:effective_initial_top_k]
        record_stage("initial_cap", deduped)

        logger.info(
            "[_orchestrate_sub_query_retrieval] fused %d sub-query result lists "
            "→ %d raw fused → %d after dedup",
            len(successful_results),
            len(fused),
            len(deduped),
        )

        # Extract score_type and relevance_hint from the first successful retrieval.
        first_result = None
        for result in gathered:
            if not isinstance(result, BaseException) and result:
                first_result = result
                break
        score_type = "distance"
        relevance_hint: Optional[str] = None
        if first_result is not None:
            score_type = first_result[4] if len(first_result) > 4 else "distance"
            relevance_hint = first_result[1] if len(first_result) > 1 else None

        # Aggregate rerank_success, hybrid_status, and rerank_status from sub-queries.
        # rerank_success: True if ANY sub-query had rerank_success=True (index 3).
        # hybrid_status: most "enabled" value across sub-queries (index 5).
        # rerank_status: "ok" if any sub-query had "ok", else "fallback", else "disabled".
        agg_rerank_success: Optional[bool] = None
        agg_hybrid_status: str = "disabled"
        agg_rerank_status: str = "disabled"
        for result in gathered:
            if isinstance(result, BaseException) or not result:
                continue
            # index 3: rerank_success
            rs = result[3] if len(result) > 3 else None
            if rs is True:
                agg_rerank_success = True
            # index 5: hybrid_status
            hs = result[5] if len(result) > 5 else "disabled"
            if hs == "both" and agg_hybrid_status != "both":
                agg_hybrid_status = "both"
            elif hs == "dense_only" and agg_hybrid_status == "disabled":
                agg_hybrid_status = "dense_only"
            # index 7: rerank_status
            rrs = result[7] if len(result) > 7 else "disabled"
            if rrs == "ok":
                agg_rerank_status = "ok"
            elif rrs == "fallback" and agg_rerank_status == "disabled":
                agg_rerank_status = "fallback"

        # Phase 4 (RAG-DEEP-02): one consolidated rerank over the fused,
        # identity-deduped, capped set. The fan-out above ran with
        # defer_rerank=True, so this single call against the user's actual
        # question decides rerank_success/score_type/rerank_status for the
        # whole orchestration (same derivation rules as _execute_retrieval:
        # True → "rerank"/"ok", False → "distance"/"fallback",
        # None → "distance"/"disabled").
        if consolidated_rerank:
            agg_rerank_success = None
            if self.reranking_enabled and self.reranking_service and deduped:
                try:
                    async with get_admission_controller().admit(
                        AdmissionClass.RERANKING
                    ):
                        reranked_chunks, consolidated_success = (
                            await self.reranking_service.rerank(
                                query=user_input,
                            chunks=deduped,
                            top_n=effective_reranker_top_n,
                        )
                    )
                    if reranked_chunks:
                        deduped = reranked_chunks
                    agg_rerank_success = consolidated_success
                    logger.info(
                        "[_orchestrate_sub_query_retrieval] consolidated rerank: "
                        "%d chunks in → %d out (success=%s)",
                        len(fused),
                        len(deduped),
                        consolidated_success,
                    )
                except ProviderPolicyError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[_orchestrate_sub_query_retrieval] consolidated rerank "
                        "failed, keeping fused order: %s",
                        exc,
                    )
                    # #715 T1-32-K-06 (sibling): attempted-and-failed maps to
                    # "fallback" here too, mirroring _execute_retrieval's
                    # exception semantics, never the turned-off "disabled".
                    agg_rerank_success = False
                record_stage("consolidated_rerank", deduped)
            score_type = "rerank" if agg_rerank_success else "distance"
            if agg_rerank_success is True:
                agg_rerank_status = "ok"
            elif agg_rerank_success is False:
                agg_rerank_status = "fallback"
            else:
                agg_rerank_status = "disabled"

        return deduped, True, failed_sub_queries, score_type, relevance_hint, agg_rerank_success, agg_hybrid_status, agg_rerank_status

    async def _execute_retrieval(
        self,
        query_embeddings: List[Tuple[str, List[float]]],
        user_input: str,
        vault_id: Optional[int],
        effective_alpha: float = 0.6,
        variants_dropped: List[str] = None,
        override_initial_top_k: Optional[int] = None,
        override_reranker_top_n: Optional[int] = None,
        active_client: Optional[LLMClient] = None,
        mode: Optional["ChatMode"] = None,
        skip_evaluation: bool = False,
        defer_rerank: bool = False,
        retrieval_mode: Optional[str] = None,
        filter_expr: Optional[str] = None,
        override_top_k: Optional[int] = None,
    ) -> tuple[List[Dict[str, Any]], Optional[str], str, Optional[bool], str, str, int, str, List[str], bool, Dict[str, int]]:
        """Execute vector search and retrieval evaluation.

        Args:
            query_embeddings: List of (variant_type, embedding) tuples to search
            user_input: Query text for the lexical (BM25/FTS) arm, the
                reranker, and the CRAG evaluator. Callers pass the retrieval
                query for their route: query() passes the follow-up rewrite
                (``retrieval_query``); the eval/retrieve_sources surfaces
                pass their own query verbatim.
            vault_id: Optional vault ID to filter by
            effective_alpha: Hybrid search alpha weight
            variants_dropped: List of variant types that failed embedding (e.g., step_back, hyde)
            defer_rerank: Skip the Phase 1b rerank and return with
                rerank_success=None / score_type="distance" (RAG-DEEP-02,
                issue #511 B2). Used by the multi-sub-query orchestration,
                which reranks ONCE over the consolidated fused set after
                fan-out; the return-tuple shape is unchanged.
            retrieval_mode: Per-query retrieval control (issue #510 UI-004);
                "semantic" = dense-only, "keyword" = pure BM25 (alpha 0.0),
                None/"auto" = settings-driven hybrid. Callers inside query()
                pass the request's controls explicitly (PR #523 review
                PRR-001: no per-request engine state — instance attributes
                raced across concurrent requests on the shared singleton).
            filter_expr: LanceDB filter expression (issue #510 AC-16).
                Passed explicitly by query()-internal callers; standalone
                retrieval surfaces (retrieve_sources, eval) pass None for
                engine defaults.
            override_top_k: Per-call replacement for ``retrieval_top_k``
                (fetch size when reranking is off, and the final cap). The
                agentic RetrievalTool passes its ``top_k`` argument here
                instead of mutating the shared engine (issue #1343).

        Returns:
            Tuple of (vector_results, relevance_hint, eval_result, rerank_success, score_type,
            hybrid_status, fts_exceptions, rerank_status, variants_dropped, exact_match_promoted,
            token_pack_stats)
        """
        final_top_k = (
            override_top_k if override_top_k is not None else self.retrieval_top_k
        )
        logger.info(
            "[_execute_retrieval] ENTER: vault_id=%s, top_k=%s, query_embeddings=%d",
            vault_id,
            final_top_k,
            len(query_embeddings),
        )
        # OPS-005 (issue #494) / #715 T1-32-K-08: single choke point. Every
        # retrieval surface (standard query, multi-sub-query fan-out, eval,
        # retrieve_sources' document kinds, agentic RetrievalTool) reaches the
        # store through here, so the maintenance gate belongs here rather than
        # at each call site. Callers absorb the raise: query()'s upstream gates
        # keep their fallback-answer UX, retrieve_eval_results surfaces
        # ``unavailable``, retrieve_sources records the kind as failed, and
        # RetrievalTool returns a failed ToolResult.
        if self.maintenance_mode:
            raise RAGEngineError("RAG index is under maintenance")
        # Controls arrive exclusively via explicit parameters (PR #523 review
        # PRR-001): the former per-query engine-state fallback read
        # self._active_* instance attributes that raced across concurrent
        # requests on the shared singleton.
        # Ensure variants_dropped is always a list (never None)
        if variants_dropped is None:
            variants_dropped = []
        eval_result = "CONFIDENT"
        rerank_success: Optional[bool] = None
        fts_exceptions = 0  # Initialize before try in case get_fts_exceptions() raises
        final_relevance_hint: Optional[str] = None  # Initialize before try block
        # #715 T1-32-S-06: request-scoped FTS attribution window. Opened below
        # just before the search tasks are created, closed in the finally after
        # the diagnostics read — never left dangling on a raised path.
        fts_attribution_token = None

        # Phase 1: Search phase - original query failures propagate immediately
        vector_results = []
        try:
            effective_initial = (
                override_initial_top_k
                if override_initial_top_k is not None
                else self.initial_retrieval_top_k
            )
            fetch_k = (
                effective_initial
                if self.reranking_enabled
                else final_top_k
            )
            top_k_value = fetch_k if fetch_k is not None else final_top_k

            # Search with all query embeddings concurrently and fuse results.
            # retrieval_mode (issue #510 UI-004) overrides the hybrid
            # settings per query: "semantic" = dense-only (hybrid off),
            # "keyword" = pure lexical (hybrid on, alpha 0.0 → BM25-only
            # RRF weighting); None/"auto" keeps the configured behavior.
            if retrieval_mode == "semantic":
                _hybrid = False
                _alpha = effective_alpha
            elif retrieval_mode == "keyword":
                _hybrid = True
                _alpha = 0.0
            else:
                _hybrid = self.hybrid_search_enabled
                _alpha = effective_alpha
            _top_k = int(top_k_value) if top_k_value is not None else 10
            _vault = str(vault_id) if vault_id is not None else None
            # #715 T1-32-S-06: open the per-request FTS attribution window
            # BEFORE the search tasks exist — gather-created Tasks inherit the
            # buffer object through their copied context, so every increment
            # inside this request's searches lands on this request's buffer.
            fts_attribution_token, _fts_buffer = start_request_fts_attribution()
            search_tasks = [
                self.vector_store.search(
                    embedding_tuple[1],  # Extract embedding from (variant_type, embedding) tuple
                    _top_k,
                    vault_id=_vault,
                    query_text=user_input,
                    hybrid=_hybrid,
                    hybrid_alpha=_alpha,
                    filter_expr=filter_expr,
                )
                for embedding_tuple in query_embeddings
            ]
            gather_results = await asyncio.gather(*search_tasks, return_exceptions=True)
            all_results = []
            for i, result in enumerate(gather_results):
                variant_type = query_embeddings[i][0] if i < len(query_embeddings) else f"variant_{i}"
                if isinstance(result, SearchSemaphoreTimeoutError):
                    # OPS-006 (issue #494): a search-capacity timeout is a
                    # server-busy signal for EVERY variant type (including
                    # paraphrase/step_back/hyde) — propagate it so the outer
                    # handlers surface HTTP 503 instead of degrading to
                    # generation with no documents. The ``except
                    # SearchSemaphoreTimeoutError: raise`` at the end of this
                    # search phase passes it through unchanged.
                    raise result
                if isinstance(result, BaseException):
                    # ORIGINAL QUERY FAILURE: propagate error immediately
                    if variant_type == 'original':
                        raise RAGEngineError(f"Original query vector search failed: {result}") from result

                    # Paraphrase/step_back/hyde failure: log and track
                    logger.warning(
                        "[_execute_retrieval] vector search variant=%d failed: %s",
                        i, result,
                    )
                    if variant_type not in variants_dropped:
                        variants_dropped.append(variant_type)
                    all_results.append([])  # Degrade gracefully — use empty result for failed variant
                else:
                    all_results.append(result)
                    logger.debug(
                        "[_execute_retrieval] vector_store.search() variant=%d (%s) returned %d results",
                        i,
                        variant_type,
                        len(result),
                    )
            # Issue #1343 ledger: every row any variant surfaced.
            record_stage("search", [row for rows in all_results for row in rows])

            # Compute recency scores for tiebreaking in multi-query fusion
            recency_scores: Optional[Dict[str, float]] = None
            if settings.retrieval_recency_weight > 0.0 and len(all_results) > 1:
                dates: Dict[str, float] = {}
                for result_list in all_results:
                    for record in result_list:
                        uid = record.get("id", "")
                        if not uid:
                            continue
                        metadata = self._normalize_metadata(record.get("metadata", {}))
                        proc_at = metadata.get("processed_at") or record.get(
                            "processed_at"
                        )
                        if proc_at:
                            try:
                                dates[uid] = datetime.fromisoformat(
                                    str(proc_at)
                                ).timestamp()
                            except (ValueError, TypeError):
                                pass
                if len(dates) > 1:
                    min_ts = min(dates.values())
                    max_ts = max(dates.values())
                    span = max_ts - min_ts or 1.0
                    recency_scores = {
                        uid: (ts - min_ts) / span for uid, ts in dates.items()
                    }

            # Capture top-1 from original query for exact-match promotion (before fusion modifies ordering)
            original_top1_id = None
            exact_match_promoted = False
            if all_results and all_results[0]:
                original_top1_id = all_results[0][0].get("id") if all_results[0] else None

            # Fuse results from all query variants using RRF with configurable k and per-arm weights
            if len(all_results) > 1:
                # Build per-arm weights based on variant types
                # query_embeddings is a list of (variant_type, embedding) tuples
                if not settings.rrf_legacy_mode:
                    weight_map = {
                        'original': settings.rrf_weight_original,
                        'step_back': settings.rrf_weight_stepback,
                        'hyde': settings.rrf_weight_hyde,
                    }
                    variant_weights = []
                    filtered_results = []
                    for i, result_list in enumerate(all_results):
                        variant_type = query_embeddings[i][0] if i < len(query_embeddings) else 'original'
                        w = weight_map.get(variant_type, settings.rrf_weight_original)
                        if w > 0.0:
                            variant_weights.append(w)
                            filtered_results.append(result_list)
                    fusion_k = settings.multi_query_rrf_k
                else:
                    # Legacy mode: k=60, uniform weights, no filtering
                    variant_weights = None
                    filtered_results = all_results
                    fusion_k = 60

                vector_results = rrf_fuse(
                    filtered_results,
                    k=fusion_k,
                    limit=fetch_k,
                    weights=variant_weights,
                    recency_scores=recency_scores,
                    recency_weight=settings.retrieval_recency_weight,
                )
                logger.info(
                    "Fused results from %d query variants: %d results",
                    len(all_results),
                    len(vector_results),
                )

                # Exact-match promotion: ensure original query's top-1 dense result
                # is not completely demoted out of top-5 by variant fusion math
                exact_match_promoted = False
                if (
                    settings.exact_match_promote
                    and not settings.rrf_legacy_mode
                    and original_top1_id is not None
                    and len(vector_results) >= 5
                ):
                    top5_ids = {r.get("id") for r in vector_results[:5]}
                    if original_top1_id not in top5_ids:
                        # Find the original top-1 in fused results
                        promote_idx = None
                        for idx, r in enumerate(vector_results):
                            if r.get("id") == original_top1_id:
                                promote_idx = idx
                                break
                        if promote_idx is not None:
                            # Promote to rank 5 (index 4) — a nudge, not a crown.
                            # Exact string match does not override semantic ranking;
                            # rank 5 keeps it in the Primary Evidence window.
                            promoted_record = vector_results.pop(promote_idx)
                            vector_results.insert(4, promoted_record)
                            exact_match_promoted = True
                            logger.info(
                                "Exact-match promotion: moved original top-1 from position %d to rank 5",
                                promote_idx,
                            )
                record_stage("fuse", vector_results)
            else:
                vector_results = all_results[0] if all_results else []
                exact_match_promoted = False

            # Log vector search results
            logger.info(
                "Vector search: vault_id=%s, top_k=%d, results=%d, distances=%s",
                vault_id,
                top_k_value,
                len(vector_results),
                [r.get("_distance") for r in vector_results[:3]]
                if vector_results
                else "N/A",
            )

            # Phase 1b: Reranking (if enabled) - also part of search phase.
            # defer_rerank: the orchestration caller reranks the consolidated
            # fused set itself, so the per-call rerank is skipped here and
            # rerank_success stays None (score_type "distance") until the
            # caller's single consolidated call derives the final values.
            if (
                self.reranking_enabled
                and self.reranking_service
                and vector_results
                and not defer_rerank
            ):
                try:
                    # E3 admission (issue #518): reranker-device budget. An
                    # AdmissionRejected is caught by the existing graceful
                    # handler below — rerank is skipped, scores stay distance.
                    async with get_admission_controller().admit(
                        AdmissionClass.RERANKING
                    ):
                        reranked_chunks, rerank_success = (
                            await self.reranking_service.rerank(
                                query=user_input,
                                chunks=vector_results,
                                top_n=(
                                    override_reranker_top_n
                                    if override_reranker_top_n is not None
                                    else self.reranker_top_n
                                ),
                            )
                        )
                    if reranked_chunks:
                        vector_results = reranked_chunks
                    logger.info(
                        "[_execute_retrieval] After reranking: result_count=%d",
                        len(vector_results),
                    )
                except ProviderPolicyError:
                    raise
                except Exception as e:
                    logger.warning("Reranking failed, using original results: %s", e)
                    # #715 T1-32-K-06: the rerank WAS attempted and failed —
                    # that maps to status "fallback", not "disabled" (the
                    # turned-off value), so operators can tell a reranker
                    # outage from a configuration choice.
                    rerank_success = False
                record_stage("rerank", vector_results)

            # Determine final rerank_success value
            # rerank_success is set inside the reranking block (from unpacking)
            # or remains None if reranking wasn't attempted
            if not self.reranking_enabled:
                # Reranking is globally disabled
                rerank_success = None
            elif rerank_success is None:
                # We attempted reranking but exception occurred, so no success value from service
                rerank_success = None
            else:
                # rerank_success is the boolean from the service (True=succeeded, False=fallback)
                # Keep the value as-is
                pass
            logger.debug(
                "[_execute_retrieval] Rerank success: %s",
                rerank_success,
            )

            # Compute score_type from actual rerank_success (not config flag)
            if rerank_success:
                score_type = "rerank"
            else:
                score_type = "distance"

            # Compute hybrid_status from the EFFECTIVE per-query hybrid flag
            # (#715 T1-32-K-06): retrieval_mode "semantic" resolves _hybrid to
            # False above, and reporting "both"/"dense_only" for a dense-only
            # query would claim a lexical arm that never ran.
            if not _hybrid:
                hybrid_status = "disabled"
            else:
                # Check if any result has _fts_status='ok'
                has_fts_ok = any(
                    r.get("_fts_status") == "ok" for r in vector_results
                )
                hybrid_status = "both" if has_fts_ok else "dense_only"

            # Get FTS exceptions (call ONCE per query — resets counter)
            fts_exceptions = self.vector_store.get_fts_exceptions()

            # Compute rerank_status string from rerank_success boolean
            if rerank_success is True:
                rerank_status = "ok"
            elif rerank_success is False:
                rerank_status = "fallback"
            else:
                rerank_status = "disabled"

        except RAGEngineError:
            # Re-raise original query search failures immediately
            raise
        except SearchSemaphoreTimeoutError:
            # Propagate search semaphore timeouts so callers can return 503
            raise
        except ProviderPolicyError:
            # Draft-only egress denials must settle the compile with their
            # policy code, never degrade to partial results (#1443).
            raise
        except Exception as search_error:
            # Handle paraphrase/search task failures - log and return empty results
            logger.warning(
                "[_execute_retrieval] Search phase exception: %s, using partial results",
                search_error,
            )
            vector_results = []
            rerank_success = None
            score_type = "distance"
            hybrid_status = "disabled"
            fts_exceptions = 0
            rerank_status = "disabled"
            exact_match_promoted = False
            ledger = active_ledger()
            if ledger is not None:
                ledger.gate = "search_error"
        finally:
            # #715 T1-32-S-06: close the attribution window on every exit
            # path. On the normal path the get_fts_exceptions() read above
            # has already consumed this request's buffer; on a raised path
            # the unconsumed buffer is simply discarded.
            if fts_attribution_token is not None:
                end_request_fts_attribution(fts_attribution_token)
                fts_attribution_token = None

        # Phase 2: Evaluation/post-processing phase (only reached if search succeeds with results)
        token_pack_stats: Dict[str, int] = {
            "token_pack_included": 0,
            "token_pack_skipped": 0,
            "token_pack_truncated": 0,
        }
        if vector_results:
            try:
                # Token packing (only if we have results)
                if settings.context_max_tokens > 0:
                    # Build temp RAGSource objects with first-class artifact
                    # identity lifted from the proxy metadata (P2, issue #462) so
                    # identity survives packing. metadata may be a JSON string at
                    # this stage; artifact_fields_from_metadata is defensive.
                    temp_sources = [
                        RAGSource(
                            text=r.get("text", ""),
                            file_id=str(r.get("file_id", "")),
                            score=r.get("_distance", 0.0),
                            metadata=r.get("metadata", {}),
                            **artifact_fields_from_metadata(r.get("metadata", {})),
                        )
                        for r in vector_results
                    ]
                    packed_sources, token_pack_stats = self._pack_context_by_token_budget(
                        temp_sources, settings.context_max_tokens
                    )
                    # Rebuild vector_results in packed_sources ORDER (preserves
                    # reranker ranking). Identity-aware key (issue #462): distinct
                    # artifact proxies with identical proxy text must not collapse.
                    _key_to_result: Dict[tuple, Any] = {}
                    for r in vector_results:
                        k = source_dedup_key(
                            r.get("file_id", ""), r.get("text", ""), r.get("metadata")
                        )
                        if k not in _key_to_result:  # first-seen wins (reranker order)
                            _key_to_result[k] = r
                    vector_results = [
                        _key_to_result[packed.artifact_identity_key()]
                        for packed in packed_sources
                        if packed.artifact_identity_key() in _key_to_result
                    ]
                    logger.info(
                        "Token packing: %d results → %d results (budget=%d tokens, "
                        "included=%d, skipped=%d, truncated=%d)",
                        len(temp_sources),
                        len(packed_sources),
                        settings.context_max_tokens,
                        token_pack_stats["token_pack_included"],
                        token_pack_stats["token_pack_skipped"],
                        token_pack_stats["token_pack_truncated"],
                    )
                    record_stage("token_pack", vector_results)

                # Final limit to retrieval_top_k (or the per-call override)
                vector_results = vector_results[:final_top_k]
                record_stage("top_k_cap", vector_results)

                # Retrieval evaluation (CRAG-style self-evaluation)
                relevance_hint_eval: Optional[str] = None
                from app.models.chat_mode import ChatMode  # local to avoid cycles
                skip_retrieval_evaluation = (
                    mode == ChatMode.INSTANT
                    and settings.instant_skip_retrieval_evaluation
                )
                if (
                    settings.retrieval_evaluation_enabled
                    and active_client is not None
                    and not skip_retrieval_evaluation
                    and not skip_evaluation
                ):
                    try:
                        # Read once: a concurrent save can change which lane
                        # the accessor returns (issue #1246).
                        aux = self.aux_llm_client
                        evaluator_key = id(aux)
                        if evaluator_key not in self._retrieval_evaluators:
                            self._retrieval_evaluators[evaluator_key] = RetrievalEvaluator(
                                aux
                            )
                        retrieval_evaluator = self._retrieval_evaluators[evaluator_key]
                        eval_result = await retrieval_evaluator.evaluate(
                            user_input, vector_results
                        )
                        if eval_result == "NO_MATCH":
                            if logger.isEnabledFor(logging.DEBUG):
                                logger.debug(
                                    "Retrieval evaluation: NO_MATCH for query '%s'",
                                    user_input,
                                )
                            relevance_hint_eval = "Note: The retrieved documents may not be directly relevant to your query."
                        elif eval_result == "AMBIGUOUS":
                            if logger.isEnabledFor(logging.DEBUG):
                                logger.debug(
                                    "Retrieval evaluation: AMBIGUOUS for query '%s'",
                                    user_input,
                                )
                    except Exception as e:
                        logger.warning("Retrieval evaluation failed: %s", e)
                # Final relevance_hint from evaluation, or None
                final_relevance_hint = relevance_hint_eval

            except Exception as eval_error:
                logger.warning("Post-retrieval evaluation failed: %s", eval_error)
                # Continue with original results if evaluation fails
                # NOTE: Do NOT reset exact_match_promoted here — if promotion already
                # succeeded (modifying vector_results ordering), the flag must remain True.

        # Compute score_type from actual rerank_success (not config flag)
        if rerank_success:
            score_type = "rerank"
        else:
            score_type = "distance"

        # hybrid_status was already derived inside the search try-block from
        # the EFFECTIVE per-query hybrid flag (#715 T1-32-K-06); the former
        # second derivation here was flag-blind (self.hybrid_search_enabled)
        # and unconditionally overwrote that value before the return, so the
        # per-query fix never reached callers. Removed — the in-try value is
        # authoritative, including on the except path (which sets
        # "disabled").

        # Compute rerank_status string from rerank_success boolean
        if rerank_success is True:
            rerank_status = "ok"
        elif rerank_success is False:
            rerank_status = "fallback"
        else:
            rerank_status = "disabled"

        return vector_results, final_relevance_hint, eval_result, rerank_success, score_type, hybrid_status, fts_exceptions, rerank_status, variants_dropped, exact_match_promoted, token_pack_stats

    async def _stream_llm_response(
        self,
        messages: List[Dict[str, str]],
        client: Optional[LLMClient] = None,
        max_tokens: int = 32768,
        temperature: Optional[float] = None,
        finish_reason_capture: Optional[Dict[str, Any]] = None,
        distillation_provenance: Optional[list] = None,
        rebuild_prompt: Optional[Callable[[LLMClient], List[Dict[str, str]]]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Stream LLM response chunks.

        Args:
            messages: List of message dictionaries
            client: Override LLM client (defaults to self.llm_client for back-compat).
            max_tokens: Max output tokens for the model.

        Yields:
            Response chunks as dictionaries.

        Error Contract:
            When the LLM raises LLMError during streaming, this method yields
            an error dict ``{'type': 'error', 'message': str(exc), 'code': 'LLM_ERROR'}``
            instead of raising. The generator completes normally after the error chunk.
            This prevents mid-stream exceptions from killing the SSE connection.
        """
        target = client or self.llm_client
        last_error: Optional[LLMError] = None
        chain = self._fallback_clients(target)
        if not chain:
            # Every candidate is a cleared lane's parked client (issue #1246).
            no_lane = LLMError("no configured chat lane")
            _merge_request_llm_failure(
                {"status": "error", "error": str(no_lane), "stream": True}
            )
            yield {"type": "error", "message": str(no_lane), "code": "LLM_ERROR"}
            return
        for candidate in chain:
            emitted_content = False
            try:
                # Forward an explicit per-request temperature when provided
                # (issue #510 CHAT-003); omitted keeps the provider default.
                candidate_messages, candidate_output = self._candidate_request(
                    candidate, target, max_tokens, messages, rebuild_prompt
                )
                stream_kwargs: Dict[str, Any] = {"max_tokens": candidate_output}
                if temperature is not None:
                    stream_kwargs["temperature"] = temperature
                # Cross-lane fallback: the answer comes from the other mode's
                # model. The client re-badges (and the route persists) the
                # mode only once this candidate yields visible content, so a
                # fallback that itself fails never relabels the turn.
                pending_mode = self._fallback_mode(candidate, target)
                async for chunk in candidate.chat_completion_stream(
                    candidate_messages, **stream_kwargs
                ):
                    if isinstance(chunk, ReasoningDelta):
                        # Issue #554: provider reasoning rides a distinct
                        # chunk type; it is NOT user-visible answer content,
                        # so it must not set ``emitted_content`` (a stream
                        # that produced only reasoning still counts as a
                        # failed visible answer and falls through to the
                        # next fallback client below).
                        yield {"type": "reasoning_delta", "text": chunk.text}
                        continue
                    if pending_mode is not None:
                        yield {"type": "mode", "mode": pending_mode}
                        pending_mode = None
                    if not emitted_content and finish_reason_capture is not None and rebuild_prompt is not None:
                        # Preserve evidence identity even if a visible stream fails later.
                        finish_reason_capture["prompt_id"] = id(candidate_messages)
                    emitted_content = True
                    yield {"type": "content", "content": chunk}

                # Reasoning models can finish a stream having emitted only
                # provider-side reasoning_content, which LLMClient correctly
                # withholds from users. Treat that as a failed visible answer
                # and continue to the next configured client instead of
                # persisting a blank assistant message.
                if not emitted_content:
                    last_error = LLMError("LLM stream completed without user-visible content")
                    logger.warning(
                        "[_stream_llm_response] Empty visible response from %s; trying fallback",
                        getattr(candidate, "base_url", "<unknown>"),
                    )
                    continue

                metrics = dict(getattr(candidate, "last_metrics", {}) or {})
                if candidate is not target:
                    metrics["fallback_from"] = getattr(target, "base_url", None)
                self._last_llm_metrics = metrics
                _set_request_llm_metrics(metrics)
                self._last_distillation_provenance = list(
                    distillation_provenance or []
                )
                if finish_reason_capture is not None:
                    finish_reason_capture["finish_reason"] = metrics.get(
                        "finish_reason"
                    )
                return
            except LLMError as exc:
                last_error = exc
                if emitted_content:
                    logger.error("[_stream_llm_response] LLMError after content: %s", exc)
                    _merge_request_llm_failure(
                        dict(getattr(candidate, "last_metrics", {}) or {})
                        or {"status": "error", "error": str(exc), "stream": True}
                    )
                    yield {"type": "error", "message": str(exc), "code": "LLM_ERROR"}
                    return
                logger.warning(
                    "[_stream_llm_response] LLMError before content from %s: %s",
                    getattr(candidate, "base_url", "<unknown>"),
                    exc,
                )
        if last_error is not None:
            metrics = dict(getattr(candidate, "last_metrics", {}) or {})
            if metrics.get("status") in (None, "ok"):
                metrics.update(status="error", error=str(last_error), stream=True)
            _merge_request_llm_failure(metrics)
            yield {"type": "error", "message": str(last_error), "code": "LLM_ERROR"}

    async def _get_llm_response(
        self,
        messages: List[Dict[str, str]],
        client: Optional[LLMClient] = None,
        max_tokens: int = 32768,
        temperature: Optional[float] = None,
        finish_reason_capture: Optional[Dict[str, Any]] = None,
        distillation_provenance: Optional[list] = None,
        rebuild_prompt: Optional[Callable[[LLMClient], List[Dict[str, str]]]] = None,
        stream_provider: bool = False,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Get non-streaming LLM response.

        Args:
            messages: List of message dictionaries
            client: Override LLM client (defaults to self.llm_client for back-compat).
            max_tokens: Max output tokens for the model.

        Yields:
            Response content dictionary

        Raises:
            RAGEngineError: If the LLM call fails with LLMError. Unlike
                _stream_llm_response which yields error dicts, this method
                propagates failures as exceptions to the caller.
        """
        target = client or self.llm_client
        last_error: Optional[LLMError] = None
        chain = self._fallback_clients(target)
        if not chain:
            # Every candidate is a cleared lane's parked client (issue #1246).
            no_lane = LLMError("no configured chat lane")
            _merge_request_llm_failure({"status": "error", "error": str(no_lane)})
            raise RAGEngineError(f"LLM chat failed: {no_lane}") from no_lane
        for candidate in chain:
            try:
                # Forward an explicit per-request temperature when provided
                # (issue #510 CHAT-003); omitted keeps the provider default.
                candidate_messages, candidate_output = self._candidate_request(
                    candidate, target, max_tokens, messages, rebuild_prompt
                )
                completion_kwargs: Dict[str, Any] = {"max_tokens": candidate_output}
                if temperature is not None:
                    completion_kwargs["temperature"] = temperature
                if stream_provider:
                    # Buffer one candidate at a time. If it fails after text,
                    # discard its buffer and let the next candidate answer.
                    content = "".join([
                        chunk async for chunk in candidate.chat_completion_stream(
                            candidate_messages, **completion_kwargs
                        ) if not isinstance(chunk, ReasoningDelta)
                    ])
                else:
                    content = await candidate.chat_completion(
                        candidate_messages, **completion_kwargs
                    )
                # Same visible-answer contract as _stream_llm_response,
                # classified at the content level (the streaming sibling
                # tracks emitted chunks instead of a completed string): a
                # blank (or reasoning-only) completion is a failed visible
                # answer, not a success to persist as an empty 200.
                if not content or not content.strip():
                    last_error = LLMError(
                        "LLM completion returned no user-visible content"
                    )
                    logger.warning(
                        "[_get_llm_response] Empty visible response from %s; trying fallback",
                        getattr(candidate, "base_url", "<unknown>"),
                    )
                    continue
                metrics = dict(getattr(candidate, "last_metrics", {}) or {})
                if candidate is not target:
                    metrics["fallback_from"] = getattr(target, "base_url", None)
                    logger.warning(
                        "LLM fallback succeeded: %s -> %s",
                        getattr(target, "base_url", "<unknown>"),
                        getattr(candidate, "base_url", "<unknown>"),
                    )
                self._last_llm_metrics = metrics
                _set_request_llm_metrics(metrics)
                self._last_distillation_provenance = list(
                    distillation_provenance or []
                )
                if finish_reason_capture is not None:
                    if rebuild_prompt is not None:
                        finish_reason_capture["prompt_id"] = id(candidate_messages)
                    finish_reason_capture["finish_reason"] = metrics.get(
                        "finish_reason"
                    )
                yield {"type": "content", "content": content}
                return
            except LLMError as exc:
                last_error = exc
                logger.warning(
                    "LLM candidate failed: %s: %s",
                    getattr(candidate, "base_url", "<unknown>"),
                    exc,
                )
        if last_error is not None:
            metrics = dict(getattr(candidate, "last_metrics", {}) or {})
            if metrics.get("status") in (None, "ok"):
                metrics.update(status="error", error=str(last_error))
            _merge_request_llm_failure(metrics)
            raise RAGEngineError(f"LLM chat failed: {last_error}") from last_error

    def _candidate_context_limit(self, candidate: LLMClient) -> Optional[int]:
        """Read the loaded client's pins and apply the optional app context cap."""
        ollama_pin = getattr(candidate, "num_ctx", None)
        if candidate is self._instant_client_override and ollama_pin is None:
            thinking = self.thinking_client
            # Unified Instant shares the loaded Thinking model, but carries
            # no Ollama residency settings of its own.
            if (
                candidate is not thinking
                and getattr(candidate, "base_url", None)
                and candidate.base_url == getattr(thinking, "base_url", None)
                and candidate.model == getattr(thinking, "model", None)
            ):
                ollama_pin = getattr(thinking, "num_ctx", None)
        limits = [
            value for value in (
                ollama_pin,
                getattr(candidate, "context_length", None),
                settings.model_context_tokens if settings.prompt_budget_enabled is True else None,
            )
            if type(value) is int and value > 0
        ]
        return min(limits) if limits else None

    @staticmethod
    def _requested_candidate_output(
        candidate: LLMClient, target: LLMClient, max_tokens: int
    ) -> int:
        own = getattr(candidate, "max_tokens", None)
        if candidate is not target and type(own) is int and own > 0:
            return min(max_tokens, own)
        return max_tokens

    @staticmethod
    def _candidate_output_reserve(limit: int, requested: int) -> int:
        reserve = settings.prompt_reserve_output_tokens
        if type(reserve) is not int or reserve < 1:
            return 1
        return max(1, min(reserve, requested, limit // 2))

    def _candidate_request(
        self,
        candidate: LLMClient,
        target: LLMClient,
        max_tokens: int,
        messages: List[Dict[str, str]],
        rebuild_prompt: Optional[Callable[[LLMClient], List[Dict[str, str]]]],
    ) -> Tuple[List[Dict[str, str]], int]:
        try:
            available = self._candidate_max_tokens(candidate, target, max_tokens, messages)
        except LLMError:
            if candidate is target or rebuild_prompt is None:
                raise
        else:
            limit = self._candidate_context_limit(candidate)
            if candidate is target or rebuild_prompt is None or limit is None:
                return messages, available
            requested = self._requested_candidate_output(candidate, target, max_tokens)
            if available >= self._candidate_output_reserve(limit, requested):
                return messages, available
        # Recover output headroom on a smaller fallback where the prompt
        # can be reduced. The final fit still allows protected evidence.
        rebuilt = rebuild_prompt(candidate)
        return rebuilt, self._candidate_max_tokens(candidate, target, max_tokens, rebuilt)

    def _candidate_max_tokens(
        self,
        candidate: LLMClient,
        target: LLMClient,
        max_tokens: int,
        messages: List[Dict[str, str]],
    ) -> int:
        """Cap the requested output using the actual prompt and candidate window."""
        max_tokens = self._requested_candidate_output(candidate, target, max_tokens)
        limit = self._candidate_context_limit(candidate)
        if limit is None:
            return max_tokens
        remaining = limit - chat_prompt_token_count(messages)
        if remaining < 1:
            raise LLMError("Chat prompt exceeds the available model context")
        return min(max_tokens, remaining)

    def _fallback_mode(self, candidate: LLMClient, target: LLMClient) -> Optional[str]:
        """Chat mode a fallback ``candidate`` serves, when it crosses lanes."""
        instant = self._instant_client_override
        thinking = self.thinking_client
        if candidate is target or instant is None or instant is thinking:
            return None
        if target is thinking and candidate is instant:
            return "instant"
        if target is instant and candidate is thinking:
            return "thinking"
        return None

    def _fallback_clients(self, primary: LLMClient) -> List[LLMClient]:
        """Return primary plus distinct fallback clients in configured mode order.

        LLM-002 (issue #494): the dedup key is (base_url, model), so a
        same-endpoint fallback running a DIFFERENT model is still tried.
        Exact duplicates (same url AND model) still collapse to one entry.
        Clients without a usable base_url attribute (test fakes) fall back to
        an identity-based key so distinct fakes are never collapsed.

        Clients of lanes whose endpoint pair a settings save cleared are
        dropped from every position, the primary included (issue #1246). The
        result is empty when no configured lane remains; both callers turn
        that into their ``no configured chat lane`` error.
        """
        instant_override = self._instant_client_override
        thinking_override = self._thinking_client_override
        candidates = [
            primary,
            instant_override or self.llm_client,
            thinking_override or self.llm_client,
            self.llm_client,
        ]
        # Clients of lanes whose endpoint pair a settings save cleared (the
        # parked clients, issue #1246) are never tried, not even as the
        # primary. ``self.llm_client`` is the Thinking lane's client.
        cleared: List[LLMClient] = []
        if instant_override is not None and not instant_endpoint_configured(settings):
            cleared.append(instant_override)
        if not thinking_endpoint_configured(settings):
            cleared.extend(c for c in (thinking_override, self.llm_client) if c is not None)
        out: List[LLMClient] = []
        seen: set[tuple] = set()
        for candidate in candidates:
            if candidate is None:
                continue
            if any(candidate is c for c in cleared):
                continue
            url = getattr(candidate, "base_url", None)
            if url:
                key = (url, getattr(candidate, "model", None))
            else:
                key = (str(id(candidate)),)
            if key in seen:
                continue
            seen.add(key)
            out.append(candidate)
        return out

    def _serialize_source_candidates(
        self, relevant_chunks: List[RAGSource]
    ) -> List[Dict[str, Any]]:
        """Serialize chunks exactly as done.sources does: to_source_metadata
        with 1-based source labels. evidence_type is NOT set here; it is a
        done-time distinction assigned only for final sources.

        Issue #800 AC8 (F13d/F13e): the answer-time ``files.file_hash``
        snapshot is attached HERE — the final-source serialization seam both
        the candidates payload and the done sources flow through, after
        filtering/window expansion by construction. ``attach_file_hashes``
        is write-once per chunk, so the second serialization (done sources)
        can never refresh a snapshot the first (candidates) took before a
        files-table replacement.

        This does a synchronous pooled SELECT, so it MUST be dispatched off the
        event loop by the caller (``asyncio.to_thread`` at both call sites —
        issue #1153/#800 review F-04): an earlier revision ran it directly in the
        async stream generator and under pool exhaustion ``pool.get`` waited up
        to ~15s on the loop, stalling every concurrent request.

        When every chunk already carries the write-once ``_file_hash`` key
        (the done path re-serializes the same chunk objects the candidate path
        stamped), the SELECT is skipped entirely — the second checkout is pure
        waste.
        """
        if any("_file_hash" not in chunk.metadata for chunk in relevant_chunks):
            try:
                pool = _get_pool()
                with pool.connection() as conn:
                    attach_file_hashes(relevant_chunks, conn)
            except Exception as exc:  # noqa: BLE001 — defensive
                # Enrichment must never break serialization: unenriched chunks
                # keep the explicit missing-marker (None) instead.
                logger.debug("file-hash enrichment skipped: %s", exc)
                for chunk in relevant_chunks:
                    if "_file_hash" not in chunk.metadata:
                        chunk.metadata["_file_hash"] = None
        return [
            self.document_retrieval.to_source_metadata(chunk, source_index=idx + 1)
            for idx, chunk in enumerate(relevant_chunks)
        ]

    def _build_done_message(
        self,
        relevant_chunks: List[RAGSource],
        memories: List[Any],
        score_type: str,
        hybrid_status: str,
        fts_exceptions: int,
        rerank_status: str,
        variants_dropped: List[str] = None,
        exact_match_promoted: bool = False,
        token_pack_stats: Optional[Dict[str, int]] = None,
        cited_labels: Optional[set] = None,
        wiki_candidates: Optional[List[Any]] = None,
        cited_wiki_labels: Optional[set] = None,
        kms_candidates: Optional[List[Any]] = None,
        cited_kms_labels: Optional[set] = None,
    ) -> Dict[str, Any]:
        """Build the final done message with sources.

        Args:
            relevant_chunks: Filtered relevant chunks
            memories: Retrieved memories
            score_type: Score type used ("rerank" or "distance")
            hybrid_status: Hybrid search status ("disabled", "dense_only", or "both")
            fts_exceptions: Number of FTS exceptions encountered
            rerank_status: Reranking status ("ok", "fallback", or "disabled")
            variants_dropped: Query variant types that failed embedding/search
            exact_match_promoted: Whether exact-match promotion was triggered
            token_pack_stats: Token packing counters (included, skipped, truncated)

        Returns:
            Done message dictionary
        """
        _pack_stats = token_pack_stats or {
            "token_pack_included": 0,
            "token_pack_skipped": 0,
            "token_pack_truncated": 0,
        }
        retrieval_debug: Dict[str, Any] = {
            "max_distance_threshold": self.max_distance_threshold,
            "vector_metric": self.vector_metric,
            "retrieval_top_k": self.retrieval_top_k,
            "hybrid_status": hybrid_status,
            "fts_exceptions": fts_exceptions,
            "rerank_status": rerank_status,
            "variants_dropped": variants_dropped or [],
            "exact_match_promoted": exact_match_promoted if settings.exact_match_promote else None,
            "token_pack_included": _pack_stats["token_pack_included"],
            "token_pack_skipped": _pack_stats["token_pack_skipped"],
            "token_pack_truncated": _pack_stats["token_pack_truncated"],
        }

        # Split into primary and supporting (same split as prompt builder)
        primary_count = calculate_primary_count(len(relevant_chunks))

        sources = self._serialize_source_candidates(relevant_chunks)
        for idx, source_meta in enumerate(sources):
            source_meta["evidence_type"] = (
                "primary" if idx < primary_count else "supporting"
            )

        # Build structured memories_used list with stable [M#] labels.
        # Memories are not document sources — they get their own label space.
        # Only memories whose label was actually cited in the response are
        # included; injected-but-uncited candidates are excluded so that
        # memories_used means "evidence the assistant used," not "candidates
        # that were available." Original label numbers are preserved to match
        # the [M#] references in the response text.
        memories_used: List[Dict[str, Any]] = []
        for idx, mem in enumerate(memories):
            label = f"M{idx + 1}"
            if cited_labels is not None and label not in cited_labels:
                continue
            memories_used.append(
                {
                    "id": str(getattr(mem, "id", "")) or label,
                    "memory_label": label,
                    "content": getattr(mem, "content", "") or "",
                    "category": getattr(mem, "category", None),
                    "tags": getattr(mem, "tags", None),
                    "source": getattr(mem, "source", None),
                    "vault_id": getattr(mem, "vault_id", None),
                    "score": getattr(mem, "score", None),
                    "score_type": getattr(mem, "score_type", None) or "fts",
                    "created_at": getattr(mem, "created_at", None),
                    "updated_at": getattr(mem, "updated_at", None),
                    # Issue #1168: downstream consumers (the query wiki
                    # compile job, session reads) must tell a personal
                    # memory from a shared one without re-reading the row.
                    "scope": getattr(mem, "scope", None),
                    "created_by": getattr(mem, "created_by", None),
                }
            )

        # Build wiki_used: only wiki evidence whose label was cited in the response
        wiki_used: List[Dict[str, Any]] = []
        if wiki_candidates and cited_wiki_labels:
            for ev in wiki_candidates:
                if ev.label_placeholder in cited_wiki_labels:
                    wiki_used.append(ev.to_dict())

        # Build kms_used: only KMS evidence whose label was cited in the response
        kms_used: List[Dict[str, Any]] = []
        if kms_candidates and cited_kms_labels:
            for ev in kms_candidates:
                if ev.label_placeholder in cited_kms_labels:
                    kms_used.append(ev.to_dict())

        return {
            "type": "done",
            "sources": sources,
            "memories_used": memories_used,
            "wiki_used": wiki_used,
            "kms_used": kms_used,
            "retrieval_debug": retrieval_debug,
            "score_type": score_type,
            # Issue #1168 / PR #1300: memories_used lists only CITED memories,
            # but an uncited sentence may still restate a personal memory
            # that was in the prompt. The chat route reads this (never sends
            # it to the client) so the query wiki compile keeps only the
            # sentences citing a non-personal source.
            "personal_memory_in_context": any(
                getattr(mem, "scope", None) == "personal" for mem in memories
            ),
            # The [M#] labels of every RETRIEVED personal memory, cited or
            # not (labels follow the prompt order above). The chat route
            # reads this (never sends it to the client) to drop the sentences
            # citing them, grouped citations such as "[M1, M2]" included,
            # before the wiki compile.
            "personal_memory_labels": [
                f"M{idx + 1}"
                for idx, mem in enumerate(memories)
                if getattr(mem, "scope", None) == "personal"
            ],
        }

    def _ensure_services(self) -> None:
        """Ensure extracted services are initialized.

        This handles edge cases where __init__ was patched or skipped (e.g., in tests).
        """
        if not hasattr(self, "document_retrieval") or self.document_retrieval is None:
            self.document_retrieval = DocumentRetrievalService(
                vector_store=getattr(self, "vector_store", None),
                max_distance_threshold=getattr(self, "max_distance_threshold", None),
                retrieval_top_k=getattr(self, "retrieval_top_k", None),
                retrieval_window=getattr(self, "retrieval_window", None),
            )
        if not hasattr(self, "prompt_builder") or self.prompt_builder is None:
            self.prompt_builder = PromptBuilderService()

    def _sync_document_retrieval_settings(self) -> None:
        """Push the engine's live settings into the DocumentRetrievalService.

        Called before any ``filter_relevant`` invocation so the service uses
        current values when settings have changed since construction (or when
        a test pinned values via ``engine.X = Y`` per-instance overrides).
        Without this sync, DocumentRetrievalService keeps the snapshot it
        captured at construction time.
        """
        self._ensure_services()
        self.document_retrieval.max_distance_threshold = self.max_distance_threshold
        self.document_retrieval.relevance_threshold = self.relevance_threshold
        self.document_retrieval.retrieval_top_k = self.retrieval_top_k
        self.document_retrieval.retrieval_window = self.retrieval_window

    # Backward compatibility methods - delegate to document_retrieval service
    async def _filter_relevant(
        self, results: List[Dict[str, Any]], top_k: Optional[int] = None
    ) -> List[RAGSource]:
        """Filter retrieved documents by relevance (backward compatibility).

        Syncs live settings from the engine to document_retrieval before each
        call so admin Settings UI changes and per-instance test overrides take
        effect without re-instantiating the service.
        """
        self._sync_document_retrieval_settings()
        return await self.document_retrieval.filter_relevant(results, top_k)

    def _pack_context_by_token_budget(
        self, chunks: List[RAGSource], max_tokens: int = 6000
    ) -> Tuple[List[RAGSource], Dict[str, int]]:
        """
        Pack context chunks by token budget, respecting max token limit.

        Strategy is controlled by settings.token_pack_strategy:

        - ``reserved_best_fit`` (default): Always includes the top
          ``min(3, len(chunks))`` chunks regardless of budget (never skipped).
          For remaining chunks, uses best-fit: a chunk that doesn't fit is
          *skipped* but evaluation continues for smaller subsequent chunks
          (no early ``break``).  Oversize reserved chunks are tracked in
          ``token_pack_truncated`` — they inflate the running total but are
          never dropped.

        - ``greedy`` (legacy): First-fit scan; stops entirely on first overflow
          (original behavior, kept for rollback).

        Args:
            chunks: List of RAGSource chunks to pack (in rank order).
            max_tokens: Approximate token budget (default 6000).

        Returns:
            Tuple of (packed_chunks, debug_stats) where debug_stats contains:
              - token_pack_included: count of chunks included
              - token_pack_skipped:  count of rank-4+ chunks that didn't fit
              - token_pack_truncated: count of reserved top-3 chunks whose
                                      token estimate exceeded the remaining budget
                                      (included anyway; no actual text modification)
        """
        _empty_stats: Dict[str, int] = {
            "token_pack_included": 0,
            "token_pack_skipped": 0,
            "token_pack_truncated": 0,
        }
        if not chunks:
            return [], _empty_stats

        strategy = settings.token_pack_strategy

        if strategy == "greedy":
            packed, token_count = [], 0
            for chunk in chunks:
                # ~3.5 chars/token for English; overestimates to prevent overflow
                chunk_tokens = _estimate_tokens(chunk.text)
                if token_count + chunk_tokens > max_tokens and packed:
                    break
                packed.append(chunk)
                token_count += chunk_tokens
            stats: Dict[str, int] = {
                "token_pack_included": len(packed),
                "token_pack_skipped": max(0, len(chunks) - len(packed)),
                "token_pack_truncated": 0,
            }
            return packed, stats

        # reserved_best_fit (default)
        n_reserved = min(3, len(chunks))
        reserved_chunks = chunks[:n_reserved]
        remaining_chunks = chunks[n_reserved:]

        packed = []
        token_count = 0
        truncated = 0

        # Phase 1: reserved top-N — always include, even if over budget.
        # Track when a reserved chunk pushes past the remaining budget.
        for chunk in reserved_chunks:
            chunk_tokens = _estimate_tokens(chunk.text)
            if token_count + chunk_tokens > max_tokens and packed:
                # Over budget for this reserved slot — include anyway, mark truncated.
                # (The LLM context window provides the final safety net.)
                truncated += 1
            packed.append(chunk)
            token_count += chunk_tokens

        # Phase 2: best-fit for rank 4+ — skip overflows but keep evaluating.
        skipped = 0
        for chunk in remaining_chunks:
            chunk_tokens = _estimate_tokens(chunk.text)
            if token_count + chunk_tokens <= max_tokens:
                packed.append(chunk)
                token_count += chunk_tokens
            else:
                skipped += 1
                # Intentionally no ``break``: continue checking smaller chunks.

        stats = {
            "token_pack_included": len(packed),
            "token_pack_skipped": skipped,
            "token_pack_truncated": truncated,
        }
        return packed, stats

    async def _check_supersession(self, sources: List[RAGSource]) -> Optional[str]:
        """Query SQLite to check if any retrieved files have been superseded by newer versions.

        Feature-flag gated by files table schema — only runs if supersedes_file_id column exists.
        """
        file_ids = list({src.file_id for src in sources if src.file_id})
        if not file_ids:
            return None

        # Use cached column existence check to avoid repeated PRAGMA probes
        if self._supersedes_column_exists is None:

            def _probe() -> bool:
                pool = _get_pool()
                with pool.connection() as conn:
                    cursor = conn.execute("PRAGMA table_info(files)")
                    columns = {row[1] for row in cursor.fetchall()}
                    return "supersedes_file_id" in columns

            try:
                self._supersedes_column_exists = await asyncio.to_thread(_probe)
            except Exception as exc:
                # Transient failure (pool exhaustion, locked DB) must NOT be
                # cached as "column absent" — leave the state unknown so the
                # next query re-probes (issue #510 RAG-008). Only successful
                # observations may populate the cache; a successful probe of
                # an absent column may still cache False.
                logger.warning(
                    "Supersession probe failed (will retry next query; suppressed): %s",
                    exc,
                )
                # self._supersedes_column_exists stays None (unknown).

        if not self._supersedes_column_exists:
            logger.debug(
                "Supersession check skipped: supersedes_file_id column not in files table"
            )
            return None

        try:

            def _query() -> list:
                pool = _get_pool()
                with pool.connection() as conn:

                    placeholders = ",".join("?" * len(file_ids))
                    # Issue #963 (site 5): 'partial' is a content-available
                    # state (#693/#793 semantics) — a truthfully-partial newer
                    # version exists and holds retrievable content, so the
                    # currency warning surfaces it exactly like an indexed
                    # successor. Indexed-only was pre-#693 drift, not design.
                    sql = (
                        f"SELECT id FROM files "
                        f"WHERE supersedes_file_id IN ({placeholders}) "
                        f"AND status IN ('indexed', 'partial')"
                    )
                    rows = conn.execute(sql, file_ids).fetchall()
                    return rows

            rows = await asyncio.to_thread(_query)
            if rows:
                # Ids and counts only: file names are user content and stay
                # out of the default logs (issue #1343 M3-04).
                logger.warning(
                    "Supersession warning: %d retrieved file(s) %s superseded by %d newer file(s) %s",
                    len(file_ids),
                    sorted(file_ids),
                    len(rows),
                    sorted(str(r[0]) for r in rows),
                )
                return (
                    "\u26a0\ufe0f Note: One or more retrieved documents may have been superseded by a "
                    "newer version in the knowledge base. Verify currency of information where critical."
                )
        except Exception as exc:
            logger.warning("Supersession check failed (suppressed): %s", exc)
        return None

    async def _check_supersession_file_ids(
        self, file_ids: List[str]
    ) -> Optional[str]:
        """Supersession check for already-serialized source dicts (agentic path).

        Same semantics as :meth:`_check_supersession` (including the shared
        ``_supersedes_column_exists`` cache and its no-caching-on-failure
        contract from issue #510 RAG-008), but accepts raw file-id strings so
        the agentic early-return can surface currency warnings without
        reconstructing RAGSource objects.
        """
        if not file_ids:
            return None
        # Reuse the RAGSource-based check via a minimal shim so the column
        # probe cache and failure semantics exist in exactly one place.
        shim_sources = [
            RAGSource(text="", file_id=fid, score=0.0, metadata={})
            for fid in file_ids
        ]
        return await self._check_supersession(shim_sources)

    def _get_indexed_file_ids(self, vault_id: Optional[int]) -> Optional[Set[str]]:
        """Return the set of file IDs with status='indexed' from SQLite (Issue #13).

        Used to filter out chunks belonging to files still being ingested (pending /
        processing) so that partial-ingest state is never visible to the LLM.

        Args:
            vault_id: If provided, restrict to files in this vault.

        Returns:
            Set of str file IDs, or None if the lookup fails (caller falls back to
            no filtering rather than blocking the query).
        """
        try:
            pool = _get_pool()
            conn = pool.get_connection()
            try:
                if vault_id is not None:
                    cursor = conn.execute(
                        "SELECT id FROM files WHERE status='indexed' AND vault_id=?",
                        (vault_id,),
                    )
                else:
                    cursor = conn.execute("SELECT id FROM files WHERE status='indexed'")
                rows = cursor.fetchall()
                return {str(row["id"]) for row in rows}
            finally:
                pool.release_connection(conn)
        except Exception as exc:
            # #715 T1-32-K-05: the atomic-visibility filter (issue #13) just
            # silently disabled itself — that is an operational degradation,
            # not debug noise. WARNING so operators can see partial-ingest
            # state leaking into prompts when the DB layer fails.
            logger.warning("_get_indexed_file_ids failed: %s", exc)
            return None

    @staticmethod
    async def _bound(ledger: EvidenceLedger, awaitable):
        """Await ``awaitable`` with ``ledger`` bound (issue #1343).

        Set and reset inside the same generator step: query() only binds
        around non-yielding awaits, because the streaming route runs each
        generator step in a fresh context copy.
        """
        with bind_ledger(ledger):
            return await awaitable

    def _get_superseded_file_ids(self, vault_id: Optional[int]) -> Set[str]:
        """File ids hidden by a fully indexed successor (issue #1343 AC5).

        Fail-open like the indexed-set lookup: an unavailable lookup hides
        nothing rather than blocking the query.
        """
        try:
            pool = _get_pool()
            conn = pool.get_connection()
            try:
                return superseded_file_ids_for(conn, vault_id)
            finally:
                pool.release_connection(conn)
        except Exception as exc:
            logger.warning("_get_superseded_file_ids failed: %s", exc)
            return set()

    def _get_scoped_partial_file_ids(
        self, document_ids: List[int], vault_id: Optional[int]
    ) -> Set[str]:
        """Return the subset of ``document_ids`` whose files have status='partial'.

        Companion of the document-scope seam in ``query()``: a partial file's
        succeeded segments are searchable when the user explicitly names the
        file, so those ids join the visibility set. The vault constraint mirrors
        ``_get_indexed_file_ids`` so an out-of-vault id can never be admitted
        through this path. Returns an empty set on lookup failure (the caller
        keeps the unscoped-visibility filter rather than widening it).
        """
        if not document_ids:
            return set()
        try:
            pool = _get_pool()
            conn = pool.get_connection()
            try:
                placeholders = ",".join("?" * len(document_ids))
                if vault_id is not None:
                    cursor = conn.execute(
                        "SELECT id FROM files WHERE status='partial' "
                        f"AND vault_id=? AND id IN ({placeholders})",  # nosec B608 — placeholders is a fixed '?,?,...' literal, ids are bound
                        (vault_id, *document_ids),
                    )
                else:
                    cursor = conn.execute(
                        f"SELECT id FROM files WHERE status='partial' AND id IN ({placeholders})",  # nosec B608 — placeholders is a fixed '?,?,...' literal, ids are bound
                        tuple(document_ids),
                    )
                rows = cursor.fetchall()
                return {str(row["id"]) for row in rows}
            finally:
                pool.release_connection(conn)
        except Exception as exc:
            logger.debug("_get_scoped_partial_file_ids failed: %s", exc)
            return set()

    def _expand_parent_windows(self, sources: List[RAGSource]) -> List[RAGSource]:
        """Populate parent_window_text on each source when available (Issue #12).

        Reads the pre-computed ``parent_window_text`` from chunk metadata (stored
        at ingest time) and assigns it to ``source.parent_window_text``.  The
        prompt_builder renders this wider context with ``[[MATCH: …]]`` markers
        around the original small-chunk text so the LLM sees both the precise match
        and its surrounding context.

        Only active when ``PARENT_RETRIEVAL_ENABLED=True``.  If a chunk has no
        stored parent window (legacy chunks, spreadsheets, schema files), the field
        remains None and the chunk's own text is used as-is.
        """
        expanded = 0
        for source in sources:
            pw_text = source.metadata.get("parent_window_text")
            if pw_text:
                source.parent_window_text = pw_text
                expanded += 1

        if expanded:
            logger.debug(
                "_expand_parent_windows: expanded %d/%d chunks with parent window context",
                expanded,
                len(sources),
            )
        return sources

    async def _expand_window(self, sources: List[RAGSource]) -> List[RAGSource]:
        """Expand search results by fetching adjacent chunks (backward compatibility).

        Syncs window settings from engine to document_retrieval service
        to support tests that modify engine settings after initialization.
        """
        self._ensure_services()
        self.document_retrieval.retrieval_window = getattr(self, "retrieval_window", 0)
        self.document_retrieval.retrieval_top_k = getattr(self, "retrieval_top_k", None)
        return await self.document_retrieval.expand_window(sources)

    def _normalize_metadata(self, metadata: Any) -> Dict[str, Any]:
        """Normalize metadata (backward compatibility)."""
        self._ensure_services()
        return self.document_retrieval._normalize_metadata(metadata)

    # Backward compatibility methods - delegate to prompt_builder service
    def _build_system_prompt(self) -> str:
        """Build system prompt (backward compatibility)."""
        self._ensure_services()
        return self.prompt_builder.build_system_prompt()

    def _build_messages(
        self,
        user_input: str,
        chat_history: List[Dict[str, Any]],
        chunks: List[RAGSource],
        memories: List[Any],
        relevance_hint: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """Build messages for LLM (backward compatibility)."""
        self._ensure_services()
        return self.prompt_builder.build_messages(
            user_input, chat_history, chunks, memories, relevance_hint
        )

    def _format_chunk(self, chunk: RAGSource) -> str:
        """Format chunk for context (backward compatibility)."""
        self._ensure_services()
        return self.prompt_builder.format_chunk(chunk)

    def _source_metadata(self, chunk: RAGSource) -> Dict[str, Any]:
        """Convert chunk to source metadata (backward compatibility)."""
        self._ensure_services()
        return self.document_retrieval.to_source_metadata(chunk)

    # ------------------------------------------------------------------
    # Retrieval-only query (used by LiveEvalAdapter)
    # ------------------------------------------------------------------

    async def _build_query_embeddings(
        self, query: str
    ) -> Tuple[List[Tuple[str, List[float]]], List[str]]:
        """Build (variant_type, embedding) pairs for ``query`` (shared helper).

        Genuinely shared logic factored out of ``query_retrieve_only`` so
        ``retrieve_sources`` can reuse the exact same query-transformation /
        embedding behavior. Preserves the original fatal/degrade split:
        an *original*-variant embedding failure (or zero surviving variants)
        raises ``RAGEngineError`` uncaught; other variant failures degrade
        (logged, appended to the returned ``variants_dropped`` list).

        Returns:
            ``(query_embeddings, variants_dropped)``.
        """
        from app.services.query_transformer import is_followup_query

        transformed_queries: List[Tuple[str, str]] = [("original", query)]

        skip_followup_rewrite = is_followup_query(query)
        if (
            settings.query_transformation_enabled
            and not skip_followup_rewrite
        ):
            try:
                query_transformer = self._get_query_transformer(self.aux_llm_client)
                transformed_queries = await query_transformer.transform(query)
            except ProviderPolicyError:
                raise
            except Exception as e:
                logger.warning(
                    "Query transformation failed (%s): %s, using original query only",
                    type(e).__name__,
                    e,
                )
                transformed_queries = [("original", query)]

        # Embed all transformed queries concurrently
        async def _embed_one(vtype: str, text: str) -> List[float]:
            if vtype == "hyde":
                return await self.embedding_service.embed_passage(text)
            return await self.embedding_service.embed_single(text)

        # E3 admission (issue #518): the eval/retrieve_sources query embeds
        # share the process-wide embedding budget; the coroutines are built
        # inside the admitted context so a rejection never leaves un-awaited
        # coroutines behind.
        async with get_admission_controller().admit(AdmissionClass.EMBEDDING):
            embed_tasks = [_embed_one(vt, t) for vt, t in transformed_queries]
            raw_embeddings = await asyncio.gather(
                *embed_tasks, return_exceptions=True
            )

        query_embeddings: List[Tuple[str, List[float]]] = []
        variants_dropped: List[str] = []

        # A policy denial wins over a coincident transient failure: a
        # non-policy error on one variant must not mask a later variant's
        # denial (#1443), so scan every gather result before the
        # fatal/degrade split.
        for result in raw_embeddings:
            if isinstance(result, ProviderPolicyError):
                raise result

        for (variant_label, _), result in zip(transformed_queries, raw_embeddings):
            if isinstance(result, BaseException):
                if variant_label == "original":
                    raise RAGEngineError(f"Original query embedding failed: {result}") from result
                logger.warning(
                    "Query embedding failed for variant '%s': %s",
                    variant_label,
                    result,
                )
                variants_dropped.append(variant_label)
            else:
                query_embeddings.append((variant_label, result))

        if not query_embeddings:
            raise RAGEngineError("Unable to encode any query variants")

        return query_embeddings, variants_dropped

    async def query_retrieve_only(
        self,
        query: str,
        vault_id: Optional[int] = None,
        top_k: Optional[int] = None,
    ) -> List[str]:
        """Return the ordered list of retrieved file_ids for a query.

        This method short-circuits the full RAG pipeline — it performs
        embedding, vector/keyword search, fusion, reranking, and relevance
        filtering, but skips LLM generation, citation parsing, and distillation.
        The result is the ranked list of file_ids the live pipeline would
        retrieve for the given query.

        Used by ``LiveEvalAdapter.run_live`` to drive retrieval-quality
        benchmarks without requiring a full end-to-end RAG run.

        Args:
            query: Natural-language query string.
            vault_id: Optional vault scope. When None the query is unscoped.
            top_k: Maximum number of file_ids to return. Defaults to
                ``self.retrieval_top_k``.

        Returns:
            Ordered list of file_ids (rank 1 = most relevant per the live
            retrieval pipeline scoring).
        """
        effective_top_k = top_k if top_k is not None else self.retrieval_top_k
        outcome = await self._retrieve_eval_outcome(query, vault_id, effective_top_k)
        # Legacy public contract preserved: return ordered file_ids; the rich status
        # + artifact ids are available via ``retrieve_eval_results`` (issue #462).
        return outcome.retrieved_ids[:effective_top_k]

    async def retrieve_eval_results(
        self,
        query: str,
        vault_id: Optional[int] = None,
        top_k: Optional[int] = None,
    ) -> RetrievalOutcome:
        """Rich retrieval-only outcome with explicit status + artifact ids.

        Unlike ``query_retrieve_only``, a total retrieval failure is reported as
        ``unavailable`` (never an empty list), and multiple artifacts per file are
        surfaced as ranked ``artifact_ids`` (issue #462 eval contract).
        """
        effective_top_k = top_k if top_k is not None else self.retrieval_top_k
        return await self._retrieve_eval_outcome(query, vault_id, effective_top_k)

    async def _retrieve_eval_outcome(
        self, query: str, vault_id: Optional[int], top_k: int
    ) -> RetrievalOutcome:
        """Shared retrieval-only pipeline returning a rich, status-explicit outcome."""
        # Execute retrieval (reuse internal method)
        effective_alpha = self.hybrid_alpha

        # Fetch indexed file IDs for atomic visibility filter (Issue #13) and
        # the superseded set (issue #1343 AC5) through the shared helper.
        indexed_file_ids, superseded_ids = await load_retrieval_visibility(self, vault_id)
        # Issue #1343: the live eval runner binds a per-query ledger.
        ledger = active_ledger()
        if ledger is not None:
            ledger.indexed_file_ids = (
                set(indexed_file_ids) if indexed_file_ids is not None else None
            )

        try:
            # Build query embeddings (shared with retrieve_sources' document
            # adapter). Issue #480 (B3): an original-query embedding failure (or
            # zero surviving variants) raises RAGEngineError — this is a total
            # retrieval outage, so it MUST surface as ``unavailable`` (per the
            # ``retrieve_eval_results`` docstring) rather than propagating and
            # aborting the whole eval run. It therefore sits inside this try.
            query_embeddings, variants_dropped = await self._build_query_embeddings(query)
            vector_results, _, _, rerank_success, _, _, _, _, _, _, _ = await self._execute_retrieval(
                query_embeddings,
                query,
                vault_id,
                effective_alpha=effective_alpha,
                variants_dropped=variants_dropped,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Issue #462: a total retrieval outage (embedding failure OR retrieval
            # failure) must be `unavailable`, not an empty result that looks like
            # zero recall (and not an exception that aborts the eval run).
            logger.warning("retrieve_eval: retrieval unavailable (%s)", exc)
            if ledger is not None:
                ledger.gate = "search_error"
            return RetrievalOutcome(status="unavailable")

        vector_results = exclude_superseded(vector_results, superseded_ids)

        # Filter to indexed files only
        if indexed_file_ids is not None:
            vector_results = [
                r for r in vector_results
                if r.get("file_id") in indexed_file_ids
            ]

        # Apply relevance filter and top_k cap
        self._sync_document_retrieval_settings()
        relevant_chunks = await self.document_retrieval.filter_relevant(
            vector_results,
            reranked=rerank_success if rerank_success is not None else False,
            indexed_file_ids=indexed_file_ids,
        )
        capped = relevant_chunks[:top_k]
        file_rank_slots = tuple(src.file_id or None for src in capped)
        return RetrievalOutcome(
            status="ok",
            retrieved_ids=[file_id for file_id in file_rank_slots if file_id is not None],
            artifact_ids=[
                src.artifact_id for src in capped if getattr(src, "artifact_id", None)
            ],
            file_rank_slots=file_rank_slots,
        )

    # ------------------------------------------------------------------
    # Public multi-kind retrieval seam (SPEC §4.4, Draft Room issue #436)
    # ------------------------------------------------------------------

    async def _retrieve_document_sources_for_kinds(
        self, query: str, vault_id: int, limit: int
    ) -> tuple[List[RAGSource], bool]:
        """Full document-retrieval flow for ``retrieve_sources``' 'document' kind.

        Reuses ``_build_query_embeddings`` (the part genuinely shared with
        ``query_retrieve_only``) then runs the same vector/hybrid search +
        visibility filtering + relevance filtering. Unlike
        ``query_retrieve_only``, this raises on ANY failure (embedding,
        search, or filtering) — ``retrieve_sources`` is responsible for
        catching that and recording the 'document' kind as failed rather
        than silently returning an empty successful list.
        """
        query_embeddings, variants_dropped = await self._build_query_embeddings(query)

        effective_alpha = self.hybrid_alpha
        # Issue #13 visibility + issue #1343 supersession (shared helper,
        # each half fail-open).
        indexed_file_ids, superseded_ids = await load_retrieval_visibility(self, vault_id)

        # Carry the ACTUAL rerank status into the retrieval-only path too
        # (issue #510 RAG-006 defect class: never hardcode reranked=False
        # when _execute_retrieval already reported whether reranking ran).
        (
            vector_results,
            _retrieve_relevance_hint,
            _retrieve_eval_result,
            rerank_success,
            _retrieve_score_type,
            _retrieve_hybrid_status,
            _retrieve_fts_exceptions,
            _retrieve_rerank_status,
            _retrieve_variants_dropped,
            _retrieve_exact_match,
            _retrieve_token_pack,
        ) = await self._execute_retrieval(
            query_embeddings,
            query,
            vault_id,
            effective_alpha=effective_alpha,
            variants_dropped=variants_dropped,
        )
        vector_results = exclude_superseded(vector_results, superseded_ids)

        if indexed_file_ids is not None:
            vector_results = [
                r for r in vector_results
                if r.get("file_id") in indexed_file_ids
            ]

        self._sync_document_retrieval_settings()
        reranked = bool(rerank_success) if rerank_success is not None else False
        relevant_chunks = await self.document_retrieval.filter_relevant(
            vector_results,
            reranked=reranked,
            indexed_file_ids=indexed_file_ids,
        )
        return relevant_chunks[:limit], reranked

    def _document_chunk_to_retrieved_source(
        self, chunk: RAGSource, *, default_score_kind: str = "unknown"
    ) -> Optional[RetrievedSource]:
        """Map a ``document_retrieval.RAGSource`` chunk to ``RetrievedSource``.

        ``chunk_uid`` is derived exactly the way
        ``DocumentRetrievalService.to_source_metadata`` derives its wire-facing
        ``id`` field: prefer the persisted chunk id stored in metadata
        (``_chunk_id`` / ``chunk_uid``), else fall back to the same
        ``{file_id}_{chunk_scale}_{chunk_index}`` / ``{file_id}_{chunk_index}``
        scheme. A chunk with no derivable file_id, chunk_uid, or passage text
        is treated as unusable evidence and skipped (returns ``None``) rather
        than inventing an identity.
        """
        if not chunk.file_id:
            return None
        try:
            file_id = int(chunk.file_id)
        except (TypeError, ValueError):
            return None

        metadata = chunk.metadata or {}
        stored_chunk_id = metadata.get("_chunk_id") or metadata.get("chunk_uid")
        if stored_chunk_id:
            chunk_uid = str(stored_chunk_id)
        else:
            chunk_index = metadata.get("chunk_index", "")
            chunk_scale = metadata.get("chunk_scale", "")
            if chunk_scale:
                chunk_uid = f"{chunk.file_id}_{chunk_scale}_{chunk_index}"
            else:
                chunk_uid = f"{chunk.file_id}_{chunk_index}"
        if not chunk_uid:
            return None

        passage = metadata.get("raw_text") or chunk.text
        if not passage:
            return None

        title = (
            metadata.get("source_file")
            or metadata.get("filename")
            or metadata.get("section_title")
            or "Unknown document"
        )

        return RetrievedSource(
            kind="document",
            title=title,
            passage=passage,
            score=chunk.score,
            content_sha256=_sha256_text(passage),
            updated_at=metadata.get("processed_at"),
            file_id=file_id,
            chunk_uid=chunk_uid,
            # Multi-modal artifact identity (issue #462) — for artifact recall/MRR
            # and to distinguish multiple artifacts in one file in the eval adapter.
            artifact_id=chunk.artifact_id,
            modality=chunk.modality,
            asset_id=chunk.asset_id,
            score_kind=chunk.score_type or default_score_kind,
        )

    def _wiki_evidence_to_retrieved_source(self, ev: Any) -> Optional[RetrievedSource]:
        """Map a ``wiki_retrieval.WikiEvidence`` record to ``RetrievedSource``.

        ``WikiEvidence`` uses ``page_id``/``claim_id`` — mapped explicitly to
        ``wiki_page_id``/``wiki_claim_id``. Claim-level evidence uses the exact
        claim text as the passage; page-level evidence (``claim_id is None``)
        uses the page excerpt/summary.
        """
        passage = ev.claim_text if (ev.claim_id and ev.claim_text) else ev.excerpt
        if not passage:
            return None
        return RetrievedSource(
            kind="wiki",
            score_kind=getattr(ev, "score_type", "unknown") or "unknown",
            title=ev.title,
            passage=passage,
            score=ev.score,
            content_sha256=_sha256_text(passage),
            updated_at=ev.freshness,
            wiki_page_id=ev.page_id,
            wiki_claim_id=ev.claim_id,
        )

    def _kms_evidence_to_retrieved_source(self, ev: Any) -> Optional[RetrievedSource]:
        """Map a ``kms_retrieval.KMSEvidence`` record to ``RetrievedSource``.

        ``KMSEvidence`` uses ``entry_id`` — mapped explicitly to
        ``kms_entry_id``. ``KMSEvidence`` carries no update/freshness
        timestamp field today, so ``updated_at`` is honestly ``None`` rather
        than a fabricated value.
        """
        passage = ev.excerpt or ev.summary
        if not passage:
            return None
        return RetrievedSource(
            kind="kms",
            title=ev.title,
            passage=passage,
            score=ev.score,
            score_kind=getattr(ev, "score_type", "unknown") or "unknown",
            content_sha256=_sha256_text(passage),
            updated_at=None,
            kms_entry_id=ev.entry_id,
        )

    async def retrieve_sources(
        self,
        query: str,
        vault_id: int,
        *,
        limit: int,
        source_kinds: Optional[Set[RAGSourceKind]] = None,
    ) -> RAGRetrievalResult:
        """Public multi-kind retrieval seam for Draft Room (SPEC §4.4).

        Retrieves document, wiki, and/or KMS evidence for ``query`` within
        ``vault_id``. Never includes chat memory, Draft inputs, deleted
        sources, unauthorized sources, or other vaults — those exclusions
        hold structurally: memory retrieval is a separate code path never
        invoked here, Draft inputs are a Draft Room-only concept this engine
        has no access to, and document/wiki/KMS adapters are already
        vault-scoped by construction (see ``_execute_retrieval``,
        ``WikiRetrievalService.retrieve``, ``KMSRetrievalService.retrieve``).

        Each requested kind is attempted independently. A failure (exception,
        timeout, missing index/adapter) for a kind is recorded in
        ``failed_kinds`` — it is NEVER converted into an empty successful
        result for that kind.

        ``source_only=True`` is only set when every requested kind succeeded
        and zero authorized sources were returned across all of them.

        Raises:
            ValueError: if ``source_kinds`` is empty or contains a value
                outside ``{"document", "wiki", "kms"}``.
        """
        requested: FrozenSet[RAGSourceKind] = (
            frozenset(source_kinds) if source_kinds is not None else _ALL_RAG_SOURCE_KINDS
        )
        if not requested or not requested <= _ALL_RAG_SOURCE_KINDS:
            raise ValueError(
                f"retrieve_sources: source_kinds must be a non-empty subset of "
                f"{sorted(_ALL_RAG_SOURCE_KINDS)}, got {source_kinds!r}"
            )

        successful_kinds: Set[RAGSourceKind] = set()
        failed_kinds: Set[RAGSourceKind] = set()
        sources: List[RetrievedSource] = []

        if "document" in requested:
            try:
                doc_chunks, doc_reranked = (
                    await self._retrieve_document_sources_for_kinds(
                        query, vault_id, limit
                    )
                )
            except ProviderPolicyError:
                raise
            except Exception as exc:
                logger.warning("retrieve_sources: document retrieval failed: %s", exc)
                failed_kinds.add("document")
            else:
                successful_kinds.add("document")
                if doc_reranked:
                    default_kind = "rerank"
                elif settings.vector_metric in ("cosine", "l2", "dot"):
                    default_kind = f"{settings.vector_metric}_distance"
                else:
                    default_kind = "unknown"
                for chunk in doc_chunks:
                    mapped = self._document_chunk_to_retrieved_source(
                        chunk, default_score_kind=default_kind
                    )
                    if mapped is not None:
                        sources.append(mapped)

        if "wiki" in requested:
            if self._wiki_retrieval is None or vault_id is None:
                logger.warning("retrieve_sources: wiki adapter not configured")
                failed_kinds.add("wiki")
            else:
                try:
                    wiki_evidence = await asyncio.to_thread(
                        self._wiki_retrieval.retrieve, query, vault_id
                    )
                except Exception as exc:
                    logger.warning("retrieve_sources: wiki retrieval failed: %s", exc)
                    failed_kinds.add("wiki")
                else:
                    successful_kinds.add("wiki")
                    for ev in wiki_evidence[:limit]:
                        mapped = self._wiki_evidence_to_retrieved_source(ev)
                        if mapped is not None:
                            sources.append(mapped)

        if "kms" in requested:
            if (
                self._kms_retrieval is None
                or vault_id is None
                or not settings.kms_enabled
            ):
                logger.warning("retrieve_sources: kms adapter not configured/enabled")
                failed_kinds.add("kms")
            else:
                try:
                    kms_evidence = await asyncio.to_thread(
                        self._kms_retrieval.retrieve, query, vault_id
                    )
                except Exception as exc:
                    logger.warning("retrieve_sources: kms retrieval failed: %s", exc)
                    failed_kinds.add("kms")
                else:
                    successful_kinds.add("kms")
                    for ev in kms_evidence[:limit]:
                        mapped = self._kms_evidence_to_retrieved_source(ev)
                        if mapped is not None:
                            sources.append(mapped)

        if failed_kinds == requested:
            status: Literal["ok", "partial", "unavailable"] = "unavailable"
        elif failed_kinds:
            status = "partial"
        else:
            status = "ok"

        source_only = not failed_kinds and not sources

        return RAGRetrievalResult(
            status=status,
            sources=tuple(sources),
            requested_kinds=requested,
            successful_kinds=frozenset(successful_kinds),
            failed_kinds=frozenset(failed_kinds),
            source_only=source_only,
        )


# ---------------------------------------------------------------------------
# ``retrieve_sources`` is deliberately NOT re-exported as a module-level
# function. The implementation needs engine-scoped state (vector_store,
# embedding_service, document/wiki/KMS adapters), and the live engine is
# owned by the application at ``app.state.rag_engine`` (see
# ``app/api/deps.py::get_rag_engine``), so a module-level function could not
# reach it without constructing a second, independent RAG engine — which
# SPEC §4.3 prohibits.
#
# A bare ``retrieve_sources = RAGEngine.retrieve_sources`` alias would be
# actively misleading: it is an *unbound* function, so a caller following the
# SPEC §4.4 signature (``retrieve_sources(query, vault_id, limit=...)``)
# would silently bind ``query`` to ``self``.
#
# Draft Room therefore consumes the BOUND method through injection:
# ``PipelineDeps.retrieve_sources = engine.retrieve_sources``, which has
# exactly the SPEC §4.4 signature and lets tests substitute a deterministic
# fake without touching the engine.
# ---------------------------------------------------------------------------
