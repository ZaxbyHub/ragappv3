"""
Application configuration using Pydantic Settings.
"""

import logging
import math
import threading
import warnings
from pathlib import Path
from typing import Annotated, Literal, Mapping, Optional, Union

from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.services.document_artifacts import RASTER_IMAGE_EXTENSIONS
from app.utils.paths import normalize_root_path

logger = logging.getLogger(__name__)

settings_publication_lock = threading.Lock()

# Chat-model topology and reasoning-control vocabularies (shared with the
# settings API validators and the LLM client factories).
LLM_TOPOLOGIES = ("split", "unified")
REASONING_CONTROLS = ("auto", "enable_thinking", "reasoning", "none")
REASONING_EFFORTS = ("", "none", "low", "medium", "high", "max")

# The well-known insecure default (issue #494). Compared against in
# reject_insecure_defaults to REFUSE unchanged secrets: the comparison IS the
# security guard, so B105 is suppressed at this single definition site.
_INSECURE_DEFAULT_JWT_SECRET = "change-me-to-a-random-64-char-string"  # nosec B105 — intentional placeholder constant used only to detect unchanged defaults

# The well-known insecure default admin token (issue #1001, Item A). The exact
# literal is published in this repository (docs/tests), so in single-admin mode
# it is both a public sole credential and public audit-HMAC key material via
# derive_audit_key's fallback. Compared against in reject_insecure_defaults to
# REFUSE the unchanged literal: the comparison IS the security guard, so B105
# is suppressed at this single definition site (twin inline literals live in
# main.py's startup warning and deps.py's defense-in-depth guard).
_INSECURE_DEFAULT_ADMIN_TOKEN = "admin-secret-token"  # nosec B105 — intentional placeholder constant used only to detect unchanged defaults


# Legacy → new settings-field migration table (issue #494 CONFIG-004).
#
# Each row is (legacy field, replacement field, conversion factor). The
# factors are pinned by issue #494 acceptance check C15:
#   chunk_size       → chunk_size_chars   (x4: 4 chars per token)
#   chunk_overlap    → chunk_overlap_chars (x4: 4 chars per token)
#   vector_top_k     → retrieval_top_k     (x1: same unit — chunk count)
LEGACY_SETTINGS_CONVERSIONS: tuple[tuple[str, str, int], ...] = (
    ("chunk_size", "chunk_size_chars", 4),
    ("chunk_overlap", "chunk_overlap_chars", 4),
    ("vector_top_k", "retrieval_top_k", 1),
)


# LanceDB distance types the app supports (hamming is binary-vector only).
VECTOR_METRICS: frozenset[str] = frozenset({"cosine", "l2", "dot"})

VECTOR_METRIC_ALIASES: Mapping[str, str] = {
    "euclidean": "l2",
    "dot_product": "dot",
}


def canonicalize_vector_metric(value: object) -> object:
    """Map the two supported legacy vector metric aliases to LanceDB names.

    Unknown values pass through this mapping unchanged; the ``vector_metric``
    validators on ``Settings`` and the settings API then reject anything
    outside ``VECTOR_METRICS`` (issue #1245), and startup replay skips such a
    persisted value instead of applying it.
    """
    if isinstance(value, str):
        return VECTOR_METRIC_ALIASES.get(value, value)
    return value


def apply_legacy_settings_conversion(data: Mapping[str, object]) -> dict:
    """Apply deprecated legacy settings values onto their replacement fields.

    THE single implementation of the legacy→new precedence, shared by Settings
    construction (``_convert_legacy_fields_at_construction`` below) and the
    live settings API (``app/api/routes/settings.py``, issue #494 CONFIG-004):

      - an explicit replacement-field value (not None) is NEVER overridden;
      - a legacy value present while its replacement is absent produces the
        converted replacement value (factors in ``LEGACY_SETTINGS_CONVERSIONS``);
      - neither present → untouched (field defaults apply).

    Returns a new dict; the input mapping is not mutated.
    """
    converted = dict(data)
    for legacy_field, new_field, factor in LEGACY_SETTINGS_CONVERSIONS:
        legacy_value = converted.get(legacy_field)
        if legacy_value is None:
            continue
        # pydantic-settings delivers env/.env values as STRINGS into the
        # mode="before" validator; multiply numerically, never lexically
        # ("512" * 4 == "512512512512" — PR #576 review F1).
        if isinstance(legacy_value, str):
            try:
                legacy_value = int(legacy_value.strip())
            except ValueError:
                logger.warning(
                    "Deprecated: '%s' value %r is not an integer; ignoring.",
                    legacy_field,
                    legacy_value,
                )
                continue
        if converted.get(new_field) is None:
            converted[new_field] = legacy_value * factor
            logger.warning(
                "Deprecated: '%s' is deprecated. Use '%s' instead. "
                "Auto-converting %s=%s to %s=%s.",
                legacy_field,
                new_field,
                legacy_field,
                legacy_value,
                new_field,
                legacy_value * factor,
            )
    if "vector_metric" in converted:
        converted["vector_metric"] = canonicalize_vector_metric(
            converted["vector_metric"]
        )
    return converted


# Hard per-text embedding input cap (issue #698): chunk-size-family
# configuration is bounded by what the embedder can actually accept, so an
# out-of-bounds value fails at configuration time instead of mid-ingest.
# EmbeddingService.MAX_TEXT_LENGTH (app/services/embeddings.py) mirrors this
# value; config cannot import the service (circular import), so the equality
# is pinned by a guardrail test instead of by an import.
EMBEDDING_MAX_TEXT_CHARS = 8192


class Settings(BaseSettings):
    """Application settings with environment variable support."""

    # Pydantic Settings applies ``_env_file`` during construction but does not
    # retain that per-instance choice.  The settings API needs that resolved
    # source configuration to report provenance faithfully, including callers
    # that intentionally use an alternate dotenv file in tests or tooling.
    _configured_env_file: object = PrivateAttr(default=None)

    model_config = SettingsConfigDict(
        # hide_input_in_errors: boot validation errors must not echo
        # co-located env values (the ValidationError input repr) into
        # startup logs (pydantic >= 2.6; #1001 feedback V-1007-4).
        hide_input_in_errors=True,
        env_file=".env", env_file_encoding="utf-8", extra="ignore",
    )
    # NOTE (PR #576 review F2): empty-string values are MEANINGFUL here —
    # OLLAMA_EMBEDDING_URL="" disables embeddings, RERANKER_URL="" selects
    # local mode, REDIS_URL="" selects the in-memory limiter. The compose
    # file therefore forwards documented keys in short form (`- KEY`), which
    # OMITS unset keys entirely instead of injecting "" — do not add
    # env_ignore_empty=True, it would silently break those contracts.

    def __init__(self, **values: object) -> None:
        configured_env_file = values.get("_env_file", self.model_config.get("env_file"))
        super().__init__(**values)
        self._configured_env_file = configured_env_file

    # Server configuration
    port: int = 9090
    app_root_path: str = ""
    """External app root path when deployed behind a prefix-stripping proxy, e.g. /knowledgevault."""

    # Base data directory - use relative path for cross-platform compatibility
    data_dir: Path = Path("./data")

    # Ollama configuration
    ollama_embedding_url: str = "http://harrier-embed:8080/v1/embeddings"
    # Chat endpoints ship unconfigured (issue #570): operators point them at
    # their own inference (Ollama, LM Studio, vLLM, any OpenAI-compatible
    # remote) via env or Settings -> Models; nothing is prescribed by default.
    ollama_chat_url: str = ""

    # Model configuration
    embedding_model: str = "microsoft/harrier-oss-v1-0.6b"
    chat_model: str = ""

    # LLM HTTP client pool configuration
    llm_max_connections: int = 100
    """Maximum HTTP connections in the LLM client pool (httpx.AsyncClient)."""
    llm_max_keepalive_connections: int = 50
    """Maximum keep-alive connections in the LLM client pool."""

    # Instant mode (operator-configured; LM Studio or any OpenAI-compatible server)
    editorial_chat_url: str = Field(default="", alias="DRAFT_EDITORIAL_CHAT_URL")
    editorial_chat_model: str = Field(default="", alias="DRAFT_EDITORIAL_CHAT_MODEL")
    instant_chat_url: str = ""
    instant_chat_model: str = ""
    # Operator-supplied API keys for keyed remote providers (issue #622).
    # Settings-kv-persisted write-only secrets: never in .env.example, never
    # echoed by GET /settings, redacted below admin, never logged.
    chat_api_key: str = ""
    instant_api_key: str = ""
    editorial_api_key: str = Field(default="", repr=False)
    default_chat_mode: str = "thinking"  # "instant" | "thinking"

    # Per-mode retrieval overrides (Instant uses smaller budget)
    instant_initial_retrieval_top_k: int = 10
    instant_reranker_top_n: int = 4
    instant_memory_context_top_k: int = 2
    instant_max_tokens: int = 4096
    thinking_max_tokens: int = 32768
    """Maximum output tokens for the thinking (high-quality) chat mode. Mirrors
    ``instant_max_tokens`` for the thinking branch of RAGEngine.query; default
    32768 preserves the prior hardcoded budget exactly. Configurable so operators
    can shrink the thinking-mode token budget without editing source (issue #395
    DD-rag-005). Must be >= 1 (see validate_per_mode_positive_ints)."""

    # Per-mode HTTP request timeouts (issue #652)
    thinking_request_timeout_seconds: float = 300.0
    """Read timeout for thinking-mode chat/model calls (seconds). Defaults to
    the pre-#652 hardcoded ``create_thinking_client`` constant exactly.
    Streaming consumers get a per-chunk reset (httpx applies the timeout per
    read), so this bounds the longest chunk gap, not the total generation;
    a non-streaming call must fit its whole response inside it. Restart
    required after a change (clients capture the timeout at construction)."""
    editorial_request_timeout_seconds: float = 300.0
    """Same contract as ``thinking_request_timeout_seconds`` for the editorial
    desk stages (copy/standards/fact), defaulting to the pre-#652 hardcoded
    ``create_editorial_client`` constant."""
    stream_total_deadline_seconds: float = 3600.0
    """Total wall-clock budget for one streamed chat generation (seconds,
    issue #1247). The request timeouts above apply per read, so a provider
    trickling one chunk per read window could otherwise hold the request (and
    a circuit-breaker trial slot) indefinitely; this caps the whole stream.
    The default allows a 32768-token generation at roughly 10 tok/s; raise it
    for slower deployments. Expiry is reported as ``deadline_exceeded`` and
    never charges the breaker. Environment-only (not exposed through
    ``PUT /api/settings``): read at startup, so a change needs a restart."""

    # No-think control for the editorial lane (issue #712): editorial desk
    # stages need short, machine-shaped answers; a reasoning-on template
    # default burns the whole token budget reasoning and returns empty
    # content. False sends {"enable_thinking": False}; True sends no control
    # and the provider default governs (same posture as the instant lane's
    # instant_enable_thinking).
    editorial_enable_thinking: bool = Field(
        default=False, alias="DRAFT_EDITORIAL_ENABLE_THINKING"
    )
    editorial_reasoning_control: str = Field(
        default="enable_thinking", alias="DRAFT_EDITORIAL_REASONING_CONTROL"
    )
    """Which no-think template control the editorial lane sends when an
    explicit editorial model (DRAFT_EDITORIAL_CHAT_MODEL) is configured; same
    vocabulary as ``thinking_reasoning_control``. The ``enable_thinking``
    default preserves the issue #712 behavior for aliased editorial models.
    Without an editorial model the stages run on the Thinking model and the
    Thinking lane's control applies."""
    instant_request_timeout_seconds: float = 120.0
    """Same contract for the Instant client, defaulting to the pre-#652
    hardcoded ``create_instant_client`` constant."""

    auxiliary_request_timeout_seconds: float = Field(
        default=30.0, gt=0, le=86400, allow_inf_nan=False,
    )
    """Total time available to one auxiliary model operation, including any
    built-in retry. Applies to retrieval helpers, agentic planning, and
    distillation synthesis."""

    instant_enable_thinking: bool = False
    """Whether Instant-mode chat requests should leave the model's chat-template
    thinking mode enabled. False (default) sends the family-appropriate no-think
    control (issue #554): ``enable_thinking: False`` via ``chat_template_kwargs``
    for Qwen-family models, and no control at all for unrecognized families
    (fail open — e.g. the nemotron default, which documents no template
    mechanism). True sends no control regardless of family so the provider/model
    template default governs. Documented call-role setting per issue #494 FU-005;
    per-provider capability tables belong to model qualification (F2), not this
    switch."""

    # Chat-model topology: "split" runs Thinking and Instant on two endpoint
    # pairs; "unified" serves both modes from the Thinking pair
    # (OLLAMA_CHAT_URL + CHAT_MODEL) with one hybrid model whose reasoning is
    # toggled per request, and ignores the INSTANT_CHAT_* pair.
    llm_topology: str = "split"  # "split" | "unified"
    thinking_reasoning_control: str = "auto"
    """How the Thinking model's chat template switches reasoning OFF for the
    short machine-shaped calls (titles, planning, distillation, editorial
    fallback). ``auto`` selects by model-name family (Qwen / LFM3 →
    ``enable_thinking``, GigaChat → ``reasoning``); ``enable_thinking`` /
    ``reasoning`` force that ``chat_template_kwargs`` key (for models served
    under an alias); ``none`` sends no template control. In ``unified``
    topology this also governs the Instant lane (same model)."""
    instant_reasoning_control: str = "auto"
    """Same contract as ``thinking_reasoning_control`` for the Instant model in
    ``split`` topology (ignored in ``unified``)."""
    thinking_reasoning_effort: str = "high"
    """``reasoning_effort`` sent on Thinking-lane chat payloads (Ollama /v1
    field, issue #554). Empty string omits the field for providers that do
    not accept it."""

    # Provider residency / context-window contracts (issue #571, E08)
    ollama_keep_alive: str = "-1"
    """Ollama ``keep_alive`` sent on the native preload call for the
    thinking/editorial backends (issue #571). ``-1`` keeps the model loaded
    indefinitely — the same effective residency the retired 30-second ping
    loop provided; Ollama also accepts duration strings like ``"30m"`` or a
    number of seconds (``0`` unloads immediately)."""
    ollama_num_ctx: int = 4096
    """Explicit ``num_ctx`` context window pinned at model load for the
    thinking/editorial Ollama backends (issue #571). Defaults to Ollama's
    documented default so this is a controls change, not a capability
    change; the OpenAI-compatible surface cannot set it per request."""
    lm_studio_ttl: int = 86400
    """Idle TTL in seconds sent on Instant (LM Studio) chat payloads
    (issue #571). The idle timer resets on every request; 86400 (24h) is far
    more generous than LM Studio's 60-minute JIT default and than the
    30-second-interval ping loop it replaces. LM Studio's JIT Auto-Evict
    still unloads the model when a DIFFERENT model is requested."""
    lm_studio_context_length: int = 4096
    """Explicit context length requested from LM Studio's native model-load
    endpoint for the Instant backend (issue #571). Defaults to LM Studio's
    JIT default context window; the OpenAI-compatible surface cannot set it
    per request."""

    # Library vault mapping for file watcher
    library_vault_id: Optional[int] = None

    # Embedding dimension (auto-detected from model, but can be overridden)
    embedding_dim: int = 1024

    # Document processing configuration (character-based - NEW)
    chunk_size_chars: int | None = None
    """Character-based chunk size for document processing. Default 2000 chars (~500 tokens) leaves room for instruction prefix."""
    chunk_overlap_chars: int | None = None
    """Character-based overlap between chunks. Default 200 chars (~50 tokens)."""
    document_parsing_strategy: str = "auto"
    """Document parsing strategy for unstructured.io: 'fast' (fastest), 'hi_res' (best quality), 'auto' (automatic selection)."""
    document_parse_timeout: float = 300.0
    """Timeout in seconds for document parsing. Prevents worker threads from being blocked indefinitely by complex documents."""
    retrieval_top_k: int | None = None
    """Number of top chunks to retrieve (unifies max_context_chunks and vector_top_k)."""
    vector_metric: str = "cosine"
    """Distance metric for vector similarity search."""
    vector_refine_factor: int = 2
    """Refine factor for IvfPq dense queries (issue #1516): candidates
    fetched from the compressed index are re-scored against their full
    vectors, so returned neighbours and distances are true values.
    2 keeps >=90% of the exact top-20 in the audit probe; bypass-index
    searches are unaffected. Override via VECTOR_REFINE_FACTOR."""
    max_distance_threshold: float = 0.75
    """Maximum distance threshold for relevance filtering (replaces rag_relevance_threshold).

    For cosine distance: 0=identical, 1=orthogonal, 2=opposite.
    Calibrated 2026-09 (issue #36) against the deployed harrier-oss-v1-0.6b
    stack: gold-result cosine distances center at ~0.61 (q25/q75 = 0.56/0.67),
    so the legacy 0.5 default dropped ~76% of relevant results on every
    non-rerank path (measured gold-recall@7 0.236 -> 0.909 at 0.75, ceiling
    0.927; no-answer leakage 16.7%). 0.75 also matches the calibrated
    Related/Tangential UI boundary. Reranked paths bypass this filter
    (document_retrieval: skip_distance_filter = reranked).
    Can be overridden via MAX_DISTANCE_THRESHOLD env var.
    """
    embedding_doc_prefix: str = ""
    """Prefix to prepend to documents during embedding."""
    embedding_query_prefix: str = ""
    """Prefix to prepend to queries during embedding."""
    retrieval_window: int = 1
    """Window size for retrieval context expansion. 0 disables neighbor-chunk
    expansion entirely (document_retrieval skips expand_window when the value
    is not > 0); positive values expand each retrieved chunk by that many
    neighboring chunks. Documented UI range 0-3."""
    embedding_batch_size: int = 64
    """Number of texts to send per embedding API request. Capped at 128 for TEI compatibility."""
    embedding_batch_max_retries: int = 3
    """Maximum number of retries for adaptive batching when token overflow occurs."""
    embedding_batch_min_sub_size: int = 1
    """Minimum sub-batch size for adaptive batching fallback."""
    embedding_batch_max_chars: int = 131072
    """Maximum total characters per embedding API batch (issue #513 W23).
    ``embed_batch`` closes a batch BEFORE adding a text that would exceed this
    budget; an oversized single text ships alone (per-text validation still
    applies). Bounds the token cost of each request alongside
    ``embedding_batch_size``. Range 4096-1048576."""
    embedding_probe_batch_count: int = 4
    """Number of synthetic inputs in the deep-health embedding probe's batch
    payload (issue #1009). The probe must exercise the LIST input shape
    ingest traffic uses, so a provider that only has capacity for single
    short texts reports unhealthy during a live outage. Defaults are a
    deliberately light capacity-shape smoke (count x chars completes well
    inside the health checker's timeout); raise toward ``embedding_batch_size``
    to approximate the full production ingest batch. Same 1-128 ceiling as
    ``embedding_batch_size``; count*chars must stay within
    ``embedding_batch_max_chars``."""
    embedding_probe_batch_chars: int = 512
    """Character size of each synthetic input in the deep-health embedding
    probe's batch payload (issue #1009); bounded by the documented
    chunk-scale ceiling (2000 chars) so the probe payload is chunk-shaped.
    See ``embedding_probe_batch_count`` for the probe contract."""
    embedding_cache_max_entries: int = 50000
    """Capacity bound for the persistent embedding cache (issue #513 W24),
    stored in its own sqlite file under ``data_dir`` by
    ``app.services.embedding_cache``. Oldest entries are pruned beyond the cap.
    Range 1000-1000000."""
    near_dup_threshold: float = 0.96
    """Cosine threshold for advisory near-duplicate grouping (issue #513 W26).
    Files whose chunk-embedding centroids are at least this similar (cosine)
    share an advisory ``group_id``; grouping never blocks, deletes, or rejects
    documents. Range 0.5-0.999999."""
    orphan_rescan_interval_seconds: float = 3600.0
    """Interval in seconds for the periodic stranded-ingestion rescan loop
    (issue #513 W25). Each tick re-enqueues stranded pending/processing rows
    (with an active-job lease guard); the startup sweep is separate and runs
    unconditionally. Range 60.0-86400.0."""
    jobs_heartbeat_interval_seconds: float = 30.0
    """Interval in seconds between lease-heartbeat renewals for a running
    ingestion job (issue #559). Must stay well below the reclaim timeout so a
    slow-but-alive worker is never mistaken for a dead one. Range 5.0-600.0."""
    jobs_lease_reclaim_timeout_seconds: float = 300.0
    """Janitor reclaim timeout for ingestion job leases (issue #559): a
    'running' job whose heartbeat is older than this is requeued (or failed at
    the attempts cap). Must exceed 4x jobs_heartbeat_interval_seconds.
    Range 15.0-3600.0."""
    jobs_stall_timeout_seconds: float = 900.0
    """Per-file progress stall budget for lease-mode reindex jobs (issue
    #1010): a 'running' job whose progress watermark (progress_at, falling
    back to started_at/created_at) is older than this while its worker is
    live is released by the deadline-driven stall watchdog and re-claimed by
    the same worker — the heartbeat proves liveness, not progress, so a
    wedged-but-heartbeating job otherwise stays 'running' forever. The
    janitor's heartbeat-age reclaim remains the crash backstop. Must exceed
    jobs_lease_reclaim_timeout_seconds AND document_parse_timeout (a single
    slow first file must never look stalled). Range 60.0-7200.0."""
    jobs_max_attempts: int = 3
    """Durable attempt cap per ingestion job row (issue #559): the janitor
    settles a row at/over this many attempts terminally instead of requeuing
    it again. Range 1-20."""
    ingestion_job_lease_enabled: bool = True
    """Env-only deployment switch for the DB-claimed ingestion lease
    (issue #559 stage 1). Deliberately NOT runtime-settable: it selects the
    claim path at process start, and flipping it requires a restart so the
    in-flight migration always runs before the new claim path serves work."""
    wiki_kms_job_lease_enabled: bool = True
    """Env-only deployment switch for the shared DB-claimed lease on the wiki
    and KMS compile queues (issue #559 stage 2). Same env-only rule as
    ``ingestion_job_lease_enabled``: selects the claim path at process start;
    a restart applies a flip, and a lease-disabled boot reverse-syncs
    not-yet-claimed rows back to the legacy tables (non-lossy rollback)."""
    reindex_job_lease_enabled: bool = True
    """Env-only deployment switch for the shared DB-claimed lease on the
    reindex queue (issue #559 stage 3). Same env-only rule as
    ``ingestion_job_lease_enabled``: selects the claim path at process start;
    a restart applies a flip, and a lease-disabled boot reverse-syncs
    not-yet-claimed rows back to ``document_reindex_jobs``."""
    draft_job_lease_enabled: bool = True
    """Env-only deployment switch for the shared lease primitives on the draft
    job queue (issue #559 stage 4). ``draft_jobs`` IS the lease store in both
    modes, so this switch changes only the claim/fencing code path; flipping
    it requires a restart."""

    # ── Ingestion performance configuration ──────────────────────────────────
    ingestion_queue_max_size: int = 1000
    """Max size for the ingestion and enrichment asyncio.Queue (backpressure bound).
    1000 follows the Python/asyncio best-practice range (100-1000) for I/O-bound RAG workers.
    """
    ingestion_worker_count: int = 2
    """Number of concurrent document ingestion workers (1-16)."""
    optimize_mode: str = "periodic"
    """LanceDB table compaction mode: 'after_every_write' (current), 'periodic' (every N chunks), 'manual' (never during ingestion)."""
    optimize_interval_chunks: int = 5000
    """Number of chunks between optimize() calls when optimize_mode is 'periodic'."""
    embedding_concurrent_batches: int = 4
    """Maximum number of embedding batches to process concurrently (1-16). Set to 1 for sequential behavior."""
    embedding_global_concurrent_batches: int = 4
    """Global cap for concurrent embedding batch API calls across all simultaneous documents (1-16)."""
    optimize_on_shutdown: bool = True
    """When True, BackgroundProcessor.stop() calls VectorStore.flush_optimize() during graceful shutdown."""
    ingestion_llm_mode: str = "instant"
    """LLM client used for optional ingestion-time LLM work: 'instant', 'thinking', or 'disabled'."""
    vector_search_concurrency: int = 32
    """Maximum concurrent LanceDB search operations (1-64). Semaphore size for parallel vector searches."""
    search_semaphore_timeout_seconds: float = 30.0
    """Timeout in seconds for search semaphore acquisitions. Prevents indefinite blocking if search concurrency is saturated."""
    write_lock_timeout_seconds: float = 30.0
    """Timeout in seconds for write lock acquisitions. Prevents indefinite
    deadlock if a write operation hangs. The 1.0-300.0 range is deliberately
    RETAINED even though a full vector-index build can hold the lock for
    longer (a 204K-row IVF-PQ build measured ~706 s in the 2026-10-22
    incident): a waiter that times out on maintenance contention raises
    WriteLockTimeoutError, which classifies to its own stable code and
    requeues with backoff floored at this window (capped at
    max(60, this value)) WITHOUT consuming the terminal attempt cap, so an
    ingest survives any build length without a bigger wait (issue #1011).
    The janitor still cap-settles a contention-marked row whose WORKER DIED
    (the crash path); the never-terminal guarantee is for a live worker."""

    # ── Shared inference admission (issue #518, Workstream E3) ──────────────
    # Per-endpoint/per-device admission budgets shared by chat, Instant,
    # embedding, reranking, vision and background workers. Defaults are
    # conservative and deliberately generous (>= the per-process semaphores
    # they complement) so enabling admission does not change throughput;
    # tighten only after baseline observation. Set ADMISSION_STORE_URL to a
    # redis:// URL to share budgets across uvicorn workers/replicas — empty
    # means process-local (the documented single-process boundary).
    admission_enabled: bool = True
    """Enable shared inference admission. False = zero-overhead pass-through."""
    admission_chat_budget: int = 8
    """Concurrent chat (thinking-mode) generation admits. Generous by design (no bound exists today).
    Chat and background share one LLM-device budget key sized max(chat, background)
    (#687), so foreground chat preempts local background holders when the device saturates."""
    admission_instant_budget: int = 4
    """Concurrent instant-mode generation admits."""
    admission_embedding_budget: int = 4
    """Concurrent embedding admits (mirrors embedding_global_concurrent_batches)."""
    admission_reranking_budget: int = 4
    """Concurrent reranking admits (rerank is sequential per request; 4 is generous)."""
    admission_vision_budget: int = 2
    """Concurrent vision/multimodal admits (mirrors multimodal_concurrency)."""
    admission_background_budget: int = 2
    """Concurrent background-work admits. Shares the LLM-device budget key with chat
    (budget = max(chat, background), #687), so at the default chat budget of 8 this
    setting does NOT cap background work — any value up to the chat budget has no
    effect, and a value ABOVE the chat budget raises the chat cap with it. Background
    is preemptable by foreground chat and queues when chat saturates the key (see
    docs/operations.md for the queue-bound arithmetic)."""
    admission_queue_max_size: int = 64
    """Per-class bound on in-flight holders for the budget key plus queued waiters
    for the class; at or over the bound requests are rejected immediately (queue_full)."""
    admission_deadline_seconds: Optional[float] = None
    """Default queue deadline per admit in seconds. None = no deadline (conservative default)."""
    admission_store_url: str = ""
    """Shared admission store URL (redis://...). Empty = process-local MemoryAdmissionStore."""

    # ── Telemetry (issue #518, Workstream E3) ───────────────────────────────
    telemetry_enabled: bool = True
    """Enable turn correlation, measured stage/queue/provider metrics and /metrics. OTel export is an optional extra."""
    telemetry_registry_dir: str = ""
    """Shared shard directory for multiprocess /metrics aggregation. Empty =
    single-process counters; set per deployment (all workers share one dir)
    when running uvicorn/workers > 1 (swarm review F-008)."""


    # ── Embedding model validation configuration ───────────────────────────────────
    strict_embedding_model_check: bool = True
    """Enable strict validation that the live TEI model matches EMBEDDING_MODEL at startup."""

    # ── Reranker configuration ────────────────────────────────────────────────
    reranker_url: str = ""
    """TEI-compatible reranker endpoint URL. Empty = use sentence-transformers locally."""
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    """HuggingFace model ID for local reranking, or model name sent to TEI endpoint."""
    reranking_enabled: bool = True
    """Enable cross-encoder reranking after vector retrieval."""
    reranker_top_n: int = 7
    """Number of chunks to keep after reranking."""
    initial_retrieval_top_k: int = 20
    """Chunks fetched from vector store BEFORE reranking."""
    reranker_max_batch: int = 32
    """Max texts per /rerank request (issue #719). TEI enforces a per-request
    client batch cap (bundled default 32; host-side --max-client-batch-size).
    A larger candidate set is split into batches of this size so an over-cap
    set still reranks instead of silently degrading to vector order."""
    reranker_timeout_seconds: float = 12.0
    """HTTP timeout (seconds) for the TEI reranker endpoint. On timeout or failure the
    query degrades to un-reranked vector order, so keep this comfortably above the
    reranker's p99 latency to avoid quality regressions and circuit-breaker trips
    (reranking_cb fail_max=3 → a 30s outage for all callers). Lower it only to bound
    worst-case pre-generation latency. Read once when the HTTP client is first created."""

    # ── Hybrid search configuration ─────────────────────────────────────────
    hybrid_search_enabled: bool = True
    """Combine BM25 keyword search with dense vector search using RRF fusion."""
    hybrid_alpha: float = 0.6
    """Weight for dense vs BM25 scores in RRF. 0.0 = pure BM25, 1.0 = pure dense."""

    # ── RRF fusion tuning ───────────────────────────────────────────────────
    hybrid_rrf_k: int = 60
    """RRF k parameter for per-arm dense/FTS fusion within a single scale. Lower = sharper top-list preference."""
    multi_query_rrf_k: int = 60
    """RRF k parameter for cross-variant fusion (original + stepback + HyDE). Lower = sharper top-list preference. Operators may lower to 20 for recall-heavy workloads."""
    multi_scale_rrf_k: int = 60
    """RRF k parameter for multi-scale fusion across chunk sizes."""
    memory_rrf_k: int = 60
    """RRF k parameter for memory hybrid retrieval (FTS + dense fusion)."""
    memory_retrieval_enabled: bool = True
    """Enable memory retrieval as part of RAG queries. When False, the
    chat pipeline skips the memory_store search step entirely."""
    memory_retrieval_top_k: int = 5
    """Maximum memories returned by hybrid memory search per query."""
    memory_embed_budget_seconds: float = Field(default=10.0, gt=0)
    """Total per-call budget in seconds for the memory query-embedding precompute
    (issue #939): one asyncio.timeout window covering BOTH the EMBEDDING admission
    acquire and the embed await, on the chat-turn path and the memories search
    route. On expiry the memory leg degrades to FTS-only with a WARNING naming
    the mechanism instead of stalling the turn; the embed task is cancelled.
    Finite-bounded (<= 600.0) by validate_memory_embed_budget_seconds — a
    non-finite value would silently disable the budget (swarm-review F-005)."""
    memory_store_pool_size: int = 10
    """Dedicated SQLiteConnectionPool max_size for MemoryStore concurrent
    retrieval operations. Default 10 matches the application pool default
    and removes the historical bottleneck of 2."""
    db_pool_max_size: int = 10
    """Maximum number of connections in the main application SQLiteConnectionPool
    (the singleton seeded at startup and shared by the get_pool() cache). Default
    10. Must be >= 1. This is the pool backing auth/permission checks, route DB
    access, and (briefly) the streaming-chat pre-stream auth boundary. Separate
    from memory_store_pool_size, which governs the MemoryStore pool."""
    memory_relevance_filter_enabled: bool = True
    """When True, apply similarity thresholds to filter out weakly related memories
    before injecting them into the prompt. Prevents unrelated memories from polluting
    document-grounded answers."""
    memory_dense_min_similarity: float = 0.30
    """Minimum cosine similarity for a memory to pass dense-path filtering.
    Memories with sim <= 0.0 are always excluded. Raise this to tighten relevance."""
    memory_rrf_min_score: float = 0.005
    """Minimum RRF fused score for a memory to pass RRF-path filtering."""
    memory_context_top_k: int = 3
    """Maximum memories actually injected into the prompt after relevance filtering.
    Applied after threshold filtering; further limits prompt context pollution."""
    memory_dense_max_candidates: int = 1000
    """Maximum memories scanned by the dense (cosine) memory search on the full,
    unfiltered path, ordered by recency before similarity ranking. Dense is now the
    sole path to purely-semantic recall (it is no longer pre-filtered to FTS hits), so
    this bounds the Python-side cosine work while giving semantic recall a wide pool.
    For vaults larger than this, the oldest memories fall outside the dense scan; raise
    it (at O(n) CPU cost) if a vault needs deeper recency reach."""
    memory_eviction_interval_seconds: int = 300
    """Interval, in seconds, between periodic background sweeps that delete expired
    memories (rows with a past `expires_at`). Runs off the search hot path (issue #263);
    see `MemoryStore.periodic_eviction_loop` in memory_store.py."""
    memory_embed_heal_interval_seconds: int = 600
    """Interval, in seconds, between periodic embed-heal ticks that re-embed
    memory rows whose embedding is NULL (issue #937): a runtime embed failure
    heals itself once the provider recovers — no restart and no superadmin
    action. Bounded to [60, 86400]: the floor keeps an unhealthy provider
    from being hot-looped; the ceiling keeps an arbitrarily large value from
    breaking asyncio.sleep arithmetic. The healer selects NULL rows only and
    each row's embed runs inside the #939 EMBEDDING admission +
    memory_embed_budget_seconds window; see
    MemoryStore.periodic_embed_heal_loop in memory_store.py."""
    rag_trace_in_response: bool = False
    """When True, RAG queries emit a ``trace`` field in the streaming
    done event with detailed retrieval/generation observability. Default
    False keeps the trace out of normal user-visible metadata; flip on
    for eval runs or when the existing debug panel is active."""
    rrf_weight_original: float = 1.0
    """Weight for original query arm in cross-variant RRF fusion. Applied directly (not normalized). Defaults sum to 2.0."""
    rrf_weight_stepback: float = 0.5
    """Weight for step-back variant arm in cross-variant RRF fusion. Applied directly (not normalized). Set to 0.0 to exclude."""
    rrf_weight_hyde: float = 0.5
    """Weight for HyDE variant arm in cross-variant RRF fusion. Applied directly (not normalized). Set to 0.0 to exclude."""
    exact_match_promote: bool = True
    """Promote the top-1 dense result from the original query into the top-5 of fused results if missing. Belt-and-suspenders safeguard against fusion math demoting exact matches."""
    rrf_legacy_mode: bool = False
    """When True, forces k=60 uniform weights and disables exact-match promotion. Fast rollback to pre-change behavior."""

    # ── Contextual chunking configuration ─────────────────────────────────────
    contextual_chunking_enabled: bool = False
    """Enable LLM-based contextual chunking (prepends document context to each chunk)."""
    contextual_chunking_concurrency: int = 5
    """Maximum concurrent LLM calls for contextual chunking."""

    # ── Multi-scale chunk indexing configuration ──────────────────────────────
    multi_scale_indexing_enabled: bool = True
    """Enable multi-scale chunk indexing (index chunks at multiple sizes for varied recall)."""
    multi_scale_chunk_sizes: str = "768,1536"
    """Comma-separated list of chunk sizes (in characters) for multi-scale indexing."""
    multi_scale_overlap_ratio: float = 0.1
    """Overlap ratio between adjacent chunks at each scale (0.0-1.0)."""

    # ── Query transformation configuration ────────────────────────────────────
    query_transformation_enabled: bool = True
    """Enable query transformation using step-back prompting for broader retrieval."""

    stepback_enabled: bool = True
    """Enable step-back prompting: generate a broader, more general version of the query to improve recall."""

    retrieval_consolidated_rerank: bool = True
    """Sub-query orchestration (issue #511): fuse + dedupe evidence from all sub-queries BEFORE one
    final rerank call instead of reranking every sub-query separately. Set False to restore the
    legacy per-sub-query rerank behavior (rollback switch)."""

    retrieval_kms_overlap: bool = True
    """Start KMS retrieval concurrently with the document pipeline (issue #511) instead of awaiting
    wiki+KMS before document retrieval; wiki evidence still gates raw RAG (precedence preserved).
    Set False to restore the legacy serialized wiki/KMS gather (rollback switch)."""

    query_transform_temperature: float = 0.0
    """Temperature for LLM calls during query transformation (step-back). Set to 0.0 for deterministic results."""

    hyde_temperature: float = 0.0
    """Temperature for LLM calls during HyDE hypothetical document generation. Set to 0.0 for deterministic results."""

    query_transform_cache_ttl_sec: int = 86400
    """Time-to-live in seconds for cached query transformation results. Default 24 hours."""

    chat_message_max_chars: int = 20000
    """Maximum length in characters of a LIVE chat message accepted by the chat
    endpoints (POST /api/chat message and POST /api/chat/stream final message).
    Bounds raw-user-input regex work on the query-transformer hot path (#922)
    and prompt cost. Prior-turn history is intentionally NOT bounded by this
    setting (legitimate assistant answers can be long)."""

    assistant_message_max_chars: int = 131072
    """Floor for the assistant-role body backstop on the two chat write routes.
    The effective cap is this value or `thinking_max_tokens * 8`, whichever is
    larger, so it follows the live thinking-mode budget and a legitimate long
    answer still saves; it is not the LIVE-user cap (#922/#1202)."""

    active_user_cache_ttl_seconds: int = 30
    """Time-to-live in seconds for cached active-user lookups in get_current_active_user.
    0 disables the in-memory cache entirely. Positive values must be between 5 and 300
    inclusive.
    """

    # ── Retrieval evaluation configuration ────────────────────────────────────
    retrieval_evaluation_enabled: bool = True
    """Enable CRAG-style retrieval evaluation (CONFIDENT/AMBIGUOUS/NO_MATCH classification)."""

    # ── Context distillation configuration ────────────────────────────
    context_distillation_enabled: bool = True
    """Enable context distillation: deduplicate sentences and optionally synthesize context."""

    context_distillation_dedup_threshold: float = 0.92
    """Cosine similarity threshold for sentence deduplication in context distillation (0.0-1.0)."""

    context_distillation_synthesis_enabled: bool = True
    """Enable LLM-based context synthesis when retrieval evaluation returns NO_MATCH only."""

    # ── Instant-mode latency overrides ────────────────────────────────────
    # Instant mode trades retrieval quality for speed. These flags skip the
    # expensive pre-generation LLM aux calls in Instant mode only; Thinking
    # mode is unaffected and keeps the full quality pipeline.
    instant_skip_query_transformation: bool = True
    """In Instant mode, skip step-back query transformation (saves one LLM call)."""

    instant_skip_retrieval_evaluation: bool = True
    """In Instant mode, skip CRAG retrieval evaluation (saves one LLM call)."""

    instant_skip_distillation_synthesis: bool = True
    """In Instant mode, skip context-distillation LLM synthesis. Defense-in-depth:
    synthesis only runs on a NO_MATCH verdict, which Instant no longer produces when
    instant_skip_retrieval_evaluation is True, so this is a belt-and-suspenders guard."""

    instant_skip_followup_rewrite: bool = False
    """In Instant mode, skip the follow-up rewrite LLM call. Default False: the rewrite
    runs on the fast Instant client and improves multi-turn retrieval, so it is kept on
    unless an operator explicitly trades it away for latency."""

    # ── Token budget configuration ────────────────────────────────────────
    context_max_tokens: int = 6000
    """Maximum approximate tokens for packed context before prompt building."""

    primary_evidence_count: int = 0
    """Override for primary evidence chunk count in prompt builder. 0 = use formula (min(max(n-2, 3), min(n, 5)))."""

    anchor_best_chunk: bool = True
    """Anchor the top-ranked chunk at both the start and end of the context region.
    Standard mitigation for lost-in-the-middle. Skipped if the top chunk exceeds 50% of context_max_tokens."""

    token_pack_strategy: str = "reserved_best_fit"
    """Token packing strategy: 'reserved_best_fit' reserves top-3 (never skipped) and uses best-fit for
    remaining chunks (no early break). 'greedy' is the legacy first-fit with early break."""

    prompt_budget_enabled: bool = False
    """Apply the optional model_context_tokens cap to the assembled prompt (issue #511).
    Chat still respects the configured provider context window when this option is disabled."""

    model_context_tokens: int = 8192
    """Total context window of the selected chat model, in tokens. Operators MUST set this to match
    the deployed model; 8192 is a deliberately conservative default. Only used when
    prompt_budget_enabled is True."""

    prompt_reserve_output_tokens: int = 2048
    """Target answer headroom before trimming a chat prompt to the provider window.
    The target is capped by the requested output and half of the provider window. The optional
    model_context_tokens budget also uses this setting when prompt_budget_enabled is True."""

    context_distiller_max_sentences: int = 600
    """Hard cap on sentences admitted to context-distiller dedup (issue #511). The greedy
    similarity loop is O(n^2); inputs above the cap are truncated with a logged note."""

    # ── Chunking strategy ──────────────────────────────────────────────
    semantic_chunking_strategy: str = "title"
    """Chunking strategy: 'title' for fixed-size, 'embedding' for cosine-similarity breakpoints."""

    # ── HyDE (Hypothetical Document Embeddings) configuration ──
    hyde_enabled: bool = False
    """Enable HyDE: generate a hypothetical answer passage and embed it as additional query vector. Default False."""

    # ── Retrieval recency configuration ──────────────────────────
    retrieval_recency_weight: float = 0.1
    """Weight for recency score blending in RRF fusion (0.0 = disabled, 1.0 = fully recency-based)."""

    # ── Parent-document retrieval configuration (Issue #12) ──────────────────
    parent_retrieval_enabled: bool = True
    """Enable parent-window expansion at prompt time: retrieve on small chunks, deliver the
    surrounding parent window to the LLM for broader context.

    When True, the prompt builder reads chunk.parent_window_text and renders
    the broader window with [[MATCH: …]] markers around the original small
    chunk. Chunks without a stored parent window (legacy ingest, spreadsheets,
    schema files) gracefully degrade to small-chunk-only rendering — the
    feature is safe to enable on un-migrated databases.

    Operators who explicitly want the legacy behavior can set this to False
    via env. The startup validation in lifespan.py emits a log warning when
    the chunks table does not yet have parent-window columns populated."""

    new_dedup_policy: bool = True
    """Enable group-aware dedup: preserve up to PER_DOC_CHUNK_CAP chunks per document and
    cap breadth at UNIQUE_DOCS_IN_TOP_K distinct documents. Replaces UID-strip dedup that
    collapsed the best document's multiple strong chunks to one. Default True (safe improvement)."""

    per_doc_chunk_cap: int = 5
    """Maximum chunks kept per document after group-aware dedup. Higher values give more
    context from each document at the cost of less diversity across sources."""

    unique_docs_in_top_k: int = 5
    """Maximum distinct documents allowed in the final dedup output when new_dedup_policy is
    enabled. Balances breadth vs. depth in source diversity."""

    parent_window_chars: int = 6000
    """Size of the parent window (in characters) delivered to the prompt when
    parent_retrieval_enabled=True. The matched small chunk is bracketed with [[MATCH:…]]
    markers inside this window for the LLM to orient itself."""

    # ── Ingestion integrity configuration (Issue #13) ────────────────────────
    index_rebuild_delta: float = 0.2
    """Fraction of row churn (deletes / previous row count) that triggers an IVF_PQ index
    rebuild. Default 0.2 = 20% row loss triggers rebuild. Keeps ANN search accurate after
    bulk deletes without rebuilding on every small delete."""

    reupload_safe_order: bool = True
    """Use insert-then-delete ordering for re-uploads with a changed file hash. When True,
    new chunks are inserted and the file pointer is flipped BEFORE old chunks are deleted,
    ensuring the corpus is never in a zero-chunk state for a live document."""

    # ── Agentic RAG configuration ────────────────────────────────────────
    agentic_rag_enabled: bool = False
    """Enable agentic multi-step RAG (iterative retrieval + LLM synthesis via tool registry)."""

    # ── Chunk enrichment / curator configuration ───────────────────────────
    chunk_enrichment_enabled: bool = False
    """Enable curator-style chunk enrichment (generates auxiliary metadata for retrieval)."""
    chunk_enrichment_concurrency: int = 5
    """Maximum concurrent LLM calls for chunk enrichment."""
    chunk_enrichment_fields: str = "summary,questions,entities"
    """Comma-separated list of enrichment fields to generate: summary, questions, entities, aliases."""

    # ── Wiki / Knowledge Compiler configuration ──────────────────────────
    wiki_enabled: bool = True
    """Master switch for the Knowledge Compiler / wiki subsystem."""
    wiki_fts_page_search_max_candidates: int = 5
    """Upper bound on the candidate-pool size that triggers the FTS page-search
    fallback (phase 4 of wiki retrieval). Page search only runs when the
    candidates dict from phases 1–3 contains fewer than this many entries.
    Lower values (e.g. 0) make page search more aggressive; higher values
    make it rarer. Default 5 preserves the historical hardcoded threshold;
    issue #101 reported a default of 3 — operators that want to recover the
    original behavior can set WIKI_FTS_PAGE_SEARCH_MAX_CANDIDATES=3."""
    wiki_compile_on_ingest: bool = True
    """Run wiki compile when a document finishes indexing."""
    wiki_compile_on_query: bool = True
    """Run wiki compile when a chat query touches the vault."""
    wiki_compile_after_indexing: bool = True
    """Legacy opt-out; indexing compile requires this and wiki_compile_on_ingest."""
    wiki_lint_enabled: bool = True
    """Run wiki lint sweeps when triggered from the UI."""

    # ── Optional LLM Wiki Curator (PR C wires this through) ───────────────
    wiki_llm_curator_enabled: bool = False
    """Master switch for the LLM-assisted wiki curator. Default OFF."""
    wiki_llm_curator_url: str = ""
    """OpenAI-compatible /v1/chat/completions base URL for the curator model.
    Empty when the curator is disabled. SSRF-guarded at the route boundary."""
    wiki_llm_curator_model: str = ""
    """Model name passed to the curator endpoint. Empty when disabled."""
    wiki_llm_curator_temperature: float = 0.0
    """Temperature for curator calls. Default 0.0 for determinism."""
    wiki_llm_curator_max_input_chars: int = 6000
    """Maximum source characters, taken from the start of the document,
    curated across all curator calls for one document (1000-24000); each
    call's prompt re-applies this bound to its own chunk snippet. The
    curated span never goes below one 2000-char chunk."""
    wiki_llm_curator_max_output_tokens: int = 2048
    """max_tokens passed to the curator per call."""
    wiki_llm_curator_timeout_sec: float = 120.0
    """Per-call timeout in seconds (10-600)."""
    wiki_llm_curator_concurrency: int = 1
    """Maximum concurrent curator calls inside one compile job (1-4)."""
    wiki_llm_curator_mode: str = "draft"
    """draft (always status='needs_review') or active_if_verified
    (status='active' iff source_quote + chunk_id verify)."""
    wiki_llm_curator_require_quote_match: bool = True
    """Reject candidates whose source_quote does not match the source text."""
    wiki_llm_curator_require_chunk_id: bool = True
    """Reject candidates whose chunk_id is not in the provided chunk set."""
    wiki_llm_curator_run_on_ingest: bool = True
    """Run the curator in ingest compile jobs when curator is enabled."""
    wiki_llm_curator_run_on_query: bool = False
    """Run the curator in query compile jobs. Default OFF to protect chat latency."""
    wiki_llm_curator_run_on_manual: bool = True
    """Run the curator in manual / recompile jobs when curator is enabled."""
    # SSRF-guard local-endpoint opt-ins (issue #726, T1-02-K-12). These are
    # ENV-ONLY keys (documented in .env.example; deliberately NOT part of the
    # admin-writable SettingsUpdate surface). Tolerant of the shipped EMPTY
    # value (`.env.example` ships `ALLOW_LOCAL_CURATOR=` and compose forwards
    # an empty default, which plain bool parsing would reject at startup):
    # empty and unset both mean disabled.
    allow_local_curator: Union[bool, Literal[""]] = False
    """Allow loopback/private curator endpoints when ALLOW_LOCAL_CURATOR=1/true
    (case-sensitive, after trimming — the same grammar as the process
    environment; any other value is disabled, never a boot error).

    Read at call time with process-environment precedence (see
    services/curator_ssrf.py): a key present in os.environ wins verbatim so
    dynamic flipping keeps working; otherwise this .env-backed field applies.
    """

    allow_local_services: Union[bool, Literal[""]] = False
    """Allow loopback service endpoints when ALLOW_LOCAL_SERVICES=1/true
    (same grammar and precedence notes as allow_local_curator).

    Same precedence and empty-tolerance as allow_local_curator (read at call
    time in services/ssrf.py).
    """

    @field_validator("allow_local_curator", "allow_local_services", mode="before")
    @classmethod
    def _normalize_optin_bool(cls, v):
        # Normalize to the SAME grammar the call-time process-environment
        # readers use (curator_ssrf.py / ssrf.py: only "1"/"true"/"True"
        # enable, after trimming) so one operator value means one posture
        # regardless of source (review round: grammar-split closure). Empty
        # must boot as disabled, not crash pydantic's bool parser (issue
        # #726 review probe); unknown values are disabled, never boot-fatal
        # (base treated unknown keys as inert via extra="ignore").
        if isinstance(v, bool):
            return v
        if v is None:
            return False
        if isinstance(v, str):
            return v.strip() in ("1", "true", "True")
        return v


    # ── KMS / Knowledge Management configuration ─────────────────────────
    kms_enabled: bool = True
    """Master switch for the KMS (user-curated knowledge management) subsystem."""
    kms_compile_on_ingest: bool = True
    """Create/refresh a KMS document entry when a document finishes indexing."""

    general_chat_enabled: bool = False
    """Permit authenticated launches of the separate General Chat service."""
    donsetch_url: str = ""
    """Allowlisted Streamable HTTP MCP endpoint, or empty for offline chat."""
    donsetch_api_key: str = Field(default="", repr=False)
    """Optional bearer credential for the configured Donsetch endpoint."""

    # ── Draft Room configuration (issue #435, SPEC.md section 15) ────────
    # PR 1 subset. Compile/model-routing limits below this block (issue #436)
    # complete the SPEC.md §15 settings table.
    draft_room_enabled: bool = False
    """Master switch for Draft Room. Default False: every mutating route (create, edit, upload, compile, Ready, promote, single-input delete) returns 503 draft_room_disabled, while capability discovery, owner list/read/export, job cancel, revision export, and whole-draft delete stay available for cleanup."""
    draft_max_inputs: int = 10
    """Maximum number of uploaded inputs per Draft Room project."""
    draft_max_total_input_mb: int = 250
    """Maximum total raw input bytes per project, in MB. The global per-file max_file_size_mb limit still applies to each upload."""
    draft_max_total_parsed_chars: int = 500000
    """Aggregate cap on normalized parsed characters across a project's ready inputs. Bounds decompression and parser amplification."""
    draft_parse_timeout_seconds: int = 300
    """Wall-clock limit for a single input extraction job."""
    draft_upload_rate_limit: str = "20/minute"
    """Rate limit for Draft Room input uploads."""
    draft_poll_interval_seconds: float = 2.0
    """Poll interval for the durable Draft Room job processor."""

    # ── Canvas configuration (issue #509) ─────────────────────────────────
    # Versioned code/document canvas. Purely additive: no chat endpoint,
    # schema object, or prompt is altered. Every entry point (frontend buttons
    # and backend routes alike) fails closed, so default-on changes nothing for
    # users who never open a canvas. Operators wanting the pre-#509 surface
    # set CANVAS_ENABLED=false (all canvas routes 503, UI hidden).
    canvas_enabled: bool = True
    """Master switch for the versioned canvas. When False every canvas route
    returns 503 canvas_disabled and the frontend entry points stay hidden."""
    canvas_max_artifact_kb: int = 512
    """Maximum artifact content size in KB enforced at create and save (413
    canvas_artifact_too_large beyond it)."""
    canvas_max_versions: int = 500
    """Per-artifact version cap enforced on every append path (save, restore,
    model edit). 413 canvas_version_limit_reached beyond it; raise or add a
    retention policy before lowering."""

    # ── Draft Room pipeline (issue #436, SPEC.md section 15) ──────────────
    draft_allowed_model_origins: Annotated[list[str], NoDecode] = []
    """Comma-separated exact normalized origins (scheme://host:port) allowed to
    receive ordinary-tier Draft Room model content. Empty blocks compile
    (fail closed). Enforced before enqueue and before every model call."""
    draft_sensitive_allowed_model_origins: Annotated[list[str], NoDecode] = []
    """Stricter exact-origin allowlist required for the `sensitive` tier, in
    addition to draft_allowed_model_origins. Empty blocks sensitive-tier
    compile (fail closed)."""

    # ── Multimodal artifact enrichment configuration (issue #461) ──────────
    # Default OFF + fail-closed: no external multimodal provider is contacted until
    # global enablement AND a per-vault opt-in AND exact-origin allowlisting AND
    # SSRF safety all hold. Raw evidence is never rewritten; only derived
    # description/search proxies are produced for typed artifacts (image/chart/
    # table/equation) whose typed atoms/assets exist (issue #460).
    multimodal_enrichment_enabled: bool = False
    """Global master switch for multimodal artifact enrichment. Default OFF. This
    enables the pipeline (overall feature is also gated per-vault and by exact-origin
    allowlist + SSRF), it is never sufficient on its own to transmit data."""
    multimodal_allowed_model_origins: Annotated[list[str], NoDecode] = []
    """Comma-separated exact normalized origins (scheme://host:port) allowed to
    receive vault artifact content for multimodal enrichment. Empty (default)
    fails closed -- zero outbound calls."""
    multimodal_chat_url: str = ""
    """OpenAI-compatible multimodal /chat/completions base URL. Empty when disabled.
    SSRF + exact-origin policy guarded before every call."""
    multimodal_model: str = ""
    """Multimodal model name passed to the enrichment endpoint. Empty when disabled."""
    multimodal_mode: str = "thinking"
    """Logical mode label reported in safe provider snapshots/audit (thinking/instant)."""
    multimodal_timeout_seconds: float = 60.0
    """Per-call timeout for a multimodal enrichment request."""
    multimodal_concurrency: int = 2
    """Maximum concurrent multimodal enrichment calls."""
    multimodal_max_assets_per_batch: int = 4
    """Maximum typed assets enriched together in one request batch."""
    multimodal_max_asset_bytes: int = 10485760
    """Per-asset byte cap loaded for enrichment (10 MiB default)."""
    multimodal_max_total_payload_bytes: int = 41943040
    """Total per-request payload byte cap (40 MiB default)."""
    multimodal_max_pixels: int = 4000000
    """Decoded image pixel cap per asset (width*height) for enrichment."""
    multimodal_max_attempts: int = 3
    """Maximum enrichment attempts per artifact before permanent failure (retryable
    timeout/rate/temporary-provider failures back off; policy/schema failures never retry)."""
    multimodal_prompt_version: str = "v1"
    """Version identifier of the enrichment prompt template (part of the fingerprint)."""
    multimodal_schema_version: str = "v1"
    """Version identifier of the derived response schema (part of the fingerprint)."""
    multimodal_impl_version: str = "1"
    """Enrichment implementation/config version (part of the fingerprint)."""
    multimodal_query_vision_enabled: bool = False
    """Query-time vision master switch (issue #462). Default OFF. When ON, selected
    authorized artifact winners MAY be sent to the multimodal provider for
    query-conditioned observations AFTER retrieval/rerank/distill/pack. Always
    additionally gated by the per-vault multimodal provider opt-in, the exact-origin
    allowlist, and SSRF — never sufficient alone to transmit data."""

    draft_max_sections: int = 12
    """Maximum outline sections a compile job may produce."""
    draft_qa_retry_limit: int = 2
    """Number of revisions allowed for each bounded editorial (lint/copy/standards) loop."""
    draft_job_timeout_seconds: int = 1800
    """Total wall-clock budget, in seconds, for one compile job."""
    draft_job_max_model_calls: int = 40
    """Hard per-job cap on model calls across every compile stage."""
    draft_compile_rate_limit: str = "5/minute"
    """Rate limit for Draft Room compile and retry requests, per user."""
    draft_research_retrieval_limit: int = 8
    """Maximum sources retrieved per research facet via rag_engine.retrieve_sources."""
    draft_transient_retry_limit: int = 2
    """Maximum automatic retries for a transient provider/retrieval error inside
    a single compile job, with bounded backoff between attempts."""
    draft_boilerplate_rule_version: str = "1"
    """Default curated-boilerplate rule version applied by the deterministic
    lint stage and recorded on lint findings."""
    draft_lint_rewrite_limit: int = 2
    """Maximum automatic rewrite attempts the lint stage may apply before
    surfacing remaining boilerplate findings unresolved."""
    draft_default_logical_mode: str = "thinking"
    """Default logical model mode ("instant" or "thinking") for Draft Room
    compile stages that do not pin a specific mode."""
    draft_evidence_min_score: float = 0.05
    """Minimum normalized relevance for vault-retrieved evidence to enter the
    Draft Room evidence registry (issue #1149). Compared against a typed
    per-source-kind normalization in [0, 1] where higher is better (cosine
    similarity, sigmoid rerank scores, bounded wiki/KMS decays). Sources of a
    kind without an absolute scale ("fts" raw BM25 magnitudes) gate on
    draft_evidence_min_fts_score instead; kinds with unknown polarity are
    never gated. Strict comparison: equality passes."""
    draft_evidence_min_fts_score: float = 0.5
    """Minimum raw BM25/FTS score for document full-text-search evidence rows
    (issue #1149). Separate scale from draft_evidence_min_score because raw
    BM25 magnitudes have no absolute [0, 1] meaning; default aligned with the
    upstream document-retrieval FTS floor so default gating is at parity."""
    draft_quality_section_floor_words: int = 40
    """Absolute floor, in words, for the per-section over-budget blocker: a
    section blocks only above max(1.5 x budget, budget + this floor), so tiny
    sections can never trip the relative rule alone (issue #1150)."""
    draft_quality_rule_version: str = "1"
    """Version of the deterministic quality-gate rule set (length, duplicate,
    heading, process-commentary and trailing-source blockers, issue #1150).
    Recorded on those lint findings so waivers stay bound to the rule set
    they were granted against; independent of the curated boilerplate
    version. Any change to a gate rule must bump this."""

    # Document processing configuration (legacy - DEPRECATED)
    chunk_size: int | None = None
    """[DEPRECATED] Token-based chunk size. Use chunk_size_chars instead."""
    chunk_overlap: int | None = None
    """[DEPRECATED] Token-based chunk overlap. Use chunk_overlap_chars instead."""
    max_context_chunks: int = 10
    """[DEPRECATED] Number of context chunks. Use retrieval_top_k instead."""

    # RAG configuration (legacy - DEPRECATED)
    rag_relevance_threshold: float | None = None
    """[DEPRECATED] Relevance threshold. Use max_distance_threshold instead."""
    vector_top_k: int | None = None
    """[DEPRECATED] Vector top K. Use retrieval_top_k instead."""
    maintenance_mode: bool = False
    redis_url: str = "redis://localhost:6379/0"
    embedding_cache_ttl_seconds: int = 604800
    """Time-to-live in seconds for cached embeddings in Redis. Default 7 days."""

    redis_io_timeout_seconds: float = 1.0
    """Bounded timeout for OPTIONAL Redis cache reads/writes on request paths (issue #511): the sync
    client call runs in a worker thread and is abandoned past this timeout, degrading to cache-miss.
    Does not apply to auth-critical Redis use (CSRF)."""
    csrf_token_ttl: int = 900
    admin_rate_limit: str = "10/minute"

    # Rate limiting
    chat_rate_limit: str = "30/minute"
    """Rate limit for chat endpoints."""
    search_rate_limit: str = "30/minute"
    """Rate limit for search endpoints."""
    vault_create_rate_limit: str = "30/minute"
    """Rate limit for vault creation endpoints."""
    memory_mutation_rate_limit: str = "30/minute"
    """Rate limit for memory mutation endpoints (create, update, delete)."""
    health_probe_rate_limit: str = "30/minute"
    """Rate limit for the provider-probing health routes (deep health, LLM
    mode probe). These trigger real outbound LLM/embedding generations, so
    they are limited like chat; holders of health_check_api_key are exempt
    via the limiter whitelist (issue #551)."""
    trust_proxy_headers: bool = False
    """When True, trust X-Forwarded-For for client IP (use behind trusted reverse proxy). Default False for security."""

    # Host-header validation (defense-in-depth for reverse-proxy deployments).
    # When non-empty, TrustedHostMiddleware rejects requests whose Host header
    # is not in this list. Leave empty to disable (the default — useful for
    # local dev and root deployments accessed by bare IP).
    # NoDecode: pydantic-settings would otherwise JSON-decode the raw env/.env
    # value before parse_allowed_hosts runs, so the documented empty
    # (``ALLOWED_HOSTS=``) and comma-separated forms crashed Settings() at
    # import (#734).
    allowed_hosts: Annotated[list[str], NoDecode] = []

    health_check_api_key: str = ""
    csrf_cookie_secure: bool = False
    """Set Secure flag on CSRF cookie. Default False for local development. Set to True in production with HTTPS."""

    # Auto-scan configuration
    auto_scan_enabled: bool = True
    auto_scan_interval_minutes: int = 60

    # Logging configuration
    log_level: str = "INFO"

    # Feature flags
    enable_model_validation: bool = False
    eval_enabled: bool = False
    """Enable the evaluation endpoints (/eval/heuristic and /eval/live). Disabled by default for production safety."""

    # Admin security
    admin_secret_token: str = (
        ""  # Must be set via environment variable - no default for security
    )

    # Server-side token→scopes mapping for require_scope dependency.
    # Keys are admin tokens; values are lists of scopes authorized for that token.
    # The X-Scopes HTTP header is IGNORED — scopes derive only from this mapping.
    admin_token_scopes: dict[str, list[str]] = {}

    # User authentication
    users_enabled: bool = True
    """Enable multi-user JWT authentication. When False, only admin_secret_token auth is used."""

    jwt_secret_key: str = _INSECURE_DEFAULT_JWT_SECRET
    """Secret key for JWT signing. MUST be changed in production. Generate with: python -c \"import secrets; print(secrets.token_urlsafe(48))\""""

    jwt_algorithm: str = "HS256"
    """JWT signing algorithm. Restricted to the symmetric HS family (HS256, HS384,
    HS512) and validated fail-closed in auth_service.get_jwt_config. Rotating the
    algorithm invalidates outstanding tokens minted under the previous one."""

    audit_hmac_key_version: str = "v1"

    # Security settings
    max_file_size_mb: int = 100
    # NoDecode (see allowed_hosts): the shipped .env.example and the compose
    # ``${ALLOWED_EXTENSIONS:-}`` forward use comma/empty forms, which the
    # built-in JSON decode rejected before parse_allowed_extensions ran (#734).
    allowed_extensions: Annotated[set[str], NoDecode] = {
        ".txt",
        ".md",
        ".pdf",
        ".docx",
        ".pptx",
        ".csv",
        ".xls",
        ".xlsx",
        ".json",
        ".sql",
        ".py",
        ".js",
        ".ts",
        ".html",
        ".css",
        ".xml",
        ".yaml",
        ".yml",
        ".log",
    } | set(RASTER_IMAGE_EXTENSIONS)

    # Multimodal artifact storage bounds (issue #460). Binary assets are
    # confined per-vault and hardened against decompression bombs / oversize
    # generations. These default to permissive-but-bounded values; tune via env.
    max_asset_pixels: int = 50_000_000
    """Maximum decoded pixel area accepted for a standalone image asset."""
    max_asset_frames: int = 64
    """Maximum frames accepted for animated/multi-frame image assets."""
    max_assets_per_generation: int = 256
    """Maximum number of binary assets persisted per source generation."""
    max_asset_bytes_per_generation: int = 512 * 1024 * 1024
    """Maximum total asset bytes persisted per source generation (512 MB)."""

    # IMAP Email Ingestion configuration
    imap_enabled: bool = False
    imap_host: str = ""
    imap_port: int = 993
    imap_username: str = ""
    imap_password: SecretStr = SecretStr("")
    imap_use_ssl: bool = True
    imap_mailbox: str = "INBOX"
    imap_poll_interval: int = 60  # seconds
    imap_max_attachment_size: int = 10 * 1024 * 1024  # 10MB
    # NoDecode (see allowed_hosts): docs/email-ingestion.md documents the
    # comma-separated form, which the built-in JSON decode rejected before
    # parse_imap_allowed_mime_types ran (#734).
    imap_allowed_mime_types: Annotated[set[str], NoDecode] = {
        "application/pdf",
        "text/plain",
        "text/markdown",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "text/csv",
        "application/json",
        "application/sql",
        "text/x-python",
        "application/javascript",
        "text/html",
        "text/css",
        "application/xml",
        "application/x-yaml",
        "text/x-log",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }

    # CORS settings
    backend_cors_origins: Annotated[list[str], NoDecode] = [
        "http://localhost:5173",
        "http://localhost:3000",
    ]

    # Helper validation functions (consolidated validators)
    @staticmethod
    def _validate_int_range(
        v: int, min_val: int | None, max_val: int | None, field_name: str
    ) -> int:
        """Validate an integer is within a specified range."""
        if min_val is not None and v < min_val:
            raise ValueError(f"{field_name} must be >= {min_val}")
        if max_val is not None and v > max_val:
            raise ValueError(f"{field_name} must be <= {max_val}")
        return v

    @staticmethod
    def _validate_float_range(
        v: float, min_val: float | None, max_val: float | None, field_name: str
    ) -> float:
        """Validate a float is within a specified range (and finite).

        NaN slips past both ``<`` and ``>`` comparisons, and a non-finite
        value reaching a SQLite ``datetime('now', ?)`` modifier or budget
        computation silently disables the guarded behavior (issue #1011
        review: ``'-nan seconds'`` evaluates to NULL). Every knob this
        helper validates is finite-bounded, so non-finite values are
        rejected outright.
        """
        if not math.isfinite(v):
            raise ValueError(f"{field_name} must be a finite number")
        if min_val is not None and v < min_val:
            raise ValueError(f"{field_name} must be >= {min_val}")
        if max_val is not None and v > max_val:
            raise ValueError(f"{field_name} must be <= {max_val}")
        return v

    @staticmethod
    def _validate_enum(v: str, allowed: set[str], field_name: str) -> str:
        """Validate a string is one of the allowed values."""
        if v not in allowed:
            raise ValueError(
                f"{field_name} must be one of: {', '.join(sorted(allowed))}"
            )
        return v

    @field_validator("app_root_path", mode="after")
    @classmethod
    def validate_app_root_path(cls, v: str) -> str:
        """Normalize and validate the browser-visible app root path."""
        return normalize_root_path(v)

    @field_validator("backend_cors_origins", mode="before")
    @classmethod
    def parse_backend_cors_origins(cls, v):
        """Support JSON lists and comma-separated env values for CORS origins."""
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("["):
                import json

                try:
                    parsed = json.loads(value)
                except RecursionError as exc:
                    raise ValueError(
                        "backend_cors_origins JSON value is nested too deeply"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError("backend_cors_origins JSON value must be a list")
                return parsed
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return v

    @field_validator(
        "draft_allowed_model_origins",
        "draft_sensitive_allowed_model_origins",
        "multimodal_allowed_model_origins",
        mode="before",
    )
    @classmethod
    def parse_allowed_model_origins(cls, v):
        """Support JSON lists and comma-separated env values for provider-origin
        allowlists (Draft Room and multimodal), same convention as backend_cors_origins."""
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("["):
                import json

                try:
                    parsed = json.loads(value)
                except RecursionError as exc:
                    raise ValueError(
                        "origin allowlist JSON value is nested too deeply"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError("origin allowlist JSON value must be a list")
                return parsed
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return v

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v):
        """Support JSON lists and comma-separated env values for allowed hosts."""
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("["):
                import json

                try:
                    parsed = json.loads(value)
                except RecursionError as exc:
                    raise ValueError(
                        "allowed_hosts JSON value is nested too deeply"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError("allowed_hosts JSON value must be a list")
                if any(not isinstance(host, str) for host in parsed):
                    raise ValueError(
                        "allowed_hosts JSON value must contain only strings"
                    )
                return [host.strip() for host in parsed if host.strip()]
            return [host.strip() for host in value.split(",") if host.strip()]
        return v

    @field_validator("allowed_extensions", mode="before")
    @classmethod
    def parse_allowed_extensions(cls, v):
        """Support JSON lists and comma-separated env values for allowed extensions.

        A raw empty value (docker-compose forwards ``${ALLOWED_EXTENSIONS:-}``)
        selects the field's code default — mapping it to an empty set would
        reject every upload on default deployments. The deliberate empty set
        remains available as the JSON form ``[]`` (#734).
        """
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return set(cls.model_fields["allowed_extensions"].default)
            if value.startswith("["):
                import json

                try:
                    parsed = json.loads(value)
                except RecursionError as exc:
                    raise ValueError(
                        "allowed_extensions JSON value is nested too deeply"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError("allowed_extensions JSON value must be a list")
                if any(not isinstance(ext, str) for ext in parsed):
                    raise ValueError(
                        "allowed_extensions JSON value must contain only strings"
                    )
                return [ext.strip() for ext in parsed if ext.strip()]
            return [ext.strip() for ext in value.split(",") if ext.strip()]
        return v

    @field_validator("imap_allowed_mime_types", mode="before")
    @classmethod
    def parse_imap_allowed_mime_types(cls, v):
        """Support JSON lists and comma-separated env values for allowed MIME
        types; a raw empty value selects the field's code default (same
        convention as parse_allowed_extensions, #734)."""
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return set(cls.model_fields["imap_allowed_mime_types"].default)
            if value.startswith("["):
                import json

                try:
                    parsed = json.loads(value)
                except RecursionError as exc:
                    raise ValueError(
                        "imap_allowed_mime_types JSON value is nested too deeply"
                    ) from exc
                if not isinstance(parsed, list):
                    raise ValueError(
                        "imap_allowed_mime_types JSON value must be a list"
                    )
                if any(not isinstance(mime, str) for mime in parsed):
                    raise ValueError(
                        "imap_allowed_mime_types JSON value must contain only strings"
                    )
                return [mime.strip() for mime in parsed if mime.strip()]
            return [mime.strip() for mime in value.split(",") if mime.strip()]
        return v

    # Migration validators for backward compatibility
    @model_validator(mode="before")
    @classmethod
    def _convert_legacy_fields_at_construction(cls, data):
        """Apply legacy→new conversion BEFORE field validation (issue #494 CONFIG-004).

        The per-field migration validators below (migrate_chunk_size_chars
        etc.) run in field-declaration order, and the legacy fields
        (chunk_size etc.) are declared AFTER the new fields in this model —
        so ``values.data`` never contains the legacy value when those
        validators run, and ``Settings(chunk_size=512)`` used to silently
        yield the DEFAULT chunk_size_chars (2000) instead of the converted
        2048. Running the shared converter (``apply_legacy_settings_conversion``,
        the same implementation the live settings API uses) over the complete
        input dict first makes the conversion work at construction time. The
        pinned per-field validators keep their exact behavior for direct
        invocations and for explicit-value passthrough.
        """
        if isinstance(data, dict):
            return apply_legacy_settings_conversion(data)
        return data

    @field_validator("admission_deadline_seconds", mode="before")
    @classmethod
    def coerce_empty_admission_deadline(cls, v):
        """Treat an empty string as "unset".

        Compose long-form forwarding (``${VAR:-}``) and a copied
        ``.env.example`` both inject ``""`` for unset keys; without this
        coercion pydantic raises float_parsing at import time.
        """
        if v is None or v == "":
            return None
        return v

    @field_validator(
        "thinking_request_timeout_seconds",
        "editorial_request_timeout_seconds",
        "instant_request_timeout_seconds",
        "stream_total_deadline_seconds",
    )
    @classmethod
    def validate_request_timeout_bounds(cls, v):
        """Reject non-positive or absurd LLM timeouts and deadlines at construction.

        For the three ``*_request_timeout_seconds`` fields this mirrors the
        ``PUT /api/settings`` validation (issue #654 review); the
        environment-only ``stream_total_deadline_seconds`` (#1247) shares the
        same bounds. ``0``/negative would fail every provider call, and the
        error would surface only per-request, long after startup. Upper bound
        86400 (24 h): a larger value is a configuration error, not a tuning
        choice.
        """
        if not 0 < float(v) <= 86400:
            raise ValueError(
                "timeout must be a positive number of seconds (<= 86400)"
            )
        return v

    @field_validator("chunk_size_chars", mode="before")
    @classmethod
    def migrate_chunk_size_chars(cls, v: int | None, values) -> int:
        """Auto-convert from legacy chunk_size if chunk_size_chars not provided."""
        if v is not None:
            return v
        legacy_chunk_size = values.data.get("chunk_size")
        if legacy_chunk_size is not None:
            logger.warning(
                "Deprecated: 'chunk_size' is deprecated. Use 'chunk_size_chars' instead. "
                f"Auto-converting chunk_size={legacy_chunk_size} to chunk_size_chars={legacy_chunk_size * 4}."
            )
            return legacy_chunk_size * 4
        return 2000  # ~500 tokens with llama.cpp -ub 8192 batch size

    @field_validator("chunk_size_chars", mode="after")
    @classmethod
    def validate_chunk_size_chars_bounds(cls, v: int | None) -> int | None:
        """Bound chunk_size_chars to the embedder's per-text cap (issue #698).

        Runs after the legacy `mode="before"` migrator, so direct values and
        legacy chunk_size x4 conversions are both checked. An out-of-bounds
        chunk size can only fail per-chunk mid-ingest otherwise — the exact
        settings-to-runtime contract drift this closes.
        """
        if v is not None and (v <= 0 or v > EMBEDDING_MAX_TEXT_CHARS):
            raise ValueError(
                f"chunk_size_chars must be between 1 and "
                f"{EMBEDDING_MAX_TEXT_CHARS} (the embedder's per-text cap; "
                f"see EMBEDDING_MAX_TEXT_CHARS)"
            )
        return v

    @model_validator(mode="after")
    def validate_chunk_overlap_below_size(self) -> "Settings":
        """chunk_overlap_chars must stay strictly below chunk_size_chars.

        The chunker (unstructured, pinned 0.18.32) rejects overlap >= size
        with ``'overlap' argument must be less than max_characters`` — a
        config that passes validation here would otherwise fail EVERY
        document ingest at chunk time (issue #698 review: the same
        knowable-but-unenforced bound class as the per-text cap). Runs after
        both legacy migrators, so direct and chunk_size/chunk_overlap x4
        derived values are both checked.
        """
        overlap = self.chunk_overlap_chars
        size = self.chunk_size_chars
        if overlap is not None and size is not None and overlap >= size:
            raise ValueError(
                f"chunk_overlap_chars ({overlap}) must be strictly less than "
                f"chunk_size_chars ({size}) — the chunker rejects overlap >= "
                f"chunk size at ingest time (issue #698)"
            )
        return self

    @field_validator("chunk_overlap_chars", mode="before")
    @classmethod
    def migrate_chunk_overlap_chars(cls, v: int | None, values) -> int:
        """Auto-convert from legacy chunk_overlap if chunk_overlap_chars not provided."""
        if v is not None:
            return v
        legacy_chunk_overlap = values.data.get("chunk_overlap")
        if legacy_chunk_overlap is not None:
            logger.warning(
                "Deprecated: 'chunk_overlap' is deprecated. Use 'chunk_overlap_chars' instead. "
                f"Auto-converting chunk_overlap={legacy_chunk_overlap} to chunk_overlap_chars={legacy_chunk_overlap * 4}."
            )
            return legacy_chunk_overlap * 4
        return 200  # ~50 tokens overlap

    @field_validator("retrieval_top_k", mode="before")
    @classmethod
    def migrate_retrieval_top_k(cls, v: int | None, values) -> int:
        """Auto-convert from legacy vector_top_k if retrieval_top_k not provided."""
        if v is not None:
            return v
        legacy_vector_top_k = values.data.get("vector_top_k")
        if legacy_vector_top_k is not None:
            logger.warning(
                "Deprecated: 'vector_top_k' is deprecated. Use 'retrieval_top_k' instead. "
                f"Auto-copying vector_top_k={legacy_vector_top_k} to retrieval_top_k={legacy_vector_top_k}."
            )
            return legacy_vector_top_k
        return 12

    @field_validator("max_context_chunks", mode="after")
    @classmethod
    def deprecate_max_context_chunks(cls, v: int) -> int:
        """Emit deprecation warning if max_context_chunks is set to non-default value."""
        if v != 10:
            warnings.warn(
                "MAX_CONTEXT_CHUNKS is deprecated. Use RETRIEVAL_TOP_K instead. "
                "This setting will be removed in a future version.",
                DeprecationWarning,
                stacklevel=2,
            )
        return v

    # Consolidated range validators using helper functions
    @field_validator("vector_search_concurrency", mode="after")
    @classmethod
    def validate_vector_search_concurrency(cls, v: int) -> int:
        """Validate vector_search_concurrency is in range 1..64."""
        return cls._validate_int_range(v, 1, 64, "vector_search_concurrency")

    @field_validator("vector_refine_factor", mode="after")
    @classmethod
    def validate_vector_refine_factor(cls, v: int) -> int:
        """Validate vector_refine_factor is in range 1..64."""
        return cls._validate_int_range(v, 1, 64, "vector_refine_factor")

    @field_validator("search_semaphore_timeout_seconds", mode="after")
    @classmethod
    def validate_search_semaphore_timeout_seconds(cls, v: float) -> float:
        """Validate search semaphore timeout is in range 1.0..300.0."""
        return cls._validate_float_range(v, 1.0, 300.0, "search_semaphore_timeout_seconds")

    @field_validator("write_lock_timeout_seconds", mode="after")
    @classmethod
    def validate_write_lock_timeout_seconds(cls, v: float) -> float:
        """Validate write lock timeout is in range 1.0..300.0."""
        return cls._validate_float_range(v, 1.0, 300.0, "write_lock_timeout_seconds")

    @field_validator("memory_embed_budget_seconds", mode="after")
    @classmethod
    def validate_memory_embed_budget_seconds(cls, v: float) -> float:
        """Validate the memory embed budget is finite and at most 600.0s.

        A non-finite value (``inf`` passes ``gt=0``) would hand
        ``asyncio.timeout`` an infinite deadline and silently disable the
        #939 budget, so the knob is finite-bounded like the sibling
        timeout knobs (swarm-review F-005). The 600s ceiling stays well
        above any useful embed budget while bounding operator typos
        (``1e400`` parses to ``inf`` and is caught by the finite check).
        """
        return cls._validate_float_range(v, None, 600.0, "memory_embed_budget_seconds")

    @field_validator("active_user_cache_ttl_seconds", mode="after")
    @classmethod
    def validate_active_user_cache_ttl_seconds(cls, v: int) -> int:
        """Validate active-user cache TTL is within the allowed range 0..300.

        0 disables the in-memory cache entirely; positive values must be
        between 5 and 300 seconds.
        """
        if v == 0:
            return v
        return cls._validate_int_range(v, 5, 300, "active_user_cache_ttl_seconds")

    @field_validator("embedding_batch_max_retries", mode="after")
    @classmethod
    def validate_embedding_batch_max_retries(cls, v: int) -> int:
        """Validate embedding batch max retries is in range 0..10."""
        return cls._validate_int_range(v, 0, 10, "embedding_batch_max_retries")

    @field_validator("embedding_batch_min_sub_size", mode="after")
    @classmethod
    def validate_embedding_batch_min_sub_size(cls, v: int) -> int:
        """Validate embedding batch minimum sub-size is >= 1."""
        return cls._validate_int_range(v, 1, None, "embedding_batch_min_sub_size")

    @field_validator("ingestion_worker_count", mode="after")
    @classmethod
    def validate_ingestion_worker_count(cls, v: int) -> int:
        """Validate ingestion worker count is in range 1..16."""
        return cls._validate_int_range(v, 1, 16, "ingestion_worker_count")

    @field_validator("optimize_mode", mode="after")
    @classmethod
    def validate_optimize_mode(cls, v: str) -> str:
        """Validate optimize_mode is one of the allowed values."""
        return cls._validate_enum(
            v, {"after_every_write", "periodic", "manual"}, "optimize_mode"
        )

    @field_validator("ingestion_llm_mode", mode="after")
    @classmethod
    def validate_ingestion_llm_mode(cls, v: str) -> str:
        """Validate ingestion LLM routing mode."""
        return cls._validate_enum(
            v, {"instant", "thinking", "disabled"}, "ingestion_llm_mode"
        )

    @field_validator("optimize_interval_chunks", mode="after")
    @classmethod
    def validate_optimize_interval_chunks(cls, v: int) -> int:
        """Validate optimize_interval_chunks is >= 1."""
        return cls._validate_int_range(v, 1, None, "optimize_interval_chunks")

    @field_validator("ingestion_queue_max_size", mode="after")
    @classmethod
    def validate_ingestion_queue_max_size(cls, v: int) -> int:
        """Ensure the ingestion queue maxsize is at least 1 (0/negative would be unbounded).

        asyncio.Queue(maxsize=0) creates an unbounded queue per asyncio docs, silently
        negating FR-6 DoS mitigation. This validator enforces v >= 1.
        """
        if v < 1:
            raise ValueError(
                f"ingestion_queue_max_size must be >= 1 (got {v}); "
                "0 or negative values create an unbounded asyncio.Queue"
            )
        return v

    @field_validator("memory_store_pool_size", mode="after")
    @classmethod
    def validate_memory_store_pool_size(cls, v: int) -> int:
        """Ensure the MemoryStore pool size is at least 5.

        Values below 5 bottleneck concurrent memory retrieval. This validator
        enforces v >= 5 per FR-004/FR-008.
        """
        if v < 5:
            raise ValueError(
                f"memory_store_pool_size must be >= 5 (got {v}); "
                "lower values bottleneck concurrent MemoryStore retrieval"
            )
        return v

    @field_validator("db_pool_max_size", mode="after")
    @classmethod
    def validate_db_pool_max_size(cls, v: int) -> int:
        """Ensure the main application DB pool size is at least 1.

        A pool of 0 would make every get_connection() block to exhaustion and
        raise RuntimeError, breaking all DB-backed requests. There is no upper
        bound here (SQLite serializes writers regardless); operators tune this
        against expected concurrent request count.
        """
        if v < 1:
            raise ValueError(
                f"db_pool_max_size must be >= 1 (got {v}); "
                "a zero/negative pool size would exhaust on every checkout"
            )
        return v

    @field_validator("memory_eviction_interval_seconds", mode="after")
    @classmethod
    def validate_memory_eviction_interval_seconds(cls, v: int) -> int:
        """Validate memory_eviction_interval_seconds is >= 1.

        0 or negative would make the periodic eviction loop a tight/instant busy loop.
        """
        return cls._validate_int_range(v, 1, None, "memory_eviction_interval_seconds")

    @field_validator("memory_embed_heal_interval_seconds", mode="after")
    @classmethod
    def validate_memory_embed_heal_interval_seconds(cls, v: int) -> int:
        """Validate memory_embed_heal_interval_seconds is in range 60..86400.

        The floor (60s) keeps an unhealthy embedding provider from being
        hot-looped by the heal ticks; the ceiling (86400s) keeps an
        arbitrarily large configured value from breaking asyncio.sleep
        arithmetic (issue #937; bounded above unlike the eviction knob
        because heal ticks issue provider work while eviction does not).
        """
        return cls._validate_int_range(v, 60, 86400, "memory_embed_heal_interval_seconds")

    @field_validator("embedding_concurrent_batches", mode="after")
    @classmethod
    def validate_embedding_concurrent_batches(cls, v: int) -> int:
        """Validate embedding concurrent batches is in range 1..16."""
        return cls._validate_int_range(v, 1, 16, "embedding_concurrent_batches")

    @field_validator("embedding_global_concurrent_batches", mode="after")
    @classmethod
    def validate_embedding_global_concurrent_batches(cls, v: int) -> int:
        """Validate global embedding concurrent batches is in range 1..16."""
        return cls._validate_int_range(v, 1, 16, "embedding_global_concurrent_batches")

    @field_validator("embedding_batch_size", mode="after")
    @classmethod
    def validate_embedding_batch_size(cls, v: int) -> int:
        """Validate embedding batch size is within safe TEI limits (1-128)."""
        return cls._validate_int_range(v, 1, 128, "embedding_batch_size")

    @field_validator("embedding_batch_max_chars", mode="after")
    @classmethod
    def validate_embedding_batch_max_chars(cls, v: int) -> int:
        """Validate embedding batch character budget is in range 4096-1048576."""
        return cls._validate_int_range(v, 4096, 1048576, "embedding_batch_max_chars")

    @field_validator("embedding_cache_max_entries", mode="after")
    @classmethod
    def validate_embedding_cache_max_entries(cls, v: int) -> int:
        """Validate embedding cache capacity is in range 1000-1000000."""
        return cls._validate_int_range(v, 1000, 1000000, "embedding_cache_max_entries")

    @field_validator("near_dup_threshold", mode="after")
    @classmethod
    def validate_near_dup_threshold(cls, v: float) -> float:
        """Validate near-duplicate cosine threshold is in range 0.5-0.999999."""
        return cls._validate_float_range(v, 0.5, 0.999999, "near_dup_threshold")

    @field_validator("orphan_rescan_interval_seconds", mode="after")
    @classmethod
    def validate_orphan_rescan_interval_seconds(cls, v: float) -> float:
        """Validate orphan rescan interval is in range 60.0-86400.0 seconds."""
        return cls._validate_float_range(v, 60.0, 86400.0, "orphan_rescan_interval_seconds")

    @field_validator("jobs_heartbeat_interval_seconds", mode="after")
    @classmethod
    def validate_jobs_heartbeat_interval_seconds(cls, v: float) -> float:
        """Validate job-lease heartbeat interval is in range 5.0-600.0 seconds."""
        return cls._validate_float_range(v, 5.0, 600.0, "jobs_heartbeat_interval_seconds")

    @field_validator("jobs_lease_reclaim_timeout_seconds", mode="after")
    @classmethod
    def validate_jobs_lease_reclaim_timeout_seconds(cls, v: float) -> float:
        """Validate job-lease reclaim timeout is in range 15.0-3600.0 seconds."""
        return cls._validate_float_range(
            v, 15.0, 3600.0, "jobs_lease_reclaim_timeout_seconds"
        )

    @field_validator("jobs_max_attempts", mode="after")
    @classmethod
    def validate_jobs_max_attempts(cls, v: int) -> int:
        """Validate the durable per-job attempt cap is in range 1-20."""
        return cls._validate_int_range(v, 1, 20, "jobs_max_attempts")

    @field_validator("jobs_stall_timeout_seconds", mode="after")
    @classmethod
    def validate_jobs_stall_timeout_seconds(cls, v: float) -> float:
        """Validate the per-file progress stall budget is in range 60-7200 s."""
        return cls._validate_float_range(
            v, 60.0, 7200.0, "jobs_stall_timeout_seconds"
        )

    @field_validator("embedding_probe_batch_count", mode="after")
    @classmethod
    def validate_embedding_probe_batch_count(cls, v: int) -> int:
        """Probe batch count shares embedding_batch_size's 1-128 ceiling."""
        return cls._validate_int_range(v, 1, 128, "embedding_probe_batch_count")

    @field_validator("embedding_probe_batch_chars", mode="after")
    @classmethod
    def validate_embedding_probe_batch_chars(cls, v: int) -> int:
        """Probe input size is bounded by the chunk-scale ceiling (2000)."""
        return cls._validate_int_range(v, 64, 2000, "embedding_probe_batch_chars")

    @model_validator(mode="after")
    def validate_jobs_lease_coherence(self) -> "Settings":
        """The janitor reclaim timeout must exceed 4x the heartbeat interval.

        A reclaim timeout at or below a few heartbeat intervals would let the
        janitor steal leases from slow-but-alive workers under ordinary event
        loop contention (issue #559 / R4-S16).
        """
        if (
            self.jobs_lease_reclaim_timeout_seconds
            <= 4 * self.jobs_heartbeat_interval_seconds
        ):
            raise ValueError(
                "jobs_lease_reclaim_timeout_seconds must be > 4x "
                "jobs_heartbeat_interval_seconds"
            )
        return self

    @model_validator(mode="after")
    def validate_jobs_stall_coherence(self) -> "Settings":
        """The stall budget must exceed the reclaim timeout AND the parse
        deadline (issue #1010).

        Below the reclaim timeout a stall release could race the crash
        backstop; below ``document_parse_timeout`` one legitimately slow
        first file would look stalled — the exact false positive the
        "slow-but-alive worker" promise forbids.
        """
        if self.jobs_stall_timeout_seconds <= self.jobs_lease_reclaim_timeout_seconds:
            raise ValueError(
                "jobs_stall_timeout_seconds must be > "
                "jobs_lease_reclaim_timeout_seconds"
            )
        if self.jobs_stall_timeout_seconds <= self.document_parse_timeout:
            raise ValueError(
                "jobs_stall_timeout_seconds must be > document_parse_timeout"
            )
        return self

    @model_validator(mode="after")
    def validate_embedding_probe_shape_budget(self) -> "Settings":
        """The probe batch must fit the per-request character budget."""
        if (
            self.embedding_probe_batch_count * self.embedding_probe_batch_chars
            > self.embedding_batch_max_chars
        ):
            raise ValueError(
                "embedding_probe_batch_count * embedding_probe_batch_chars must "
                "be <= embedding_batch_max_chars"
            )
        return self

    @field_validator("vector_metric", mode="after")
    @classmethod
    def validate_vector_metric(cls, v: str) -> str:
        """Only LanceDB metrics; aliases are canonicalized before this runs
        (``_convert_legacy_fields_at_construction``), issue #1245."""
        return cls._validate_enum(v, set(VECTOR_METRICS), "vector_metric")

    @field_validator("reranker_model", mode="after")
    @classmethod
    def validate_reranker_model(cls, v: str) -> str:
        """Same shape rule as the settings API model-name validator (#1245)."""
        if len(v) > 256:
            raise ValueError("reranker_model must be at most 256 characters")
        v = v.strip()
        if not v:
            raise ValueError("reranker_model must not be empty")
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("reranker_model must not contain control characters")
        return v

    @field_validator(
        "multimodal_timeout_seconds",
        "multimodal_concurrency",
        "multimodal_max_assets_per_batch",
        "multimodal_max_asset_bytes",
        "multimodal_max_total_payload_bytes",
        "multimodal_max_pixels",
        "multimodal_max_attempts",
        mode="after",
    )
    @classmethod
    def validate_multimodal_positive_limits(cls, v, info):
        """Multimodal limits must be > 0, matching the settings API (#1245):
        ``multimodal_concurrency=0`` would size a zero-permit semaphore."""
        if v <= 0:
            raise ValueError(f"{info.field_name} must be > 0")
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(f"{info.field_name} must be a finite number")
        return v

    @field_validator("document_parsing_strategy", mode="after")
    @classmethod
    def validate_document_parsing_strategy(cls, v: str) -> str:
        """Validate document parsing strategy is one of: fast, hi_res, auto."""
        return cls._validate_enum(
            v, {"fast", "hi_res", "auto"}, "document_parsing_strategy"
        )

    @field_validator("token_pack_strategy", mode="after")
    @classmethod
    def validate_token_pack_strategy(cls, v: str) -> str:
        """Validate token_pack_strategy is one of: reserved_best_fit, greedy."""
        return cls._validate_enum(v, {"reserved_best_fit", "greedy"}, "token_pack_strategy")

    @field_validator("multi_scale_chunk_sizes", mode="after")
    @classmethod
    def validate_multi_scale_chunk_sizes(cls, v: str) -> str:
        """Validate multi_scale_chunk_sizes is a comma-separated list of unique positive integers."""
        sizes = [int(x.strip()) for x in v.split(",") if x.strip()]
        if not sizes:
            raise ValueError("multi_scale_chunk_sizes cannot be empty")
        unique_sizes = sorted(set(sizes))
        if len(unique_sizes) != len(sizes):
            raise ValueError("multi_scale_chunk_sizes must contain unique values")
        for size in unique_sizes:
            if size <= 0:
                raise ValueError(
                    "multi_scale_chunk_sizes must contain only positive integers"
                )
            if size > EMBEDDING_MAX_TEXT_CHARS:
                raise ValueError(
                    f"multi_scale_chunk_sizes entries must not exceed "
                    f"{EMBEDDING_MAX_TEXT_CHARS} (the embedder's per-text cap) — "
                    f"an oversized scale would silently drop every chunk it "
                    f"produces at ingest (issue #698)"
                )
        return ",".join(str(x) for x in unique_sizes)

    @field_validator("multi_scale_overlap_ratio", mode="after")
    @classmethod
    def validate_multi_scale_overlap_ratio(cls, v: float) -> float:
        """Validate multi_scale_overlap_ratio is in range [0.0, 1.0).

        Strictly less than 1.0 (issue #698 review): at exactly 1.0 the
        per-scale overlap becomes ``int(scale * 1.0) == scale`` and the
        underlying chunker rejects every ingest with
        "'overlap' argument must be less than max_characters" — so the
        degenerate ratio fails at configuration time instead.
        """
        if v < 0.0 or v >= 1.0:
            raise ValueError(
                "multi_scale_overlap_ratio must be in [0.0, 1.0) — at 1.0 the "
                "per-scale chunk overlap equals the scale size and every "
                "ingest fails in the chunker (issue #698)"
            )
        return v

    @field_validator("index_rebuild_delta", mode="after")
    @classmethod
    def validate_index_rebuild_delta(cls, v: float) -> float:
        """Validate index_rebuild_delta is in range 0.0-1.0."""
        return cls._validate_float_range(v, 0.0, 1.0, "index_rebuild_delta")

    @field_validator("per_doc_chunk_cap", mode="after")
    @classmethod
    def validate_per_doc_chunk_cap(cls, v: int) -> int:
        """Validate per_doc_chunk_cap is >= 1."""
        return cls._validate_int_range(v, 1, None, "per_doc_chunk_cap")

    @field_validator("chat_message_max_chars", mode="after")
    @classmethod
    def validate_chat_message_max_chars(cls, v: int) -> int:
        """Validate chat_message_max_chars is >= 1."""
        return cls._validate_int_range(v, 1, None, "chat_message_max_chars")

    @field_validator("assistant_message_max_chars", mode="after")
    @classmethod
    def validate_assistant_message_max_chars(cls, v: int) -> int:
        """Validate the assistant backstop floor is >= 1."""
        return cls._validate_int_range(v, 1, None, "assistant_message_max_chars")

    @field_validator("unique_docs_in_top_k", mode="after")
    @classmethod
    def validate_unique_docs_in_top_k(cls, v: int) -> int:
        """Validate unique_docs_in_top_k is >= 1."""
        return cls._validate_int_range(v, 1, None, "unique_docs_in_top_k")

    @field_validator("hybrid_alpha", mode="after")
    @classmethod
    def validate_hybrid_alpha(cls, v: float) -> float:
        """Validate hybrid_alpha is in range 0.0-1.0."""
        return cls._validate_float_range(v, 0.0, 1.0, "hybrid_alpha")

    @field_validator("rrf_weight_original", "rrf_weight_stepback", "rrf_weight_hyde", mode="after")
    @classmethod
    def validate_rrf_weights(cls, v: float) -> float:
        """Validate RRF weights are non-negative."""
        if v < 0.0:
            raise ValueError("RRF weights must be >= 0.0")
        return v

    @field_validator("hybrid_rrf_k", "multi_query_rrf_k", "multi_scale_rrf_k", "memory_rrf_k", mode="after")
    @classmethod
    def validate_rrf_k(cls, v: int) -> int:
        """Validate RRF k parameters are >= 1 (prevents ZeroDivisionError in 1/(k+rank))."""
        if v < 1:
            raise ValueError("RRF k must be >= 1")
        return v

    @field_validator(
        "model_context_tokens",
        "context_distiller_max_sentences",
        mode="after",
    )
    @classmethod
    def validate_issue511_positive_ints(cls, v: int) -> int:
        """Positive-int guards for issue #511 settings. context_distiller_max_sentences<=0
        would disable the O(n^2) dedup input cap, and a non-positive model context
        window is meaningless — fail fast at startup/env-parse instead."""
        if v <= 0:
            raise ValueError("issue #511 int settings must be > 0")
        return v

    @field_validator("prompt_reserve_output_tokens", mode="after")
    @classmethod
    def validate_prompt_reserve_output_tokens(cls, v: int) -> int:
        if v < 0:
            raise ValueError("prompt_reserve_output_tokens must be >= 0")
        return v

    @field_validator("redis_io_timeout_seconds", mode="after")
    @classmethod
    def validate_redis_io_timeout_seconds(cls, v: float) -> float:
        """A value <= 0 makes asyncio.wait_for time out every optional Redis
        cache call instantly, silently degrading embeddings/query-transform
        caching to always-miss — fail fast at startup instead."""
        if v <= 0:
            raise ValueError("redis_io_timeout_seconds must be > 0")
        return v

    @field_validator("reranker_timeout_seconds", mode="after")
    @classmethod
    def validate_reranker_timeout_seconds(cls, v: float) -> float:
        """Validate the reranker HTTP timeout is positive. A value <= 0 makes
        httpx time out on every reranking request, silently degrading every
        query to un-reranked vector order — so we fail fast at startup instead."""
        if v <= 0:
            raise ValueError("reranker_timeout_seconds must be > 0")
        return v

    @field_validator("reranker_max_batch", mode="after")
    @classmethod
    def validate_reranker_max_batch(cls, v: int) -> int:
        """Validate the rerank client batch size is positive (issue #719).
        A value < 1 would slice every candidate set into zero-text batches
        and fail every rerank call, silently degrading to vector order."""
        if v < 1:
            raise ValueError("reranker_max_batch must be >= 1")
        return v

    @field_validator("default_chat_mode", mode="after")
    @classmethod
    def validate_default_chat_mode(cls, v: str) -> str:
        """Validate default chat mode from env/defaults before startup."""
        if v not in ("instant", "thinking"):
            raise ValueError("default_chat_mode must be 'instant' or 'thinking'")
        return v

    @field_validator("llm_topology", mode="after")
    @classmethod
    def validate_llm_topology(cls, v: str) -> str:
        if v not in LLM_TOPOLOGIES:
            raise ValueError("llm_topology must be 'split' or 'unified'")
        return v

    @field_validator(
        "thinking_reasoning_control",
        "instant_reasoning_control",
        "editorial_reasoning_control",
        mode="after",
    )
    @classmethod
    def validate_reasoning_control(cls, v: str) -> str:
        if v not in REASONING_CONTROLS:
            raise ValueError(
                "reasoning control must be one of: " + ", ".join(REASONING_CONTROLS)
            )
        return v

    @field_validator("thinking_reasoning_effort", mode="after")
    @classmethod
    def validate_thinking_reasoning_effort(cls, v: str) -> str:
        if v not in REASONING_EFFORTS:
            raise ValueError(
                "thinking_reasoning_effort must be one of: "
                + ", ".join(repr(e) for e in REASONING_EFFORTS)
            )
        return v

    @field_validator("draft_default_logical_mode", mode="after")
    @classmethod
    def validate_draft_default_logical_mode(cls, v: str) -> str:
        """Validate draft_default_logical_mode is 'instant' or 'thinking'."""
        return cls._validate_enum(v, {"instant", "thinking"}, "draft_default_logical_mode")

    @field_validator("multimodal_mode", mode="after")
    @classmethod
    def validate_multimodal_mode(cls, v: str) -> str:
        """Validate multimodal_mode is 'instant' or 'thinking'.

        The mode is persisted into provider_snapshot_json, so an arbitrary operator
        string would otherwise flow unnormalized into the audit/snapshot record.
        """
        return cls._validate_enum(v, {"instant", "thinking"}, "multimodal_mode")

    @field_validator(
        "draft_max_sections",
        "draft_job_timeout_seconds",
        "draft_job_max_model_calls",
        "draft_research_retrieval_limit",
        "draft_quality_section_floor_words",
        mode="after",
    )
    @classmethod
    def validate_draft_positive_ints(cls, v: int) -> int:
        """Validate Draft Room pipeline budget/limit settings are >= 1."""
        return cls._validate_int_range(v, 1, None, "draft pipeline setting")

    @field_validator("draft_evidence_min_score", mode="after")
    @classmethod
    def validate_draft_evidence_min_score(cls, v: float) -> float:
        """Validate the normalized evidence-relevance floor is finite in [0, 1]."""
        return cls._validate_float_range(v, 0.0, 1.0, "draft_evidence_min_score")

    @field_validator("draft_evidence_min_fts_score", mode="after")
    @classmethod
    def validate_draft_evidence_min_fts_score(cls, v: float) -> float:
        """Validate the raw FTS evidence floor is finite and non-negative."""
        return cls._validate_float_range(v, 0.0, None, "draft_evidence_min_fts_score")

    @field_validator("draft_quality_rule_version", mode="after")
    @classmethod
    def validate_draft_quality_rule_version(cls, v: str) -> str:
        """Validate the quality-gate rule version is a non-empty string."""
        if not v.strip():
            raise ValueError("draft_quality_rule_version must be non-empty")
        return v

    @field_validator(
        "draft_qa_retry_limit",
        "draft_transient_retry_limit",
        "draft_lint_rewrite_limit",
        mode="after",
    )
    @classmethod
    def validate_draft_nonnegative_ints(cls, v: int) -> int:
        """Validate Draft Room retry/loop cap settings are >= 0."""
        return cls._validate_int_range(v, 0, None, "draft pipeline setting")

    @field_validator(
        "instant_initial_retrieval_top_k",
        "instant_reranker_top_n",
        "instant_memory_context_top_k",
        "instant_max_tokens",
        "thinking_max_tokens",
        mode="after",
    )
    @classmethod
    def validate_per_mode_positive_ints(cls, v: int) -> int:
        """Validate per-chat-mode budgets (instant + thinking) from env/defaults
        before startup."""
        if v < 1:
            raise ValueError("per-mode numeric settings must be >= 1")
        return v

    @field_validator(
        "ollama_num_ctx",
        "lm_studio_ttl",
        "lm_studio_context_length",
        mode="after",
    )
    @classmethod
    def validate_provider_contract_positive_ints(cls, v: int) -> int:
        """Validate provider residency/context contract settings (issue #571).

        ``lm_studio_ttl`` uses LM Studio's seconds semantics (idle timer resets
        on every request; ``0`` would unload immediately, which no deployment
        wants as a default so values must be >= 1). ``ollama_num_ctx`` and
        ``lm_studio_context_length`` size a context window, so 0 is meaningless."""
        if v < 1:
            raise ValueError("provider contract settings must be >= 1")
        return v

    @field_validator("ollama_keep_alive", mode="after")
    @classmethod
    def validate_ollama_keep_alive(cls, v: str) -> str:
        """Validate the Ollama keep_alive expression (issue #571).

        Ollama accepts ``-1`` (keep loaded), ``0`` (unload immediately), a
        number of seconds, or a duration string like ``"5m"``/``"1h"``; only
        an empty value is invalid here."""
        if not v.strip():
            raise ValueError("ollama_keep_alive must be a non-empty Ollama duration expression")
        return v

    @field_validator("library_vault_id", mode="after")
    @classmethod
    def validate_library_vault_id(cls, v: Optional[int]) -> Optional[int]:
        """Validate library_vault_id is positive when set."""
        if v is not None and v <= 0:
            raise ValueError("library_vault_id must be > 0 when set")
        return v

    @model_validator(mode="after")
    def validate_rrf_weight_sanity(self) -> "Settings":
        """Validate at least one RRF arm weight is > 0.0 to prevent silent retrieval outage."""
        if (
            self.rrf_weight_original == 0.0
            and self.rrf_weight_stepback == 0.0
            and self.rrf_weight_hyde == 0.0
        ):
            raise ValueError("At least one RRF arm weight must be > 0.0")
        return self

    @model_validator(mode="after")
    def validate_batch_config_consistency(self) -> "Settings":
        """Validate embedding batch configuration consistency."""
        if self.embedding_batch_min_sub_size > self.embedding_batch_size:
            raise ValueError(
                "embedding_batch_min_sub_size must be <= embedding_batch_size"
            )
        return self

    @model_validator(mode="after")
    def reject_insecure_defaults(self) -> "Settings":
        """Refuse startup if security-critical secrets use default values."""
        if self.users_enabled and not self.admin_secret_token:
            raise ValueError(
                "ADMIN_SECRET_TOKEN must be set when USERS_ENABLED=True. "
                'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        # Comparing against the well-known default IS the security guard
        # itself (refuse startup on unchanged defaults) — not a hardcoded
        # secret; B105 suppressed accordingly.
        jwt_is_default = self.jwt_secret_key == _INSECURE_DEFAULT_JWT_SECRET
        if self.users_enabled and (not self.jwt_secret_key.strip() or jwt_is_default):
            raise ValueError(
                "JWT_SECRET_KEY must be changed from the default when USERS_ENABLED=True. "
                'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        # Single-admin mode: admin_secret_token is the ONLY authentication mechanism.
        # Running without it means the application has no authentication at all.
        if not self.users_enabled and not self.admin_secret_token.strip():
            raise ValueError(
                "ADMIN_SECRET_TOKEN must be set when USERS_ENABLED=False (single-admin mode). "
                "In single-admin mode this token is the sole authentication mechanism. "
                'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        # Single-admin mode: refuse the well-known literal token (issue #1001,
        # Item A). The exact string is published in this repository, so it is a
        # public sole credential AND public audit-HMAC key material via
        # derive_audit_key's admin-token fallback. EXACT match on the trimmed
        # value (predicate intentionally DIFFERS from main.py's untrimmed-exact
        # startup warning): case variants are not the
        # published literal and keep booting (AC2 decision). NOT refused under
        # USERS_ENABLED=True (AC3 decision: UNCHANGED) — there the token is
        # the required bootstrap/first-admin credential and seeds
        # admin_token_scopes, so only the empty-token arm above applies.
        #
        # The trim matters: derive_audit_key() strips the token before using it
        # as HMAC key material, so a whitespace-padded literal (' admin-secret-
        # token ') would otherwise boot and still derive the public key
        # b'admin-secret-token'. Trimming here matches what the derivation
        # actually does; the empty-token arm above trims for the same reason.
        if (
            not self.users_enabled
            and self.admin_secret_token.strip() == _INSECURE_DEFAULT_ADMIN_TOKEN
        ):
            raise ValueError(
                "ADMIN_SECRET_TOKEN must be changed from the well-known default "
                "'admin-secret-token' when USERS_ENABLED=False (single-admin mode). "
                "In single-admin mode this token is the sole authentication mechanism "
                "and the audit-key derivation fallback, so the published default "
                "leaves both the API and audit digests computable by anyone. "
                'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return self

    @model_validator(mode="after")
    def _build_admin_token_scopes_default(self) -> "Settings":
        """Seed admin_token_scopes from admin_secret_token when the field is empty.

        This provides a working default for deployments that set ADMIN_SECRET_TOKEN
        but don't explicitly configure admin_token_scopes. The key is the actual
        configured token value, which is available after env loading.
        """
        if not self.admin_token_scopes and self.admin_secret_token:
            self.admin_token_scopes = {self.admin_secret_token: ["admin:config"]}
        return self

    @model_validator(mode="after")
    def validate_hyde_config(self) -> "Settings":
        """Warn when HyDE is enabled without query transformation."""
        if self.hyde_enabled and not self.query_transformation_enabled:
            warnings.warn(
                "HyDE is enabled but query_transformation_enabled is False. "
                "HyDE works best when query transformation is also enabled.",
                UserWarning,
                stacklevel=2,
            )
        return self

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / "documents"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def vaults_dir(self) -> Path:
        path = self.data_dir / "vaults"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def vault_dir(self, vault_id: int) -> Path:
        """Canonical per-vault storage directory, keyed by integer ID."""
        path = self.data_dir / "vaults" / str(vault_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def vault_uploads_dir(self, vault_id: int) -> Path:
        """Canonical per-vault uploads directory."""
        path = self.vault_dir(vault_id) / "uploads"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def vault_documents_dir(self, vault_id: int) -> Path:
        """Canonical per-vault documents directory."""
        path = self.vault_dir(vault_id) / "documents"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def vault_artifacts_dir(self, vault_id: int) -> Path:
        """Confined per-vault artifact root for extracted binary assets.

        Assets are stored beneath this root and represented only by opaque IDs
        outside the storage layer; their validated relative paths are resolved
        against this root on every read/delete (issue #460).
        """
        path = self.vault_dir(vault_id) / "artifacts"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def library_dir(self) -> Path:
        return self.data_dir / "library"

    @property
    def lancedb_path(self) -> Path:
        return self.data_dir / "lancedb"

    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "app.db"


# Global settings instance
settings = Settings()
