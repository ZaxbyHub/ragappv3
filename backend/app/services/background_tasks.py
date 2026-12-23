"""
Background task processor for document ingestion.

Provides BackgroundProcessor class that manages an asyncio queue for processing
documents with retry logic and graceful shutdown.
"""

import asyncio
import inspect
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, List, Optional

from app.config import settings
from app.services.admission import (
    AdmissionClass,
    AdmissionRejected,
    get_admission_controller,
)

from ..models.database import SQLiteConnectionPool
from . import document_processor as _document_processor
from .document_processor import (
    _INGEST_ERROR_REASONS,
    ENRICHMENT_WRITE_NOT_CURRENT,
    INGEST_ERROR_DIMENSION_CHANGED,
    INGEST_ERROR_DUPLICATE_FILE,
    INGEST_ERROR_VECTOR_STORE_LOCK_TIMEOUT,
    DocumentProcessingError,
    DocumentProcessor,
    GenerationCleanupPending,
    IngestCancelledError,
    ParseDeadlineError,
    ParseInFlightError,
    ProcessedDocument,
    classify_ingest_error,
    redact_ingest_error,
)
from .embeddings import EmbeddingProgressLost, EmbeddingService
from .job_lease import (
    LEGACY_ERROR_REDACTED,
    JobLease,
    ensure_jobs_schema,
    redact_legacy_error_text,
)
from .llm_client import LLMClient
from .maintenance import MaintenanceService
from .multimodal_enrichment import ArtifactEnrichmentService
from .vector_store import (
    VectorStore,
    VectorStoreError,
    readiness_epoch,
    readiness_guard,
)

logger = logging.getLogger(__name__)


def _record_ingest_attempt(
    conn: sqlite3.Connection,
    file_id: int,
    vault_id: int,
    metadata: dict[str, Any],
    job_id: Optional[int],
) -> int:
    """Record a user action while the enqueue transaction holds its write lock."""
    cursor = conn.execute(
        "INSERT INTO file_ingest_attempts "
        "(file_id, vault_id, actor_id, batch_id, original_filename, origin, "
        "attempt_number, job_id) "
        "SELECT ?, ?, ?, ?, ?, ?, COALESCE(MAX(attempt_number), 0) + 1, ? "
        "FROM file_ingest_attempts WHERE file_id = ?",
        (
            file_id, vault_id, str(metadata["actor_id"]), metadata.get("batch_id"),
            metadata["original_filename"], metadata["origin"], job_id, file_id,
        ),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("Ingestion attempt insert returned no row ID")
    return cursor.lastrowid


def _unsettled_legacy_attempt(conn: sqlite3.Connection, file_id: int, vault_id: int) -> int | None:
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_ingest_attempts'"
    ).fetchone() is None:
        return None
    row = conn.execute(
        "SELECT id, job_id, settled_status FROM file_ingest_attempts WHERE file_id=? AND vault_id=? "
        "ORDER BY attempt_number DESC LIMIT 1",
        (file_id, vault_id),
    ).fetchone()
    if row is not None and row[1] is None and row[2] is None:
        return int(row[0])
    return None


def _accepts_conn_kwarg(fn) -> bool:
    """True when ``fn`` can take a ``conn=`` keyword (issue #1217)."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.name == "conn" or p.kind is inspect.Parameter.VAR_KEYWORD
        for p in params
    )


class ReindexOperatorGuidance(VectorStoreError):
    """Hand-written operator guidance raised on the reindex path (issue #702).

    The #562 redaction contract (``redact_ingest_error`` maps arbitrary
    exceptions to stable, content-free codes) would flatten these messages —
    which are operator constants, not exception payloads — into a generic
    code and destroy their actionable guidance ("run a full reindex", the
    rebuild-abort counts). The persist boundary in
    :meth:`BackgroundProcessor._run_reindex_job_row` persists ``str()`` of
    this type verbatim and redacts every other ``BaseException``.
    """


_REINDEX_DETAIL_SHAPE = re.compile(r"^(file_id=\d+: )(.*)$", re.DOTALL)
_OWNERSHIP_LOST = "ownership_lost"


class _IngestLeaseHolder:
    """Hold one process-local file lease across an ingestion generation."""

    def __init__(self, processor: "BackgroundProcessor") -> None:
        self.processor = processor
        self.file_id: Optional[int] = None
        self._registered = False

    async def register(self, file_id: int) -> None:
        """Acquire this holder's file lease once, after its row exists."""
        async with self.processor._active_file_ids_lock:
            if self._registered:
                if self.file_id != int(file_id):
                    raise RuntimeError("Ingest lease holder cannot change file ids")
                return
            self.file_id = int(file_id)
            self.processor._acquire_file_lease(self.file_id)
            self._registered = True

    async def release_if_settled(self) -> None:
        """Release the held row once its task generation is terminal."""
        async with self.processor._active_file_ids_lock:
            if not self._registered:
                return
            self.processor._release_file_lease(self.file_id)
            self._registered = False


class _ReindexBatchProgressCallback:
    """Per-embedding-batch watermark refresher (issue #1020).

    Contract (plan-critic rounds 1-3): NON-RAISING. A fenced stamp that
    matches zero rows (lost lease fence) or an ordinary stamp exception
    records loss — ``lost`` on this object — and stops stamping; it
    never raises into the batch gather (that would be misrouted into
    failed-batch semantics). ``CancelledError`` propagates. The batch wrapper
    in ``embed_batch`` consults ``lost`` before dispatching each queued batch
    and raises ``EmbeddingProgressLost`` after the gather; the per-file loop
    converts that to the ``_LeaseProgressLost`` lease-stop path.
    """

    def __init__(self, processor: "BackgroundProcessor") -> None:
        self._processor = processor
        self.lost = False

    async def __call__(self) -> None:
        if self.lost or self._processor._active_progress is None:
            return
        try:
            ok = await self._processor._stamp_progress_watermark()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — conservative loss-stop
            self.lost = True
            logger.warning(
                "Reindex batch watermark stamp raised; treating the lease "
                "fence as lost and stopping the attempt (issue #1020)"
            )
            return
        if not ok:
            self.lost = True
            logger.warning(
                "Reindex batch watermark stamp matched zero rows; lease "
                "fence lost mid-batch, stopping the attempt (issue #1020)"
            )

# The #562 ingest codes the composition layer (``_reindex_embed_all``)
# writes into detail entries via ``redact_ingest_error`` — trusted at
# the details boundary so a composed-clean entry survives
# byte-identically instead of being flattened by the wiki/KMS-scoped
# vocabulary in ``redact_legacy_error_text``. Derived from the closed
# ``_INGEST_ERROR_REASONS`` set — exactly the outputs
# ``format_ingest_error`` can produce, including ``PARSE_TIMEOUT``
# (``ParseDeadlineError.ingest_error_code``) and
# ``ENRICHMENT_FAILED`` — so the invariant cannot drift from the
# vocabulary it protects.
_REINDEX_DETAIL_STABLE_PREFIXES = tuple(f"{code}:" for code in _INGEST_ERROR_REASONS)


def _redact_reindex_message_part(message: str) -> str:
    """Map one detail message part to its persisted form (#957 review).

    A message part that already carries a stable code — a #562 ingest
    code composed by ``_reindex_embed_all``'s own redaction layer, or a
    wiki/KMS compile code admitted by ``redact_legacy_error_text`` —
    passes through unchanged; anything else is a raw remnant and takes
    the legacy-error marker.
    """
    if message.startswith(_REINDEX_DETAIL_STABLE_PREFIXES):
        return message
    return redact_legacy_error_text(message) or LEGACY_ERROR_REDACTED


def _redact_reindex_detail_entry(entry: object) -> str:
    """Redact one ``result["details"]`` entry at the legacy persist boundary.

    Issue #957: the stable-code check runs on the message part AFTER the
    ``file_id=<id>: `` prefix — a composed-clean entry
    (``file_id=5: PARSE_FAILED: ...``) passes byte-identically; an entry
    without that shape, or one whose message part carries no stable code,
    maps to the ``file_id=<id>: <REDACTED_LEGACY_ERROR marker>`` form (or
    the bare marker for shape-less entries).
    """
    text = entry if isinstance(entry, str) else str(entry)
    match = _REINDEX_DETAIL_SHAPE.match(text)
    if match is None:
        return _redact_reindex_message_part(text)
    prefix, message = match.group(1), match.group(2)
    return f"{prefix}{_redact_reindex_message_part(message)}"


def _redact_reindex_error(error: "BaseException | str | None") -> Optional[str]:
    """Redact a reindex failure for persistence on the legacy table.

    Issue #957: the same three-way branch the lease boundary
    (``_run_reindex_job_row``) applies — ``ReindexOperatorGuidance`` is a
    hand-written operator constant and persists verbatim (issue #702);
    any other ``BaseException`` goes through the #562
    ``redact_ingest_error`` contract; a plain string is a trusted
    operator-constant composition (per ``_reindex_embed_all``'s
    docstring) and also persists verbatim. NOT adopted inside
    ``_run_reindex_job_row`` itself — the o02 census pins that boundary's
    inline isinstance + redact_ingest_error calls.
    """
    if isinstance(error, ReindexOperatorGuidance):
        return str(error)
    if isinstance(error, BaseException):
        return redact_ingest_error(error)
    return str(error) if error else None


# Queue name for the shared jobs-lease table's ingestion rows (issue #559).
INGESTION_QUEUE = "ingestion"
_MALFORMED_JOB_PAYLOAD = "malformed_job_payload"


def _load_job_payload(raw: str) -> dict[str, Any] | None:
    """Read a stored job object without exposing corrupt payload content."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


_FILE_ID_IN_PAYLOAD_RE = re.compile(r'"file_id"\s*:\s*(\d+)')


def _recover_file_id_from_raw_payload(raw: Any) -> Optional[int]:
    """Best-effort file_id for a corrupt payload that still holds a reservation.

    The malformed-payload settle arm cannot trust ``_load_job_payload`` (it
    returned ``None``), but the recovery reservation is keyed by file_id, so
    pull the id straight from the raw text instead of re-parsing the JSON.
    Returns ``None`` when no integer file_id is present.
    """
    if not isinstance(raw, str):
        return None
    match = _FILE_ID_IN_PAYLOAD_RE.search(raw)
    return int(match.group(1)) if match else None


def _job_lease_generation(job) -> int:
    """Read ``lease_generation`` from a claimed job, defaulting to 0.

    A claimed job is normally a ``sqlite3.Row`` (indexable, raises IndexError
    on a missing column); some tests hand ``_process_ingest_job_row`` a plain
    dict that may omit the key (KeyError). Indexing covers both; the fallback
    keeps a malformed or partial row from crashing the settle path.
    """
    try:
        return int(job["lease_generation"] or 0)
    except (KeyError, IndexError, TypeError):
        return 0


# Timeout for processing rows during the PERIODIC stranded-row rescan.
# If a row has been in status='processing' for longer than this, the periodic
# sweep (issue #513 W25) resets it to 'pending' for re-processing. The startup
# sweep deliberately bypasses this timeout for rows that already reached a
# post-parse stage (at startup, single-process, such rows are orphans by
# definition — see _recover_stranded_pending_rows); rows still in a parse
# stage remain age-gated by this constant even at startup so a long legitimate
# parse is never stolen by restart alone.
STRANDED_PROCESSING_TIMEOUT_MINUTES = 30

# Per-row cap on the startup stranded-row re-enqueue (PRR-011). Recovery is
# best-effort: if the bounded queue is saturated, bow out with a warning and
# leave the row for a later sweep instead of blocking startup on the backlog.
STRANDED_REENQUEUE_TIMEOUT_SECONDS = 30.0

# Keep a large missing-file backlog from running a synchronous recovery loop
# without returning control to the event loop (issue #591 C4).
RECOVERY_COOPERATIVE_YIELD_EVERY = 32

# Retry cap for pending vector-store deletes (Issue #219). Rows that exceed
# this are left in place and logged for operator visibility — we never delete
# a pending record without confirming the chunks are actually gone.
MAX_VECTOR_DELETE_ATTEMPTS = 10

# Bound on the deferred-retry backlog (issue #513 W11 / RC-6). Workers hand
# retryable failures to a dedicated scheduler instead of sleeping inline and
# re-entering the bounded queue they alone drain; the backlog itself must stay
# bounded so a failure storm cannot grow unbounded memory. When full, the
# failure escalates to the existing permanent-error path.
RETRY_BACKLOG_MAX_SIZE = 1000

# File pipeline phases that are still inside the parse stage. A 'processing'
# row in one of these phases may belong to a legitimately long parse, so the
# startup sweep (like the periodic rescan) only recovers them by age; every
# later phase (embedding/writing_index/...) has durable stage checkpoints and
# is unconditionally recovered at startup (issue #513 W25 / AC28).
PARSE_STAGE_PHASES = ("parsing", "extracting_text", "chunking")

# Singleton instance
_processor_instance: Optional["BackgroundProcessor"] = None


def get_background_processor(
    max_retries: int = 3,
    retry_delay: float = 1.0,
    chunk_size_chars: int = 2000,
    chunk_overlap_chars: int = 200,
    vector_store: Optional[VectorStore] = None,
    embedding_service: Optional[EmbeddingService] = None,
    maintenance_service: Optional[MaintenanceService] = None,
    pool: Optional["SQLiteConnectionPool"] = None,
    llm_client: Optional[LLMClient] = None,
    multimodal_service: Optional[ArtifactEnrichmentService] = None,
) -> "BackgroundProcessor":
    """
    Get or create the singleton BackgroundProcessor instance.

    This factory function ensures that only one BackgroundProcessor exists
    across the entire application lifecycle, preventing the issue where
    local instances are created and destroyed in request handlers.

    Args:
        max_retries: Maximum retry attempts for failed tasks (default: 3)
        retry_delay: Base delay in seconds between retries (default: 1.0)
        chunk_size_chars: Target chunk size in characters for DocumentProcessor
        chunk_overlap_chars: Overlap between chunks in characters for DocumentProcessor
        vector_store: VectorStore instance for document storage
        embedding_service: EmbeddingService instance for generating embeddings
        maintenance_service: MaintenanceService instance for maintenance mode checks
        pool: SQLiteConnectionPool instance for database connections
        llm_client: LLMClient instance for contextual chunking
        multimodal_service: Optional atom-scoped multimodal enrichment service.

    Returns:
        The singleton BackgroundProcessor instance
    """
    global _processor_instance
    if _processor_instance is None:
        _processor_instance = BackgroundProcessor(
            max_retries=max_retries,
            retry_delay=retry_delay,
            chunk_size_chars=chunk_size_chars,
            chunk_overlap_chars=chunk_overlap_chars,
            vector_store=vector_store,
            embedding_service=embedding_service,
            maintenance_service=maintenance_service,
            pool=pool,
            llm_client=llm_client,
            multimodal_service=multimodal_service,
        )
        logger.info("Created singleton BackgroundProcessor instance")
    return _processor_instance


def reset_background_processor() -> None:
    """Reset the singleton instance (for testing purposes)."""
    global _processor_instance
    if _processor_instance is not None and _processor_instance.is_running:
        import asyncio

        asyncio.create_task(_processor_instance.stop())
    _processor_instance = None


# Issue #1010: the stall watchdog's cancel-conversion contract — when the
# watchdog cancels a wedged run task, the worker loop's except arm converts
# the delivered CancelledError into the stall-settle path via the one-shot
# `_stall_cancel_flag` (plus the `cancelling()` discriminator), so the
# shutdown `except asyncio.CancelledError: raise` branch stays reserved for
# shutdown and the loop CONTINUES to re-claim the released row.
class _LeaseProgressLost(Exception):
    """The run lost its lease fence mid-attempt (issue #1010).

    Raised by the progress-watermark refresh when the fenced UPDATE matches
    zero rows: a stale attempt must STOP (no further vector writes a
    successor may re-do) instead of continuing silently.
    """


# Issue #1010: the stable server-side reason the stall watchdog settles a
# no-progress release with (registered in job_lease's stable-prefix
# vocabulary; never raw exception text).
LEASE_STALL_REASON = (
    "lease_stall_reclaimed: no per-file progress within jobs_stall_timeout_seconds"
)


def _stall_watermark_age_seconds(value: str, observed_at: str) -> Optional[float]:
    """Age of a SQLite/ISO progress timestamp at the SQLite observation time.

    Accepts both ``YYYY-MM-DD HH:MM:SS`` (SQLite CURRENT_TIMESTAMP) and the
    ISO ``T``-separated form; unparseable input returns None (the watchdog
    treats it as no-signal rather than guessing).
    """
    from datetime import datetime

    try:
        observed = datetime.strptime(observed_at, "%Y-%m-%d %H:%M:%S.%f")
    except ValueError:
        return None

    # Millisecond stamps carry a fractional suffix (%f); legacy
    # second-granularity rows parse without it.
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        return (observed - parsed).total_seconds()
    return None


@dataclass
class TaskItem:
    """
    Represents a task item in the background queue.

    Attributes:
        file_path: Path to the file to process
        vault_id: Vault to associate the file with
        attempt: Current attempt count (starts at 1)
        source: Source of the file ('upload', 'scan', 'email')
        email_subject: Subject line for email-sourced files
        email_sender: Sender address for email-sourced files
        file_id: When set, the worker calls process_existing_file on this row
        file_hash: Content hash computed by the enqueueing route (issue #513
            W8 — single content hash). When None the processor computes it.
    """

    file_path: str
    vault_id: int
    attempt: int = 1
    source: str = "upload"
    email_subject: Optional[str] = None
    email_sender: Optional[str] = None
    # When set, the worker calls DocumentProcessor.process_existing_file
    # against this row id instead of process_file. The async upload route
    # populates this so the worker does NOT re-run duplicate detection or
    # create a duplicate `files` row. Scan/email paths leave this None so
    # legacy behavior (process_file) is preserved.
    file_id: Optional[int] = None
    # Pre-computed content hash from the upload route (issue #513 W8 / RC-21d:
    # the route already hashed the bytes; re-hashing in the worker duplicated
    # the work and could diverge from what the route persisted).
    file_hash: Optional[str] = None
    # Set by BackgroundProcessor.cancel_pending_jobs on queued, not-yet-started
    # items whose attributes match the caller's cancellation match (e.g.
    # file_id). The ingestion worker checks this flag at the top of item
    # handling and skips cancelled items entirely (issue #516 / DRAFT-023) —
    # the enqueueing side has already compensated by deleting the files row
    # and the bytes, so processing would only fail against missing state. A
    # fresh enqueue of the same file creates a new TaskItem with the flag
    # unset, so cancellation never leaks into later legitimate work.
    cancelled: bool = False
    # A recovery enqueue owns a process-local reservation until its task (and
    # any deferred retry) settles. Normal route tasks that were queued during
    # the recovery SELECT are skipped while this claim is active.
    recovery_claim: bool = False
    user_attempt_id: Optional[int] = None
    attempt_recorded: Optional[asyncio.Event] = None
    # When set, this item is backed by a jobs-lease row (issue #559): the
    # durable claim ledger lives in the DB, the heartbeat renews it while the
    # worker runs, and the worker settles the row (complete/requeue/fail)
    # when processing ends. None = legacy in-memory-only item.
    job_id: Optional[int] = None
    # Worker identity that claimed the backed row (fencing half; the row's
    # current worker_id is the other half).
    worker_id: Optional[str] = None
    settle_cleanup_handoff: Callable[[sqlite3.Connection, int], bool] | None = None
    # In-memory holder for a file row created by a path-only task. It survives
    # retry handoff and is never included in the durable payload.
    lease: Optional[_IngestLeaseHolder] = None
    retry_scheduled: bool = False


@dataclass
class _RetryTicket:
    """One deferred retry handed to the retry scheduler (issue #513 W11 / RC-6).

    Workers never re-enter their own bounded work queue from inside the
    consumer coroutine; they park the due time plus the target queue here and
    the dedicated scheduler task delivers the item once the backoff elapsed.
    """

    due_at: float
    queue: "asyncio.Queue"
    item: object


async def _finish_accepted_attempt(task: TaskItem, write: Callable[[], Awaitable[int]]) -> None:
    """Publish the attempt identity before permitting the owned queue item to run."""
    async def publish() -> None:
        try:
            task.user_attempt_id = await write()
        except Exception:
            logger.warning("Could not record accepted ingestion attempt", exc_info=True)
        finally:
            if task.attempt_recorded is not None:
                task.attempt_recorded.set()

    recording = asyncio.create_task(publish())
    try:
        await asyncio.shield(recording)
    except asyncio.CancelledError:
        # Queue.put already accepted the task. Let the write finish before
        # releasing the request connection or unblocking the worker.
        while not recording.done():
            try:
                await asyncio.shield(recording)
            except asyncio.CancelledError:
                continue
        raise


@dataclass
class EnrichmentTaskItem:
    """Post-index enrichment task for an already indexed file.

    Attributes:
        file_id: Database ID of the file.
        file_path: Path to the indexed file.
        vault_id: Vault the file belongs to.
        file_hash: SHA-256 hash of the file content.
        chunks: List of chunk dictionaries produced during indexing.
        document_text: Full text of the document for enrichment.
        attempt: Current retry attempt count (0 = first attempt).
            Incremented on each retry; compared against ``max_retries``.
    """

    file_id: int
    file_path: str
    vault_id: int
    file_hash: str
    chunks: list
    document_text: str
    attempt: int = 0


@dataclass
class ReindexTaskItem:
    """Reindex job task item.

    Attributes:
        job_id: Database ID of the reindex job.
    """

    job_id: int


@dataclass
class AtomEnrichmentTaskItem:
    """Atom-scoped multimodal enrichment task for an already indexed file.

    Attributes:
        file_id: Database ID of the file.
        vault_id: Vault the file belongs to.
        generation_hash: The source generation whose atoms to enrich.
        file_hash: SHA-256 of the file content.
        document_title: Title used as top-level prompt context.
        attempt: Current retry attempt (0 = first).
    """

    file_id: int
    vault_id: int
    generation_hash: str
    file_hash: str
    document_title: str
    attempt: int = 0


async def _embedding_identity_changed(vector_store: object) -> bool:
    """True when the live table's recorded embedding identity differs from
    the configured one — the #695/#834 readiness-flip condition (issue #696).

    Shape-probed so every existing harness takes a defined branch: a store
    without ``get_embedding_metadata`` (test_issue229 / test_b02 stubs) or
    whose call fails or returns a non-dict (MagicMock auto-attributes) reads
    as NOT changed — the legacy dimension-only routing. A real store whose
    recorded model id or prefix hash differs from live settings reads as
    changed, which routes same-dimension model changes through the staged
    rebuild instead of rewriting the live table in place.
    """
    get_meta = getattr(vector_store, "get_embedding_metadata", None)
    if get_meta is None:
        return False
    try:
        meta = await get_meta()
    except Exception:  # noqa: BLE001 - probe must never fail the job
        return False
    if not isinstance(meta, dict):
        return False
    stored_model = meta.get("embedding_model_id")
    if not isinstance(stored_model, str) or not stored_model:
        # No recorded identity: validate_schema's no_stored_identifier branch
        # owns that readiness state; routing stays dimension-only.
        return False
    if stored_model != str(settings.embedding_model or ""):
        return True
    stored_hash = meta.get("embedding_prefix_hash")
    hash_fn = getattr(vector_store, "_compute_embedding_prefix_hash", None)
    if isinstance(stored_hash, str) and stored_hash and callable(hash_fn):
        try:
            if stored_hash != str(hash_fn()):
                return True
        except Exception:  # noqa: BLE001 - probe must never fail the job
            return False
    return False


def _affected_rows(cursor) -> Optional[int]:
    """Rows the statement touched, or None when the driver cannot report it.

    sqlite3 cursors expose ``rowcount`` for an UPDATE, and that is the exact
    count this fence needs — no extra statement, so a caller's stub connection
    keeps its existing call sequence. Light test doubles expose no usable int,
    so callers treat ``None`` as "unknown" and keep their pre-fence behaviour;
    a real sqlite3 failure still propagates from the execute itself, so the
    fence never silently passes a broken database off as "unknown".
    """
    count = getattr(cursor, "rowcount", None)
    return count if isinstance(count, int) and count >= 0 else None


class BackgroundProcessor:
    """
    Background task processor using asyncio.Queue for document ingestion.

    Manages a worker loop that processes files using DocumentProcessor with
    retry logic (max 3 attempts). Failed tasks are requeued with exponential
    backoff delay. A separate enrichment worker retries failed enrichment jobs
    up to max_retries times with the same exponential backoff, and skips
    requeue when shutdown is in progress. Provides graceful shutdown via
    asyncio.Event.

    Attributes:
        max_retries: Maximum number of retry attempts per task
        retry_delay: Base delay in seconds between retries (doubles each attempt)
        queue: asyncio.Queue holding TaskItem objects
        enrichment_queue: asyncio.Queue holding EnrichmentTaskItem objects
        shutdown_event: asyncio.Event for graceful shutdown
        processor: DocumentProcessor instance for file processing
        _worker_tasks: List of worker task references
        _enrichment_worker_task: Enrichment worker task reference
        _running: Boolean indicating if processor is active
    """

    def __init__(
        self,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        chunk_size_chars: int = 2000,
        chunk_overlap_chars: int = 200,
        vector_store: Optional[VectorStore] = None,
        embedding_service: Optional[EmbeddingService] = None,
        maintenance_service: Optional[MaintenanceService] = None,
        pool: Optional["SQLiteConnectionPool"] = None,
        llm_client: Optional[LLMClient] = None,
        multimodal_service: Optional[ArtifactEnrichmentService] = None,
    ):
        """
        Initialize the background processor.

        Args:
            max_retries: Maximum retry attempts for failed tasks (default: 3)
            retry_delay: Base delay in seconds between retries (default: 1.0)
            chunk_size_chars: Target chunk size in characters for DocumentProcessor
            chunk_overlap_chars: Overlap between chunks in characters for DocumentProcessor
            vector_store: VectorStore instance for document storage
            embedding_service: EmbeddingService instance for generating embeddings
            maintenance_service: MaintenanceService instance for maintenance mode
            pool: SQLiteConnectionPool instance for database connections
            llm_client: LLMClient instance for contextual chunking
            multimodal_service: Optional atom-scoped multimodal enrichment service.
        """
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.queue: asyncio.Queue[TaskItem] = asyncio.Queue(
            maxsize=settings.ingestion_queue_max_size
        )
        self.enrichment_queue: asyncio.Queue[EnrichmentTaskItem] = asyncio.Queue(
            maxsize=settings.ingestion_queue_max_size
        )
        self.atom_enrichment_queue: asyncio.Queue[AtomEnrichmentTaskItem] = (
            asyncio.Queue(maxsize=settings.ingestion_queue_max_size)
        )
        self.reindex_queue: asyncio.Queue[ReindexTaskItem] = asyncio.Queue(
            maxsize=settings.ingestion_queue_max_size
        )
        self.shutdown_event = asyncio.Event()
        self.processor = DocumentProcessor(
            chunk_size_chars=chunk_size_chars,
            chunk_overlap_chars=chunk_overlap_chars,
            vector_store=vector_store,
            embedding_service=embedding_service,
            pool=pool,
            llm_client=llm_client,
        )
        self.multimodal_service = multimodal_service
        self._worker_tasks: List[asyncio.Task] = []
        self._enrichment_worker_task: Optional[asyncio.Task] = None
        self._atom_enrichment_worker_task: Optional[asyncio.Task] = None
        self._vector_delete_sweep_task: Optional[asyncio.Task] = None
        self._artifact_delete_sweep_task: Optional[asyncio.Task] = None
        # ``asyncio.to_thread`` work cannot be cancelled once the worker
        # thread has started. Keep strong ownership of artifact sweep workers
        # so a cancelled outer recovery task cannot lose track of them. Real
        # SQLite pools use a standalone connection in that worker, so pool
        # shutdown never races a still-running sweep.
        self._artifact_sweep_tasks: set[asyncio.Task] = set()
        self._reindex_worker_task: Optional[asyncio.Task] = None
        # Deferred-retry scheduler (issue #513 W11 / RC-6): workers hand
        # retryable items to this bounded backlog; the dedicated scheduler
        # task re-inserts them into their work queue once the backoff elapses.
        # A producer blocking on a full queue is safe there — the consumer
        # keeps draining — so retry storms can no longer self-deadlock the
        # sole worker of a bounded queue.
        self._retry_backlog: asyncio.Queue[_RetryTicket] = asyncio.Queue(
            maxsize=RETRY_BACKLOG_MAX_SIZE
        )
        self._retry_scheduler_task: Optional[asyncio.Task] = None
        # Periodic stranded-row rescan (issue #513 W25 / FU-007): recovers
        # orphans that appear AFTER startup, honoring the live-job lease below.
        self._orphan_rescan_task: Optional[asyncio.Task] = None
        # Live-job lease: file ids currently held by an ingestion worker. The
        # periodic rescan never steals these rows, so a legitimately long parse
        # is not recovered by age alone while it is still running.
        self._active_file_ids: set = set()
        self._active_file_ids_refs: dict[int, int] = {}
        self._active_file_ids_lock = asyncio.Lock()
        self._durable_scan_holders: dict[tuple[int, int], _IngestLeaseHolder] = {}
        # Recovery reservations close the SELECT -> action window: a route
        # enqueue either wins before recovery claims a row, or is suppressed
        # while the recovery-owned task is queued/running.
        self._recovery_file_ids: set = set()
        # Count queued tasks instead of storing only membership. The upload
        # route and deferred retry path can publish two TaskItems for one file;
        # a set loses ownership when the first item is dequeued.
        self._queued_file_ids: dict[int, int] = {}
        self._reindex_job_ids: set[int] = set()
        self._running = False
        self._starting = False
        self._startup_recovery_task: Optional[asyncio.Task] = None
        # New reindex work waits until startup has classified pre-existing
        # running rows, so detached recovery cannot interrupt a live request.
        self._reindex_start_gate = asyncio.Event()
        self._reindex_start_gate.set()
        self._startup_recovery_cutoff: Optional[str] = None
        self.maintenance_service = maintenance_service
        self._write_semaphore: Optional[asyncio.Semaphore] = None
        # DB-claimed ingestion lease (issue #559 stage 1). Enabled only when
        # the env-only switch is on AND a real pool exists; without a pool the
        # processor falls back to the legacy in-memory transport (tests).
        self._ingest_lease_enabled = (
            bool(getattr(settings, "ingestion_job_lease_enabled", False))
            and pool is not None
        )
        # Stages 2-3 per-queue lease switches (issue #559): env-only like the
        # ingestion switch, process-start-stable. The wiki/KMS stores and the
        # draft processor read their own settings at call time; the reindex
        # worker needs an instance flag because its claim loop lives here.
        self._reindex_lease_enabled = (
            bool(getattr(settings, "reindex_job_lease_enabled", False))
            and pool is not None
        )
        # Migration barrier (Round-2 R2-3): workers and the janitor wait on
        # this before their FIRST claim/reclaim, so the new claim path never
        # serves a row the in-flight migration has not yet created.
        self._jobs_barrier = asyncio.Event()
        self._jobs_migration_task: Optional[asyncio.Task] = None
        self._ingest_janitor_task: Optional[asyncio.Task] = None
        # Issue #1010: per-attempt stall-watchdog state. _stall_cancel_flag
        # is the ONE-SHOT marker of the job whose run task the watchdog just
        # cancelled (consumed by the worker loop's conversion arm so a later
        # task-level cancel can never be mistaken for a stall cancel);
        # _active_progress carries the (job_id, worker_id) fence for the
        # progress-watermark writes; _stall_retry_file_ids carries the
        # interrupted + remaining file ids from a cancelled per-file loop to
        # the stall settle's $.retry_file_ids transaction.
        self._stall_cancel_flag: Optional[int] = None
        self._active_progress: Optional[tuple[int, str]] = None
        self._stall_retry_file_ids: list[int] = []
        # Feedback FB-005: duplicate outcomes discovered by the cancelled
        # attempt must survive the watchdog settle instead of being dropped.
        self._stall_duplicate_ids: list[int] = []

    def set_llm_client(self, llm_client: Optional[LLMClient]) -> None:
        """Rebind the owned DocumentProcessor to a different ingestion LLM client."""
        self.processor.set_llm_client(llm_client)

    async def start(self) -> None:
        """
        Start the background processor worker loop.

        Creates and starts the worker task that processes items from the queue.
        Safe to call multiple times - will not create duplicate workers.

        Also runs a startup recovery sweep: under the async upload route the
        request inserts a `files` row with status='pending' / phase='queued'
        and only then enqueues. If the process crashes between the insert and
        the worker pickup, the row would be stranded forever and the
        in-flight duplicate check would 409 every retry of the same hash.
        The sweep re-enqueues stranded rows so they are processed normally.

        CRITICAL ORDERING: workers MUST be spawned before _recover_stranded_pending_rows()
        runs. The recovery sweep enqueues into the bounded queue
        (maxsize=settings.ingestion_queue_max_size, default 1000). If more
        stranded rows exist than the queue can hold, put() blocks indefinitely
        waiting for a consumer. Spawning workers first ensures the consumers
        exist before any enqueue happens.
        """
        if self._running or self._starting:
            logger.warning("Background processor is already running or starting")
            return

        self._starting = True
        self.shutdown_event.clear()
        self._reindex_start_gate.clear()
        # Detached recovery only owns rows that predate this start.
        self._startup_recovery_cutoff = datetime.now(UTC).isoformat()

        created_tasks: List[asyncio.Task] = []

        def create_owned_task(coro, *, name: str) -> asyncio.Task:
            """Create a task and close its coroutine if publication fails."""
            try:
                task = asyncio.create_task(coro, name=name)
            except BaseException:
                coro.close()
                raise
            created_tasks.append(task)
            return task

        try:
            # Step 1: configure write semaphore (before any worker can consume)
            worker_count = settings.ingestion_worker_count
            if worker_count > 1:
                self._write_semaphore = asyncio.Semaphore(1)
                self.processor._write_semaphore = self._write_semaphore
            else:
                self._write_semaphore = None
                self.processor._write_semaphore = None
            # issue #704 (T1-25-KR-09): the module-level progress helpers
            # (set_phase/clear_progress/set_wiki_pending) receive the pool
            # and cannot see the processor, so the SAME permit object is
            # carried on the pool for them to pick up (write_session reads
            # pool.write_permit). Single source of truth: this semaphore.
            if getattr(self.processor, "pool", None) is not None:
                self.processor.pool.write_permit = self._write_semaphore

            # Step 2: spawn workers BEFORE recovery so consumers exist when
            # the recovery sweep enqueues stranded rows. Workers will be idle
            # but available to consume recovered items.
            self._worker_tasks = []
            for i in range(worker_count):
                task = create_owned_task(self._worker_loop(), name=f"worker-{i}")
                self._worker_tasks.append(task)
            self._enrichment_worker_task = create_owned_task(
                self._enrichment_worker_loop(), name="enrichment-worker"
            )
            if self.multimodal_service is not None:
                self._atom_enrichment_worker_task = create_owned_task(
                    self._atom_enrichment_worker_loop(), name="atom-enrichment-worker"
                )
            self._reindex_worker_task = create_owned_task(
                self._reindex_worker_loop(), name="reindex-worker"
            )
            # Deferred-retry scheduler (issue #513 W11): deliver retry tickets into
            # the bounded work queues once their backoff elapses.
            self._retry_scheduler_task = create_owned_task(
                self._retry_scheduler_loop(), name="retry-scheduler"
            )

            # Publish all periodic tasks before detached startup recovery. Each
            # loop sleeps before its first tick, so publication does not create
            # a startup double-run window.
            self._vector_delete_sweep_task = create_owned_task(
                self._vector_delete_sweep_loop(), name="vector-delete-sweep"
            )
            self._artifact_delete_sweep_task = create_owned_task(
                self._artifact_delete_sweep_loop(), name="artifact-delete-sweep"
            )
            if not getattr(self, "_ingest_lease_enabled", False):
                # Legacy ingestion mode only: the hourly rescan re-enqueues
                # stranded rows. In lease mode the janitor owns that
                # settlement (issue #559), so the rescan would double-enqueue.
                self._orphan_rescan_task = create_owned_task(
                    self._orphan_rescan_loop(), name="orphan-rescan"
                )
            if self._any_jobs_lease_enabled():
                # Detached in-flight migration, then the shared lease janitor.
                # Both gate their first pass on _jobs_barrier (R2-3). The
                # migration covers every queue whose lease switch is on (and
                # reverse-syncs the ones whose switch is off); the janitor
                # sweep branches per queue on its switch.
                self._jobs_migration_task = create_owned_task(
                    self._run_jobs_migration(), name="jobs-migration"
                )
                self._ingest_janitor_task = create_owned_task(
                    self._ingest_janitor_loop(), name="ingest-janitor"
                )
            else:
                self._jobs_migration_task = None
                self._ingest_janitor_task = None
            self._startup_recovery_task = create_owned_task(
                self._run_startup_recovery(),
                name="startup-recovery",
            )

            # No await occurs between the guard and successful publication.
            self._running = True
            self._starting = False
            logger.info(f"Background processor started with {worker_count} worker(s)")
        except BaseException:
            for task in created_tasks:
                task.cancel()
            if created_tasks:
                await asyncio.gather(*created_tasks, return_exceptions=True)
            self._worker_tasks = []
            self._enrichment_worker_task = None
            self._atom_enrichment_worker_task = None
            self._reindex_worker_task = None
            self._retry_scheduler_task = None
            self._vector_delete_sweep_task = None
            self._artifact_delete_sweep_task = None
            self._orphan_rescan_task = None
            self._startup_recovery_task = None
            self._jobs_migration_task = None
            self._ingest_janitor_task = None
            self._write_semaphore = None
            self.processor._write_semaphore = None
            if getattr(self.processor, "pool", None) is not None:
                self.processor.pool.write_permit = None
            self._running = False
            self._starting = False
            raise

    async def _run_startup_recovery(self) -> None:
        """Run startup recovery phases in order without coupling readiness."""
        phases = (
            (
                # Lease mode (issue #559): stranded files rows are synced into
                # jobs rows (no live counterpart -> a claimable row); legacy
                # mode keeps the re-enqueue sweep.
                "stranded pending rows"
                if not getattr(self, "_ingest_lease_enabled", False)
                else "missing ingest job rows",
                (
                    lambda: (
                        self._recover_stranded_pending_rows(
                            require_older_than_minutes=None,
                            startup_cutoff=self._startup_recovery_cutoff,
                        )
                        if not getattr(self, "_ingest_lease_enabled", False)
                        else self._sync_missing_ingest_job_rows_gated()
                    )
                ),
            ),
            *(
                ()
                if getattr(self, "_reindex_lease_enabled", False)
                else (
                    (
                        "interrupted reindex jobs",
                        self._recover_interrupted_reindex_jobs,
                    ),
                )
            ),
            (
                "stranded enrichment rows",
                lambda: self._recover_stranded_enrichment_rows(
                    startup_cutoff=self._startup_recovery_cutoff
                ),
            ),
            (
                "stranded atom enrichment rows",
                lambda: self._recover_stranded_atom_enrichment_rows(
                    startup_cutoff=self._startup_recovery_cutoff
                ),
            ),
            ("pending atom enrichment", self._resume_pending_atom_enrichment),
            ("pending vector deletes", self.retry_pending_vector_deletes),
            ("pending artifact deletes", self.sweep_pending_artifact_deletes),
        )
        try:
            for phase_name, phase in phases:
                try:
                    await phase()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — continue independent recovery phases
                    logger.exception("Startup recovery phase failed: %s", phase_name)
                finally:
                    if phase_name == "interrupted reindex jobs":
                        self._reindex_start_gate.set()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive supervisor guard
            logger.exception("Startup recovery supervisor failed unexpectedly")
            raise
        finally:
            # If cancellation or an unexpected BaseException interrupts an
            # earlier phase, do not leave the reindex worker waiting forever.
            # Ordinary phase failures still follow the named-phase ordering
            # above, so the gate opens early only for an aborted recovery.
            self._reindex_start_gate.set()

    async def _orphan_rescan_loop(self) -> None:
        """Periodically re-run the stranded-row recovery (issue #513 W25).

        Each tick re-enqueues ``pending``/``queued`` rows and
        ``processing`` rows older than STRANDED_PROCESSING_TIMEOUT_MINUTES,
        skipping file ids held by a live worker (the active lease) so a long
        legitimate parse is never stolen. Rows whose file vanished are marked
        error, exactly like the startup sweep.
        """
        while True:
            # Due-time wait in slices of at most 1 s, re-reading the interval
            # each slice, so a saved interval change applies mid-wait instead
            # of after the in-flight sleep (up to 24 h; issue #1246).
            started = time.monotonic()
            while True:
                interval = settings.orphan_rescan_interval_seconds
                # Tolerate a fully-mocked settings object (tests patch the
                # module attribute wholesale); same defensive coercion
                # pattern as the vector-store semaphore helpers.
                if not isinstance(interval, (int, float)):
                    interval = 3600.0
                remaining = interval - (time.monotonic() - started)
                if remaining <= 0:
                    break
                await asyncio.sleep(min(1.0, remaining))
            if self.shutdown_event.is_set():
                break
            try:
                await self._recover_stranded_pending_rows()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — rescan must never kill the loop
                logger.exception("Periodic stranded-row rescan failed")

    async def _run_jobs_migration(self) -> None:
        """Detached boot migration for the DB-claimed leases (issue #559 R2-3).

        Stage 1: copies every files row that awaits ingestion work but has no
        live (pending/running) jobs counterpart into the shared ``jobs`` table,
        and resets stranded ``processing`` rows to ``pending``/``queued`` so
        the janitor — not the restart — owns their settlement.

        Stages 2-3: copies pending/running rows from the wiki, KMS and reindex
        legacy job tables into ``jobs`` (queues ``wiki``/``kms``/``reindex``),
        each gated by its per-queue lease switch — a queue whose switch is
        disabled stays on its legacy table, and its jobs-side rows are instead
        reverse-synced back so the legacy claim path keeps serving them
        (non-lossy rollback; draft is exempt by construction: ``draft_jobs``
        IS its lease store). The migration writes ONLY to ``jobs`` (never
        UPDATEs a source table), so the anti-join on ``payload.legacy_job_id``
        makes re-runs — including after a mid-migration crash — add zero rows.

        Idempotent and resumable. Workers and the janitor hold on
        ``_jobs_barrier`` until this completes.
        """
        try:
            if self.processor is None or self.processor.pool is None:
                return
            if getattr(self, "_ingest_lease_enabled", False):
                # Gated on the ingestion switch itself: with the ingestion
                # lease disabled the legacy queue owns the files rows and
                # this migration must not touch them (e.g. the bounded-queue
                # deadlock regression pins a mock pool per legacy drain).
                migrated = await asyncio.to_thread(self._sync_missing_ingest_job_rows)
                if migrated:
                    logger.info(
                        "Jobs migration: created %d ingestion job row(s) "
                        "from stranded files rows",
                        migrated,
                    )
            compile_migrated = await asyncio.to_thread(
                self._sync_missing_compile_job_rows
            )
            if compile_migrated:
                logger.info(
                    "Jobs migration: created %d wiki/kms/reindex job row(s) "
                    "from legacy job tables",
                    compile_migrated,
                )
            reversed_rows = await asyncio.to_thread(self._reverse_sync_disabled_queues)
            if reversed_rows:
                logger.info(
                    "Jobs migration: reverse-synced %d job row(s) back to "
                    "legacy tables for lease-disabled queues",
                    reversed_rows,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — migration must not block startup
            logger.exception("Jobs migration failed; legacy recovery remains")
        finally:
            self._jobs_barrier.set()

    async def _sync_missing_ingest_job_rows_gated(self) -> None:
        """Recovery-phase wrapper: wait out the boot migration barrier, then
        re-run the sync, so it can never race the migration task's INSERT
        (both target the same files rows)."""
        await self._jobs_barrier.wait()
        await asyncio.to_thread(self._sync_missing_ingest_job_rows)

    def _sync_missing_ingest_job_rows(self) -> int:
        """Synchronous core of the boot migration. Returns rows created.

        Phase semantics preserved from the pre-lease recovery: a ``pending``/
        ``queued`` row or a stuck ``processing`` row (single-process: an
        orphan by definition once no live jobs row covers it) becomes a
        claimable ``jobs`` row; the processing row is reset to
        ``pending``/``queued`` so file state matches.

        Issue #702 (P02-SK2-08): a file whose only job settled terminally at
        the attempts cap is NEVER minted a fresh zero-attempt job here (the
        cap must not be silently bypassed), and its files row is settled to
        the matching terminal state in the same transaction so it can never
        linger invisible in ``processing``.

        Issue #872: the capped-failure exclusion is keyed on the file's
        LATEST ingestion job — a capped failure only excludes/settles a file
        when no LATER ingestion job exists for it — so a file whose capped
        failure was followed by a later successful job is job-less again and
        mints fresh work when it returns to pending/queued (e.g. after an
        operator reset). Each arm evaluates ONE uncorrelated
        latest-job-id set per statement (O(N) over the jobs table, not
        O(capped rows x jobs rows) — a correlated per-row probe measurably
        stalls boot inside BEGIN IMMEDIATE on failure-storm deployments).
        """
        with self.processor.pool.connection() as conn:
            ensure_jobs_schema(conn)
            # Single explicit transaction: the INSERT and the files-row reset
            # commit together, and a concurrent caller (migration task vs
            # recovery phase) serializes behind BEGIN IMMEDIATE instead of
            # racing two autocommitted statements.
            owned = not conn.in_transaction
            if owned:
                conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                INSERT INTO jobs (queue, payload_json)
                SELECT 'ingestion', json_object(
                    'file_path', f.file_path,
                    'vault_id', f.vault_id,
                    'source', COALESCE(f.source, 'upload'),
                    'file_id', f.id,
                    'file_hash', NULL)
                FROM files f
                WHERE f.status IN ('pending', 'processing')
                  AND (? IS NULL OR COALESCE(f.modified_at, f.created_at) IS NULL
                       OR julianday(COALESCE(f.modified_at, f.created_at)) < julianday(?) OR julianday(COALESCE(f.modified_at, f.created_at)) IS NULL)
                  AND (f.phase IS NULL OR f.phase != 'error')
                  AND f.id NOT IN (
                    SELECT CASE WHEN json_valid(j.payload_json)
                                THEN CAST(json_extract(j.payload_json,
                                           '$.file_id') AS INTEGER)
                           END
                    FROM jobs j
                    WHERE j.queue = 'ingestion'
                      AND j.status IN ('pending', 'running')
                      AND json_valid(j.payload_json)
                      AND json_extract(CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.file_id') IS NOT NULL
                  )
                  AND f.id NOT IN (
                    SELECT CASE WHEN json_valid(j.payload_json)
                                THEN CAST(json_extract(j.payload_json,
                                           '$.file_id') AS INTEGER)
                           END
                    FROM jobs j
                    WHERE j.queue = 'ingestion'
                      AND j.status = 'failed'
                      AND j.attempts >= ?
                      AND json_valid(j.payload_json)
                      AND json_extract(CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.file_id') IS NOT NULL
                      AND j.id IN (
                        SELECT MAX(j2.id) FROM jobs j2
                        WHERE j2.queue = 'ingestion'
                          AND json_valid(j2.payload_json)
                          AND json_extract(
                              CASE WHEN json_valid(j2.payload_json) THEN j2.payload_json END, '$.file_id'
                          )
                              IS NOT NULL
                        GROUP BY CAST(json_extract(
                            CASE WHEN json_valid(j2.payload_json) THEN j2.payload_json END, '$.file_id'
                        ) AS INTEGER)
                      )
                  )
                """,
                (
                    self._startup_recovery_cutoff,
                    self._startup_recovery_cutoff,
                    settings.jobs_max_attempts,
                ),
            )
            created = cursor.rowcount
            # Files rows that are still 'processing' but now own a fresh
            # pending jobs row: reset them so the visible state matches.
            conn.execute(
                """
                UPDATE files SET status = 'pending', phase = 'queued',
                    error_message = NULL
                WHERE status = 'processing'
                  AND (? IS NULL OR COALESCE(files.modified_at, files.created_at) IS NULL
                       OR julianday(COALESCE(files.modified_at, files.created_at)) < julianday(?) OR julianday(COALESCE(files.modified_at, files.created_at)) IS NULL)
                  AND id IN (
                    SELECT CASE WHEN json_valid(j.payload_json)
                                THEN CAST(json_extract(j.payload_json,
                                           '$.file_id') AS INTEGER)
                           END
                    FROM jobs j
                    WHERE j.queue = 'ingestion'
                      AND j.status = 'pending'
                      AND json_valid(j.payload_json)
                      AND json_extract(CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.file_id') IS NOT NULL
                  )
                """,
                (self._startup_recovery_cutoff, self._startup_recovery_cutoff),
            )
            # Cap-excluded files (issue #702 / P02-SK2-08): their retry
            # budget is terminally exhausted — settle the files row to the
            # matching terminal state instead of leaving it stranded in
            # 'processing' with no job and no recovery path. Keyed on
            # TERMINAL-AT-CAP of the file's LATEST ingestion job (issue
            # #872): a capped failure only settles the file when no later
            # ingestion job supersedes it (the latest-job-id set below is
            # computed once, uncorrelated). Regardless of error text: the
            # literal marker is only written when the row's error column
            # was empty (JobLease's reclaim COALESCE), so an error-keyed
            # predicate missed the common requeue-then-crash shape (PR #858
            # feedback round: PRR-001 / out-of-band F-002, probe-proven).
            # The attempts predicate also covers worker-driven terminal
            # failures ('attempt_cap_exceeded: ...', no marker). A file
            # that a NON-TERMINAL job still covers (an admin retry that
            # minted fresh work after the cap) is left to that job — only
            # rows excluded by the cap anti-join settle here.
            conn.execute(
                """
                UPDATE files SET status = 'error', phase = 'error',
                    error_message = 'lease_attempt_cap_exceeded',
                    phase_message = 'lease_attempt_cap_exceeded'
                WHERE status IN ('pending', 'processing')
                  AND (? IS NULL OR COALESCE(files.modified_at, files.created_at) IS NULL
                       OR julianday(COALESCE(files.modified_at, files.created_at)) < julianday(?) OR julianday(COALESCE(files.modified_at, files.created_at)) IS NULL)
                  AND (phase IS NULL OR phase != 'error')
                  AND id IN (
                    SELECT CASE WHEN json_valid(j.payload_json)
                                THEN CAST(json_extract(j.payload_json,
                                           '$.file_id') AS INTEGER)
                           END
                    FROM jobs j
                    WHERE j.queue = 'ingestion'
                      AND j.status = 'failed'
                      AND j.attempts >= ?
                      AND json_valid(j.payload_json)
                      AND json_extract(CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.file_id') IS NOT NULL
                      AND j.id IN (
                        SELECT MAX(j2.id) FROM jobs j2
                        WHERE j2.queue = 'ingestion'
                          AND json_valid(j2.payload_json)
                          AND json_extract(
                              CASE WHEN json_valid(j2.payload_json) THEN j2.payload_json END, '$.file_id'
                          )
                              IS NOT NULL
                        GROUP BY CAST(json_extract(
                            CASE WHEN json_valid(j2.payload_json) THEN j2.payload_json END, '$.file_id'
                        ) AS INTEGER)
                      )
                  )
                  AND id NOT IN (
                    SELECT CASE WHEN json_valid(j.payload_json)
                                THEN CAST(json_extract(j.payload_json,
                                           '$.file_id') AS INTEGER)
                           END
                    FROM jobs j
                    WHERE j.queue = 'ingestion'
                      AND j.status IN ('pending', 'running')
                      AND json_valid(j.payload_json)
                      AND json_extract(CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.file_id') IS NOT NULL
                  )
                """,
                (
                    self._startup_recovery_cutoff,
                    self._startup_recovery_cutoff,
                    settings.jobs_max_attempts,
                ),
            )
            if owned:
                conn.commit()
        return created if created and created > 0 else 0

    # Legacy table -> jobs queue mapping for the stages 2-3 migration. Each
    # entry carries the payload projection the unified readers expect; the
    # copy is gated per queue on its lease switch.
    _COMPILE_JOB_SOURCES = (
        ("wiki_compile_jobs", "wiki"),
        ("kms_compile_jobs", "kms"),
        ("document_reindex_jobs", "reindex"),
    )

    def _sync_missing_compile_job_rows(self) -> int:
        """Copy pending/running legacy job rows into ``jobs`` (stages 2-3).

        Per-queue lease switches gate the copy: a queue whose switch is
        disabled stays on its legacy table (its rows are reverse-synced in
        :meth:`_reverse_sync_disabled_queues`). Running rows are copied as
        reclaim candidates (copied to ``pending`` — the old claim is dead by
        definition on boot); the reindex terminal ``interrupted`` status is
        deliberately mapped to ``failed`` in the unified vocabulary, with the
        original error preserved, so the status endpoint never emits
        ``interrupted`` again. Writes only to ``jobs`` — sources are read-only,
        and the anti-join on ``payload.legacy_job_id`` + queue makes re-runs
        idempotent (zero new rows).
        """
        created_total = 0
        with self.processor.pool.connection() as conn:
            ensure_jobs_schema(conn)
            owned = not conn.in_transaction
            if owned:
                conn.execute("BEGIN IMMEDIATE")
            try:
                for table, queue in self._COMPILE_JOB_SOURCES:
                    if not self._queue_lease_enabled(queue):
                        continue
                    cursor = conn.execute(
                        f"""
                        INSERT INTO jobs (queue, payload_json, status, error,
                            result_json, created_at, started_at, completed_at)
                        SELECT ?,
                            json_object('legacy_job_id', j.id,
                                'vault_id', j.vault_id,
                                'trigger_type', j.trigger_type,
                                'trigger_id', j.trigger_id,
                                'input_json', COALESCE(j.input_json, '{{}}')),
                            CASE WHEN j.status IN ('pending', 'running')
                                THEN 'pending'
                                WHEN j.status = 'interrupted' THEN 'failed'
                                ELSE j.status END,
                            j.error, COALESCE(j.result_json, '{{}}'),
                            j.created_at, j.started_at, j.completed_at
                        FROM {table} j
                        WHERE j.id NOT IN (
                            -- Issue #954: json_valid guard, same pattern as
                            -- the #792/#951 store filters — a malformed
                            -- payload_json row can never carry a
                            -- legacy_job_id, so it is simply never excluded
                            -- from copying instead of raising
                            -- OperationalError inside the sync.
                            SELECT CAST(
                                CASE WHEN json_valid(j2.payload_json)
                                THEN json_extract(j2.payload_json,
                                    '$.legacy_job_id') END AS INTEGER)
                            FROM jobs j2
                            WHERE j2.queue = ?
                              AND CASE WHEN json_valid(j2.payload_json)
                                  THEN json_extract(j2.payload_json,
                                      '$.legacy_job_id') END IS NOT NULL
                          )
                        """,  # nosec B608 - table names are module constants
                        (queue, queue),
                    )
                    created_total += max(int(cursor.rowcount), 0)
                if owned:
                    conn.commit()
            except BaseException:
                if owned:
                    conn.rollback()
                raise
        return created_total

    def _reverse_sync_disabled_queues(self) -> int:
        """Re-materialize pending jobs rows into legacy tables (rollback).

        For a queue whose lease switch is disabled at boot, a pending jobs row
        that has no legacy-table counterpart is copied back so the legacy
        claim path serves it — a flag-flip rollback never strands not-yet-
        claimed work (issue #559 rollout/rollback contract). Rows are stamped
        ``$.reversed_at`` after the copy so re-boots stay idempotent even for
        rows that never had a ``legacy_job_id`` (work created under lease
        mode). Legacy rows stuck ``running`` (pre-migration claims) are reset
        to ``pending`` so the legacy claim path can actually serve them.

        Issue #702 (P02-SK2-09): a jobs row left ``running`` by a crash is
        copied back TOO (as claimable ``pending`` — the old claim is dead by
        definition at boot), and the INGESTION queue gets its own rollback
        leg: there is no legacy ingestion table, so the files rows owning
        non-terminal ingestion jobs are reset to ``pending``/``queued``
        (pre-collected BEFORE the jobs rows are settled — the reset predicate
        reads their non-terminal status) and the abandoned jobs rows are
        settled terminally with ``error='lease_disabled_rollback'`` so they
        can never be served a second time after a later re-enable.
        """
        reversed_total = 0
        if not any(
            not self._queue_lease_enabled(queue)
            for _, queue in self._COMPILE_JOB_SOURCES
        ) and self._queue_lease_enabled(INGESTION_QUEUE):
            # Every queue's lease switch is on: nothing to reverse-sync and
            # the (possibly mock/test) pool must stay untouched.
            return 0
        with self.processor.pool.connection() as conn:
            ensure_jobs_schema(conn)
            owned = not conn.in_transaction
            if owned:
                conn.execute("BEGIN IMMEDIATE")
            try:
                for table, queue in self._COMPILE_JOB_SOURCES:
                    if self._queue_lease_enabled(queue):
                        continue
                    # Select the SOURCE jobs ids first: RETURNING on the
                    # INSERT would yield the destination table's ids, which
                    # must never be stamped back onto jobs rows.
                    source_ids = [
                        int(row[0])
                        for row in conn.execute(
                            f"""
                            SELECT j.id FROM jobs j
                            WHERE j.queue = ? AND j.status IN ('pending', 'running')
                              AND CASE WHEN json_valid(j.payload_json)
                                       THEN json_type(j.payload_json) END = 'object'
                              AND json_extract(
                                  CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.reversed_at'
                              ) IS NULL
                              AND (
                                json_extract(
                                    CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.legacy_job_id'
                                ) IS NULL
                                OR CAST(json_extract(
                                    CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.legacy_job_id'
                                ) AS INTEGER)
                                    NOT IN (SELECT id FROM {table})
                              )
                            """,  # nosec B608 - table names are module constants
                            (queue,),
                        ).fetchall()
                    ]
                    if not source_ids:
                        continue
                    placeholders = ",".join("?" * len(source_ids))
                    conn.execute(
                        f"""
                        INSERT INTO {table} (vault_id, trigger_type, trigger_id,
                            status, error, result_json, created_at, started_at,
                            completed_at)
                        SELECT json_extract(
                            CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.vault_id'
                        ),
                            COALESCE(json_extract(
                                CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.trigger_type'
                            ),
                                'manual'),
                            json_extract(CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.trigger_id'),
                            'pending', j.error, COALESCE(j.result_json, '{{}}'),
                            j.created_at, NULL, NULL
                        FROM jobs j
                        WHERE j.id IN ({placeholders})
                        """,  # nosec B608 - table names are module constants
                        source_ids,
                    )
                    # Stamp the source rows so the next boot's sync is a
                    # no-op (idempotent for legacy_job_id-less rows too).
                    conn.executemany(
                        "UPDATE jobs SET payload_json = "
                        "json_set(payload_json, '$.reversed_at', '1') "
                        "WHERE id = ?",
                        [(i,) for i in source_ids],
                    )
                    # Settle the copied sources terminally (PR #858 feedback
                    # round, out-of-band F-005): a row left non-terminal is
                    # reclaimed and served again after a later lease
                    # re-enable while the legacy copy ALSO serves it
                    # (reversed copies carry no legacy_job_id, so the
                    # re-enable import anti-join never matches them) — the
                    # job would run twice. Same terminal marker as the
                    # ingestion rollback leg below.
                    placeholders_settle = ",".join("?" * len(source_ids))
                    conn.execute(
                        f"""
                        UPDATE jobs SET status = 'failed',
                            error = 'lease_disabled_rollback',
                            completed_at = CURRENT_TIMESTAMP
                        WHERE id IN ({placeholders_settle})
                        """,  # nosec B608 - placeholders are bound params
                        source_ids,
                    )
                    reversed_total += len(source_ids)
                    # A pre-migration claim left a legacy row 'running'; the
                    # rollback boot must make it claimable again.
                    conn.execute(
                        f"UPDATE {table} SET status = 'pending', started_at = NULL "  # nosec B608 - table names are module constants
                        "WHERE status = 'running'"
                    )
                if not self._queue_lease_enabled(INGESTION_QUEUE):
                    # Ingestion rollback leg (issue #702 / P02-SK2-09): no
                    # legacy table exists — the files rows ARE the legacy
                    # queue. ORDER MATTERS: pre-collect the file_ids while
                    # the jobs rows are still non-terminal, reset those files
                    # rows to the legacy recovery entry state, THEN settle
                    # the abandoned jobs rows terminally (a settled row no
                    # longer matches the collection predicate, and a settled
                    # row can never be claimed after a re-enable).
                    ingest_fids = [
                        int(row[0])
                        for row in conn.execute(
                            """
                            SELECT DISTINCT CAST(json_extract(
                                CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.file_id'
                            ) AS INTEGER)
                            FROM jobs j
                            WHERE j.queue = ? AND j.status IN ('pending', 'running')
                              AND json_extract(
                                  CASE WHEN json_valid(j.payload_json) THEN j.payload_json END, '$.file_id'
                              ) IS NOT NULL
                            """,
                            (INGESTION_QUEUE,),
                        ).fetchall()
                        if row[0] is not None
                    ]
                    if ingest_fids:
                        conn.executemany(
                            "UPDATE files SET status = 'pending', phase = 'queued', "
                            "error_message = NULL WHERE id = ? AND status = 'processing'",
                            [(fid,) for fid in ingest_fids],
                        )
                    settled_ingest = conn.execute(
                        "UPDATE jobs SET status = 'failed', "
                        "error = 'lease_disabled_rollback', "
                        "completed_at = CURRENT_TIMESTAMP "
                        "WHERE queue = ? AND status IN ('pending', 'running')",
                        (INGESTION_QUEUE,),
                    )
                    if settled_ingest.rowcount:
                        logger.info(
                            "Reverse sync: settled %d non-terminal ingestion "
                            "job(s) at lease rollback (error="
                            "'lease_disabled_rollback'); their files rows "
                            "were reset for legacy recovery",
                            settled_ingest.rowcount,
                        )
                if owned:
                    conn.commit()
            except BaseException:
                if owned:
                    conn.rollback()
                raise
        return reversed_total

    def _queue_lease_enabled(self, queue: str) -> bool:
        """Per-queue lease switch (env-only; process-start-stable)."""
        if queue == INGESTION_QUEUE:
            return bool(getattr(self, "_ingest_lease_enabled", False))
        setting_name = {
            "wiki": "wiki_kms_job_lease_enabled",
            "kms": "wiki_kms_job_lease_enabled",
            "reindex": "reindex_job_lease_enabled",
        }.get(queue)
        if setting_name is None:
            return False
        return bool(getattr(settings, setting_name, False))

    def _any_jobs_lease_enabled(self) -> bool:
        """True when any queue's DB-claimed lease path is selected, so the
        boot migration + shared janitor tasks must run."""
        if getattr(self, "_ingest_lease_enabled", False):
            return True
        if getattr(self, "_reindex_lease_enabled", False):
            return True
        return self.processor is not None and (
            bool(getattr(settings, "wiki_kms_job_lease_enabled", False))
        )

    async def _ingest_janitor_loop(self) -> None:
        """Reclaim expired ingestion leases while the process lives (issue #559).

        The first pass runs as soon as the migration barrier opens, but a
        lease only becomes reclaimable once its heartbeat is older than
        ``jobs_lease_reclaim_timeout_seconds`` — the timeout is the crash
        detector, and expiring a boot-fresh heartbeat would fence a lease a
        live worker may still hold, so a dead process's in-flight row
        settles after that window by design. The boot sync complements this
        by never minting a fresh job over a row a non-terminal job already
        covers. A reclaimed job's files row is reset to
        ``pending``/``queued`` (or failed at the attempts cap) right here,
        which is what removes the boot-recovery dependence C05 exploited
        once the reclaim window elapses.
        """
        await self._jobs_barrier.wait()
        interval = max(5.0, float(settings.jobs_heartbeat_interval_seconds))
        while True:
            if self.shutdown_event.is_set():
                break
            try:
                await self._janitor_sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — janitor must never kill the loop
                logger.exception("Ingestion lease janitor sweep failed")
            await asyncio.sleep(interval)

    async def _janitor_sweep_once(self) -> None:
        """One janitor pass: reclaim expired leases, then re-sync files rows.

        Stage 2-3 extension (issue #559): the same pass also reclaims the
        wiki/KMS/reindex queues whose lease switch is on — their rows ARE the
        ``jobs`` rows, so no secondary resync is needed beyond the ingestion
        files-row bookkeeping below.
        """
        if self.processor is None or self.processor.pool is None:
            return

        if getattr(self, "_ingest_lease_enabled", False):
            await self._janitor_sweep_ingestion()
        await self._janitor_reclaim_compile_queues()

    async def _janitor_sweep_ingestion(self) -> None:
        """One ingestion janitor pass: reclaim expired leases, then re-sync
        files rows.

        Stage 2-3 extension (issue #559): the same pass also reclaims the
        wiki/KMS/reindex queues whose lease switch is on — their rows ARE the
        ``jobs`` rows, so no secondary resync is needed beyond the ingestion
        files-row bookkeeping below.

        Issue #702 (P02-SK2-07 + P02-SK2-08): the reclaim and the files-row
        resync now share ONE ``BEGIN IMMEDIATE`` transaction (``JobLease``'s
        write wrapper detects the caller-owned transaction and does not
        commit), so no crash window can separate a terminal cap settlement
        from its files-row update; and the cap resync acts only on jobs
        NEWLY capped by this sweep (a job-id diff against the pre-sweep
        set), never on historical capped jobs sharing a file_id.
        """

        def sweep() -> tuple[int, int, int]:
            with self.processor.pool.connection() as conn:
                ensure_jobs_schema(conn)
                owned = not conn.in_transaction
                if owned:
                    conn.execute("BEGIN IMMEDIATE")
                try:
                    # Terminal-at-cap is keyed on attempts >= jobs_max_attempts
                    # regardless of error text (PR #858 feedback round:
                    # PRR-001 / out-of-band F-002 — the literal marker is
                    # only written when the row's error column was empty,
                    # so an error-keyed scan missed the common
                    # requeue-then-crash shape).
                    pre_capped = {
                        int(r[0])
                        for r in conn.execute(
                            "SELECT id FROM jobs WHERE queue = ? "
                            "AND status = 'failed' "
                            "AND attempts >= ?",
                            (INGESTION_QUEUE, settings.jobs_max_attempts),
                        ).fetchall()
                    }
                    lease = self._make_ingest_lease(conn)
                    settled = lease.reclaim_expired(queue=INGESTION_QUEUE)
                    requeued = 0
                    cap_failed = 0
                    if settled:
                        # Reclaimed-to-pending jobs whose files row is stuck
                        # in 'processing': reset it so the worker's next
                        # attempt starts from the same visible state the
                        # route created (idempotent heal, not cap-scoped).
                        reset_cursor = conn.execute(
                            """
                            UPDATE files SET status = 'pending', phase = 'queued',
                                error_message = NULL
                            WHERE status = 'processing'
                              AND NOT EXISTS (
                                SELECT 1
                                FROM vector_generation_cleanup_pending AS cleanup
                                WHERE cleanup.file_id = files.id
                                  AND cleanup.vector_ingest_token = files.vector_ingest_token
                                  AND cleanup.ready_to_finalize = 1
                              )
                              AND id IN (
                                SELECT CAST(json_extract(
                                    CASE WHEN json_valid(payload_json) THEN payload_json END, '$.file_id'
                                ) AS INTEGER)
                                FROM jobs
                                WHERE queue = ? AND status = 'pending'
                                  AND json_extract(
                                      CASE WHEN json_valid(payload_json) THEN payload_json END, '$.file_id'
                                  ) IS NOT NULL
                                )
                            """,
                            (INGESTION_QUEUE,),
                        )
                        requeued = reset_cursor.rowcount
                        post_capped = {
                            int(r[0])
                            for r in conn.execute(
                                "SELECT id FROM jobs WHERE queue = ? "
                                "AND status = 'failed' "
                                "AND attempts >= ?",
                                (INGESTION_QUEUE, settings.jobs_max_attempts),
                            ).fetchall()
                        }
                        newly_capped = [
                            jid for jid in sorted(post_capped) if jid not in pre_capped
                        ]
                        # Jobs the janitor settled terminally at the attempts
                        # cap IN THIS SWEEP: fail their files rows too (only
                        # cap failures need this — worker-driven failures
                        # already wrote the files row).
                        cap_fids: list[int] = []
                        if newly_capped:
                            # Settle the same user attempts with the lease and
                            # file rows, before a later retry can obscure them.
                            has_attempts = conn.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_ingest_attempts'"
                            ).fetchone()
                            if has_attempts:
                                conn.execute(
                                    "UPDATE file_ingest_attempts SET settled_status = 'error' "
                                    "WHERE job_id IN (SELECT value FROM json_each(?)) AND settled_status IS NULL",
                                    (json.dumps(newly_capped),),
                                )
                            placeholders = ",".join("?" * len(newly_capped))
                            cap_rows = conn.execute(
                                f"""
                                SELECT CAST(json_extract(
                                    CASE WHEN json_valid(payload_json) THEN payload_json END, '$.file_id'
                                ) AS INTEGER)
                                    AS fid
                                FROM jobs
                                WHERE id IN ({placeholders})
                                  AND json_extract(
                                      CASE WHEN json_valid(payload_json) THEN payload_json END, '$.file_id'
                                  ) IS NOT NULL
                                """,  # nosec B608 - placeholders are bound params
                                newly_capped,
                            ).fetchall()
                            cap_fids = [
                                int(row["fid"])
                                for row in cap_rows
                                if row["fid"] is not None
                            ]
                        if cap_fids:
                            cap_cursor = conn.executemany(
                                "UPDATE files SET status = 'error', phase = 'error', "
                                "error_message = 'lease_attempt_cap_exceeded', "
                                "phase_message = 'lease_attempt_cap_exceeded' "
                                "WHERE id = ? AND status IN ('processing', 'pending') "
                                "AND NOT EXISTS (SELECT 1 FROM vector_generation_cleanup_pending AS cleanup "
                                "WHERE cleanup.file_id = files.id "
                                "AND cleanup.vector_ingest_token = files.vector_ingest_token "
                                "AND cleanup.ready_to_finalize = 1)",
                                [(fid,) for fid in cap_fids],
                            )
                            cap_failed = cap_cursor.rowcount
                    if owned:
                        conn.commit()
                except BaseException:
                    if owned:
                        conn.rollback()
                    raise
                return settled, requeued, cap_failed

        settled, requeued, cap_failed = await asyncio.to_thread(sweep)
        if settled:
            logger.info("Ingestion janitor: reclaimed %d expired lease(s)", settled)
        if requeued:
            logger.info(
                "Ingestion janitor: reset %d processing files row(s) for requeued jobs",
                requeued,
            )
        if cap_failed:
            logger.warning(
                "Ingestion janitor: failed %d files row(s) at the attempt cap",
                cap_failed,
            )

    def _make_ingest_lease(self, conn):
        """Build the ingestion JobLease on ``conn``, ensuring the schema.

        ``ensure_jobs_schema`` is idempotent IF-NOT-EXISTS DDL, so lease paths
        work against any database — including the minimal temp DBs some tests
        construct without running the full migration set.
        """
        ensure_jobs_schema(conn)
        return JobLease(
            conn,
            reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
            max_attempts=settings.jobs_max_attempts,
        )

    async def _claim_next_ingest_job(self, worker_id: str):
        """Claim one ingestion job row off the lease (off the event loop)."""
        if self.processor is None or self.processor.pool is None:
            return None

        def _claim():
            with self.processor.pool.connection() as conn:
                lease = self._make_ingest_lease(conn)
                return lease.claim(INGESTION_QUEUE, worker_id)

        try:
            return await asyncio.to_thread(_claim)
        except Exception:  # noqa: BLE001 — a failed claim is retried next poll
            logger.exception("Ingestion job claim failed")
            return None

    # ------------------------------------------------------------------
    # Stages 2-3: wiki/KMS/reindex queues on the shared lease (issue #559)
    # ------------------------------------------------------------------

    async def _janitor_reclaim_compile_queues(self) -> None:
        """Reclaim expired wiki/KMS/reindex leases whose switch is on.

        These queues have no secondary side table to resync — the jobs row IS
        the durable record — so a reclaim alone re-queues (or caps) the work.
        """
        queues = [
            queue
            for queue in ("wiki", "kms", "reindex")
            if self._queue_lease_enabled(queue)
        ]
        if not queues:
            return

        def run_reclaim() -> dict[str, int]:
            settled: dict[str, int] = {}
            with self.processor.pool.connection() as conn:
                ensure_jobs_schema(conn)
                lease = JobLease(
                    conn,
                    reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
                    max_attempts=settings.jobs_max_attempts,
                    # Issue #1010: the janitor is the stall BACKSTOP — its
                    # reclaims also release live-but-stalled rows whose
                    # progress watermark went stale while the heartbeat
                    # stayed fresh.
                    stall_timeout_seconds=self._reindex_stall_budget(),
                )
                for queue in queues:
                    settled[queue] = lease.reclaim_expired(queue=queue)
            return settled

        settled = await asyncio.to_thread(run_reclaim)
        for queue, count in settled.items():
            if count:
                logger.info(
                    "Lease janitor: reclaimed %d expired %s lease(s)",
                    count,
                    queue,
                )

    async def _claim_next_reindex_job(self, worker_id: str):
        """Claim one reindex job row off the shared lease (issue #559 stage 3).

        Barrier-gated like the ingestion claim: no row is served before the
        boot migration has copied the legacy ``document_reindex_jobs`` rows.
        """
        if self.processor is None or self.processor.pool is None:
            return None
        barrier = getattr(self, "_jobs_barrier", None)
        if barrier is not None and not barrier.is_set():
            await barrier.wait()

        def _claim():
            with self.processor.pool.connection() as conn:
                ensure_jobs_schema(conn)
                lease = JobLease(
                    conn,
                    reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
                    max_attempts=settings.jobs_max_attempts,
                )
                return lease.claim("reindex", worker_id)

        try:
            return await asyncio.to_thread(_claim)
        except Exception:  # noqa: BLE001 — a failed claim is retried next poll
            logger.exception("Reindex job claim failed")
            return None

    # Heartbeat renewal reuses the stage-1 per-job ``_heartbeat_loop`` —
    # wiki/KMS/reindex rows live on the same ``jobs`` table with the same
    # settings, so the ingestion renewal task serves them unchanged.

    async def _settle_ingest_job(
        self,
        job_id: int,
        worker_id: str,
        outcome: str,
        error: Optional[str] = None,
        delay: Optional[float] = None,
        lease_generation: Optional[int] = None,
        result: Optional[dict[str, Any]] = None,
    ) -> bool | str:
        """Settle a claimed ingestion job (complete/requeue/fail/release)."""

        def _settle() -> bool | str:
            with self.processor.pool.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    generation_row = conn.execute(
                        "SELECT lease_generation FROM jobs WHERE id = ?",
                        (job_id,),
                    ).fetchone()
                    if generation_row is None:
                        conn.rollback()
                        return False
                    current_generation = int(generation_row[0])
                    if (
                        lease_generation is not None
                        and current_generation != lease_generation
                    ):
                        conn.rollback()
                        return _OWNERSHIP_LOST
                    lease = self._make_ingest_lease(conn)
                    if outcome == "complete":
                        settled = bool(
                            lease.complete(
                                job_id,
                                worker_id,
                                result,
                                lease_generation=lease_generation,
                            )
                        )
                    elif outcome == "cancel":
                        settled = bool(
                            lease.cancel(
                                job_id,
                                worker_id,
                                (error or "cancelled")[:500],
                                lease_generation=lease_generation,
                            )
                        )
                    elif outcome == "fail":
                        settled = bool(
                            lease.fail(
                                job_id,
                                worker_id,
                                (error or "failed")[:500],
                                lease_generation=lease_generation,
                            )
                        )
                    elif outcome == "release":
                        settled = bool(
                            lease.release(
                                job_id,
                                worker_id,
                                lease_generation=lease_generation,
                            )
                        )
                    else:
                        settled = bool(
                            lease.requeue(
                                job_id,
                                worker_id,
                                delay_seconds=delay,
                                error=error,
                                lease_generation=lease_generation,
                            )
                        )
                    if settled is False and lease_generation is not None:
                        conn.rollback()
                        return _OWNERSHIP_LOST
                    cleanup_handoff = bool(
                        result and result.get("disposition") == "cleanup_pending"
                    )
                    if (
                        settled
                        and outcome in ("complete", "cancel", "fail")
                        and not cleanup_handoff
                    ):
                        has_attempts = conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_ingest_attempts'"
                        ).fetchone()
                        if has_attempts:
                            status = {"complete": "indexed", "cancel": "cancelled", "fail": "error"}[outcome]
                            conn.execute(
                                "UPDATE file_ingest_attempts SET settled_status = CASE "
                                "WHEN ? = 'indexed' THEN (SELECT CASE WHEN status IN "
                                "('indexed', 'partial') THEN status ELSE NULL END FROM files "
                                "WHERE id = file_ingest_attempts.file_id AND vault_id = "
                                "file_ingest_attempts.vault_id) ELSE ? END "
                                "WHERE job_id = ? AND settled_status IS NULL",
                                (status, status, job_id),
                            )
                    conn.commit()
                    return settled
                except BaseException:
                    conn.rollback()
                    raise
        try:
            settled = await asyncio.to_thread(_settle)
        except Exception:  # noqa: BLE001 — settlement failures are janitor food
            logger.exception(
                "Failed to settle ingestion job id=%s (%s)", job_id, outcome
            )
            return False
        if settled is _OWNERSHIP_LOST:
            logger.debug(
                "Ingestion job id=%s settlement (%s) lost ownership; "
                "successor owns the row",
                job_id,
                outcome,
            )
        elif not settled:
            # Fenced off: the lease was reclaimed mid-run. The new claimant (or
            # the janitor) owns the row now; this worker's result is void.
            logger.warning(
                "Ingestion job id=%s settlement (%s) fenced off — lease lost",
                job_id,
                outcome,
            )
        return settled

    async def _heartbeat_loop(self, job_id: int, worker_id: str) -> None:
        """Renew one job's lease every heartbeat interval until it settles.

        Exits silently when the lease is lost (janitor reclaimed it) — the
        worker's own settlement write will be fenced off in that case.
        """
        interval = max(1.0, float(settings.jobs_heartbeat_interval_seconds))

        def _renew() -> bool:
            with self.processor.pool.connection() as conn:
                lease = self._make_ingest_lease(conn)
                return bool(lease.heartbeat(job_id, worker_id))

        while True:
            await asyncio.sleep(interval)
            if self.shutdown_event.is_set():
                return
            try:
                renewed = await asyncio.to_thread(_renew)
            except Exception:  # noqa: BLE001 — a dropped beat is recoverable
                logger.debug(
                    "Heartbeat for ingestion job id=%s failed",
                    job_id,
                    exc_info=True,
                )
                continue
            if not renewed:
                return

    async def _process_ingest_job_row(self, job, worker_id: str) -> None:
        """Process one DB-claimed ingestion job end to end (issue #559).

        Rebuilds the TaskItem from the row payload, renews the lease heartbeat
        while the job runs, then settles the row: complete on success,
        requeue-with-backoff on retryable failure, terminal fail at the
        attempts cap, and release on shutdown.
        """
        job_id = int(job["id"])
        payload = _load_job_payload(job["payload_json"])
        if payload is None:
            await self._settle_ingest_job(
                job_id,
                worker_id,
                "fail",
                _MALFORMED_JOB_PAYLOAD,
                lease_generation=_job_lease_generation(job),
            )
            # A corrupt recovery payload still holds its reservation; release
            # it without trusting the payload (the unowned test protects a
            # successor's reservation).
            corrupt_file_id = _recover_file_id_from_raw_payload(
                job["payload_json"]
            )
            if corrupt_file_id is not None:
                await self._release_recovery_file_if_unowned(corrupt_file_id)
            return
        attempt = int(job["attempts"] or 1)
        lease_generation = _job_lease_generation(job)

        def settle_cleanup_handoff(conn: sqlite3.Connection, file_id: int) -> bool:
            return self._make_ingest_lease(conn).complete(
                job_id, worker_id, {"disposition": "cleanup_pending", "file_id": file_id},
                lease_generation=lease_generation,
            )

        task = TaskItem(
            file_path=payload.get("file_path") or "",
            vault_id=int(payload.get("vault_id") or 0),
            attempt=attempt,
            source=payload.get("source") or "upload",
            email_subject=payload.get("email_subject"),
            email_sender=payload.get("email_sender"),
            file_id=payload.get("file_id"),
            file_hash=payload.get("file_hash"),
            recovery_claim=payload.get("recovery_claim") is True,
            job_id=job_id,
            worker_id=worker_id,
            settle_cleanup_handoff=settle_cleanup_handoff,
        )
        lease_holder_key = (job_id, lease_generation)
        task.retry_scheduled = False
        if task.file_id is None:
            task.lease = self._durable_scan_holders.get(lease_holder_key)
            if task.lease is None:
                task.lease = _IngestLeaseHolder(self)
                self._durable_scan_holders[lease_holder_key] = task.lease
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(job_id, worker_id),
            name=f"ingest-heartbeat-{job_id}",
        )
        outcome_error: Optional[str] = None
        outcome_exc: Optional[BaseException] = None
        processing_result: Optional[GenerationCleanupPending] = None
        keep_holder_for_retry = False
        try:
            try:
                async with get_admission_controller().admit(
                    AdmissionClass.BACKGROUND, foreground=False
                ):
                    # The RAISING core, not _process_task: the lease
                    # transport owns retry/settlement for its durable row.
                    processing_result = await self._run_task_processing(task)
            except AdmissionRejected as exc:
                outcome_error = f"admission rejected: {exc.reason}"
            except IngestCancelledError as exc:
                # issue #783: terminal cancellation — unwind the generation,
                # settle the durable row as cancelled, never requeue. The
                # exception carries the scan-path row id (task.file_id is
                # None there). If the fenced settle loses the job generation,
                # re-arm cancel so a janitor-reclaimed successor cannot
                # resurrect a cancellation already returned as HTTP 200
                # (PRR-017).
                cancel_file_id = task.file_id
                if cancel_file_id is None:
                    cancel_file_id = exc.file_id
                if cancel_file_id is not None:
                    await self.processor.rollback_cancelled_ingest(cancel_file_id)
                settled = await self._settle_ingest_job(
                    job_id,
                    worker_id,
                    "cancel",
                    lease_generation=lease_generation,
                )
                if settled is _OWNERSHIP_LOST:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    if cancel_file_id is not None:
                        self.processor.request_cancel(cancel_file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                if not settled:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    if cancel_file_id is not None:
                        self.processor.request_cancel(cancel_file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                if task.recovery_claim and task.file_id is not None:
                    await self._release_recovery_file_if_unowned(task.file_id)
                await self._release_durable_scan_holder(lease_holder_key, task)
                outcome_error = None
                outcome_exc = None
                return
            except Exception as exc:  # noqa: BLE001 — outcome drives settle
                # Issue #957: jobs.error gets the #562 stable code, not the
                # raw str(exc) — the requeue and attempt-cap compositions
                # below inherit the redacted value (raw text stays in the
                # logger.exception above and files.error_message handling).
                outcome_error = redact_ingest_error(exc)
                # Retained so the terminal branch hands the exception object
                # (redacted at the persist boundary) to the permanent-failure
                # path instead of its raw str(): the jobs-table error field is
                # a server-side sink, files.error_message is user-facing
                # (issue #562).
                outcome_exc = exc

            if outcome_error is None:
                if (
                    isinstance(processing_result, GenerationCleanupPending)
                    and processing_result.job_completed
                ):
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                result_json = None
                if isinstance(processing_result, GenerationCleanupPending):
                    result_json = {
                        "disposition": "cleanup_pending",
                        "file_id": processing_result.file_id,
                    }
                settled = await self._settle_ingest_job(
                    job_id,
                    worker_id,
                    "complete",
                    lease_generation=lease_generation,
                    result=result_json,
                )
                if settled is _OWNERSHIP_LOST:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                if not settled:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                if task.recovery_claim and task.file_id is not None:
                    await self._release_recovery_file_if_unowned(task.file_id)
                await self._release_durable_scan_holder(lease_holder_key, task)
                return
            max_attempts = int(
                getattr(settings, "jobs_max_attempts", 0) or self.max_retries
            )
            # Shutdown-window failures settle exactly like any other failure
            # (PR #858 feedback round, out-of-band F-004): below the cap the
            # row requeues with its attempt ledger KEPT — the attempt did
            # real work, so the graceful-release refund must not credit it
            # back — and at the cap it fails terminally. (The pre-feedback
            # code settled shutdown failures as `release`, whose refund
            # handed the consumed attempt back.)
            delay = self.retry_delay * (2 ** min(task.attempt - 1, 6))
            if isinstance(outcome_exc, (ParseDeadlineError, ParseInFlightError)):
                # The abandoned parse worker still holds the file's
                # parse slot for at least the timeout window; retrying
                # sooner is guaranteed to be refused (issue #703).
                delay = max(delay, settings.document_parse_timeout)
            contention_retryable = (
                outcome_exc is not None
                and classify_ingest_error(outcome_exc)
                == INGEST_ERROR_VECTOR_STORE_LOCK_TIMEOUT
            )
            if contention_retryable:
                # Issue #1011: maintenance (or peer-write) contention on the
                # store write lock is never terminal while this worker
                # lives — a routine index build must not burn the attempt
                # cap. Backoff is exponent-safe, floored at the lock window
                # (each retry is a bounded lock wait) and capped at
                # max(60s, lock window) so the cap can never undercut the
                # floor.
                lock_window = float(settings.write_lock_timeout_seconds)
                delay = min(delay, max(60.0, lock_window))
                delay = max(delay, lock_window)
            if (
                outcome_exc is not None
                and classify_ingest_error(outcome_exc)
                in (
                    INGEST_ERROR_DIMENSION_CHANGED,
                    INGEST_ERROR_DUPLICATE_FILE,
                )
            ):
                # Issue #820: a dimension refusal is deterministic — the live
                # index dimension cannot change back between attempts — so
                # the lease transport settles 'failed' on the FIRST attempt
                # (unprefixed: the cap was never reached) and writes the same
                # terminal file-row state the cap path uses. Issue #1112:
                # DUPLICATE_FILE joins the deterministic set — another
                # indexed/partial row owning the hash cannot un-own it
                # between attempts. Only these two; contention keeps its
                # #1011 predicate and
                # every other class keeps the ladder. The files-row mark is
                # gated on the fenced settle having landed: a lease lost
                # mid-run means the successor/janitor owns the row (the
                # cancel arm above models the same check).
                settled = await self._settle_ingest_job(
                    job_id,
                    worker_id,
                    "fail",
                    error=outcome_error,
                    lease_generation=lease_generation,
                )
                if settled is _OWNERSHIP_LOST:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                if settled:
                    self._mark_task_permanently_failed(task, outcome_exc)
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                else:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    logger.warning(
                        "Lease ingest job %d %s settle fenced off — lease "
                        "lost; not marking the files row (successor owns "
                        "it)",
                        job_id,
                        classify_ingest_error(outcome_exc)
                        if outcome_exc is not None
                        else "deterministic-refusal",
                    )
                return
            if task.attempt < max_attempts or contention_retryable:
                requeued = await self._settle_ingest_job(
                    job_id,
                    worker_id,
                    "requeue",
                    error=outcome_error,
                    delay=delay,
                    lease_generation=lease_generation,
                )
                if requeued is _OWNERSHIP_LOST:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                if requeued is True:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    keep_holder_for_retry = True
                    await self._release_durable_scan_holder(
                        lease_holder_key, task, keep_for_retry=True
                    )
                else:
                    # Fenced off (or the janitor capped the row first): the
                    # row is no longer ours. Release the recovery reservation
                    # only when no pending/running owner remains — the same
                    # ownership test the other settle arms use.
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
            else:
                # Terminal at the durable attempt cap: carry the plan's
                # operator-visible literal (issue #559 R2-2), preserving the
                # last processing error as the detail. Same fence gate as
                # the dimension arm: no files-row write from a worker that
                # lost the lease.
                settled = await self._settle_ingest_job(
                    job_id,
                    worker_id,
                    "fail",
                    error=f"attempt_cap_exceeded: {outcome_error}"[:500],
                    lease_generation=lease_generation,
                )
                if settled is _OWNERSHIP_LOST:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    return
                if settled:
                    self._mark_task_permanently_failed(
                        task, outcome_exc if outcome_exc is not None else outcome_error
                    )
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                else:
                    if task.recovery_claim and task.file_id is not None:
                        await self._release_recovery_file_if_unowned(task.file_id)
                    await self._release_durable_scan_holder(lease_holder_key, task)
                    logger.warning(
                        "Lease ingest job %d cap-failure settle fenced "
                        "off — lease lost; not marking the files row "
                        "(successor owns it)",
                        job_id,
                    )
        finally:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
            if not keep_holder_for_retry:
                await self._release_durable_scan_holder(lease_holder_key, task)
            else:
                await self._release_terminal_durable_scan_holders()

    async def _wait_ingest_jobs_settled(self) -> None:
        """Poll until no ingestion job is pending or running (graceful stop)."""

        def _count() -> int:
            with self.processor.pool.connection() as conn:
                ensure_jobs_schema(conn)
                # Deferred (run_after in the future) rows are NOT outstanding
                # work: no worker can claim them yet and no worker holds them,
                # so waiting for them would burn the whole shutdown timeout.
                # They survive as pending and resume on the next boot.
                row = conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE queue = ? "
                    "AND status IN ('pending', 'running') "
                    "AND (status = 'running' OR run_after IS NULL "
                    "OR run_after <= CURRENT_TIMESTAMP)",
                    (INGESTION_QUEUE,),
                ).fetchone()
                return int(row[0])

        while True:
            outstanding = await asyncio.to_thread(_count)
            if outstanding == 0:
                return
            await asyncio.sleep(0.2)

    def _release_all_ingest_leases(self) -> int:
        """Give back every still-running ingestion lease (shutdown path).

        The claim-consumed attempt is refunded (issue #702 / P02-SK2-11): a
        graceful stop is not a failure and must not burn durable retry
        budget — mirrors ``JobLease.release``.
        """
        if self.processor is None or self.processor.pool is None:
            return 0
        with self.processor.pool.connection() as conn:
            ensure_jobs_schema(conn)
            cursor = conn.execute(
                "UPDATE jobs SET status = 'pending', worker_id = NULL, "
                "lease_generation = lease_generation + 1, "
                "attempts = MAX(attempts - 1, 0), heartbeat_at = NULL "
                "WHERE queue = ? AND status = 'running'",
                (INGESTION_QUEUE,),
            )
            conn.commit()
            return cursor.rowcount

    def _release_reindex_leases(self) -> int:
        """Give back every still-running reindex lease (shutdown path).

        Mirrors the ingestion release (issue #559 stage 3): a graceful stop
        never leaves a lease waiting out the reclaim timeout on next boot.
        The claim-consumed attempt is refunded like the ingestion release
        (issue #702 / P02-SK2-11).
        """
        if self.processor is None or self.processor.pool is None:
            return 0
        with self.processor.pool.connection() as conn:
            ensure_jobs_schema(conn)
            cursor = conn.execute(
                "UPDATE jobs SET status = 'pending', worker_id = NULL, "
                "lease_generation = lease_generation + 1, "
                "attempts = MAX(attempts - 1, 0), heartbeat_at = NULL "
                "WHERE queue = 'reindex' AND status = 'running'",
            )
            conn.commit()
            return cursor.rowcount

    def _ensure_retry_scheduler(self) -> None:
        """Start the retry-scheduler task if it is not already running."""
        if self.shutdown_event.is_set():
            return
        task = self._retry_scheduler_task
        if task is not None and not task.done():
            return
        self._retry_scheduler_task = asyncio.create_task(
            self._retry_scheduler_loop(), name="retry-scheduler"
        )

    def _schedule_retry(
        self, *, queue: "asyncio.Queue", item: object, delay: float
    ) -> bool:
        """Park a deferred retry with the scheduler instead of blocking the worker.

        Non-blocking: when the bounded retry backlog is full the ticket is
        refused (returns False) so the caller escalates to its existing
        permanent-error path — bounded resources are preserved (issue #513
        W11 / C7 / C31).
        """
        if self.shutdown_event.is_set():
            return False
        try:
            self._retry_backlog.put_nowait(
                _RetryTicket(
                    due_at=asyncio.get_running_loop().time() + max(0.0, delay),
                    queue=queue,
                    item=item,
                )
            )
        except asyncio.QueueFull:
            return False
        self._ensure_retry_scheduler()
        return True

    def _parked_retry_file_ids(self, ticket: "_RetryTicket") -> list[int]:
        """File ids an abandoned INGESTION retry ticket must leave recoverable.

        Issue #702 / P02-SK2-12: only ingestion TaskItem tickets carry the
        files-row status contract; enrichment tickets keep their own
        enrichment-scoped contract and are left untouched.
        """
        item = getattr(ticket, "item", None)
        if getattr(ticket, "queue", None) is self.queue and isinstance(item, TaskItem):
            if item.lease is not None and item.lease.file_id is not None:
                return [item.lease.file_id]
            if item.file_id is not None:
                return [item.file_id]
        return []

    async def _reset_parked_retry_files(self, file_ids: list[int]) -> int | None:
        """Return the number of committed resets, or None without a pool.

        The guarded update leaves already settled rows alone. Startup
        recovery re-enqueues the rows reset here.
        """
        pool = self.processor.pool if self.processor is not None else None
        if pool is None:
            return None
        if not file_ids:
            return 0

        def _reset() -> int:
            with pool.connection() as conn:
                cursor = conn.executemany(
                    "UPDATE files SET status = 'pending', phase = 'queued', "
                    "error_message = NULL WHERE id = ? AND status = 'processing'",
                    [(file_id,) for file_id in file_ids],
                )
                conn.commit()
                return cursor.rowcount

        return await asyncio.to_thread(_reset)

    async def _reset_parked_retry_ticket(
        self, ticket: "_RetryTicket", *, reset_files: bool = True
    ) -> int | None:
        """Release one abandoned ticket and report its confirmed file resets."""
        file_ids = self._parked_retry_file_ids(ticket)
        item = getattr(ticket, "item", None)
        if (
            getattr(ticket, "queue", None) is self.queue
            and isinstance(item, TaskItem)
            and item.lease is not None
        ):
            holder = item.lease
            await holder.release_if_settled()
            for holder_key, stored in tuple(self._durable_scan_holders.items()):
                if stored is holder:
                    self._durable_scan_holders.pop(holder_key, None)
        if not reset_files or not file_ids:
            return 0
        try:
            return await self._reset_parked_retry_files(file_ids)
        except Exception:  # noqa: BLE001 — abandonment must still proceed
            logger.warning(
                "Could not reset parked-retry file(s) %s; startup "
                "recovery remains the backstop",
                file_ids,
                exc_info=True,
            )
            return None

    async def _retry_scheduler_loop(self) -> None:
        """Deliver deferred retry tickets into their work queues at due time.

        The scheduler is a PRODUCER: ``await queue.put(...)`` may block on a
        full bounded queue without deadlocking, because the worker consumers
        keep draining. On shutdown, pending tickets are discarded (never
        delivered, never hung on) — and an abandoned INGESTION ticket resets
        its files row so the work stays recoverable (issue #702 /
        P02-SK2-12: a parked ticket held in this loop's delay sleep dies
        with the cancellation, so the reset happens here, not only in
        ``stop()``'s backlog drain).
        """
        while True:
            if self.shutdown_event.is_set() and self._retry_backlog.empty():
                break
            try:
                ticket = await asyncio.wait_for(self._retry_backlog.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            try:
                delay = ticket.due_at - asyncio.get_running_loop().time()
                if delay > 0:
                    await asyncio.sleep(delay)
                if self.shutdown_event.is_set():
                    reset = await self._reset_parked_retry_ticket(ticket)
                    if reset is None:
                        logger.warning(
                            "Discarding pending retry during shutdown (queue=%s, "
                            "parked file reset unconfirmed)",
                            type(ticket.queue).__name__,
                        )
                    else:
                        logger.warning(
                            "Discarding pending retry during shutdown (queue=%s, "
                            "%d file(s) reset to 'pending')",
                            type(ticket.queue).__name__,
                            reset,
                        )
                    continue
                # Producer-side blocking put is safe here (see docstring).
                await ticket.queue.put(ticket.item)
            except asyncio.CancelledError:
                # stop() tears the scheduler down mid-delay with the ticket
                # already off the backlog (its sleep was cancelled): the
                # parked work is being abandoned — make it recoverable
                # before propagating the cancellation. Only during shutdown;
                # any other canceller keeps the original semantics.
                if self.shutdown_event.is_set():
                    try:
                        await self._reset_parked_retry_ticket(ticket)
                    except Exception:  # noqa: BLE001 — cancellation proceeds
                        logger.warning(
                            "Parked-retry reset failed during scheduler shutdown",
                            exc_info=True,
                        )
                raise
            except Exception:  # noqa: BLE001 — one bad ticket must not kill the loop
                logger.exception("Retry scheduler failed to deliver a ticket")
            finally:
                self._retry_backlog.task_done()

    async def _vector_delete_sweep_loop(self, interval_seconds: float = 3600.0) -> None:
        """Hourly retry loop for pending vector deletes (startup pass runs first)."""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.retry_pending_vector_deletes()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — sweep must never kill the loop
                logger.exception("Periodic vector-delete sweep failed")

    async def sweep_pending_artifact_deletes(self) -> None:
        """Best-effort confined deletion of every pending binary-asset tombstone.

        Called at startup and hourly (issue #460) so a crash after a DB commit
        cannot leak asset bytes permanently. Best-effort: skipped when no pool.
        """
        if self.processor is None or self.processor.pool is None:
            return
        try:
            from .artifact_store import sweep_pending_asset_deletes

            def run_sweep() -> tuple[int, int]:
                def invoke(conn) -> tuple[int, int]:
                    try:
                        return sweep_pending_asset_deletes(conn)
                    except StopIteration as exc:
                        # ``asyncio.Future`` cannot transport StopIteration
                        # from an executor; normalize it so the outer
                        # best-effort guard can log and continue. Narrow test
                        # seams and unusual cursor adapters can raise it.
                        raise RuntimeError(
                            "Artifact cleanup sweep stopped unexpectedly"
                        ) from exc

                # Cancelling ``to_thread`` cannot stop the underlying
                # synchronous sweep.  A standalone SQLite connection keeps a
                # worker that outlives a cancelled startup task independent of
                # the application pool, which may be closed immediately during
                # lifespan shutdown. Narrow test doubles without ``sqlite_path``
                # retain the pooled connection seam.
                sqlite_path = getattr(self.processor.pool, "sqlite_path", None)
                if sqlite_path is not None:
                    from ..models.database import get_db_connection

                    conn = get_db_connection(str(sqlite_path))
                    try:
                        return invoke(conn)
                    finally:
                        conn.close()

                with self.processor.pool.connection() as conn:
                    return invoke(conn)

            sweep_task = asyncio.create_task(
                asyncio.to_thread(run_sweep), name="artifact-delete-sweep-worker"
            )
            self._artifact_sweep_tasks.add(sweep_task)
            sweep_task.add_done_callback(self._artifact_sweep_tasks.discard)
            removed, remaining = await asyncio.shield(sweep_task)
            if remaining:
                logger.warning(
                    "Artifact cleanup: %d removed, %d pending (will retry)",
                    removed,
                    remaining,
                )
            elif removed:
                logger.info("Artifact cleanup: removed %d orphaned asset(s)", removed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Artifact cleanup sweep failed: %s", exc)

    async def _artifact_delete_sweep_loop(
        self, interval_seconds: float = 3600.0
    ) -> None:
        """Hourly retry loop for pending binary-asset deletes."""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.sweep_pending_artifact_deletes()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — sweep must never kill the loop
                logger.exception("Periodic artifact-delete sweep failed")

    def _acquire_file_lease(self, file_id: int) -> None:
        """Register one holder while ``_active_file_ids_lock`` is held."""
        count = self._active_file_ids_refs.get(file_id, 0) + 1
        self._active_file_ids_refs[file_id] = count
        self._active_file_ids.add(file_id)

    def _release_file_lease(self, file_id: Optional[int]) -> None:
        """Release one holder while ``_active_file_ids_lock`` is held."""
        if file_id is None:
            return
        count = self._active_file_ids_refs.get(file_id, 0)
        if count <= 1:
            self._active_file_ids_refs.pop(file_id, None)
            self._active_file_ids.discard(file_id)
        else:
            self._active_file_ids_refs[file_id] = count - 1

    async def _claim_recovery_file(self, file_id: int) -> bool:
        """Reserve a row for recovery across the SELECT -> action window."""
        async with self._active_file_ids_lock:
            if (
                file_id in self._active_file_ids
                or file_id in self._queued_file_ids
                or file_id in self._recovery_file_ids
            ):
                return False
            self._recovery_file_ids.add(file_id)
            return True

    async def _release_recovery_file(self, file_id: int) -> None:
        """Release a recovery reservation unconditionally (base behaviour).

        Used by the recovery sweep and the other pre-existing callers that
        hold the claim themselves and simply drop it. The durable worker uses
        ``_release_recovery_file_if_unowned`` so it never drops a successor's
        reservation.
        """
        async with self._active_file_ids_lock:
            self._recovery_file_ids.discard(file_id)

    async def _release_recovery_file_if_unowned(self, file_id: int) -> None:
        """Release a reservation only when no queued or durable owner remains.

        The ``status IN ('pending', 'running')`` filter is the ownership test:
        a job this worker already settled to a terminal status is not an owner,
        while a pending or running row for the same file is — including the row
        being settled when a janitor reclaim flipped it back to pending on the
        same id. Excluding the settling row by id would hide that live owner.
        """
        durable_owner = False
        if self.processor is not None and self.processor.pool is not None:
            def has_durable_owner() -> bool:
                with self.processor.pool.connection() as conn:
                    rows = conn.execute(
                        "SELECT payload_json FROM jobs WHERE queue = ? "
                        "AND status IN ('pending', 'running') AND json_valid(payload_json) "
                        "AND CAST(json_extract(CASE WHEN json_valid(payload_json) "
                        "THEN payload_json END, '$.file_id') AS INTEGER) = ?",
                        (INGESTION_QUEUE, file_id),
                    ).fetchall()
                    return any(
                        (_load_job_payload(row["payload_json"]) or {}).get(
                            "recovery_claim"
                        ) is True
                        for row in rows
                    )

            durable_owner = await asyncio.to_thread(has_durable_owner)
        async with self._active_file_ids_lock:
            if (
                durable_owner
                or file_id in self._active_file_ids
                or file_id in self._queued_file_ids
            ):
                return
            self._recovery_file_ids.discard(file_id)

    async def _release_durable_scan_holder(
        self,
        holder_key: tuple[int, int],
        task: TaskItem,
        *,
        keep_for_retry: bool = False,
    ) -> None:
        """Release a scan lease unless this durable attempt requeued it."""
        holder = task.lease
        if holder is None:
            return
        if keep_for_retry:
            next_key = (holder_key[0], holder_key[1] + 1)
            self._durable_scan_holders.pop(holder_key, None)
            if holder.file_id is not None:
                self._durable_scan_holders[next_key] = holder
            return
        if self._durable_scan_holders.get(holder_key) is holder:
            self._durable_scan_holders.pop(holder_key, None)
        await holder.release_if_settled()

    async def _release_terminal_durable_scan_holders(self) -> None:
        """Drop parked scan holders when their durable jobs are terminal."""
        if self.processor is None or self.processor.pool is None:
            return
        for holder_key, holder in tuple(self._durable_scan_holders.items()):
            def job_status() -> Optional[str]:
                with self.processor.pool.connection() as conn:
                    row = conn.execute(
                        "SELECT status FROM jobs WHERE id = ?", (holder_key[0],)
                    ).fetchone()
                    return None if row is None else str(row[0])

            status = await asyncio.to_thread(job_status)
            if status in ("pending", "running"):
                continue
            if self._durable_scan_holders.get(holder_key) is holder:
                self._durable_scan_holders.pop(holder_key, None)
            await holder.release_if_settled()

    async def _recovery_owner_is_pending(self, file_id: int) -> bool:
        """Fence a recovery enqueue on its pending/queued file state."""
        if self.processor is None or self.processor.pool is None:
            return False
        try:
            async with self.processor.pool.connection_async() as conn:
                affected = _affected_rows(
                    conn.execute(
                        "UPDATE files SET phase='queued' WHERE id=? "
                        "AND status='pending' AND phase='queued'",
                        (file_id,),
                    )
                )
                conn.commit()
        except (AttributeError, TypeError):
            # A driver or stub that cannot run the fence at all: fall back to
            # the pre-fence behaviour (proceed). A real database failure still
            # propagates from the execute itself, so the fence never silently
            # passes a broken database off as "unknown".
            return True
        if affected is None:
            # The driver cannot report a rowcount: treat as unknown and keep
            # the pre-fence behaviour (proceed), matching the base fence.
            return True
        return affected > 0

    def _mark_file_queued_locked(self, file_id: int) -> None:
        """Record one queued task while ``_active_file_ids_lock`` is held."""
        self._queued_file_ids[file_id] = self._queued_file_ids.get(file_id, 0) + 1

    def _unmark_file_queued_locked(self, file_id: int) -> None:
        """Release one queued-task ownership while the lock is held."""
        count = self._queued_file_ids.get(file_id, 0)
        if count <= 1:
            self._queued_file_ids.pop(file_id, None)
        else:
            self._queued_file_ids[file_id] = count - 1

    async def _enqueue_recovery(
        self,
        *,
        file_path: str,
        source: str,
        vault_id: int,
        file_id: int,
    ) -> object:
        """Enqueue a recovery-owned item while preserving test seams.

        A few focused tests replace ``enqueue`` with a narrow coroutine seam.
        Passing the private ownership marker only when the active callable
        accepts it keeps those seams valid while production retains the marker
        needed to hold the reservation through worker processing.
        """
        kwargs = {
            "file_path": file_path,
            "source": source,
            "vault_id": vault_id,
            "file_id": file_id,
            "_maintenance_checked": True,
        }
        try:
            enqueue_parameters = inspect.signature(self.enqueue).parameters
        except (TypeError, ValueError):  # pragma: no cover - defensive
            enqueue_parameters = {}
        if "_recovery_claim" in enqueue_parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in enqueue_parameters.values()
        ):
            kwargs["_recovery_claim"] = True
        return await self.enqueue(**kwargs)

    async def _recover_stranded_pending_rows(
        self,
        *,
        ignore_active: Optional[set] = None,
        require_older_than_minutes: Optional[int] = STRANDED_PROCESSING_TIMEOUT_MINUTES,
        startup_cutoff: Optional[str] = None,
    ) -> None:
        """Re-enqueue stranded `files` rows (startup sweep AND periodic rescan).

        Detection for pending rows: status='pending' AND phase='queued'. The
        async upload route is the only writer of this exact combination; legacy
        scan/email paths leave phase NULL.

        Processing rows follow one of two age rules:

        * ``require_older_than_minutes`` set (the periodic-rescan default, and
          the pre-#513 startup behavior): only rows with a phase_started_at
          older than the given minutes are recovered.
        * ``require_older_than_minutes=None`` (the startup sweep since issue
          #513 W25 / AC28): rows that already reached a POST-PARSE phase are
          recovered regardless of age — at startup, single-process SQLite,
          every such row is an orphan by definition. Rows still inside a parse
          phase ('parsing'/'extracting_text'/'chunking') remain age-gated by
          STRANDED_PROCESSING_TIMEOUT_MINUTES so a long legitimate parse is
          never stolen by a restart alone (AC24 lease semantics).

        ``startup_cutoff`` bounds the detached startup sweep's *processing*
        arm to rows whose ``modified_at``/``created_at`` predates process
        start. Rows of unknown age -- both columns NULL, or an unparsable
        stored value -- remain recoverable. The pending arm is bounded by
        ownership instead (status/phase), not by age. The default ``None``
        preserves periodic-rescan behavior.

        ``ignore_active`` is the live-job lease: file ids in the set are never
        touched. When None, the processor's current active lease
        (``_active_file_ids``) is used.

        Best-effort: pool absence (e.g. tests) is silently skipped.
        """
        if self.processor is None or self.processor.pool is None:
            return

        if ignore_active is None:
            async with self._active_file_ids_lock:
                ignore_active = set(self._active_file_ids)

        # SELECT 1: Pending rows
        try:
            async with self.processor.pool.connection_async() as conn:
                cursor = conn.execute(
                    """
                    SELECT id, file_path, vault_id, source
                    FROM files
                    WHERE status = 'pending' AND phase = 'queued'
                    """,
                )
                stranded = cursor.fetchall()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Stranded-row recovery sweep failed at SELECT: %s", e)
            stranded = []

        # SELECT 2: Processing rows (age rule per the docstring).
        processing_stranded = []
        try:
            async with self.processor.pool.connection_async() as conn:
                if require_older_than_minutes is not None:
                    processing_cursor = conn.execute(
                        """
                        SELECT id, file_path, vault_id, source
                        FROM files
                        WHERE status = 'processing'
                          AND (phase_started_at IS NOT NULL
                               AND phase_started_at < datetime('now', ?))
                        """,
                        (f"-{int(require_older_than_minutes)} minutes",),
                    )
                else:
                    # Startup semantics: post-parse stages are unconditional;
                    # parse stages stay age-gated (live-parse lease, AC24).
                    # Detached startup recovery only owns rows that predate
                    # this process start; periodic callers leave the cutoff unset.
                    processing_cursor = conn.execute(
                        """
                        SELECT id, file_path, vault_id, source
                        FROM files
                        WHERE status = 'processing'
                          AND (? IS NULL OR COALESCE(modified_at, created_at) IS NULL
                               OR julianday(COALESCE(modified_at, created_at)) < julianday(?) OR julianday(COALESCE(modified_at, created_at)) IS NULL)
                          AND (
                            (phase IS NULL OR phase NOT IN
                              ('parsing', 'extracting_text', 'chunking'))
                            OR (phase_started_at IS NOT NULL
                                AND phase_started_at < datetime('now', ?))
                          )
                        """,
                        (
                            startup_cutoff,
                            startup_cutoff,
                            f"-{STRANDED_PROCESSING_TIMEOUT_MINUTES} minutes",
                        ),
                    )
                processing_stranded = processing_cursor.fetchall()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Processing-row recovery sweep failed at SELECT: %s", e)

        # Apply the live-job lease to both row sets (never steal a row a
        # worker currently holds, even between its dequeue and its first
        # status write).
        stranded = [
            row
            for row in stranded
            if (row["id"] if hasattr(row, "keys") else row[0]) not in ignore_active
        ]
        processing_stranded = [
            row
            for row in processing_stranded
            if (row["id"] if hasattr(row, "keys") else row[0]) not in ignore_active
        ]

        # Skip if no stranded rows to recover
        if not stranded and not processing_stranded:
            return

        # Recovery uses one maintenance snapshot per sweep. Normal enqueue
        # callers still read the live flag for every item; only these recovery
        # calls reuse the already-completed check.
        if self.maintenance_service:
            maintenance_flag = await asyncio.to_thread(
                self.maintenance_service.get_flag
            )
            if maintenance_flag and maintenance_flag.enabled:
                logger.info("Skipping stranded-row recovery during maintenance mode")
                return

        logger.info(
            "Recovering %d stranded async-upload row(s) left at status=pending/phase=queued",
            len(stranded),
        )
        for row_index, row in enumerate(stranded, start=1):
            if row_index > 1 and row_index % RECOVERY_COOPERATIVE_YIELD_EVERY == 0:
                await asyncio.sleep(0)
            try:
                row_id = row["id"] if hasattr(row, "keys") else row[0]
                file_path = row["file_path"] if hasattr(row, "keys") else row[1]
                vault_id = row["vault_id"] if hasattr(row, "keys") else row[2]
                source = (row["source"] if hasattr(row, "keys") else row[3]) or "upload"
                if not await self._claim_recovery_file(int(row_id)):
                    continue
                # The transaction-level enqueue assert validates ownership
                # again after the claim and before durable publication.
                # If the saved file no longer exists on disk, mark error
                # rather than re-enqueueing — the worker would just fail.
                from pathlib import Path as _Path

                if not _Path(file_path).exists():
                    try:
                        async with self.processor.pool.connection_async() as conn:
                            # The settlement is fenced on the same pending state
                            # the enqueue fence asserted: a row that went live in
                            # between must not be settled to 'error'.
                            conn.execute(
                                "UPDATE files SET status='error', "
                                "error_message='Upload file missing after process restart', "
                                "phase='error' WHERE id = ? "
                                "AND status = 'pending' AND phase = 'queued'",
                                (row_id,),
                            )
                            conn.commit()
                    except (AttributeError, TypeError):  # stub pools without commit
                        logger.debug(
                            "Missing stranded file settlement skipped for row id=%s "
                            "(driver cannot report ownership)",
                            row_id,
                        )
                    except Exception:  # pragma: no cover - defensive
                        logger.debug(
                            "Failed to mark missing stranded file row id=%s as error",
                            row_id,
                            exc_info=True,
                        )
                    await self._release_recovery_file(int(row_id))
                    continue
                try:
                    async with self._active_file_ids_lock:
                        acquired_during_sweep = int(row_id) in self._active_file_ids
                    if acquired_during_sweep:
                        await self._release_recovery_file(int(row_id))
                        continue
                    if not await self._recovery_owner_is_pending(int(row_id)):
                        await self._release_recovery_file(int(row_id))
                        continue
                    queued = await asyncio.wait_for(
                        self._enqueue_recovery(
                            file_path=file_path,
                            source=source,
                            vault_id=int(vault_id),
                            file_id=int(row_id),
                        ),
                        timeout=STRANDED_REENQUEUE_TIMEOUT_SECONDS,
                    )
                    if not queued:
                        await self._release_recovery_file(int(row_id))
                        continue
                except asyncio.TimeoutError:
                    # Queue saturated: leave the row for the next recovery sweep
                    # rather than blocking startup on a stranded backlog (PRR-011).
                    logger.warning(
                        "Stranded re-enqueue timed out for row id=%s; left for "
                        "the next recovery sweep",
                        row_id,
                    )
                    await self._release_recovery_file(int(row_id))
                    continue
            except Exception as e:  # pragma: no cover - defensive
                logger.warning("Failed to re-enqueue stranded row id=%s: %s", row, e)
                row_id = row["id"] if hasattr(row, "keys") else row[0]
                await self._release_recovery_file(int(row_id))

        # Recover stuck processing rows
        for row_index, row in enumerate(processing_stranded, start=1):
            if row_index > 1 and row_index % RECOVERY_COOPERATIVE_YIELD_EVERY == 0:
                await asyncio.sleep(0)
            try:
                row_id = row["id"] if hasattr(row, "keys") else row[0]
                file_path = row["file_path"] if hasattr(row, "keys") else row[1]
                vault_id = row["vault_id"] if hasattr(row, "keys") else row[2]
                source = (row["source"] if hasattr(row, "keys") else row[3]) or "upload"
                if not await self._claim_recovery_file(int(row_id)):
                    continue

                from pathlib import Path as _Path

                if not _Path(file_path).exists():
                    async with self.processor.pool.connection_async() as conn:
                        # issue #1295: same ownership fence as the demotion
                        # below — a row that went live after the SELECT must
                        # not be settled to 'error' out from under its owner.
                        settled = _affected_rows(
                            conn.execute(
                                "UPDATE files SET status='error', "
                                "error_message='File missing after process restart', "
                                "phase='error' WHERE id = ? "
                                "AND status = 'processing' "
                                "AND NOT EXISTS (SELECT 1 "
                                "FROM vector_generation_cleanup_pending AS cleanup "
                                "WHERE cleanup.file_id = files.id "
                                "AND cleanup.vector_ingest_token = files.vector_ingest_token "
                                "AND cleanup.ready_to_finalize = 1) "
                                "AND (? IS NULL OR COALESCE(modified_at, created_at) IS NULL "
                                "OR julianday(COALESCE(modified_at, created_at)) < julianday(?) OR julianday(COALESCE(modified_at, created_at)) IS NULL)",
                                (row_id, startup_cutoff, startup_cutoff),
                            )
                        )
                        conn.commit()
                    if settled == 0:
                        logger.debug(
                            "Missing-file settlement skipped for row id=%s: "
                            "changed hands after selection",
                            row_id,
                        )
                    await self._release_recovery_file(int(row_id))
                    continue

                async with self._active_file_ids_lock:
                    acquired_during_sweep = int(row_id) in self._active_file_ids
                if acquired_during_sweep:
                    await self._release_recovery_file(int(row_id))
                    continue

                async with self.processor.pool.connection_async() as conn:
                    # issue #704 review (PRR-011): guarded like the sibling
                    # reset — the sweep's row set is a snapshot, so a row that
                    # settled through another path between SELECT and UPDATE
                    # must not be demoted or have its error wiped.
                    # issue #1295: the ownership check is re-evaluated in the
                    # SAME statement as the demotion, so a scan worker that
                    # flipped the row to processing after the SELECT (it holds
                    # no live-job lease) cannot be demoted out from under itself.
                    demoted = _affected_rows(
                        conn.execute(
                            "UPDATE files SET status='pending', phase='queued', "
                            "error_message=NULL WHERE id = ? "
                            "AND status = 'processing' "
                            "AND NOT EXISTS (SELECT 1 "
                            "FROM vector_generation_cleanup_pending AS cleanup "
                            "WHERE cleanup.file_id = files.id "
                            "AND cleanup.vector_ingest_token = files.vector_ingest_token "
                            "AND cleanup.ready_to_finalize = 1) "
                            "AND (? IS NULL OR COALESCE(modified_at, created_at) IS NULL "
                            "OR julianday(COALESCE(modified_at, created_at)) < julianday(?) OR julianday(COALESCE(modified_at, created_at)) IS NULL)",
                            (row_id, startup_cutoff, startup_cutoff),
                        )
                    )
                    conn.commit()
                if demoted == 0:
                    # The row went live (or settled) between SELECT and UPDATE:
                    # a worker owns it now, so enqueuing again would ingest the
                    # same file twice — the exact defect of issue #1295.
                    logger.debug(
                        "Processing row id=%s changed hands after selection; "
                        "leaving it to its worker",
                        row_id,
                    )
                    await self._release_recovery_file(int(row_id))
                    continue

                logger.info(
                    "Recovered stuck processing row id=%s: status=pending, phase=queued",
                    row_id,
                )
                # Re-enqueue for processing, bounded like the pending loop so a
                # saturated queue cannot stall startup (PRR-011).
                try:
                    async with self._active_file_ids_lock:
                        acquired_during_sweep = int(row_id) in self._active_file_ids
                    if acquired_during_sweep:
                        await self._release_recovery_file(int(row_id))
                        continue
                    if not await self._recovery_owner_is_pending(int(row_id)):
                        await self._release_recovery_file(int(row_id))
                        continue
                    queued = await asyncio.wait_for(
                        self._enqueue_recovery(
                            file_path=file_path,
                            source=source,
                            vault_id=int(vault_id),
                            file_id=int(row_id),
                        ),
                        timeout=STRANDED_REENQUEUE_TIMEOUT_SECONDS,
                    )
                    if not queued:
                        await self._release_recovery_file(int(row_id))
                        continue
                except asyncio.TimeoutError:
                    # The row was already flipped to pending/queued above, so the
                    # first recovery loop naturally re-queues it on the next start.
                    logger.warning(
                        "Processing-row re-enqueue timed out for row id=%s; left "
                        "for the next recovery sweep",
                        row_id,
                    )
                    await self._release_recovery_file(int(row_id))
                    continue
            except Exception as e:
                logger.warning("Failed to recover processing row %s: %s", row, e)
                row_id = row["id"] if hasattr(row, "keys") else row[0]
                await self._release_recovery_file(int(row_id))

        if processing_stranded:
            logger.info(
                "Recovered %d stuck processing row(s)",
                len(processing_stranded),
            )

    async def _recover_interrupted_reindex_jobs(self) -> None:
        """Take ownership of `document_reindex_jobs` rows at startup (issue #513 W12).

        A reindex job row must never survive a restart as 'running': the
        process that owned it is gone (single-process SQLite), so the row is
        marked 'interrupted' — an explicit terminal status the operator can
        see — with job identity and progress columns preserved. Pending jobs
        are re-enqueued (bounded by queue capacity, matching the stranded-row
        recovery semantics) so queued-but-never-started work resumes.

        Best-effort: pool absence (e.g. tests) is silently skipped.
        """
        if self.processor is None or self.processor.pool is None:
            return
        try:
            async with self.processor.pool.connection_async() as conn:
                cursor = conn.execute(
                    """
                    UPDATE document_reindex_jobs
                    SET status = 'interrupted',
                        error = 'Interrupted by process restart',
                        completed_at = CURRENT_TIMESTAMP
                    WHERE status = 'running'
                    """,
                )
                interrupted = cursor.rowcount
                conn.commit()
                pending = conn.execute(
                    """
                    SELECT id FROM document_reindex_jobs
                    WHERE status = 'pending'
                    ORDER BY id
                    """
                ).fetchall()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Reindex-job recovery sweep failed: %s", e)
            return

        if interrupted:
            logger.info(
                "Marked %d reindex job(s) interrupted by restart (no auto-resume)",
                interrupted,
            )

        requeued = 0
        for row in pending:
            job_id = row["id"] if hasattr(row, "keys") else row[0]
            job_id = int(job_id)
            if job_id in self._reindex_job_ids:
                continue
            self._reindex_job_ids.add(job_id)
            try:
                self.reindex_queue.put_nowait(ReindexTaskItem(job_id=job_id))
                requeued += 1
            except asyncio.QueueFull:
                self._reindex_job_ids.discard(job_id)
                logger.warning(
                    "Reindex queue full during startup recovery; %d pending "
                    "job(s) left for the next restart or manual trigger",
                    len(pending) - requeued,
                )
                break
        if requeued:
            logger.info("Re-enqueued %d pending reindex job(s) on startup", requeued)

    def _mark_running_reindex_jobs_interrupted(self, reason: str) -> None:
        """Shutdown half of the reindex lifecycle (issue #513 W12): after the
        reindex worker is cancelled, any 'running' row is marked 'interrupted'
        so a stopped job is never abandoned as 'running'."""
        if self.processor is None or self.processor.pool is None:
            return
        try:
            with self.processor.pool.connection() as conn:
                cursor = conn.execute(
                    """
                    UPDATE document_reindex_jobs
                    SET status = 'interrupted',
                        error = ?,
                        completed_at = CURRENT_TIMESTAMP
                    WHERE status = 'running'
                    """,
                    (reason,),
                )
                conn.commit()
            if cursor.rowcount:
                logger.info(
                    "Marked %d running reindex job(s) interrupted at shutdown",
                    cursor.rowcount,
                )
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Failed to mark reindex jobs interrupted: %s", e)

    async def retry_pending_vector_deletes(self) -> None:
        """Retry vector-store chunk deletes recorded by failed document deletes.

        Document deletes record a `vector_delete_pending` row when removing the
        file's LanceDB chunks fails (Issue #219) — without this sweep those
        orphaned chunks would stay searchable forever. On success the pending
        row is removed; on failure `attempts` is incremented and the row is
        left for the next sweep. Rows past MAX_VECTOR_DELETE_ATTEMPTS are kept
        and logged for operator visibility.

        Best-effort: pool/vector-store absence (e.g. tests) is silently skipped.
        VectorStore.delete_by_file serializes writes via its own write lock.
        """
        if self.processor is None or self.processor.pool is None:
            return

        retry_generation_cleanups = getattr(
            self.processor, "retry_generation_cleanups", None
        )
        if callable(retry_generation_cleanups):
            try:
                cleanup_result = retry_generation_cleanups(
                    max_attempts=MAX_VECTOR_DELETE_ATTEMPTS,
                    on_indexed=self._enqueue_indexed_enrichment,
                )
                if inspect.isawaitable(cleanup_result):
                    await cleanup_result
            except Exception:  # noqa: BLE001 — this additive lane cannot stop legacy deletes
                logger.warning(
                    "Generation cleanup sweep failed", exc_info=True
                )

        vector_store = self.processor.vector_store
        if vector_store is None:
            return

        token_column_available = True
        try:
            async with self.processor.pool.connection_async() as conn:
                try:
                    cursor = conn.execute(
                        "SELECT id, file_id, vault_id, vector_ingest_token, attempts "
                        "FROM vector_delete_pending"
                    )
                except sqlite3.OperationalError as exc:
                    if "no such column" not in str(exc).lower():
                        raise
                    token_column_available = False
                    cursor = conn.execute(
                        "SELECT id, file_id, attempts FROM vector_delete_pending"
                    )
                pending = cursor.fetchall()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Pending vector-delete sweep failed at SELECT: %s", e)
            return

        if not pending:
            return

        logger.info("Retrying %d pending vector delete(s)", len(pending))
        for row in pending:
            if hasattr(row, "keys"):
                row_id = row["id"]
                file_id = row["file_id"]
                attempts = row["attempts"]
                vault_id = row["vault_id"] if "vault_id" in row.keys() else None
                token = (
                    row["vector_ingest_token"]
                    if "vector_ingest_token" in row.keys()
                    else None
                )
            elif token_column_available:
                row_id, file_id, vault_id, token, attempts = row
            else:
                row_id, file_id, attempts = row
                vault_id = None
                token = None
            attempts = int(attempts or 0)

            if attempts >= MAX_VECTOR_DELETE_ATTEMPTS:
                logger.error(
                    "Pending vector delete for file_id=%s exceeded %d attempts; "
                    "leaving row for operator review",
                    file_id,
                    MAX_VECTOR_DELETE_ATTEMPTS,
                )
                continue

            if token is None:
                tombstone_predicate = (
                    "id = ? AND vector_ingest_token IS NULL"
                    if token_column_available
                    else "id = ?"
                )
                tombstone_params = (row_id,)
            else:
                tombstone_predicate = "id = ? AND vector_ingest_token = ?"
                tombstone_params = (row_id, token)

            try:
                if token is not None:
                    if vault_id is None:
                        raise ValueError(
                            "Bound cancellation tombstone has no vault_id"
                        )
                    retry_bound_cancel_delete = getattr(
                        self.processor, "retry_bound_cancel_delete", None
                    )
                    if not callable(retry_bound_cancel_delete):
                        raise RuntimeError(
                            "Bound cancellation cleanup handler is unavailable"
                        )
                    retry_result = retry_bound_cancel_delete(
                        int(file_id), int(vault_id), str(token)
                    )
                    if inspect.isawaitable(retry_result):
                        await retry_result
                else:
                    await vector_store.delete_by_file(str(file_id))
            except Exception as e:
                logger.warning(
                    "Retry of %s vector delete for file_id=%s failed: %s",
                    "bound cancellation" if token is not None else "legacy",
                    file_id,
                    e,
                )
                try:
                    async with self.processor.pool.connection_async() as conn:
                        conn.execute(
                            # Predicate choices are fixed SQL, values are bound below.
                            "UPDATE vector_delete_pending SET attempts = attempts + 1 "  # nosec B608
                            f"WHERE {tombstone_predicate}",
                            tombstone_params,
                        )
                        conn.commit()
                except Exception:  # pragma: no cover - defensive
                    logger.debug(
                        "Failed to record vector-delete retry attempt for row id=%s",
                        row_id,
                        exc_info=True,
                    )
                continue

            try:
                async with self.processor.pool.connection_async() as conn:
                    conn.execute(
                        # Predicate choices are fixed SQL, values are bound below.
                        "DELETE FROM vector_delete_pending "  # nosec B608
                        f"WHERE {tombstone_predicate}",
                        tombstone_params,
                    )
                    conn.commit()
                logger.info("Completed deferred vector delete for file_id=%s", file_id)
            except Exception as e:  # pragma: no cover - defensive
                logger.warning(
                    "Failed to clear pending vector delete row id=%s: %s", row_id, e
                )

    async def _recover_stranded_enrichment_rows(
        self, *, startup_cutoff: Optional[str] = None
    ) -> None:
        """Mark interrupted post-index enrichment as failed without touching indexed files."""
        if self.processor is None or self.processor.pool is None:
            return
        cutoff = startup_cutoff or getattr(self, "_startup_recovery_cutoff", None)
        try:
            async with self.processor.pool.connection_async() as conn:
                if cutoff is not None:
                    # ``enrichment_updated_at`` is written when the route or
                    # worker enters pending/processing.  Comparing its SQLite
                    # timestamp value (with a created_at fallback for legacy
                    # rows) prevents startup recovery from touching work
                    # submitted after this start began.
                    # Issue #963 (site 2): 'partial' files carry retrievable
                    # base-index content (#693) and their enrichment fan-out
                    # runs like any returned result — a stranded partial
                    # enrichment row must be recovered, not left 'processing'
                    # forever.
                    cursor = conn.execute(
                        """
                        UPDATE files
                        SET enrichment_status = 'error',
                            enrichment_error = 'Enrichment interrupted or queued before completion; base index remains available',
                            enrichment_updated_at = ?
                        WHERE status IN ('indexed', 'partial')
                          AND enrichment_status IN ('pending', 'processing')
                          AND julianday(COALESCE(enrichment_updated_at, created_at)) < julianday(?)
                        """,
                        (datetime.now(UTC).isoformat(), cutoff),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE files
                        SET enrichment_status = 'error',
                            enrichment_error = 'Enrichment interrupted or queued before completion; base index remains available',
                            enrichment_updated_at = ?
                        WHERE status IN ('indexed', 'partial')
                          AND enrichment_status IN ('pending', 'processing')
                        """,
                        (datetime.now(UTC).isoformat(),),
                    )
                recovered = cursor.rowcount
                conn.commit()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Stranded enrichment recovery sweep failed: %s", e)
            return

        if recovered:
            logger.info("Recovered %d stranded enrichment row(s)", recovered)

    async def _recover_stranded_atom_enrichment_rows(
        self, *, startup_cutoff: Optional[str] = None
    ) -> None:
        """Reclaim stranded atom-scoped 'enrich' stage rows (running -> pending).

        This is distinct from the file-level chunk-enrichment recovery above: it
        operates on the #460 ``ingestion_stage_states`` atom rows, resuming atom-
        scoped work instead of marking it as a file-level error. Safe to run on a
        worker that owns no multimodal service (no-op).
        """
        if self.processor is None or self.processor.pool is None:
            return
        try:
            from . import enrichment_state as est

            async with self.processor.pool.connection_async() as conn:
                cutoff = startup_cutoff or getattr(
                    self, "_startup_recovery_cutoff", None
                )
                recovered = est.recover_stranded_atom_stages(
                    conn, startup_cutoff=cutoff
                )
                conn.commit()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Stranded atom enrichment recovery sweep failed: %s", exc)
            return
        if recovered:
            logger.info("Recovered %d stranded atom enrichment stage(s)", recovered)

    async def _resume_pending_atom_enrichment(self) -> None:
        """Re-enqueue files with actionable atom stages after a restart.

        Recovering stranded ``running`` rows to ``pending`` in itself only marks
        them actionable; this step finds every file with an actionable atom stage
        and enqueues it (still gated by the global/vault/allowlist authorization
        check) so interrupted multimodal work actually resumes on startup.
        """
        if self.multimodal_service is None or self.processor is None:
            return
        if self.processor.pool is None:
            return
        try:
            from . import enrichment_state as est

            enqueued = 0
            async with self.processor.pool.connection_async() as conn:
                # (1) Files with actionable stage rows (interrupted work).
                rows = conn.execute(
                    "SELECT DISTINCT s.file_id, f.vault_id, f.file_hash "
                    "FROM ingestion_stage_states s "
                    "JOIN files f ON f.id = s.file_id "
                    "WHERE s.stage = ? "
                    "AND s.status IN (?, ?, ?)",
                    (
                        est.ENRICH_STAGE,
                        est.PENDING,
                        est.FAILED_RETRYABLE,
                        est.SKIPPED_NOT_APPLICABLE,
                    ),
                ).fetchall()
                # (1b) SUCCEEDED atoms whose durable proxy never landed
                # (issue #513 W17 / RC-10): the stage was committed before the
                # LanceDB proxy write failed, leaving the derived row with
                # proxy_vector_id NULL. Mirrors the actionable logic of
                # est.list_enrichable_atoms so recovery re-enqueues them.
                proxy_missing_rows = conn.execute(
                    "SELECT DISTINCT s.file_id, f.vault_id, f.file_hash "
                    "FROM ingestion_stage_states s "
                    "JOIN document_atoms a ON a.id = s.atom_id "
                    "AND a.file_id = s.file_id AND a.generation_hash = s.generation_hash "
                    "JOIN document_atom_enrichments d ON d.file_id = a.file_id "
                    "AND d.generation_hash = a.generation_hash AND d.atom_id = a.atom_id "
                    "JOIN files f ON f.id = s.file_id "
                    "WHERE s.stage = ? AND s.status = ? "
                    "AND a.kind IN ('image','chart','table','equation') "
                    "AND d.proxy_vector_id IS NULL",
                    (est.ENRICH_STAGE, est.SUCCEEDED),
                ).fetchall()
                rows = rows + proxy_missing_rows
                # (2) Backfill: files whose active generation has eligible-kind
                # atoms but NO enrichment stage row at all. Enabling multimodal
                # after ingestion creates no stage rows (F-6a), so these files
                # would otherwise never be enriched without a re-ingest.
                # Restricted to content-available states — 'indexed' and
                # 'partial' (#963 site 3: parsing completes before chunk
                # embedding fails, so partial files carry atoms) — so
                # error/deleted/processing-state rows are not (re)enqueued for
                # enrichment.
                backfill_rows = conn.execute(
                    "SELECT DISTINCT a.file_id, f.vault_id, f.file_hash "
                    "FROM document_atoms a "
                    "JOIN files f ON f.id = a.file_id "
                    "WHERE f.status IN ('indexed', 'partial') "
                    "AND a.generation_hash = f.active_generation_hash "
                    "AND a.kind IN ('image','chart','table','equation') "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM ingestion_stage_states s "
                    "  WHERE s.file_id = a.file_id "
                    "  AND s.generation_hash = a.generation_hash "
                    "  AND s.stage = ? "
                    "  AND s.atom_id = a.id"
                    ")",
                    (est.ENRICH_STAGE,),
                ).fetchall()
            seen: set[tuple[int, int]] = set()
            for row_index, row in enumerate(rows + backfill_rows, start=1):
                if row_index > 1 and row_index % RECOVERY_COOPERATIVE_YIELD_EVERY == 0:
                    await asyncio.sleep(0)
                if self.shutdown_event.is_set():
                    break
                key = (row["file_id"], row["vault_id"])
                if key in seen:
                    continue
                seen.add(key)
                file_id = row["file_id"]
                vault_id = row["vault_id"]
                if not await asyncio.to_thread(
                    self._should_enqueue_atom_enrichment, file_id, vault_id
                ):
                    continue
                gen_row = None
                async with self.processor.pool.connection_async() as conn:
                    gen_row = conn.execute(
                        "SELECT active_generation_hash FROM files WHERE id = ?",
                        (file_id,),
                    ).fetchone()
                generation_hash = gen_row["active_generation_hash"] if gen_row else None
                if not generation_hash:
                    continue
                try:
                    self.atom_enrichment_queue.put_nowait(
                        AtomEnrichmentTaskItem(
                            file_id=file_id,
                            vault_id=vault_id,
                            generation_hash=generation_hash,
                            file_hash=row["file_hash"] or "",
                            document_title="",
                            attempt=0,
                        )
                    )
                    enqueued += 1
                except asyncio.QueueFull:
                    break
            if enqueued:
                logger.info(
                    "Resumed atom enrichment for %d file(s) on startup", enqueued
                )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Atom enrichment resume sweep failed: %s", exc)

    def _should_enqueue_atom_enrichment(self, file_id: int, vault_id: int) -> bool:
        """Return True when atom enrichment should be enqueued (authorization gate).

        Checks global + vault opt-in + non-empty allowlist + presence of eligible
        typed atoms. Policy is rechecked immediately before every provider call.
        """
        if self.multimodal_service is None:
            return False
        if not settings.multimodal_enrichment_enabled:
            return False

        with self.processor.pool.connection() as conn:
            vault_row = conn.execute(
                "SELECT multimodal_provider_enabled FROM vaults WHERE id = ?",
                (vault_id,),
            ).fetchone()
            if vault_row is None:
                return False
            raw = vault_row["multimodal_provider_enabled"]
            # Multimodal enrichment sends vault artifacts to an external
            # provider, so it requires an EXPLICIT per-vault opt-in. The column
            # is SQLite INTEGER (1/0) — normalize via bool() so a stored 1 is
            # accepted and NULL (inherit) and 0 (off) are fail-closed.
            if not bool(raw):
                return False
            gen_row = conn.execute(
                "SELECT active_generation_hash FROM files WHERE id = ?", (file_id,)
            ).fetchone()
            generation_hash = gen_row["active_generation_hash"] if gen_row else None
            if not generation_hash:
                return False
            eligible = conn.execute(
                "SELECT 1 FROM document_atoms WHERE file_id = ? AND generation_hash = ? "
                "AND kind IN ('image','chart','table','equation') LIMIT 1",
                (file_id, generation_hash),
            ).fetchone()
            if eligible is None:
                return False
        allow = list(settings.multimodal_allowed_model_origins or [])
        if not (allow and settings.multimodal_chat_url):
            return False
        # Run the real exact-origin + SSRF policy check here, not just the
        # allowlist-non-empty test. Without it, a misconfigured origin (trailing
        # slash, scheme/port mismatch, non-allowlisted host) would pass enqueue and
        # then stamp every atom SKIPPED_POLICY permanently at the worker, where the
        # policy-only status is terminal (F-6). Catching it at the gate means the
        # item is simply not enqueued and no irrecoverable stage is written.
        try:
            self.multimodal_service.client._assert_policy()
        except Exception:  # noqa: BLE001 — policy denial is the point
            return False
        return True

    def enqueue_atom_enrichment(
        self,
        *,
        file_id: int,
        vault_id: int,
        file_hash: str,
        document_title: str,
        require_ingest_token: str | None = None,
    ) -> bool:
        """Enqueue atom enrichment (best-effort). Returns True if enqueued."""
        if not self._should_enqueue_atom_enrichment(file_id, vault_id):
            return False
        with self.processor.pool.connection() as conn:
            if require_ingest_token is None:
                gen_row = conn.execute(
                    "SELECT active_generation_hash FROM files WHERE id = ?", (file_id,)
                ).fetchone()
            else:
                gen_row = conn.execute(
                    "SELECT active_generation_hash FROM files WHERE id = ? AND vault_id = ? "
                    "AND vector_ingest_token = ? AND status IN ('indexed', 'partial')",
                    (file_id, vault_id, require_ingest_token),
                ).fetchone()
            generation_hash = gen_row["active_generation_hash"] if gen_row else None
        if not generation_hash:
            return False
        try:
            self.atom_enrichment_queue.put_nowait(
                AtomEnrichmentTaskItem(
                    file_id=file_id,
                    vault_id=vault_id,
                    generation_hash=generation_hash,
                    file_hash=file_hash,
                    document_title=document_title or "",
                    attempt=0,
                )
            )
            return True
        except asyncio.QueueFull:
            logger.warning("Atom enrichment queue full for file_id=%s", file_id)
            return False

    async def _atom_enrichment_worker_loop(self) -> None:
        """Process queued atom-scoped multimodal enrichment with bounded retry.

        Runs only when a multimodal service is configured. On each completed job,
        derived proxies are embedded and written through the existing LanceDB path
        with add-then-delete so a failed re-embed leaves the base/raw proxy intact.

        Retries (job-level exceptions AND per-atom retryable provider outcomes,
        issue #513 W17 / AC10) go through the deferred-retry scheduler, bounded
        by settings.multimodal_max_attempts total attempts per file.
        """
        while True:
            if self.shutdown_event.is_set() and self.atom_enrichment_queue.empty():
                break
            try:
                item = await asyncio.wait_for(
                    self.atom_enrichment_queue.get(), timeout=0.5
                )
            except asyncio.TimeoutError:
                continue
            retryable_atoms = 0
            try:
                outcome = await self.multimodal_service.enrich_atoms(
                    vault_id=item.vault_id,
                    file_id=item.file_id,
                    generation_hash=item.generation_hash,
                    document_title=item.document_title,
                )
                proxy_records = outcome.get("proxy_records", [])
                retryable_atoms = int(outcome.get("retryable", 0) or 0)
                if proxy_records:
                    await self._write_atom_proxies(
                        proxy_records,
                        file_id=item.file_id,
                        vault_id=item.vault_id,
                        generation_hash=item.generation_hash,
                    )
                # Per-file aggregate status reflects partial/failed atoms.
                self._sync_file_enrichment_status(item)
                # In-run retry for transient per-atom outcomes (AC10): without
                # this only a restart's resume sweep would ever re-reach the
                # atom. Bounded by multimodal_max_attempts total attempts.
                if retryable_atoms and not self.shutdown_event.is_set():
                    self._schedule_atom_enrichment_retry(item)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Atom enrichment job failed for file_id=%s", item.file_id
                )
                if not self.shutdown_event.is_set():
                    self._schedule_atom_enrichment_retry(item)
            finally:
                self.atom_enrichment_queue.task_done()

    def _schedule_atom_enrichment_retry(self, item: AtomEnrichmentTaskItem) -> None:
        """Schedule the next bounded atom-enrichment attempt (W17 / W11).

        Attempts are capped at settings.multimodal_max_attempts TOTAL runs per
        file (attempt is 0-based). Scheduling is non-blocking; when the retry
        backlog is full or the cap is exhausted the failure is terminal and
        the atom stages keep their retryable status for the next startup
        resume sweep.
        """
        max_atom_attempts = max(1, int(settings.multimodal_max_attempts or 1))
        if item.attempt + 1 >= max_atom_attempts:
            logger.error(
                "Atom enrichment permanently failed for file_id=%s after %d "
                "attempt(s) (multimodal_max_attempts=%d)",
                item.file_id,
                item.attempt + 1,
                max_atom_attempts,
            )
            return
        delay = self.retry_delay * (2**item.attempt)
        new_item = AtomEnrichmentTaskItem(
            file_id=item.file_id,
            vault_id=item.vault_id,
            generation_hash=item.generation_hash,
            file_hash=item.file_hash,
            document_title=item.document_title,
            attempt=item.attempt + 1,
        )
        if self._schedule_retry(
            queue=self.atom_enrichment_queue, item=new_item, delay=delay
        ):
            logger.warning(
                "Atom enrichment retry for file_id=%s scheduled in %.2fs "
                "(attempt %d/%d, retryable atoms in batch)",
                item.file_id,
                delay,
                item.attempt + 2,
                max_atom_attempts,
            )
        else:
            logger.error(
                "Atom enrichment retry for file_id=%s could not be scheduled "
                "(backlog full or shutdown); leaving atom stages retryable",
                item.file_id,
            )

    def _sync_file_enrichment_status(self, item: AtomEnrichmentTaskItem) -> None:
        """Map atom-stage aggregates onto files.enrichment_status (distinct from base).

        Issues #1075/#1076: one atomic statement — the aggregate decision is
        the shared correlated CASE from ``enrichment_state`` (evaluated inside
        the UPDATE, so decision and write cannot interleave), and the
        ``enrichment_error IS NULL`` predicate is the currency guard: every
        chunk-pipeline failure/stale/cancel/recovery writer sets a NON-NULL
        error, while this sync is the only aggregate writer that clears it (the chunk
        pipeline's own terminal writes clear it too, but those are the states
        the guard protects), so a
        settled atom batch can never overwrite a chunk-pipeline terminal
        failure for the same file row. A zero-row result (row absent, or a
        chunk failure present) skips the write.
        """
        try:
            from . import enrichment_state as est

            with self.processor.pool.connection() as conn:
                # The concatenated fragment is the module-level CASE
                # expression; every value is a bound parameter
                # (issues #1075/#1076).
                cursor = conn.execute(
                    "UPDATE files SET enrichment_status = ("
                    + est.aggregate_status_case_sql()
                    + "), enrichment_error = NULL, enrichment_updated_at = ? "
                    "WHERE id = ? AND enrichment_error IS NULL",
                    (datetime.now(UTC).isoformat(), item.file_id),
                )
                conn.commit()
                if cursor.rowcount == 0:
                    logger.info(
                        "Atom enrichment sync skipped for file_id=%s "
                        "(row absent or carries a chunk-pipeline enrichment_error)",
                        item.file_id,
                    )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Could not sync atom enrichment status: %s", exc)

    async def _write_atom_proxies(
        self,
        proxy_records: list[dict],
        *,
        file_id: int,
        vault_id: int,
        generation_hash: str,
    ) -> None:
        """Embed proxy texts and write them via the LanceDB add-then-delete path.

        New proxy rows are added first; only after they are durable are the prior
        proxy rows (tracked by id in the derived table) deleted. A failed re-embed
        therefore never removes the base/raw proxy.

        Durability and staleness rules (issue #513 W17/W18):

        * A per-text None embedding (failed proxy embed) is NOT a silent skip:
          the atom's stage is reverted to FAILED_RETRYABLE (bounded by
          multimodal_max_attempts via est.mark_proxy_missing_retryable), so the
          startup resume sweep and list_enrichable_atoms both re-reach it and
          the file is never reported complete without its durable proxy.
        * Immediately before each vector insert the atom's stage fingerprint is
          re-verified (est.is_atom_stage_current): a newer generation may have
          claimed the atom during the embedding await, and an obsolete proxy
          vector must not be published.
        """
        from . import enrichment_state as est

        emb_service = self.processor.embedding_service
        vec_store = self.processor.vector_store
        if emb_service is None or vec_store is None:
            return
        gen_short = generation_hash[:12]
        new_records: list[dict] = []
        new_ids: list[str] = []
        texts = [pr["proxy_text"] for pr in proxy_records]
        # Resolve the atoms' row PKs once (stage/proxy helpers key on the
        # document_atoms rowid, proxy records carry the opaque atom id).
        async with self.processor.pool.connection_async() as conn:
            atom_pks: dict[str, Optional[int]] = {
                pr.get("atom_id") or "": est.resolve_atom_pk(
                    conn,
                    file_id=file_id,
                    generation_hash=generation_hash,
                    atom_id=pr.get("atom_id") or "",
                )
                for pr in proxy_records
            }
        embeddings = await emb_service.embed_batch(texts, fail_fast=False)
        emb_list, _failed = embeddings
        max_attempts = max(1, int(settings.multimodal_max_attempts or 1))
        for i, pr in enumerate(proxy_records):
            atom_pk = atom_pks.get(pr.get("atom_id") or "")
            if emb_list[i] is None:
                # Failed proxy embedding: revert the atom's stage so recovery
                # re-reaches it (W17 / AC16) instead of silently skipping.
                if atom_pk is not None:
                    try:
                        async with self.processor.pool.connection_async() as conn:
                            new_status = est.mark_proxy_missing_retryable(
                                conn,
                                file_id=file_id,
                                generation_hash=generation_hash,
                                atom_pk=atom_pk,
                                max_attempts=max_attempts,
                            )
                            conn.commit()
                        if new_status:
                            logger.warning(
                                "Proxy embedding failed for atom=%s (file_id=%s): "
                                "stage reverted to '%s' for bounded retry",
                                pr.get("atom_id"),
                                file_id,
                                new_status,
                            )
                    except Exception as exc:  # noqa: BLE001 — never abort the batch
                        logger.warning(
                            "Could not revert atom=%s stage after proxy embed "
                            "failure: %s",
                            pr.get("atom_id"),
                            exc,
                        )
                continue
            # Pre-insert staleness re-verify (W18 / AC17): the embedding await
            # above may have straddled a newer generation claiming the atom.
            if atom_pk is not None:
                try:
                    async with self.processor.pool.connection_async() as conn:
                        stage_current = est.is_atom_stage_current(
                            conn,
                            file_id=file_id,
                            generation_hash=generation_hash,
                            atom_pk=atom_pk,
                            input_fingerprint=pr.get("fingerprint") or "",
                        )
                except Exception:  # noqa: BLE001 — on read failure, write as before
                    stage_current = True
                if not stage_current:
                    logger.info(
                        "Skipping proxy insert for superseded atom=%s "
                        "(file_id=%s): stage fingerprint moved on",
                        pr.get("atom_id"),
                        file_id,
                    )
                    continue
            pid = f"{file_id}_{pr['atom_id']}_{gen_short}_{(pr.get('fingerprint') or '')[:8]}"
            new_ids.append(pid)
            metadata = {
                "proxy": True,
                "atom_id": pr.get("atom_id"),
                "atom_kind": pr.get("atom_kind"),
                "asset_id": pr.get("asset_id"),
                "generation_hash": generation_hash,
                "enrichment_status": pr.get("status", "succeeded"),
                "fingerprint": pr.get("fingerprint"),
                "description": pr.get("description", ""),
                "raw_text": pr.get("proxy_text", ""),
                # Persistent artifact presentation metadata (issue #462). bbox was
                # already bounded/validated at enrichment time; never raw paths.
                "page_number": pr.get("page_number"),
                "bbox": pr.get("bbox"),
            }
            new_records.append(
                {
                    "id": pid,
                    "text": pr["proxy_text"],
                    "file_id": str(file_id),
                    "vault_id": str(vault_id),
                    "chunk_index": 0,
                    "metadata": json.dumps(metadata),
                    "embedding": emb_list[i],
                }
            )
        if not new_records:
            return
        # Determine which atoms were (re-)written in THIS batch so stale-id deletion
        # is scoped to them only. Using the whole-file prior_proxy_ids here would
        # delete sibling atoms' durable proxies that a partial re-enrichment did not
        # touch, leaving dangling proxy_vector_id references in SQL (F-2 fix).
        batch_atom_ids = [pr.get("atom_id") for pr in proxy_records]
        async with self.processor.pool.connection_async() as conn:
            prior_ids = est.prior_proxy_ids_for_atoms(
                conn,
                file_id=file_id,
                generation_hash=generation_hash,
                atom_ids=[aid for aid in batch_atom_ids if aid],
            )
        stale_ids = [pid for pid in prior_ids if pid not in new_ids]
        # Last-write staleness gate (issue #692 / T1-21-S2-10): the embedding
        # awaits above straddled generations, so a vault/file delete may have
        # committed meanwhile — proxy vectors must not land for a files row
        # that no longer exists, with no tombstone to sweep them.
        try:
            self.processor._raise_if_file_row_missing(file_id)
        except DocumentProcessingError:
            logger.info("Skipping proxy vector write for deleted file_id=%s", file_id)
            return
        # [issue #736, swarm review F-001] Enrichment proxies embed with the
        # LIVE settings (embed_batch), so this fourth vector-write seam takes
        # the same ordinary-ingest gate as the document-chunk seams: a ticket
        # queued before an identity flip must not write new-model proxies
        # into the old-model live table, and a staged rebuild's cutover must
        # not silently discard the write. Enrichment is never reindex
        # context, so no exemption applies. The gate error propagates to
        # the enrichment worker's bounded retry (skipping here leaves the
        # prior proxy generation in place); recovery is the all-vault
        # reindex / startup resume sweep, not a per-file error row — this
        # seam writes no files-row settlement of its own.
        self.processor._raise_if_ingest_gate_closed(reindex=False)
        await vec_store.add_chunks_then_delete_ids(new_records, stale_ids)
        # Post-write compensation (issue #692 review follow-up F-004): the
        # pre-write gate above cannot cover the embedding awaits between it
        # and this write. If the row vanished meanwhile, discard the just-
        # written proxy vectors instead of leaving orphans, and skip the
        # derived-table writes below (those rows cascade away with the files
        # row anyway).
        try:
            self.processor._raise_if_file_row_missing(file_id)
        except DocumentProcessingError:
            try:
                await vec_store.delete_by_file(str(file_id))
                logger.warning(
                    "Discarded enrichment proxy vectors written for "
                    "file_id=%s after its row was removed mid-write",
                    file_id,
                )
            except Exception:  # noqa: BLE001 — compensation is best-effort
                logger.exception(
                    "Failed to discard proxy vectors for removed file_id=%s",
                    file_id,
                )
            return
        # Record the new proxy vector ids in the derived table. Records are only
        # persisted when the atom's current derived-record fingerprint still
        # matches (set_proxy_vector_id is fingerprint-guarded and returns 0 on a
        # stale row), so a concurrent re-enrichment can never pin a vector id to
        # the wrong/outdated derived record.
        async with self.processor.pool.connection_async() as conn:
            for rec in new_records:
                meta = json.loads(rec["metadata"])
                est.set_proxy_vector_id(
                    conn,
                    file_id=file_id,
                    generation_hash=generation_hash,
                    atom_id=meta.get("atom_id") or "",
                    input_fingerprint=meta.get("fingerprint"),
                    proxy_vector_id=rec["id"],
                )
            # A batch atom may have had a durable prior proxy superseded (stale) but
            # produced no replacement row this run (e.g. its embed failed and was
            # skipped). Its vector was just deleted from LanceDB (it is in stale_ids),
            # so clear the dangling proxy_vector_id reference rather than let SQL keep
            # claiming a proxy that no longer exists. Atoms that DID get a replacement
            # this batch keep their freshly-recorded vector id.
            #
            # We derive the atom ids from the batch records directly rather than by
            # splitting the composite vector id, which is not a safe reversible
            # encoding (atom ids may contain underscores).
            written_atom_ids = {
                (json.loads(r["metadata"]).get("atom_id") or "") for r in new_records
            }
            for pr in proxy_records:
                clear_atom_id = pr.get("atom_id") or ""
                if clear_atom_id and clear_atom_id not in written_atom_ids:
                    est.clear_proxy_vector_id(
                        conn,
                        file_id=file_id,
                        generation_hash=generation_hash,
                        atom_id=clear_atom_id,
                    )
            conn.commit()

    async def stop(self, timeout: float = 60.0) -> None:
        """
        Stop the background processor gracefully.

        Signals the worker to shut down and waits for it to complete.
        Pending queue items ARE processed before shutdown (up to timeout).

        The ``timeout`` is ONE aggregate deadline for the whole composed
        shutdown sequence (issue #854): every awaited stage below — the
        pre-drain task gathers, the four drain phases, the worker/sweep
        cancellations, the lease-release and retry-reset maintenance calls,
        and the trailing optimize — runs with the REMAINING budget, so the
        composed worst case is the deadline itself, not a per-phase multiple
        of it. The ONE exception is the maintenance block: it reserves a
        single shared slice (min(5 s, timeout)) when it starts, so the
        lease hand-back still happens when the drain phases consumed the
        whole budget — the composed worst case is therefore the deadline
        PLUS that one slice. A stage whose budget slice expires logs its
        existing-shaped warning and the sequence proceeds; janitor/
        startup-recovery backstops own anything left un-finished.

        THE BOUND IS NOT A HARD WALL-CLOCK CEILING. A stage is bounded by
        ``asyncio.wait_for``, which CANCELS the awaited work and then
        waits for that cancellation to land: a stage whose cancellation is
        delayed (a to_thread worker finishing a statement under the SQLite
        busy_timeout, for example) can hold the sequence past its slice.
        The delay is bounded by that work, not by this budget. When the
        CALLER cancels ``stop()`` from outside (the lifespan's
        ``_stop_stage`` does that when the stage budget expires), the
        processor still reaches its terminal state: ``_stop_guarded``
        applies it from a ``finally``. What an outside cancellation can
        skip is the work that had not finished yet — the lease
        hand-back and the parked-retry reset — and the janitor and the
        next startup's recovery own those.

        Args:
            timeout: Aggregate shutdown budget (default: 60 seconds)
        """
        retry_scheduler = getattr(self, "_retry_scheduler_task", None)
        retry_backlog = getattr(self, "_retry_backlog", None)
        has_parked_retries = retry_backlog is not None and not retry_backlog.empty()
        if (
            not self._running
            and not has_parked_retries
            and (retry_scheduler is None or retry_scheduler.done())
        ):
            logger.warning("Background processor is not running")
            return
        await self._stop_guarded(self._stop_sequence(timeout))

    async def _stop_guarded(self, sequence) -> None:
        """Run the shutdown sequence, ALWAYS reaching the terminal state.

        The lifespan's ``_stop_stage`` cancels the stage task when the
        stage's budget expires, so a cancellation can arrive inside
        ``stop()`` and abort it. The processor's terminal state (the
        shutdown event, the remaining task cancellations, the registry
        clears, the permit release and ``_running = False``) must be
        applied in that case too: a half-stopped processor keeps its
        worker threads alive and its write permit held, which would
        outlive the composed envelope at interpreter exit.
        """
        try:
            await sequence
        finally:
            self._finalize_stop_state()

    async def _stop_sequence(self, timeout: float) -> None:
        """The composed shutdown sequence (the body of the old ``stop()``)."""
        logger.info("Stopping background processor...")
        deadline = time.monotonic() + timeout

        def remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        async def _bounded(awaitable, stage: str):
            # Aggregate-budget wrapper (#854): each stage gets only what is
            # left of the single deadline. Cancellation of the await cannot
            # kill a to_thread worker; those threads finish on their own
            # bounded by their SQLite busy_timeout and are skipped by the
            # bounded tail exit (lifespan shutdown) or joined at interpreter
            # exit inside the documented envelope.
            try:
                await asyncio.wait_for(awaitable, timeout=remaining())
            except asyncio.TimeoutError:
                logger.warning(
                    "Shutdown stage '%s' exceeded the aggregate stop() budget; "
                    "continuing shutdown (backstops own the remainder)",
                    stage,
                )

        # Shared maintenance budget: the shutdown-critical "hand the leases
        # back" sweeps (ingest lease release, reindex lease release, parked-
        # retry reset) are single fast UPDATEs that must not be STARVED when
        # the drain phases consumed the whole budget
        # (test_559_lease_integration: a 3 s quiescence wait burning the
        # full budget must still release the lease). ONE slice is reserved
        # when the maintenance phase STARTS and shared by every maintenance
        # call — a per-call slice would let three slow calls consume three
        # slices (worst case timeout + 3*slice), breaking the ONE-aggregate-
        # deadline contract and outrunning the lifespan wrapper's
        # remaining+5 bound. The slice is capped at the timeout itself so a
        # tiny test budget cannot stretch far past its own scale.
        maintenance_deadline: float | None = None

        async def _bounded_call(awaitable, stage: str):
            # Result-returning twin of _bounded for the maintenance calls
            # whose outcome is logged. The stage gets whatever is left of
            # the aggregate deadline; when that is exhausted it falls back
            # to the SHARED slice (never a fresh one) — so the lease hand-
            # back still happens, and the composed cost is at most
            # timeout + slice.
            nonlocal maintenance_deadline
            now = time.monotonic()
            if maintenance_deadline is None:
                maintenance_deadline = now + min(5.0, timeout)
            budget = max(0.0, max(deadline, maintenance_deadline) - now)
            try:
                return await asyncio.wait_for(awaitable, timeout=budget)
            except asyncio.TimeoutError:
                logger.warning(
                    "Shutdown stage '%s' exceeded the aggregate stop() budget; "
                    "continuing shutdown (backstops own the remainder)",
                    stage,
                )
                return None

        # Detached startup recovery owns its enqueue side effects. Cancel and
        # await it before queue draining so shutdown cannot race a new enqueue.
        startup_recovery_task = getattr(self, "_startup_recovery_task", None)
        if startup_recovery_task is not None:
            startup_recovery_task.cancel()
            await _bounded(
                asyncio.gather(startup_recovery_task, return_exceptions=True),
                "startup-recovery cancellation",
            )
            self._startup_recovery_task = None
        # Same for the detached jobs migration (issue #559): short-lived, but
        # shutdown must never race it mid-copy.
        jobs_migration_task = getattr(self, "_jobs_migration_task", None)
        if jobs_migration_task is not None:
            jobs_migration_task.cancel()
            await _bounded(
                asyncio.gather(jobs_migration_task, return_exceptions=True),
                "jobs-migration cancellation",
            )
            self._jobs_migration_task = None

        # The outer recovery task may have been cancelled while a synchronous
        # artifact sweep is still running in a worker thread. Cancel and await
        # the owned asyncio tasks so shutdown observes their cancellation and
        # never leaves an orphaned task behind. ``asyncio.to_thread`` cannot
        # interrupt the underlying call; production sweeps use a standalone
        # connection, so this gather remains bounded while that thread drains.
        artifact_sweep_tasks = getattr(self, "_artifact_sweep_tasks", None)
        if artifact_sweep_tasks:
            owned_artifact_tasks = tuple(artifact_sweep_tasks)
            for task in owned_artifact_tasks:
                if not task.done():
                    task.cancel()
            await _bounded(
                asyncio.gather(*owned_artifact_tasks, return_exceptions=True),
                "artifact-sweep cancellation",
            )
            artifact_sweep_tasks.clear()

        # Phase 1: let ingestion workers finish first. They may enqueue
        # post-index enrichment, so do not signal the enrichment worker to exit
        # until the ingestion queue has drained.
        queue_drained = True
        try:
            await asyncio.wait_for(self.queue.join(), timeout=remaining())
        except asyncio.TimeoutError:
            queue_drained = False
            logger.warning(
                "Queue did not drain within timeout, force-cancelling workers..."
            )

        if queue_drained:
            try:
                await asyncio.wait_for(
                    self.enrichment_queue.join(), timeout=remaining()
                )
            except asyncio.TimeoutError:
                logger.warning("Enrichment queue did not drain within timeout")
            # The atom (multimodal) enrichment queue is drained too, so queued
            # artifacts are not silently dropped on a graceful shutdown.
            atom_queue = getattr(self, "atom_enrichment_queue", None)
            if atom_queue is not None:
                try:
                    await asyncio.wait_for(
                        atom_queue.join(), timeout=remaining()
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "Atom enrichment queue did not drain within timeout"
                    )
        # Phase 1b (issue #559): in lease mode, let workers drain the durable
        # queue before the shutdown flag stops claiming — the graceful
        # analogue of "pending queue items ARE processed before shutdown".
        # Deferred (run_after in the future) rows are excluded from the wait
        # (no worker can claim them mid-deferral); they survive as pending
        # and resume on the next lease-enabled boot.
        if getattr(self, "_ingest_lease_enabled", False):
            try:
                await asyncio.wait_for(
                    self._wait_ingest_jobs_settled(), timeout=remaining()
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Ingestion jobs did not settle within timeout; "
                    "unclaimed leases will be released for the next boot"
                )
        self.shutdown_event.set()
        if self._worker_tasks:
            for task in self._worker_tasks:
                task.cancel()
            await _bounded(
                asyncio.gather(*self._worker_tasks, return_exceptions=True),
                "worker cancellation",
            )
        if self._enrichment_worker_task:
            self._enrichment_worker_task.cancel()
            await _bounded(
                asyncio.gather(
                    self._enrichment_worker_task, return_exceptions=True
                ),
                "enrichment worker cancellation",
            )
        atom_task = getattr(self, "_atom_enrichment_worker_task", None)
        if atom_task:
            atom_task.cancel()
            await _bounded(
                asyncio.gather(atom_task, return_exceptions=True),
                "atom worker cancellation",
            )
        if self._vector_delete_sweep_task:
            self._vector_delete_sweep_task.cancel()
            await _bounded(
                asyncio.gather(
                    self._vector_delete_sweep_task, return_exceptions=True
                ),
                "vector delete sweep cancellation",
            )
        if getattr(self, "_artifact_delete_sweep_task", None):
            self._artifact_delete_sweep_task.cancel()
            await _bounded(
                asyncio.gather(
                    self._artifact_delete_sweep_task, return_exceptions=True
                ),
                "artifact delete sweep cancellation",
            )
        if self._reindex_worker_task:
            self._reindex_start_gate.set()
            self._reindex_worker_task.cancel()
            await _bounded(
                asyncio.gather(
                    self._reindex_worker_task, return_exceptions=True
                ),
                "reindex worker cancellation",
            )
            # Reindex lifecycle ownership (issue #513 W12, legacy mode only):
            # with the worker cancelled, a 'running' job row would be
            # abandoned forever — mark it 'interrupted' (terminal,
            # operator-visible). In lease mode (issue #559 stage 3) the
            # janitor owns settlement, so the marking is retired here and the
            # held reindex leases are released below instead.
            if not getattr(self, "_reindex_lease_enabled", False):
                await _bounded(
                    asyncio.to_thread(
                        self._mark_running_reindex_jobs_interrupted,
                        "Interrupted by processor shutdown",
                    ),
                    "reindex interruption marking",
                )
        # Deferred-retry scheduler (issue #513 W11): cancel the deliverer, then
        # discard any still-pending tickets with a warning — shutdown never
        # hangs on the backlog and never silently delivers post-stop retries.
        if getattr(self, "_retry_scheduler_task", None):
            self._retry_scheduler_task.cancel()
            await _bounded(
                asyncio.gather(
                    self._retry_scheduler_task, return_exceptions=True
                ),
                "retry scheduler cancellation",
            )
            self._retry_scheduler_task = None
        if getattr(self, "_orphan_rescan_task", None):
            self._orphan_rescan_task.cancel()
            await _bounded(
                asyncio.gather(
                    self._orphan_rescan_task, return_exceptions=True
                ),
                "orphan rescan cancellation",
            )
            self._orphan_rescan_task = None
        if getattr(self, "_ingest_janitor_task", None):
            self._ingest_janitor_task.cancel()
            await _bounded(
                asyncio.gather(
                    self._ingest_janitor_task, return_exceptions=True
                ),
                "ingest janitor cancellation",
            )
            self._ingest_janitor_task = None
        # Shutdown lease release (issue #559): after the workers are gone, a
        # still-'running' ingestion row would wait out the reclaim timeout on
        # the next boot for no reason — hand every lease back immediately.
        if getattr(self, "_ingest_lease_enabled", False):
            try:
                released = await _bounded_call(
                    asyncio.to_thread(self._release_all_ingest_leases),
                    "ingest lease release",
                )
                if released:
                    logger.info(
                        "Released %d ingestion lease(s) at shutdown", released
                    )
            except Exception:  # noqa: BLE001 — janitor reclaims on next boot
                logger.warning("Shutdown lease release failed", exc_info=True)
        # Same shutdown release for the reindex queue (issue #559 stage 3).
        if getattr(self, "_reindex_lease_enabled", False):
            try:
                released = await _bounded_call(
                    asyncio.to_thread(self._release_reindex_leases),
                    "reindex lease release",
                )
                if released:
                    logger.info(
                        "Released %d reindex lease(s) at shutdown", released
                    )
            except Exception:  # noqa: BLE001 — janitor reclaims on next boot
                logger.warning(
                    "Reindex shutdown lease release failed", exc_info=True
                )
        # Guarded like every other lifecycle attribute above: ``stop`` must be
        # safe on partially constructed instances (tests and shutdown paths
        # build minimal processors without running ``__init__``).
        retry_backlog = getattr(self, "_retry_backlog", None)
        if retry_backlog is not None:
            pending_retries = retry_backlog.qsize()
            if pending_retries:
                # Issue #702 / P02-SK2-12: a discarded ticket's file must not
                # stay stuck mid-attempt forever. Drain the backlog, collect
                # the INGESTION tickets (TaskItem doubles carry file_id;
                # enrichment tickets keep their own status contract) and
                # reset their files rows to the recoverable state BEFORE the
                # next startup recovery. NOT gated on any lease switch — the
                # legacy retry path is exactly the surface that parks
                # tickets. A ticket the scheduler already took off the
                # backlog is reset by its cancellation path instead.
                parked_tickets: list[_RetryTicket] = []
                while True:
                    try:
                        ticket = retry_backlog.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    parked_tickets.append(ticket)
                    retry_backlog.task_done()
                parked_file_ids = [
                    file_id
                    for ticket in parked_tickets
                    for file_id in self._parked_retry_file_ids(ticket)
                ]
                async def reset_parked_retries() -> int | None:
                    try:
                        return await self._reset_parked_retry_files(parked_file_ids)
                    finally:
                        for ticket in parked_tickets:
                            await self._reset_parked_retry_ticket(
                                ticket, reset_files=False
                            )

                files_reset = None
                try:
                    files_reset = await _bounded_call(
                        reset_parked_retries(),
                        "parked-retry file reset",
                    )
                except Exception:  # noqa: BLE001 — best-effort recovery hint
                    logger.warning(
                        "Could not reset parked-retry files at shutdown; "
                        "startup recovery remains the backstop",
                        exc_info=True,
                    )
                if files_reset is not None:
                    logger.warning(
                        "Discarding %d pending deferred retry ticket(s) at "
                        "shutdown; reset %d parked file(s) to 'pending' for "
                        "startup recovery",
                        pending_retries,
                        files_reset,
                    )
                else:
                    logger.warning(
                        "Discarding %d pending deferred retry ticket(s) at "
                        "shutdown; attempted to reset %d parked file(s) to "
                        "'pending' for startup recovery",
                        pending_retries,
                        len(parked_file_ids),
                    )

        # Phase 3: Flush optimize on VectorStore if available. The optimize
        # stays on the MAIN event loop under the remaining budget (#854 /
        # #799 AC12): flush_optimize serializes on an asyncio write lock
        # bound to this loop, and the underlying table.optimize() runs on
        # LanceDB's native async runtime — a timed-out continuation is never
        # a Python ThreadPoolExecutor worker, so it contributes nothing to
        # the interpreter-exit join.
        if (
            hasattr(self.processor, "vector_store")
            and self.processor.vector_store is not None
        ):
            try:
                from app.config import settings as _settings

                if _settings.optimize_on_shutdown:
                    await _bounded(
                        self.processor.vector_store.flush_optimize(),
                        "vector store optimize",
                    )
            except Exception as e:
                logger.warning("Failed to flush vector store on shutdown: %s", e)

        # Keep shutdown safe for the minimal processor doubles used by tests and
        # partial-construction paths that predate these ownership registries.
        for state_name in (
            "_recovery_file_ids",
            "_queued_file_ids",
            "_reindex_job_ids",
        ):
            state = getattr(self, state_name, None)
            if state is not None:
                state.clear()
        # issue #704 review (PRR-009): release the pool-carried permit so
        # post-stop writers return to the documented no-serialization
        # contract instead of acquiring an orphaned loop-bound semaphore.
        if getattr(self.processor, "pool", None) is not None:
            self.processor.pool.write_permit = None
        self.processor._write_semaphore = None
        self._write_semaphore = None
        self._running = False
        logger.info("Background processor stopped")

    def _finalize_stop_state(self) -> None:
        """Apply the processor's terminal state (idempotent).

        Called on the normal shutdown path AND from ``_stop_guarded``'s
        ``finally``, so an outside cancellation cannot skip it. It SIGNALS
        the shutdown (the workers must stop), CANCELS the tasks that are
        still owned, clears the ownership registries, releases the write
        permit and clears the running flag. The cancellations are issued
        without awaiting them: the shutdown sequence's own ordered
        cancellations have already run on the normal path, and on the
        cancellation path there is no time left to await.
        """
        # The terminal state must never raise: a failing shutdown_event.set()
        # must not abort the cleanup that follows.
        with suppress(Exception):
            self.shutdown_event.set()
        for attr in (
            "_worker_tasks",
            "_enrichment_worker_task",
            "_atom_enrichment_worker_task",
            "_vector_delete_sweep_task",
            "_artifact_delete_sweep_task",
            "_reindex_worker_task",
            "_retry_scheduler_task",
            "_orphan_rescan_task",
            "_ingest_janitor_task",
            # The pre-drain tasks the sequence owns as well: an outside
            # cancellation can land BETWEEN their cancellation steps, so
            # the finalizer must cover them too.
            "_startup_recovery_task",
            "_jobs_migration_task",
            "_artifact_sweep_tasks",
        ):
            owned = getattr(self, attr, None)
            if owned is None:
                continue
            tasks = owned if isinstance(owned, (list, tuple, set)) else [owned]
            for task in tasks:
                # Best effort: a task whose cancel() raises must not stop
                # the remaining tasks from being cancelled.
                with suppress(Exception):
                    if not task.done():
                        task.cancel()
        # partial-construction paths that predate these ownership registries.
        for state_name in (
            "_recovery_file_ids",
            "_queued_file_ids",
            "_reindex_job_ids",
        ):
            state = getattr(self, state_name, None)
            if state is not None:
                state.clear()
        # issue #704 review (PRR-009): release the pool-carried permit so
        # post-stop writers return to the documented no-serialization
        # contract instead of acquiring an orphaned loop-bound semaphore.
        if getattr(self.processor, "pool", None) is not None:
            self.processor.pool.write_permit = None
        self.processor._write_semaphore = None
        self._write_semaphore = None
        self._running = False

    async def check_enqueue_maintenance(
        self, conn: Optional[sqlite3.Connection] = None
    ) -> None:
        """Reject ingestion during maintenance before a caller publishes a file.

        ``conn``: a connection the caller already holds (issue #1217); a
        cache-miss flag read runs on it instead of a pooled checkout. It is
        only forwarded to a read whose signature accepts it; a provider
        whose read lacks the keyword is called exactly as before (its own
        checkout), so maintenance stays enforced for every provider.
        """
        if not self.maintenance_service:
            return
        # Keep the flag's SQLite read off the event loop and use the TTL
        # cache when available (older maintenance providers expose get_flag).
        try:
            read = (
                getattr(self.maintenance_service, "get_flag_cached", None)
                or self.maintenance_service.get_flag
            )
            if conn is not None and _accepts_conn_kwarg(read):
                flag = await asyncio.to_thread(read, conn=conn)
            else:
                flag = await asyncio.to_thread(read)
        except Exception:
            logger.warning(
                "maintenance flag read failed during enqueue; failing open",
                exc_info=True,
            )
            return
        if flag and flag.enabled:
            raise DocumentProcessingError("Maintenance mode prevents enqueueing")

    async def enqueue(
        self,
        file_path: str,
        vault_id: int,
        source: str = "upload",
        email_subject: Optional[str] = None,
        email_sender: Optional[str] = None,
        file_id: Optional[int] = None,
        file_hash: Optional[str] = None,
        *,
        _maintenance_checked: bool = False,
        _recovery_claim: bool = False,
        _dedupe_existing_job: bool = False,
        conn: Optional[sqlite3.Connection] = None,
        attempt_metadata: Optional[dict[str, Any]] = None,
    ) -> bool:
        """
        Add a file to the processing queue.

        Args:
            file_path: Path to the file to process
            vault_id: Vault to associate the file with
            source: Source of the file ('upload', 'scan', 'email')
            email_subject: Subject line for email-sourced files
            email_sender: Sender address for email-sourced files
            file_id: When provided, the worker calls
                ``DocumentProcessor.process_existing_file`` against this row
                instead of ``process_file``. Used by the async upload route
                so duplicate detection and row insertion do not run twice.
            file_hash: Content hash already computed by the enqueueing route
                (issue #513 W8 — single content hash). When provided it is
                passed through to ``process_existing_file`` so the file is
                hashed once; reindex/recovery callers leave it None and the
                processor computes it.
            conn: A connection the caller already holds (the upload route's
                request-scoped ``Depends(get_db)`` connection, issue #1217).
                The maintenance-flag read (on a cache miss) and the durable
                job-row insert run on it instead of checking out a second
                pooled connection; the caller keeps ownership.

        Note:
            If the processor is not running, the item will still be queued
            and processed when start() is called.

        Returns:
            ``True`` when the file is queued — including when a path-level
            dedupe suppressed a duplicate insert because an equivalent
            non-terminal job already holds the slot (issue #693) — or
            ``False`` when the file is already owned by the recovery path,
            or when ``_dedupe_existing_job`` is set and a non-terminal
            ingestion job already covers this file_id (issue #702 /
            P02-SK2-14: the admin retry route's "already_in_progress"
            answer; a second job row would double-queue the file).
        """
        reservation_added = False
        if file_id is not None:
            # issue #783: a fresh enqueue (retry-after-cancel, re-upload)
            # must not inherit a stale cancel request — the registry entry
            # belongs to the cancelled generation only. The clear itself is
            # deferred to the accepted-work paths below (lease insert /
            # legacy put): an enqueue that answers ``already_in_progress``
            # without inserting anything must leave the cancel mark of the
            # in-flight generation intact (PR #858 feedback round, OOB F-007).
            async with self._active_file_ids_lock:
                if _recovery_claim:
                    if file_id not in self._recovery_file_ids:
                        if (
                            file_id in self._active_file_ids
                            or file_id in self._queued_file_ids
                        ):
                            return False
                        self._recovery_file_ids.add(file_id)
                        reservation_added = True
                elif file_id in self._recovery_file_ids:
                    logger.debug(
                        "Skipping route enqueue for file_id=%s claimed by recovery",
                        file_id,
                    )
                    return False

        if not _maintenance_checked:
            try:
                await self.check_enqueue_maintenance(conn=conn)
            except DocumentProcessingError:
                if reservation_added:
                    await self._release_recovery_file(file_id)
                raise
        job_id: Optional[int] = None
        job_insert_suppressed = False
        insert_failed = False
        if getattr(self, "_ingest_lease_enabled", False):
            # Durable claim row first (issue #559): the jobs row is the
            # authoritative queue entry; the asyncio.Queue below is only the
            # legacy transport and this method's return contract. A failed
            # insert falls back to the legacy transport for this item.
            payload = {
                "file_path": file_path,
                "vault_id": vault_id,
                "source": source,
                "email_subject": email_subject,
                "email_sender": email_sender,
                "file_id": file_id,
                "file_hash": file_hash,
            }
            if _recovery_claim:
                payload["recovery_claim"] = True
            if file_id is None:
                # Path-based item (scan / email attachment): carry a
                # normalized dedupe key (issue #693 / T1-27-S-05). The
                # enqueue-side window is the only layer that sees every
                # producer — the watcher's files-row check cannot help
                # before a worker creates the row — and the normalized key
                # keeps the dedupe independent of the path form (relative
                # vs resolved) each producer used.
                payload["path_key"] = os.path.normcase(os.path.abspath(file_path))

            caller_conn = conn

            def _insert_job() -> "int | None | str":
                # Returns the new job id; None when a path-level dedupe
                # suppressed the insert (issue #693); or the marker
                # "in_progress" when the file-scoped dedupe (issue #702 /
                # P02-SK2-14) found a non-terminal job covering this file.
                # The dedupe check, recovery ownership assert, and insert share
                # ONE BEGIN IMMEDIATE so concurrent callers cannot publish work
                # after the file row changed hands (issue #1309).
                with (
                    nullcontext(caller_conn)
                    if caller_conn is not None
                    else self.processor.pool.connection()
                ) as conn:
                    owned = not conn.in_transaction
                    if owned:
                        conn.execute("BEGIN IMMEDIATE")
                    else:
                        conn.execute("SAVEPOINT ingest_attempt_enqueue")
                    try:
                        if _recovery_claim and file_id is not None:
                            owned_row = conn.execute(
                                "UPDATE files SET phase='queued' WHERE id=? "
                                "AND status='pending' AND phase='queued'",
                                (file_id,),
                            )
                            if _affected_rows(owned_row) == 0:
                                if owned:
                                    conn.rollback()
                                else:
                                    conn.execute(
                                        "ROLLBACK TO SAVEPOINT ingest_attempt_enqueue"
                                    )
                                    conn.execute(
                                        "RELEASE SAVEPOINT ingest_attempt_enqueue"
                                    )
                                return _OWNERSHIP_LOST
                        if _dedupe_existing_job and file_id is not None:
                            row = conn.execute(
                                "SELECT 1 FROM jobs WHERE queue = ? "
                                "AND status IN ('pending', 'running') "
                                "AND CAST(json_extract(CASE WHEN json_valid(payload_json) "
                                "THEN payload_json END, '$.file_id') AS INTEGER) = ? LIMIT 1",
                                (INGESTION_QUEUE, file_id),
                            ).fetchone()
                            if row is not None:
                                if owned:
                                    conn.commit()
                                else:
                                    conn.execute("RELEASE SAVEPOINT ingest_attempt_enqueue")
                                return "in_progress"
                        lease = self._make_ingest_lease(conn)
                        if file_id is None:
                            inserted: Optional[int] = lease.enqueue_deduped(
                                INGESTION_QUEUE,
                                payload,
                                path_key=payload["path_key"],
                            )
                        else:
                            inserted = lease.enqueue(INGESTION_QUEUE, payload)
                        if inserted is not None and file_id is not None:
                            if attempt_metadata is not None:
                                _record_ingest_attempt(conn, file_id, vault_id, attempt_metadata, inserted)
                            elif _recovery_claim:
                                attempt_id = _unsettled_legacy_attempt(conn, file_id, vault_id)
                                if attempt_id is not None:
                                    conn.execute(
                                        "UPDATE file_ingest_attempts SET job_id=? WHERE id=?",
                                        (inserted, attempt_id),
                                    )
                        if owned:
                            conn.commit()
                        else:
                            conn.execute("RELEASE SAVEPOINT ingest_attempt_enqueue")
                        return inserted
                    except BaseException:
                        if owned:
                            conn.rollback()
                        else:
                            conn.execute("ROLLBACK TO SAVEPOINT ingest_attempt_enqueue")
                            conn.execute("RELEASE SAVEPOINT ingest_attempt_enqueue")
                        raise

            try:
                outcome = await asyncio.to_thread(_insert_job)
            except Exception:  # noqa: BLE001 — degrade to legacy transport
                logger.warning(
                    "Jobs-row insert failed (path_len=%d); using in-memory "
                    "queue only",
                    len(str(file_path)),
                    exc_info=True,
                )
                logger.debug("Jobs-row insert failed for %s", file_path)
                outcome = None
                # An insert EXCEPTION is not a dedupe suppression: with no
                # durable row created, the legacy in-memory put below is the
                # item's only queue entry — fall through to it exactly as
                # the pre-#702 contract did (round-2 review finding 1:
                # collapsing the two None causes silently dropped the work
                # behind a True return).
                insert_failed = True
            if outcome == _OWNERSHIP_LOST:
                if reservation_added:
                    await self._release_recovery_file(file_id)
                return False
            if outcome == "in_progress":
                # A non-terminal job already covers this file (issue #702):
                # the work is queued — report that instead of inserting a
                # second row.
                if reservation_added:
                    await self._release_recovery_file(file_id)
                logger.debug(
                    "Non-terminal ingestion job already covers "
                    "file_id=%s; reporting already-in-progress",
                    file_id,
                )
                return False
            job_id = outcome
            if job_id is None and not insert_failed:
                job_insert_suppressed = True
        task = TaskItem(
            file_path=file_path,
            attempt=1,
            source=source,
            email_subject=email_subject,
            email_sender=email_sender,
            vault_id=vault_id,
            file_id=file_id,
            file_hash=file_hash,
            recovery_claim=_recovery_claim,
            job_id=job_id,
            attempt_recorded=(
                asyncio.Event() if job_id is None and file_id is not None and attempt_metadata is not None else None
            ),
        )
        if job_insert_suppressed:
            # An equivalent non-terminal job already holds this path's
            # ingestion slot (issue #693 / T1-27-S-05): the file IS queued,
            # just not twice. No in-memory put — that would double-process
            # the row the lease already owns.
            logger.debug("Path already holds a queued ingestion job: %s", file_path)
            return True
        if job_id is not None:
            # Lease mode: the DB row is the queue entry; workers poll-claim it.
            # No in-memory put — a put here would double-process the row.
            # Work accepted: the stale cancel of a previous generation is
            # discarded now (deferred from the top of enqueue — see above).
            if file_id is not None:
                self.processor.clear_cancel(file_id)
            logger.debug(f"Enqueued file to jobs lease: {file_path} (job_id={job_id})")
            return True
        if _recovery_claim and file_id is not None and self.processor.pool is not None:
            def restore_attempt() -> int | None:
                with self.processor.pool.connection() as attempt_conn:
                    return _unsettled_legacy_attempt(attempt_conn, file_id, vault_id)

            try:
                task.user_attempt_id = await asyncio.to_thread(restore_attempt)
            except Exception:
                logger.warning("Could not restore ingestion attempt for file %s", file_id, exc_info=True)
        if _recovery_claim and file_id is not None:
            if not await self._recovery_owner_is_pending(file_id):
                if reservation_added:
                    await self._release_recovery_file(file_id)
                return False
        if file_id is not None:
            async with self._active_file_ids_lock:
                self._mark_file_queued_locked(file_id)
        try:
            if file_id is not None:
                self.processor.clear_cancel(file_id)
            await self.queue.put(task)
        except BaseException:
            if file_id is not None:
                async with self._active_file_ids_lock:
                    self._unmark_file_queued_locked(file_id)
            if reservation_added:
                await self._release_recovery_file(file_id)
            raise
        if file_id is not None and attempt_metadata is not None:
            def _record_legacy_attempt() -> int:
                with (
                    nullcontext(conn) if conn is not None else self.processor.pool.connection()
                ) as attempt_conn:
                    owned = not attempt_conn.in_transaction
                    try:
                        attempt_id = _record_ingest_attempt(attempt_conn, file_id, vault_id, attempt_metadata, None)
                        if owned:
                            attempt_conn.commit()
                        return attempt_id
                    except BaseException:
                        if owned and attempt_conn.in_transaction:
                            attempt_conn.rollback()
                        raise

            await _finish_accepted_attempt(task, lambda: asyncio.to_thread(_record_legacy_attempt))
        logger.debug(f"Enqueued file: {file_path} (file_id={file_id})")
        return True

    def request_ingest_cancel(self, file_id: int) -> None:
        """Request cancellation of an in-flight document ingest (issue #783).

        Synchronous BY CONTRACT — the cancel route calls this without
        ``await``. Marks the DocumentProcessor's cancel registry (observed by
        the between-steps gates inside both ingest paths) and cancels any
        still-QUEUED items for the file via the existing #516 machinery
        (in-memory TaskItems + pending ``jobs`` rows in lease mode); an item
        a worker already claimed is cancelled at its next gate seam.
        """
        self.processor.request_cancel(file_id)
        self.cancel_pending_jobs(file_id=file_id)

    def clear_ingest_cancel(self, file_id: int) -> None:
        """Inverse of :meth:`request_ingest_cancel` for refused/failed route
        flips (issue #783 review re-gate Critical): discards the registry
        mark so a refused request leaves no cancel state behind.

        Queued-intent restore is intentionally NOT attempted here: on the
        refused path the files row has already settled (indexed/partial/
        error), which means its queued item was claimed and completed — no
        pending rows remain to restore. The duplicate-queued-item edge is
        covered by the #516 worker-skip contract plus the fresh-enqueue
        clear in :meth:`enqueue`.
        """
        self.processor.clear_cancel(file_id)

    async def _handle_cancellation(
        self, task: TaskItem, exc: Optional[IngestCancelledError] = None
    ) -> None:
        """Unwind a cancelled ingest (issue #783) — no retry, no 'error'.

        The registry flip already happened route-side; the processor's
        rollback (guarded status UPDATE + vector/atom cleanup + terminal
        phase) is idempotent, so this runs it for the worker-side decision
        points (gate A/B, finalize guard, failure-raced-cancel) alike. The
        scan/sync path's TaskItem carries ``file_id=None`` (the processor
        assigns the row mid-run), so the exception's own ``file_id`` is the
        authoritative anchor there — without it the terminal phase would
        never land on that path.
        """
        logger.info(
            "Cancelling ingestion task (file_id=%s, path_len=%d)",
            task.file_id,
            len(task.file_path),
        )
        logger.debug(
            "Cancelling ingestion task for %s (file_id=%s)",
            task.file_path,
            task.file_id,
        )
        file_id = task.file_id
        if file_id is None and exc is not None:
            file_id = exc.file_id
        if file_id is not None:
            await self.processor.rollback_cancelled_ingest(file_id)

    def _cancel_pending_jobs_lease_active(self) -> bool:
        """True when queued work lives in the jobs table (issue #559 lease mode)."""
        return bool(
            getattr(self, "_ingest_lease_enabled", False)
            and self.processor is not None
            and self.processor.pool is not None
        )

    def _cancel_pending_jobs_rows(self, **match: object) -> int:
        """Lease-mode jobs-row cancellation pass (sync, blocking pooled SQL).

        Runs on whatever thread calls it — ``cancel_pending_jobs_async`` runs
        it on a worker thread via ``asyncio.to_thread`` so the blocking pooled
        checkout never lands on the event loop (issue #786). Never raises.
        """
        cancelled = 0
        try:
            with self.processor.pool.connection() as conn:
                rows = conn.execute(
                    "SELECT id, payload_json FROM jobs "
                    "WHERE queue = ? AND status = 'pending'",
                    (INGESTION_QUEUE,),
                ).fetchall()
                for row in rows:
                    payload = _load_job_payload(row["payload_json"])
                    if payload is None:
                        continue
                    if not all(
                        payload.get(key) == value for key, value in match.items()
                    ):
                        continue
                    conn.execute(
                        "UPDATE jobs SET status = 'cancelled', "
                        "worker_id = NULL, heartbeat_at = NULL, "
                        "completed_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (row["id"],),
                    )
                    cancelled += 1
                conn.commit()
        except Exception as exc:  # noqa: BLE001 — must never raise
            logger.warning(
                "cancel_pending_jobs jobs-row pass failed after %d item(s): %s",
                cancelled,
                exc,
            )
        if cancelled:
            logger.info(
                "Cancelled %d queued ingestion job row(s) matching %s",
                cancelled,
                match,
            )
        return cancelled

    def _cancel_pending_jobs_queue(self, **match: object) -> int:
        """In-memory queue drain (sync; MUST run on the event-loop thread).

        ``asyncio.Queue`` is not thread-safe and the drain-and-refill is
        deliberately atomic with respect to the event-loop workers (see
        ``cancel_pending_jobs``), so this helper is only ever called inline
        from the event loop — never through ``asyncio.to_thread``.
        """
        cancelled = 0
        try:
            drained: List[TaskItem] = []
            while True:
                try:
                    drained.append(self.queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            for item in drained:
                if all(
                    getattr(item, key, None) == value for key, value in match.items()
                ):
                    item.cancelled = True
                    cancelled += 1
                # Balance the unfinished-task bookkeeping for the get_nowait
                # above, then requeue in FIFO order (capacity was freed by the
                # get, so put_nowait cannot hit QueueFull here).
                self.queue.task_done()
                self.queue.put_nowait(item)
        except Exception as exc:  # noqa: BLE001 — must never raise
            logger.warning(
                "cancel_pending_jobs(%s) failed after %d item(s): %s",
                match,
                cancelled,
                exc,
            )
        if cancelled:
            logger.info(
                "Cancelled %d queued ingestion task(s) matching %s",
                cancelled,
                match,
            )
        return cancelled

    def cancel_pending_jobs(self, **match: object) -> int:
        """Best-effort cancellation of queued, not-yet-started ingestion tasks
        (issue #516 / DRAFT-023).

        Marks every :class:`TaskItem` still sitting on the ingestion queue
        whose attributes match ``match`` (e.g. ``file_id=42`` — each keyword
        must compare equal on the item) as ``cancelled``. The worker-skip
        contract: the ingestion worker checks the flag at the top of item
        handling and drops cancelled items without processing them; the
        enqueueing side (draft promotion compensation) has already deleted the
        ``files`` row and the bytes, and the worker's existing missing-file
        failure path remains as a second guard for an item a worker already
        claimed past the flag check. Only the ingestion queue is scanned —
        enrichment/reindex queues hold post-index work, never a
        not-yet-started ingestion. Matching applies only to items still
        QUEUED: one already claimed by a worker is past cancellation.

        Lease mode (issue #559): queued-but-unclaimed work lives in the jobs
        table, not on the in-memory queue; the jobs-row pass runs directly on
        the calling thread (blocking pooled checkout included).

        ``asyncio.Queue`` supports no removal, so the queue is drained and
        refilled in FIFO order. This method is deliberately synchronous — it
        never awaits, so the drain-and-refill is atomic with respect to the
        event-loop workers (no coroutine can run mid-drain and observe a
        partially drained queue, and a concurrently-blocked producer cannot
        interleave). ``task_done()``/``put_nowait()`` pairs keep the
        ``queue.join()`` unfinished-task bookkeeping balanced. Async callers
        that must not block the event loop use ``cancel_pending_jobs_async``.

        An empty ``match`` is a caller bug (it would match everything) and is
        refused. Never raises — a cancellation failure is logged and the
        count so far is returned — because callers invoke it from
        failure-path compensation where a second exception would mask the
        original one.

        Returns the number of items marked cancelled.
        """
        if not match:
            logger.error("cancel_pending_jobs called with an empty match; refusing")
            return 0
        if self._cancel_pending_jobs_lease_active():
            return self._cancel_pending_jobs_rows(**match)
        return self._cancel_pending_jobs_queue(**match)

    async def cancel_pending_jobs_async(self, **match: object) -> int:
        """Async twin of :meth:`cancel_pending_jobs` (issue #786).

        In lease mode (``ingestion_job_lease_enabled=True``, the default) the
        jobs-row pass performs a blocking pooled checkout plus SQL; running
        that on the event loop froze every request whenever
        ``_compensate`` cancelled under a busy pool, and the surrounding
        ``move_on_after`` timeout could not interrupt a blocking sync call.
        This variant runs the jobs-row pass on a worker thread via
        ``asyncio.to_thread``, so the timeout is enforceable at the await.
        The in-memory queue drain still runs inline on the event loop —
        ``asyncio.Queue`` is not thread-safe and the drain must stay atomic
        with respect to loop workers.

        An empty ``match`` is refused exactly like the sync method. Never
        raises; returns the number of items/rows cancelled.
        """
        if not match:
            logger.error(
                "cancel_pending_jobs_async called with an empty match; refusing"
            )
            return 0
        if self._cancel_pending_jobs_lease_active():
            return await asyncio.to_thread(self._cancel_pending_jobs_rows, **match)
        return self._cancel_pending_jobs_queue(**match)

    async def enqueue_enrichment(self, item: EnrichmentTaskItem) -> None:
        """Add a post-index enrichment job to the enrichment queue."""
        await self.enrichment_queue.put(item)
        logger.debug("Enqueued enrichment for file_id=%s", item.file_id)

    async def enqueue_reindex(self, job_id: int) -> None:
        """Add a reindex job to the reindex queue.

        Lease mode (issue #559 stage 3) is a no-op here: the durable ``jobs``
        row the route inserted IS the work order, and the lease worker claims
        it straight from the DB.
        """
        if getattr(self, "_reindex_lease_enabled", False):
            return
        job_id = int(job_id)
        if job_id in self._reindex_job_ids:
            logger.debug("Skipping duplicate reindex enqueue for job_id=%s", job_id)
            return
        self._reindex_job_ids.add(job_id)
        try:
            await self.reindex_queue.put(ReindexTaskItem(job_id=job_id))
        except BaseException:
            self._reindex_job_ids.discard(job_id)
            raise
        logger.debug("Enqueued reindex job: %s", job_id)

    async def _worker_loop(self) -> None:
        """
        Main worker loop that processes items from the queue.

        Continuously processes tasks until shutdown_event is set AND queue is empty.
        Ensures all pending tasks are processed before shutdown.
        Handles retries with exponential backoff on failure.

        Dual transport (issue #559): legacy in-memory TaskItems (flag off,
        pool-less tests, or an item whose jobs-row insert failed) are consumed
        from the queue exactly as before; when the lease is enabled, an idle
        poll claims the oldest claimable ingestion row from the shared jobs
        table and processes it under its lease.
        """
        worker_id = f"ingest-{uuid.uuid4().hex[:8]}"
        while True:
            # Check if we should shutdown: shutdown_event is set AND queue is empty
            if self.shutdown_event.is_set() and self.queue.empty():
                break

            task = None
            try:
                # Wait for task with timeout to check shutdown periodically.
                # In lease mode the poll doubles as the claim tick, so the
                # idle wait is short.
                task = await asyncio.wait_for(
                    self.queue.get(),
                    timeout=(
                        0.25 if getattr(self, "_ingest_lease_enabled", False) else 0.5
                    ),
                )
            except asyncio.TimeoutError:
                task = None

            if task is not None:
                # E3 admission (issue #518): ingestion work shares the background
                # device budget. Under interactive pressure the admit is rejected
                # (foreground preference) — defer through the retry scheduler.
                # Balanced bookkeeping (swarm review F-007): the get() above
                # consumed a join() unit, so task_done() must run on EVERY path
                # that does not reach _process_task_wrapper (whose finally calls
                # it); the re-delivery is a producer-side put by the scheduler,
                # never an inline re-put from this consumer.
                try:
                    async with get_admission_controller().admit(
                        AdmissionClass.BACKGROUND, foreground=False
                    ):
                        await self._process_task_wrapper(task)
                except AdmissionRejected as exc:
                    self.queue.task_done()
                    if not self._schedule_retry(queue=self.queue, item=task, delay=0.5):
                        # Retry backlog full or shutdown began: fail the task
                        # outright rather than wedge the queue drain.
                        logger.error(
                            "Ingestion admission deferral (path_len=%d) "
                            "could not be scheduled (retry backlog full or "
                            "shutdown); treating as permanent failure",
                            len(task.file_path),
                        )
                        logger.debug(
                            "Ingestion admission deferral for %s could not be "
                            "scheduled",
                            task.file_path,
                        )
                        self._mark_task_permanently_failed(
                            task, f"admission rejected: {exc.reason}"
                        )
                continue

            # Lease transport (issue #559): claim-driven processing. Gated on
            # the migration barrier so no claim is served before the boot
            # migration has created the rows (Round-2 R2-3).
            if getattr(self, "_ingest_lease_enabled", False) is False:
                continue
            if self.shutdown_event.is_set():
                continue
            barrier = getattr(self, "_jobs_barrier", None)
            if barrier is not None and not barrier.is_set():
                await barrier.wait()
            job = await self._claim_next_ingest_job(worker_id)
            if job is None:
                await self._release_terminal_durable_scan_holders()
                continue
            await self._process_ingest_job_row(job, worker_id)

    async def _enrichment_worker_loop(self) -> None:
        """Process optional enrichment after base indexing completes."""
        while True:
            if self.shutdown_event.is_set() and self.enrichment_queue.empty():
                break
            try:
                item = await asyncio.wait_for(self.enrichment_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            try:
                async with get_admission_controller().admit(
                    AdmissionClass.BACKGROUND, foreground=False
                ):
                    await self.processor.run_enrichment_job(
                        file_id=item.file_id,
                        file_path=item.file_path,
                        vault_id=item.vault_id,
                        file_hash=item.file_hash,
                        chunks=item.chunks,
                        document_text=item.document_text,
                    )
            except Exception:
                logger.exception("Enrichment job failed for file_id=%s", item.file_id)
                if self.shutdown_event.is_set():
                    logger.warning(
                        "Enrichment failed for file_id=%s during shutdown, not requeuing",
                        item.file_id,
                    )
                    continue
                if item.attempt < self.max_retries:
                    delay = self.retry_delay * (2**item.attempt)
                    logger.warning(
                        "Enrichment failed for file_id=%s, retrying in %ss "
                        "(attempt %s/%s)",
                        item.file_id,
                        delay,
                        item.attempt + 1,
                        self.max_retries,
                    )
                    # Deferred retry (issue #513 W11 / RC-6): the backoff runs in
                    # the dedicated scheduler, NOT in this worker's consume
                    # slot, so other queued jobs keep being processed and the
                    # requeue can never self-deadlock a full bounded queue.
                    new_item = EnrichmentTaskItem(
                        file_id=item.file_id,
                        file_path=item.file_path,
                        vault_id=item.vault_id,
                        file_hash=item.file_hash,
                        chunks=item.chunks,
                        document_text=item.document_text,
                        attempt=item.attempt + 1,
                    )
                    if not self._schedule_retry(
                        queue=self.enrichment_queue, item=new_item, delay=delay
                    ):
                        # Retry backlog full (or shutdown began): escalate to
                        # the permanent-failure path instead of blocking.
                        logger.error(
                            "Enrichment retry for file_id=%s could not be "
                            "scheduled (retry backlog full); treating as "
                            "permanent failure",
                            item.file_id,
                        )
                else:
                    logger.error(
                        "Enrichment permanently failed for file_id=%s after %s attempts",
                        item.file_id,
                        self.max_retries,
                    )
            finally:
                self.enrichment_queue.task_done()

    async def _reindex_worker_loop(self) -> None:
        """Process reindex jobs — legacy in-memory queue or the shared lease.

        Lease mode (issue #559 stage 3): poll the DB claim directly; the
        in-memory queue and its dedupe set are not involved. The
        ``_reindex_start_gate`` (startup recovery ordering, issue #556) still
        applies in both modes.
        """
        await self._reindex_start_gate.wait()
        if getattr(self, "_reindex_lease_enabled", False):
            await self._reindex_lease_worker_loop()
            return
        while True:
            if self.shutdown_event.is_set() and self.reindex_queue.empty():
                break
            try:
                item = await asyncio.wait_for(self.reindex_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            try:
                await self._process_reindex_job(item.job_id)
            finally:
                self.reindex_queue.task_done()
                self._reindex_job_ids.discard(item.job_id)

    async def _reindex_lease_worker_loop(self) -> None:
        """Claim-and-run reindex jobs through the shared lease.

        Issue #1010: the run is a TASK with a deadline-driven stall watchdog
        alongside the heartbeat. The watchdog cancels the run when EITHER the
        progress deadline passes while the row is still ours (watchdog-first,
        the primary release mechanism — budget-exact) OR the row no longer
        belongs to this attempt (janitor-first, the backstop that exists for
        a watchdog that itself died). Both orderings cancel AND drain the old
        attempt: this loop awaits the run task to completion before its next
        claim iteration, so old and new attempts never coexist on one worker
        and a late settle from a foreign claimant is fenced by the janitor's
        generation bump.
        """
        worker_id = f"reindex-{id(self)}"
        while True:
            if self.shutdown_event.is_set():
                break
            row = await self._claim_next_reindex_job(worker_id)
            if row is None:
                await asyncio.sleep(0.25)
                continue
            job_id = int(row["id"])
            heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(job_id, worker_id),
                name=f"reindex-heartbeat-{job_id}",
            )
            run_task = asyncio.create_task(
                self._run_reindex_job_row(row, worker_id),
                name=f"reindex-run-{job_id}",
            )
            watchdog_task = asyncio.create_task(
                self._stall_watchdog(job_id, worker_id, run_task, heartbeat_task),
                name=f"reindex-stall-watchdog-{job_id}",
            )
            stall_cancelled = False
            try:
                await run_task
            except asyncio.CancelledError:
                me = asyncio.current_task()
                if (
                    self._stall_cancel_flag == job_id
                    and not self.shutdown_event.is_set()
                    and (me is None or me.cancelling() == 0)
                ):
                    # Watchdog stall-cancel of the run TASK (issue #1010):
                    # convert to a normal exception so this coroutine does
                    # not end. The flag is one-shot (consumed here) and the
                    # cancelling() count proves THIS task was not itself
                    # cancelled, so a task-level cancel (shutdown, test
                    # teardown) can never be swallowed as a stall.
                    self._stall_cancel_flag = None
                    stall_cancelled = True
                else:
                    # shutdown/task-level cancellation must reach the loop's
                    # exit path
                    raise
            except Exception:  # noqa: BLE001 — settle failures are janitor food
                # Issue #702 / P02-SK2-01: one job-level exception must never
                # end this loop — the ingestion transport's _settle_ingest_job
                # already wraps every settle the same way. The abandoned lease
                # (its settle raised) keeps a dead heartbeat and is reclaimed
                # by the janitor, so no work is lost.
                logger.exception(
                    "Reindex lease worker: job %s failed to settle; leaving "
                    "the lease for janitor reclaim and claiming the next job",
                    job_id,
                )
            finally:
                # Drain the old attempt completely before the next claim:
                # the run task has resolved (normal, stall-cancelled, or
                # fenced failure) and the heartbeat/watchdog are gathered.
                for task in (heartbeat_task, watchdog_task):
                    task.cancel()
                await asyncio.gather(
                    heartbeat_task, watchdog_task, return_exceptions=True
                )
            if stall_cancelled:
                # The watchdog cancelled a no-progress run (issue #1010):
                # settle it ourselves — cap-aware, with the interrupted +
                # remaining file ids as the retry scope — then CONTINUE; the
                # released row is re-claimable and the next iteration of
                # THIS loop re-claims it (same worker, no restart).
                await self._settle_stalled_reindex(job_id, worker_id)

    def _reindex_stall_budget(self) -> Optional[float]:
        """The configured stall budget, None when the knob is absent.

        Read defensively (``getattr`` with a None default) so the frozen
        b13/f3 harnesses that pre-date the knob keep working on mocked
        settings objects.
        """
        value = getattr(settings, "jobs_stall_timeout_seconds", None)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    async def _stall_watchdog(
        self,
        job_id: int,
        worker_id: str,
        run_task: "asyncio.Task",
        heartbeat_task: "asyncio.Task",
    ) -> None:
        """Stall watchdog for one claimed reindex job (progress-polling).

        Polls the row at ``max(0.25, min(budget/4, 5.0))`` second intervals
        (NOT a sleep-until-deadline: the watermark is durable state that can
        advance between polls) and cancels the run + heartbeat when the
        watermark age passes the stall budget while the row is still ours,
        OR when the row no longer belongs to this attempt. Release is
        therefore budget-bounded from above, but poll latency and the
        bounded batch granularity (issue #1020: the watermark advances
        after every dispatched embedding batch, so a large file on a slow
        embedder stays fresh as long as its batches progress; a genuinely
        wedged attempt — no batch completing — still trips the budget) mean
        the release can land after the nominal budget: the janitor's
        heartbeat-age arm stays the crash backstop either way.
        """
        budget = self._reindex_stall_budget()
        if budget is None:
            return
        try:
            while not run_task.done():
                await asyncio.sleep(max(0.25, min(budget / 4.0, 5.0)))
                if run_task.done():
                    return

                # Refresh the deadline from the durable watermark and check
                # ownership in one read.
                def _probe():
                    with self.processor.pool.connection() as conn:
                        return conn.execute(
                            "SELECT status, worker_id, progress_at,"
                            " started_at, created_at,"
                            " strftime('%Y-%m-%d %H:%M:%f', 'now') AS observed_at"
                            " FROM jobs WHERE id = ?",
                            (job_id,),
                        ).fetchone()

                try:
                    probe = await asyncio.to_thread(_probe)
                except Exception:  # noqa: BLE001 — a dropped probe retries
                    logger.debug(
                        "Stall watchdog probe failed for job %d",
                        job_id,
                        exc_info=True,
                    )
                    continue
                if probe is None:
                    continue
                if probe["status"] != "running" or probe["worker_id"] != worker_id:
                    # Ownership lost (janitor-first backstop): cancel the
                    # wedged run so THIS loop can continue.
                    logger.info(
                        "Stall watchdog: reindex job %d no longer owned by "
                        "this worker (status=%r) — cancelling the stale run "
                        "(issue #1010)",
                        job_id,
                        probe["status"],
                    )
                    self._stall_cancel_flag = job_id
                    run_task.cancel()
                    heartbeat_task.cancel()
                    return
                watermark = (
                    probe["progress_at"] or probe["started_at"] or probe["created_at"]
                )
                if watermark is None:
                    continue
                # Use the same SQLite time source as the watermark and
                # janitor cutoff, in the same snapshot as the row.
                age = _stall_watermark_age_seconds(
                    str(watermark), str(probe["observed_at"])
                )
                if age is None:
                    continue
                if age >= budget:
                    logger.warning(
                        "Stall watchdog: reindex job %d made no per-file "
                        "progress for over %.1fs (heartbeat fresh) — "
                        "cancelling the wedged run and releasing the lease "
                        "(issue #1010)",
                        job_id,
                        budget,
                    )
                    self._stall_cancel_flag = job_id
                    run_task.cancel()
                    heartbeat_task.cancel()
                    return
        except asyncio.CancelledError:
            raise

    async def _settle_stalled_reindex(self, job_id: int, worker_id: str) -> None:
        """Cap-aware stall settle for a watchdog-cancelled run (issue #1010).

        Below the attempts cap: fenced requeue with the stable stall reason
        and the interrupted + remaining file ids as ``$.retry_file_ids``.
        At/over the cap: fenced fail with the existing cap composition
        wrapped around the stall reason (fail() stamps completed_at) — a
        repeatedly re-wedging job terminates instead of requeueing forever.
        A fenced-off settle (the janitor won the race) only logs.
        """
        retry_ids = list(getattr(self, "_stall_retry_file_ids", None) or [])
        # FB-005: keep the discovering attempt's duplicate outcome in the
        # terminal result instead of losing it when ABSORB removes the row
        # from the next retry scope.
        stall_duplicate_ids = sorted(
            {int(i) for i in (getattr(self, "_stall_duplicate_ids", None) or [])}
        )

        def _settle():
            with self.processor.pool.connection() as conn:
                lease = JobLease(
                    conn,
                    reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
                    max_attempts=settings.jobs_max_attempts,
                    stall_timeout_seconds=self._reindex_stall_budget(),
                )
                row = conn.execute(
                    "SELECT attempts, payload_json FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
                if row is None:
                    return False
                attempts = int(row["attempts"])
                payload_before = _load_job_payload(row["payload_json"])
                if payload_before is None:
                    return lease.fail(job_id, worker_id, _MALFORMED_JOB_PAYLOAD)
                # Stage B: compute the cumulative duplicate ledger FIRST,
                # independent of whether a retry scope was captured (a
                # watchdog stall outside the per-file handler leaves
                # retry_ids empty; the cap settlement must still work).
                prior_duplicates = {
                    int(i) for i in payload_before.get("duplicate_file_ids", [])
                }
                all_duplicates = sorted(prior_duplicates | set(stall_duplicate_ids))
                settled_result = (
                    {
                        "duplicate_file_ids": all_duplicates,
                        "failed": len(all_duplicates),
                    }
                    if all_duplicates
                    else None
                )
                # Stage B r5: persist the cumulative ledger on EVERY requeue,
                # including a stall with no captured retry scope. Two FIXED
                # fenced statements (no dynamic SQL) — each key is independent.
                if retry_ids:
                    conn.execute(
                        "UPDATE jobs SET payload_json = json_set(payload_json,"
                        " '$.retry_file_ids', json(?)) "
                        "WHERE id = ? AND worker_id = ? AND status = 'running'",
                        (
                            json.dumps([int(i) for i in retry_ids]),
                            job_id,
                            worker_id,
                        ),
                    )
                if all_duplicates:
                    conn.execute(
                        "UPDATE jobs SET payload_json = json_set(payload_json,"
                        " '$.duplicate_file_ids', json(?)) "
                        "WHERE id = ? AND worker_id = ? AND status = 'running'",
                        (json.dumps(all_duplicates), job_id, worker_id),
                    )
                if attempts >= int(settings.jobs_max_attempts):
                    settled = bool(
                        lease.fail(
                            job_id,
                            worker_id,
                            f"attempt_cap_exceeded: {LEASE_STALL_REASON}"[:500],
                            result=settled_result,
                        )
                    )
                else:
                    settled = bool(
                        lease.requeue(job_id, worker_id, error=LEASE_STALL_REASON)
                    )
                conn.commit()
                return settled

        try:
            settled = await asyncio.to_thread(_settle)
        except Exception:  # noqa: BLE001 — the janitor still owns the row
            logger.exception(
                "Stall settle for reindex job %d raised; the janitor owns "
                "the row (issue #1010)",
                job_id,
            )
            return
        if settled:
            logger.warning(
                "Reindex job %d released by the stall watchdog (%s); "
                "retry scope: %d file(s) (issue #1010)",
                job_id,
                LEASE_STALL_REASON,
                len(retry_ids),
            )
        else:
            logger.info(
                "Stall settle for reindex job %d fenced off — the janitor "
                "already released the row (issue #1010)",
                job_id,
            )

    async def _stamp_progress_watermark(self) -> bool:
        """Write the fenced progress watermark for the armed attempt.

        No-op (True) when no attempt is armed. A zero-row match means the
        lease fence was lost: callers decide what that means (the entry
        stamp refuses to run; the per-file refresh raises
        ``_LeaseProgressLost`` so a stale attempt stops).
        """
        context = self._active_progress
        if context is None:
            return True
        job_id, worker_id = context

        def _stamp():
            with self.processor.pool.connection() as conn:
                cur = conn.execute(
                    # Millisecond precision: a second-granular
                    # CURRENT_TIMESTAMP can read as up to 1s old the moment
                    # it is written, which a sub-second stall budget would
                    # misread as an immediate stall (issue #1010).
                    "UPDATE jobs SET progress_at = "
                    "strftime('%Y-%m-%d %H:%M:%f', 'now') "
                    "WHERE id = ? AND worker_id = ? AND status = 'running'",
                    (job_id, worker_id),
                )
                conn.commit()
                return cur.rowcount > 0

        return bool(await asyncio.to_thread(_stamp))

    async def _refresh_progress_watermark(self) -> None:
        """Refresh the watermark after a completed file (issue #1010).

        Raises ``_LeaseProgressLost`` when the fenced write matched zero
        rows: the stale attempt must stop rather than keep writing vectors a
        successor may re-do.
        """
        if self._active_progress is None:
            return
        if not await self._stamp_progress_watermark():
            raise _LeaseProgressLost(
                f"reindex job {self._active_progress[0]} lost its lease "
                "fence mid-attempt (issue #1010)"
            )

    async def _run_reindex_job_row(self, row, worker_id: str) -> None:
        """Run one claimed reindex ``jobs`` row and settle it on the lease.

        Success completes the lease; a failure requeues it with backoff
        (``run_after``) until ``jobs_max_attempts`` is exhausted, then fails
        it terminally — the durable-retry semantics the legacy queue never
        had (release-noted as the intended improvement).

        Issue #702: the failure detail now travels as an exception OBJECT so
        the #562 redaction guard at this persist boundary actually fires (the
        pre-fix code stringified first, defeating the isinstance check);
        hand-written operator guidance (``ReindexOperatorGuidance``)
        persists verbatim. A below-cap failure records the failed file ids
        in the payload (``$.retry_file_ids``) so the next attempt re-embeds
        only the files that failed, never the whole scope (P02-SK2-04).
        """
        job_id = int(row["id"])
        attempts = int(row["attempts"] or 0)
        payload = _load_job_payload(row["payload_json"])
        if payload is None:
            def fail_corrupt_payload() -> bool:
                with self.processor.pool.connection() as conn:
                    return JobLease(conn).fail(job_id, worker_id, _MALFORMED_JOB_PAYLOAD)

            if await asyncio.to_thread(fail_corrupt_payload):
                logger.warning("Reindex job %d failed: %s", job_id, _MALFORMED_JOB_PAYLOAD)
            return
        vault_id = payload.get("vault_id")
        retry_file_ids = payload.get("retry_file_ids") or []
        # issue #1112: duplicate-hash failures accumulated by EARLIER attempts
        # of this job (they are deterministic, excluded from every retry
        # scope, and must surface in the terminal result_json).
        cumulative_duplicate_ids: list[int] = sorted(
            {int(i) for i in payload.get("duplicate_file_ids") or []}
        )
        logger.info("Starting lease-claimed reindex job %d", job_id)
        # Issue #1010: stamp the progress watermark BEFORE the first per-file
        # await (rowcount-checked — a lost fence means the janitor owns the
        # row and this attempt must not run) and arm the per-attempt
        # watermark context the per-file loop refreshes. The context is
        # re-armed at every entry, so a stale value left by an exceptional
        # exit is inert (watermark writes are fenced by id+worker+status).
        self._active_progress = (job_id, worker_id)
        self._stall_retry_file_ids = []
        self._stall_duplicate_ids = []
        if not await self._stamp_progress_watermark():
            self._active_progress = None
            logger.warning(
                "Lease reindex job %d progress stamp fenced off — lease "
                "lost before the run started; leaving the row to its "
                "owner (issue #1010)",
                job_id,
            )
            return
        # Two-argument call unless a retry scope is recorded (issue #702):
        # the marker-less first attempt needs no narrowing, and test doubles
        # of this coroutine bind exactly (job_id, vault_id).
        if retry_file_ids:
            status, result, exc = await self._reindex_embed_all(
                job_id, vault_id, retry_file_ids=[int(i) for i in retry_file_ids]
            )
        else:
            status, result, exc = await self._reindex_embed_all(job_id, vault_id)
        # FB-016 / Stage B r9: the producer captures externally discovered
        # duplicate ids on self._stall_duplicate_ids at the point of discovery
        # (including readiness/metadata/identity failure returns, whose result
        # shapes must stay GLOBAL for retry semantics). Union them here BEFORE
        # any settlement decision so the ledger survives every terminal arm.
        discovered_duplicates = {
            int(i) for i in (getattr(self, "_stall_duplicate_ids", None) or [])
        }
        if discovered_duplicates:
            cumulative_duplicate_ids = sorted(
                set(cumulative_duplicate_ids) | discovered_duplicates
            )
        # FB-016 / Stage B r10: distinguish a GLOBAL operator-guidance failure
        # (empty result, full-scope retry) from a real staged compose, which
        # carries these transport ledger keys even though its exception is
        # ALSO ReindexOperatorGuidance. Capture BEFORE the pops below.
        staged_compose = isinstance(result, dict) and (
            "duplicate_file_ids" in result or "transient_failed_ids" in result
        )
        # The retry-scope key is transport metadata, not a persisted result:
        # pop it before ANY persistence (issue #702 — sibling suites pin the
        # persisted result shapes by equality).
        failed_ids = result.pop("failed_ids", None) or []
        # issue #1112: this attempt's duplicate-hash failures join the
        # cumulative set (transport metadata, popped before persistence —
        # same contract as failed_ids).
        attempt_duplicate_ids = result.pop("duplicate_file_ids", None) or []
        # Delta-review r2 F-1: a mixed staged-abort compose carries this
        # attempt's transient failures under transient_failed_ids (the
        # producer deliberately omits failed_ids so no narrowed retry scope
        # is ever persisted). Pop them here — transport metadata, popped
        # before persistence, and NEVER a retry input — so the terminal
        # settlement can count them; the producer's own 'failed' count
        # dies with the runner's cross-attempt recount.
        attempt_transient_ids = result.pop("transient_failed_ids", None) or []
        cumulative_duplicate_ids = sorted(
            {*cumulative_duplicate_ids, *(int(i) for i in attempt_duplicate_ids)}
        )
        retry_scope_ids = [i for i in failed_ids if int(i) not in set(cumulative_duplicate_ids)]
        # Issue #562 invariant: persisted error fields are user-facing —
        # redact exception payloads at the persist boundary; operator
        # constants remain verbatim (issue #702 P02-SK2-03/P02-SK2-10: a
        # literal None must never reach jobs.error either). The verbatim
        # guidance guarantee is LEASE-PATH-ONLY: the legacy transport's
        # settlement persists the result-JSON shape instead (feedback
        # round PRR-008).
        if isinstance(exc, ReindexOperatorGuidance):
            error_text = str(exc)
        elif isinstance(exc, BaseException):
            error_text = redact_ingest_error(exc)
        elif exc:
            error_text = str(exc)
        else:
            error_text = "reindex failed (no detail recorded)"
        async with self.processor.pool.connection_async() as conn:
            lease = JobLease(
                conn,
                reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
                max_attempts=settings.jobs_max_attempts,
            )
            if status == "completed":
                # issue #1112: cumulative duplicate-hash failures from earlier
                # attempts are permanent file failures — the any-failure
                # contract (:4863-4870 era) forbids completing a job that
                # still holds one. Compose the cumulative duplicate outcomes
                # into the result and settle 'failed' instead.
                if cumulative_duplicate_ids:
                    composed = dict(result) if isinstance(result, dict) else {}
                    composed["duplicate_file_ids"] = list(cumulative_duplicate_ids)
                    # failed_ids was popped above (:pop-contract) — the local
                    # is the only surviving copy of this attempt's transient
                    # failures (Stage B review r1).
                    composed["failed"] = len(
                        {
                            *(int(i) for i in failed_ids),
                            *cumulative_duplicate_ids,
                        }
                    )
                    # Same #957 persist-boundary redaction the cap arm
                    # applies to identical producer output (review FB-014).
                    details = composed.get("details")
                    if isinstance(details, list):
                        composed["details"] = [
                            _redact_reindex_detail_entry(entry)
                            if isinstance(entry, str)
                            else entry
                            for entry in details
                        ]
                    failed_ok = lease.fail(
                        job_id,
                        worker_id,
                        f"{INGEST_ERROR_DUPLICATE_FILE}: cumulative "
                        "duplicate-file settlements; transient scope "
                        "completed",
                        result=composed,
                    )
                    if not failed_ok:
                        logger.warning(
                            "Lease reindex job %d duplicate-composition failure "
                            "fenced off — lease lost",
                            job_id,
                        )
                    logger.error(
                        "Lease reindex job %d settled 'failed' with %d "
                        "cumulative duplicate-hash file(s); transient scope "
                        "completed",
                        job_id,
                        len(cumulative_duplicate_ids),
                    )
                    return
                settled = lease.complete(job_id, worker_id, result)
                if settled:
                    logger.info(
                        "Lease reindex job %d completed for vault %s",
                        job_id,
                        vault_id,
                    )
                else:
                    # Fenced off (janitor reclaimed / shutdown released the
                    # lease mid-run): the new claimant or janitor owns the
                    # row — this worker's result is void (PRR-006 parity
                    # with _settle_ingest_job).
                    logger.warning(
                        "Lease reindex job %d completion fenced off — lease lost",
                        job_id,
                    )
                return
            if attempts >= settings.jobs_max_attempts:
                # Issue #819: a terminal failure with a COMPOSED result
                # (processed/failed/details — the per-file partial-failure
                # shape) persists that payload into result_json so
                # lease-mode operators see the same diagnostics the legacy
                # settlement table records. Stall-cap and janitor settlements
                # have no composed result and keep the error-only shape. The
                # details pass the same #957 persist-boundary redaction the
                # legacy arm applies.
                fail_result: Optional[dict] = None
                if isinstance(result, dict) and result:
                    fail_result = dict(result)
                    details = fail_result.get("details")
                    if isinstance(details, list):
                        fail_result["details"] = [
                            _redact_reindex_detail_entry(entry)
                            if isinstance(entry, str)
                            else entry
                            for entry in details
                        ]
                    # issue #1112: the cap-path terminal result composes the
                    # CUMULATIVE duplicate outcomes (this attempt plus every
                    # prior attempt's), never current-attempt-only.
                    if cumulative_duplicate_ids:
                        fail_result["duplicate_file_ids"] = list(
                            cumulative_duplicate_ids
                        )
                elif cumulative_duplicate_ids:
                    # issue #1112: a GLOBAL failure shape at the cap (a
                    # staged-rebuild abort or a metadata failure returning
                    # ("failed", {}, exc)) carries no per-file result — the
                    # accumulated duplicates still surface in the terminal
                    # result_json instead of persisting result=None.
                    fail_result = {
                        "duplicate_file_ids": list(cumulative_duplicate_ids)
                    }
                if fail_result is not None and cumulative_duplicate_ids:
                    # Consistent operator accounting: 'failed' covers every
                    # DISTINCT terminal file (this attempt's plus prior
                    # attempts' duplicates), matching the completed arm.
                    # failed_ids was popped above — the local is the only
                    # surviving copy of this attempt's transient failures
                    # (Stage B review r1). Delta-review r3: a mixed staged
                    # abort reaches the CAP arm first when
                    # jobs_max_attempts == 1 (a supported config), so this
                    # recount folds attempt_transient_ids in exactly like
                    # the below-cap duplicate-only arm or it drops the
                    # transients the same way that arm did.
                    fail_result["failed"] = len(
                        {
                            *(int(i) for i in failed_ids),
                            *(int(i) for i in attempt_transient_ids),
                            *cumulative_duplicate_ids,
                        }
                    )
                failed_ok = lease.fail(
                    job_id,
                    worker_id,
                    f"attempt_cap_exceeded: {error_text}"[:500],
                    result=fail_result,
                )
                if not failed_ok:
                    logger.warning(
                        "Lease reindex job %d cap failure fenced off — lease lost",
                        job_id,
                    )
                logger.error(
                    "Lease reindex job %d failed terminally at the attempt cap: %s",
                    job_id,
                    error_text,
                )
            else:
                # issue #1112: a duplicate-ONLY failure has an EMPTY retry
                # scope (deterministic duplicates are excluded) — requeueing
                # would either rerun zero files or, with the scope marker
                # removed, re-embed the WHOLE vault. Settle terminally now
                # (no cap prefix: the cap was never reached) with the
                # composed duplicate outcome. The `result` guard keeps a
                # GLOBAL failure shape (("failed", {}, exc) —
                # PURE-transient staged-rebuild abort, vector-store refusal
                # outside per-file accounting) on the retry ladder: it
                # carries no duplicate outcomes, and a pending payload
                # retry scope must survive it. (An abort WITH duplicates
                # composes a non-empty result above and settles here on
                # the first attempt; review F-001.)
                if (
                    not retry_scope_ids
                    and cumulative_duplicate_ids
                    and isinstance(result, dict)
                    and result
                    # FB-016 / Stage B r9: operator-guidance failures are
                    # GLOBAL (retry-ladder) outcomes even when the producer
                    # discovered a duplicate. Only a genuine duplicate-only
                    # compose settles terminally below the cap.
                    and (not isinstance(exc, ReindexOperatorGuidance) or staged_compose)
                ):
                    composed = dict(result) if isinstance(result, dict) else {}
                    composed["duplicate_file_ids"] = list(cumulative_duplicate_ids)
                    # Consistent operator accounting (Stage B review r1):
                    # 'failed' recomputes to the DISTINCT terminal-file union
                    # exactly like the completed and cap arms — a multi-attempt
                    # duplicate-only settlement (prior-attempt duplicates from
                    # payload + this attempt's) must not persist the producer's
                    # current-attempt-only count. Delta-review r2 F-1: for a
                    # mixed staged abort the transient ids ride in via
                    # transient_failed_ids (failed_ids is deliberately empty
                    # there — no narrowed retry scope), so they join the union
                    # here or the recount silently drops them.
                    composed["failed"] = len(
                        {
                            *(int(i) for i in failed_ids),
                            *(int(i) for i in attempt_transient_ids),
                            *cumulative_duplicate_ids,
                        }
                    )
                    # Same #957 persist-boundary redaction the cap arm
                    # applies to identical producer output (review FB-014).
                    details = composed.get("details")
                    if isinstance(details, list):
                        composed["details"] = [
                            _redact_reindex_detail_entry(entry)
                            if isinstance(entry, str)
                            else entry
                            for entry in details
                        ]
                    failed_ok = lease.fail(
                        job_id, worker_id, error_text, result=composed
                    )
                    if not failed_ok:
                        logger.warning(
                            "Lease reindex job %d duplicate-only failure "
                            "fenced off — lease lost",
                            job_id,
                        )
                    logger.error(
                        "Lease reindex job %d settled 'failed': %d "
                        "deterministic duplicate-hash file(s), no retryable "
                        "scope",
                        job_id,
                        len(cumulative_duplicate_ids),
                    )
                    return
                delay = 2.0 ** max(attempts - 1, 0)
                # Record the retry scope BEFORE the requeue (issue #702 /
                # P02-SK2-04): the marker and the requeue commit as ONE
                # unit — the payload UPDATE opens the transaction, requeue's
                # write wrapper sees it open and joins it, and the explicit
                # commit below closes both (a crash between two separate
                # commits could only ever have degraded to the same narrowed
                # scope, but one unit is strictly safer). The UPDATE carries
                # the same worker/status fence as requeue so a
                # lease-reclaimed worker cannot rewrite a row its successor
                # now owns.
                if retry_scope_ids:
                    conn.execute(
                        "UPDATE jobs SET payload_json = json_set(payload_json,"
                        " '$.retry_file_ids', json(?)) "
                        "WHERE id = ? AND worker_id = ? AND status = 'running'",
                        (
                            json.dumps([int(i) for i in retry_scope_ids]),
                            job_id,
                            worker_id,
                        ),
                    )
                if cumulative_duplicate_ids:
                    # FB-016: a GLOBAL guidance failure keeps its retry ladder
                    # but the externally discovered duplicate ledger must
                    # still be persisted for the next attempt / terminal arm.
                    conn.execute(
                        "UPDATE jobs SET payload_json = json_set(payload_json,"
                        " '$.duplicate_file_ids', json(?)) "
                        "WHERE id = ? AND worker_id = ? AND status = 'running'",
                        (json.dumps(cumulative_duplicate_ids), job_id, worker_id),
                    )
                # else: either per-file accounting ran and the narrowed scope
                # is genuinely empty (every failure was a deterministic
                # duplicate — the duplicate-only settle above already
                # returned), or a GLOBAL failure shape (("failed", {}, exc))
                # carried no per-file outcomes and the payload's prior retry
                # scope (issue #702) must survive untouched for the next
                # attempt.
                # issue #1112: persist the CUMULATIVE duplicate set at every
                # requeue (same one-transaction unit as the retry scope) so
                # terminal composition and the next attempt's exclusion both
                # survive completion's result_json replacement.
                if cumulative_duplicate_ids:
                    conn.execute(
                        "UPDATE jobs SET payload_json = json_set(payload_json,"
                        " '$.duplicate_file_ids', json(?)) "
                        "WHERE id = ? AND worker_id = ? AND status = 'running'",
                        (
                            json.dumps([int(i) for i in cumulative_duplicate_ids]),
                            job_id,
                            worker_id,
                        ),
                    )
                requeued_ok = lease.requeue(
                    job_id, worker_id, delay_seconds=delay, error=error_text
                )
                conn.commit()
                if not requeued_ok:
                    # Fenced off: both the payload UPDATE above and the
                    # requeue matched zero rows — the successor/janitor owns
                    # the row, so the "retrying N file(s)" claim below would
                    # be false evidence (PRR-006).
                    logger.warning(
                        "Lease reindex job %d requeue fenced off — lease "
                        "lost; not retrying from this worker",
                        job_id,
                    )
                    return
                logger.warning(
                    "Lease reindex job %d failed; retrying %d file(s) in %.1fs: %s",
                    job_id,
                    len(retry_scope_ids),
                    delay,
                    error_text,
                )

    async def _process_reindex_job(self, job_id: int) -> None:
        """Legacy-path reindex processing (``reindex_job_lease_enabled=false``).

        Steps preserved verbatim: the ``pending``->``running`` claim on
        ``document_reindex_jobs``, then the shared embed body, then the legacy
        settlement writes on the same table. In lease mode the worker claims
        from ``jobs`` instead (:meth:`_run_reindex_job_row`).
        """
        logger.info("Starting reindex job %d", job_id)
        if self.processor is None or self.processor.pool is None:
            logger.warning(
                "Processor or pool unavailable for reindex job %d; skipping.", job_id
            )
            return

        try:
            # Step 1: Mark as running (only pending jobs can transition)
            async with self.processor.pool.connection_async() as conn:
                cursor = conn.execute(
                    """
                    UPDATE document_reindex_jobs
                    SET status = 'running', started_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND status = 'pending'
                    """,
                    (job_id,),
                )
                conn.commit()
                if cursor.rowcount == 0:
                    logger.warning(
                        "Reindex job %d not found or not in pending state; skipping.",
                        job_id,
                    )
                    return
            logger.info("Reindex job %d status updated to running.", job_id)

            # Step 2: Read vault_id and input_json from the job row
            async with self.processor.pool.connection_async() as conn:
                row = conn.execute(
                    "SELECT vault_id, input_json FROM document_reindex_jobs WHERE id = ? AND status = 'running'",
                    (job_id,),
                ).fetchone()
                if not row:
                    logger.warning(
                        "Reindex job %d not found or not running; skipping.", job_id
                    )
                    return
                vault_id = row["vault_id"] if hasattr(row, "keys") else row[0]

            status, result, error = await self._reindex_embed_all(job_id, vault_id)
            # Issue #702: transport metadata never persists — pop before the
            # settlement writes below (the legacy error/result payloads keep
            # their exact historical shapes).
            result.pop("failed_ids", None)
            # Delta-review r2 F-1 companion: the mixed staged-abort compose
            # carries this attempt's transients the same way — transport
            # metadata only (the legacy transport settles after one pass and
            # keeps the producer's own 'failed' count, which already counts
            # them), so pop it to keep the persisted shape free of
            # transport keys.
            result.pop("transient_failed_ids", None)
            # issue #1112: the legacy transport settles terminally after one
            # pass (no retry ladder), so duplicates ride the composed result
            # directly — popped only to keep the persisted shape free of
            # transport metadata, then re-added as a persisted outcome key.
            # Legacy settlement on document_reindex_jobs, mapped from the
            # shared body's outcome (writes preserved verbatim per branch).
            # duplicate_file_ids stays in result (it is a persisted operator
            # outcome here, not transport metadata — the legacy transport
            # settles terminally after one pass).
            if status == "completed":
                async with self.processor.pool.connection_async() as conn:
                    conn.execute(
                        "UPDATE document_reindex_jobs SET status = 'completed', result_json = ?, completed_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (json.dumps(result), job_id),
                    )
                    conn.commit()
                logger.info(
                    "Reindex job %d completed successfully.",
                    job_id,
                )
            else:
                if error is not None and result == {}:
                    # Metadata/identity failure path. Issue #957: the raw
                    # vector here is the ("failed", {}, exc) returns from
                    # _reindex_embed_all — redact exception objects
                    # (guidance carve-out included); trusted operator-
                    # constant strings persist verbatim as before.
                    async with self.processor.pool.connection_async() as conn:
                        conn.execute(
                            "UPDATE document_reindex_jobs SET status = 'failed', completed_at = ?, error = ? WHERE id = ?",
                            (
                                datetime.now(UTC).isoformat(),
                                _redact_reindex_error(error),
                                job_id,
                            ),
                        )
                        conn.commit()
                else:
                    # Issue #957: the details list is redacted AT THE PERSIST
                    # BOUNDARY (unconditional, so any composer's output is
                    # clean) — the message part after "file_id=<id>: " must
                    # already carry a stable code (the composition layer in
                    # _reindex_embed_all redacts as hygiene); entries without
                    # that shape, or without a code in the message part, map
                    # to the legacy-error marker. Result KEYS are unchanged.
                    details = result.get("details")
                    if isinstance(details, list):
                        result["details"] = [
                            _redact_reindex_detail_entry(entry) for entry in details
                        ]
                    async with self.processor.pool.connection_async() as conn:
                        conn.execute(
                            "UPDATE document_reindex_jobs SET status = 'failed', error = ?, completed_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (json.dumps(result), job_id),
                        )
                        conn.commit()
                logger.error(
                    "Reindex job %d failed; stored model identity left unchanged.",
                    job_id,
                )

        except Exception as exc:
            logger.exception("Error processing reindex job %s", job_id)
            try:
                async with self.processor.pool.connection_async() as conn:
                    conn.execute(
                        "UPDATE document_reindex_jobs SET status = 'failed', completed_at = ?, error = ? WHERE id = ?",
                        (
                            datetime.now(UTC).isoformat(),
                            _redact_reindex_error(exc),
                            job_id,
                        ),
                    )
                    conn.commit()
            except Exception:
                logger.warning(
                    "Failed to update reindex job %s status to failed", job_id
                )

    async def _reindex_embed_all(
        self,
        job_id: int,
        vault_id: Optional[int],
        retry_file_ids: Optional[list[int]] = None,
    ) -> tuple[str, dict, Optional[BaseException | str]]:
        """Re-embed all stored documents for one reindex job (shared body).

        Returns ``(status, result, error)`` where status is ``completed`` or
        ``failed`` and the caller owns settlement on its own table. Behavior
        preserved from the pre-refactor legacy path EXCEPT the zero-file
        case (issue #736 review2): zero files no longer early-returns — the
        guarded identity record + readiness lift still run (an empty index
        must be recoverable); any file failure -> failed after every file
        was visited; a dimension
        rebuild (issue #513 W13) commits only when ALL files succeed and is
        aborted otherwise; stored model identity is updated (and its failure
        fails the job) before ``completed`` is reported.

        Issue #702: ``error`` carries the failure as an exception OBJECT (a
        trusted operator-constant string remains a string) so the lease
        settlement's #562 redaction guard fires at the persist boundary; a
        per-file failure additionally reports ``result["failed_ids"]`` (and
        the FIRST failing exception) so the lease caller can narrow the next
        retry attempt to the failed files via ``retry_file_ids``. The
        zero-files and exception-path ``result`` shapes are pinned by
        sibling suites and must not gain keys.

        Issue #696 extends the staged path to same-dimension MODEL-identity
        changes (the live table is never rewritten in place under a new
        embedder) and guards the job against mid-run identity moves: the
        identity is snapshotted at job start, re-checked before commit (a
        changed identity aborts the staged rebuild — never commit a
        mixed-generation table) and at completion (skip the metadata write +
        readiness lift so the mismatch stays detectable).
        """

        def _job_identity() -> tuple[str, str, str]:
            # R1 snapshot basis: the raw identity triple as the settings-side
            # readiness hook compares it (#695) — model + prefixes.
            return (
                str(settings.embedding_model or ""),
                str(settings.embedding_doc_prefix or ""),
                str(settings.embedding_query_prefix or ""),
            )

        # Issue #723 (T1-21-S-07): a vault-scoped reindex whose vault was
        # deleted settles as a clean skip instead of embedding (its files
        # are gone, so this would otherwise be a 0-file "completed" with the
        # job row surviving forever). vault_id NULL means a GLOBAL all-vaults
        # reindex and is never gated — `WHERE id = NULL` matches nothing.
        if vault_id is not None:
            async with self.processor.pool.connection_async() as conn:
                vault_exists = conn.execute(
                    "SELECT 1 FROM vaults WHERE id = ?", (vault_id,)
                ).fetchone()
            if vault_exists is None:
                logger.info(
                    "Reindex job %d skipped: vault %s was deleted", job_id, vault_id
                )
                return (
                    "completed",
                    {
                        "processed": 0,
                        "failed": 0,
                        "skipped": True,
                        "reason": "vault_deleted",
                    },
                    None,
                )

        # issue #1131 RP-001: staged-abort marker + failure-ledger defaults,
        # initialized BEFORE the outer try so an early SELECT/probe failure
        # reaching the outer except cannot compose against unbound locals
        # (plan-critic round-2 finding 14).
        staged_aborted = False
        # Issue #702 (P02-SK2-04): the structured failure ledger the lease
        # caller narrows the next retry attempt with, plus the first
        # failing exception object so the persisted cap error carries a
        # real (redacted, #562) reason instead of a literal None.
        failed_ids: list[int] = []
        # issue #1112: deterministic duplicate-hash failures tracked
        # separately from transient failures so the job settlers exclude
        # them from every retry scope.
        duplicate_ids: list[int] = []
        failed_details: list[str] = []

        try:
            # Select files to reindex. Issue #702 (P02-SK2-04): a retry
            # attempt narrows the scope to the files that failed the
            # previous attempt ($.retry_file_ids); a first attempt (or a
            # marker-less payload) embeds the full scope. json_each keeps
            # the id list on ONE host parameter regardless of scope size.
            retry_scope_json = (
                json.dumps([int(i) for i in retry_file_ids]) if retry_file_ids else None
            )

            # FB-016 / Stage B r11: capture externally duplicate-settled
            # retry-scope ids BEFORE the SELECT and every post-selection
            # failure return (a narrowed retry with a changed model/identity
            # can raise guidance before the old, late recount is reached).
            if retry_scope_json is not None:
                async with self.processor.pool.connection_async() as zconn:
                    scope_sql = (
                        "SELECT id FROM files WHERE status = 'error' "
                        "AND error_message IS NOT NULL "
                        "AND error_message LIKE 'DUPLICATE_FILE:%' "
                        "AND id IN (SELECT value FROM json_each(?))"
                    )
                    scope_args: list = [retry_scope_json]
                    if vault_id is not None:
                        scope_sql += " AND vault_id = ?"
                        scope_args.append(vault_id)
                    settled = zconn.execute(scope_sql, scope_args).fetchall()
                for srow in settled:
                    sid = int(srow["id"] if hasattr(srow, "keys") else srow[0])
                    if sid not in duplicate_ids:
                        duplicate_ids.append(sid)
                if duplicate_ids:
                    self._stall_duplicate_ids = list(duplicate_ids)
            async with self.processor.pool.connection_async() as conn:
                # Issue #963 (site 1): 'partial' is a content-available state
                # (#693 producer contract; #793 widened the KMS twin to the
                # same set) — a partial file (parsed_text retrievable, at
                # least one failed chunk) is exactly the state a reindex
                # heals. Indexed-only selection was pre-#693 drift; the
                # per-file retry path has always included partial.
                if vault_id is not None and retry_scope_json is not None:
                    sql = (
                        "SELECT id, file_path, vault_id FROM files "
                        "WHERE vault_id = ? AND status IN "
                        "('indexed', 'partial', 'error') "
                        "AND id IN (SELECT value FROM json_each(?)) "
                        # issue #1131 ABSORB: duplicate-settled rows are
                        # deterministic no-owner files — re-selecting them
                        # re-fails the pre-vector guard on every later
                        # reindex and blocks the readiness lift.
                        "AND NOT (status = 'error' AND error_message "
                        "IS NOT NULL AND error_message LIKE "
                        "'DUPLICATE_FILE:%')"
                    )
                    params: tuple = (vault_id, retry_scope_json)
                elif vault_id is not None:
                    sql = (
                        "SELECT id, file_path, vault_id FROM files "
                        "WHERE vault_id = ? AND status IN "
                        "('indexed', 'partial', 'error') "
                        "AND NOT (status = 'error' AND error_message "
                        "IS NOT NULL AND error_message LIKE "
                        "'DUPLICATE_FILE:%')"
                    )
                    params = (vault_id,)
                elif retry_scope_json is not None:
                    sql = (
                        "SELECT id, file_path, vault_id FROM files "
                        "WHERE status IN ('indexed', 'partial', 'error') "
                        "AND id IN (SELECT value FROM json_each(?)) "
                        "AND NOT (status = 'error' AND error_message "
                        "IS NOT NULL AND error_message LIKE "
                        "'DUPLICATE_FILE:%')"
                    )
                    params = (retry_scope_json,)
                else:
                    sql = (
                        "SELECT id, file_path, vault_id FROM files "
                        "WHERE status IN ('indexed', 'partial', 'error') "
                        "AND NOT (status = 'error' AND error_message "
                        "IS NOT NULL AND error_message LIKE "
                        "'DUPLICATE_FILE:%')"
                    )
                    params = ()
                rows = conn.execute(sql, params).fetchall()

            # Group by vault_id
            vaults_files: dict[int, list[tuple[int, str, int]]] = {}
            for row in rows:
                fid = row["id"] if hasattr(row, "keys") else row[0]
                fpath = row["file_path"] if hasattr(row, "keys") else row[1]
                vid = row["vault_id"] if hasattr(row, "keys") else row[2]
                vaults_files.setdefault(vid, []).append((fid, fpath, vid))

            # Dimension probe (issue #513 W13 / RC-8). Embed one probe
            # text BEFORE iterating files; when the target dimension differs
            # from the live table's dimension, every per-file vector write is
            # routed into a rebuild temp table and the live index is replaced
            # by a validated atomic swap only after ALL files succeed. On any
            # failure the temp table is dropped and the old index is preserved.
            # Issue #696: a same-dimension embedding-IDENTITY change (the
            # live table was recorded under a different model/prefix set —
            # the #695/#834 readiness-flip case) routes through the same
            # staged path instead of rewriting the live table in place.
            vector_store = self.processor.vector_store
            rebuild_handle = None
            probe_dim: Optional[int] = None
            # [issue #706] Set on the staged path; read by the completion-time
            # metadata write.
            job_identity_snapshot: Optional[dict] = None
            job_start_identity = _job_identity()
            if vector_store is not None and vaults_files:
                emb_service = self.processor.embedding_service
                if emb_service is not None:
                    # fail_fast=True returns just the embeddings list, not the
                    # (embeddings, failed) tuple of the fail_fast=False mode —
                    # tuple-unpacking it raised ValueError on every reindex
                    # with a healthy embedding service (found by the #229 F3
                    # live qualification; introduced with the #513 W13 probe).
                    probe_embeddings = await emb_service.embed_batch(
                        ["dimension_probe"], fail_fast=True
                    )
                    if probe_embeddings and probe_embeddings[0] is not None:
                        probe_dim = len(probe_embeddings[0])
                live_dim = await vector_store.get_live_embedding_dim()
                identity_changed = await _embedding_identity_changed(vector_store)
                dim_changed = (
                    probe_dim is not None
                    and live_dim is not None
                    and probe_dim != live_dim
                )
                if dim_changed or identity_changed:
                    if retry_scope_json is not None:
                        # Issue #702 feedback round (PRR-002 / out-of-band
                        # F-001, probe-proven): a narrowed retry attempt must
                        # never enter the staged rebuild — the commit swaps
                        # the GLOBAL chunks table with only the failed files
                        # staged, silently dropping every other indexed
                        # file's vectors. Fail with operator guidance; a
                        # fresh (marker-less) full reindex owns migrations.
                        raise ReindexOperatorGuidance(
                            "embedding model/dimension changed while this "
                            "job holds a file-scoped retry scope: the "
                            "staged index rebuild would swap the whole "
                            "vector index with only the previously failed "
                            "files re-embedded. Run a fresh full reindex "
                            "(all vaults, no retry scope) instead."
                        )
                    if vault_id is not None:
                        # [issue #691 review, extended to identity changes by
                        # #696] A vault-scoped reindex re-embeds only its own
                        # vault's files, but the rebuild commit swaps the
                        # GLOBAL chunks table: every other vault's indexed
                        # files would lose their vectors while their rows
                        # still say status='indexed' — the same defect class
                        # as the bare-call wipe this PR removes. Refuse the
                        # migration for vault-scoped jobs; a full (all-vaults)
                        # reindex owns it. This also closes tracked race R2
                        # (#696 comment 5946440228): a vault-scoped reindex
                        # after an identity change can no longer lift the
                        # readiness gate over a mixed index.
                        if dim_changed:
                            reason = (
                                f"embedding dimension changed ({live_dim} -> "
                                f"{probe_dim})"
                            )
                        else:
                            reason = "embedding model identity changed"
                        # ReindexOperatorGuidance (issue #702): operator
                        # constant — persists verbatim at the boundary.
                        raise ReindexOperatorGuidance(
                            f"{reason}: a vault-scoped reindex cannot migrate "
                            f"the index because the rebuild swaps the whole "
                            f"vector index while re-embedding only this "
                            f"vault's files. Run a full reindex (all vaults) "
                            f"instead."
                        )
                    if probe_dim is None:
                        # Identity changed but no probe ran (embedding service
                        # unavailable): staging needs the target dimension and
                        # an in-place rewrite is exactly what #696 removes.
                        raise ReindexOperatorGuidance(
                            "embedding identity changed but the embedding "
                            "service is unavailable; re-run the reindex when "
                            "the embedding service is reachable"
                        )

                    # [issue #706] Job-start embedding identity snapshot:
                    # settings-only plus a guarded shape-probe (the
                    # _embedding_identity_changed idiom) — stub stores lack
                    # store methods and never reach this call's effects. The
                    # snapshot rides the handle so commit persists the
                    # identity THIS job built with, closing the
                    # commit-to-completion metadata window for concurrent
                    # reindex jobs.
                    snapshot_model_id = str(settings.embedding_model or "")
                    hash_fn = getattr(
                        vector_store, "_compute_embedding_prefix_hash", None
                    )
                    snapshot_prefix_hash = hash_fn() if callable(hash_fn) else None
                    if not isinstance(snapshot_prefix_hash, str):
                        snapshot_prefix_hash = None
                    job_identity_snapshot = {
                        "model_id": snapshot_model_id,
                        "prefix_hash": snapshot_prefix_hash,
                    }

                    async def _converged_after_wait() -> bool:
                        # Re-derive the staging decision AFTER the admission
                        # wait (issue #706): another job may have committed
                        # the migration while this one waited. Runs under the
                        # store's admission-condition lock — no write-lock or
                        # begin/commit/abort calls here.
                        post_live_dim = await vector_store.get_live_embedding_dim()
                        post_identity = await _embedding_identity_changed(vector_store)
                        return not (
                            (
                                probe_dim is not None
                                and post_live_dim is not None
                                and probe_dim != post_live_dim
                            )
                            or post_identity
                        )

                    rebuild_handle = await vector_store.begin_dimension_rebuild(
                        probe_dim,
                        converged=_converged_after_wait,
                        staged_metadata=job_identity_snapshot,
                    )
                    if rebuild_handle is None:
                        # Converged while waiting: the live index already
                        # holds the target generation (another job's commit);
                        # re-embed every file bare against it.
                        logger.info(
                            "Reindex job %d: live index already converged "
                            "after waiting for a concurrent rebuild — "
                            "proceeding WITHOUT a new staged rebuild",
                            job_id,
                        )
                    else:
                        logger.info(
                            "Reindex job %d: %s — rebuilding into temp table "
                            "'%s' (live index untouched until commit)",
                            job_id,
                            (
                                f"embedding dimension {probe_dim} != live table "
                                f"dimension {live_dim}"
                                if dim_changed
                                else "embedding model identity changed at equal dimension"
                            ),
                            getattr(rebuild_handle, "table_name", "?"),
                        )

            # Initialize counters (the RP-001/#702/#1112 ledgers above the
            # outer try are the authoritative initializations)
            total_files = 0
            processed_files = 0
            failed_files = 0
            cancelled_files = 0
            # Issue #1010: the per-file iteration order, precomputed so a
            # watchdog cancellation can record the interrupted + remaining
            # scope as the settle's $.retry_file_ids without re-walking.
            ordered_file_ids: list[int] = [
                int(entry[0])
                for _vault in sorted(vaults_files.keys())
                for entry in vaults_files[_vault]
            ]
            first_failure: Optional[BaseException] = None
            commit_attempted = False

            try:
                for vault_id_sorted in sorted(vaults_files.keys()):
                    file_list = vaults_files[vault_id_sorted]
                    for file_id, file_path, vault_id_file in file_list:
                        total_files += 1
                        logger.info(
                            "Re-embedding file_id=%d in vault_id=%d",
                            file_id,
                            vault_id_file,
                        )

                        # Issue #963 (F4/R2-7): serialize with chunk retry on
                        # the same W15 per-file lock, and take the status
                        # snapshot + stale-cancel clear only AFTER acquiring
                        # it — restoration uses the at-acquisition status, so
                        # a retry that promotes the file while the reindex
                        # waited can never be overwritten with a stale
                        # value.
                        async with _document_processor._per_file_retry_lock(
                            file_id
                        ):
                            # Issue #1020: fresh per-file batch-progress
                            # callback (None when no attempt is armed — the
                            # legacy transport — so the embed call keeps its
                            # historical shape).
                            progress_cb = (
                                _ReindexBatchProgressCallback(self)
                                if self._active_progress is not None
                                else None
                            )
                            # Snapshot the pre-reindex status: a cancel during a
                            # staged rebuild must not destroy the document's
                            # previously indexed live content (issue #783 review
                            # F-001) — the file is skipped and its prior serving
                            # state restored instead.
                            def _read_prior_status():
                                with self.processor.pool.connection() as _conn:
                                    return _conn.execute(
                                        "SELECT status FROM files WHERE id = ?",
                                        (file_id,),
                                    ).fetchone()

                            prior_status_row = await asyncio.to_thread(_read_prior_status)
                            prior_status = (
                                prior_status_row["status"]
                                if prior_status_row is not None
                                else None
                            )
                            # A stale document-cancel registered before this
                            # rebuild must not trip the gates for this file
                            # (issue #783 review F-006): the rebuild owns the row
                            # until it finishes.
                            self.processor.clear_cancel(file_id)
                            reprocess_kwargs = (
                                {"vector_target": rebuild_handle}
                                if rebuild_handle is not None
                                else {}
                            )
                            try:
                                result = await self.processor.process_existing_file(
                                    file_id,
                                    file_path,
                                    vault_id_file,
                                    retry_context="reindex",
                                    progress_cb=progress_cb,
                                    **reprocess_kwargs,
                                )
                                if result is None or isinstance(result, GenerationCleanupPending):
                                    raise DocumentProcessingError(
                                        "Reindex publication did not complete for this file"
                                    )
                                processed_files += 1
                                # Issue #1010: refresh the per-file progress
                                # watermark (a lost fence stops this attempt).
                                await self._refresh_progress_watermark()
                            except EmbeddingProgressLost:
                                # Issue #1020: the per-batch callback recorded a
                                # lost lease fence mid-embed (the row's status was
                                # already restored by process_existing_file's
                                # dedicated loss arm — never 'processing'). Same
                                # stop semantics as the per-file fence loss: no
                                # failed_ids accumulation, no successor-scope
                                # mutation; the successor owns the row.
                                _lost_job = (
                                    self._active_progress[0]
                                    if self._active_progress is not None
                                    else job_id
                                )
                                raise _LeaseProgressLost(
                                    f"reindex job {_lost_job} lost its lease "
                                    "fence mid-batch (issue #1020)"
                                ) from None
                            except _LeaseProgressLost:
                                # Issue #1010: this attempt lost the lease fence —
                                # STOP (no failed_ids accumulation, no successor
                                # scope mutation); the successor owns the row.
                                raise
                            except asyncio.CancelledError:
                                # Issue #1010: the stall watchdog cancelled a
                                # wedged per-file await. Record the interrupted +
                                # remaining file ids (the settle's
                                # $.retry_file_ids scope) and re-raise so the
                                # worker wrapper converts and settles; the file
                                # row itself was restored by
                                # process_existing_file's cancellation handler.
                                # Files that already FAILED earlier in THIS
                                # attempt (failed_ids) must ride the retry scope
                                # too — otherwise the narrowed retry re-runs only
                                # the interrupted+remaining files, the failed
                                # ones keep their error rows, and the job
                                # completes reporting false success (PR #1018
                                # review B2: file1 raises, file2 hangs → scope
                                # [2, 3], file 1 never retried). Order-stable
                                # dedupe: failed first (oldest failure first),
                                # then the interrupted + remaining tail.
                                # FB-005: carry the discovering attempt's
                                # duplicate ledger into the stall settle.
                                self._stall_duplicate_ids = [
                                    int(fid) for fid in duplicate_ids
                                ]
                                self._stall_retry_file_ids = list(
                                    dict.fromkeys(
                                        [int(fid) for fid in failed_ids]
                                        + [
                                            int(fid)
                                            for fid in ordered_file_ids[
                                                max(total_files - 1, 0) :
                                            ]
                                        ]
                                    )
                                )
                                raise
                            except IngestCancelledError:
                                # issue #783 review PRR-011/F-001: a user
                                # cancellation during a staged rebuild skips the
                                # file WITHOUT destroying its previously indexed
                                # live content — the prior serving state is
                                # restored so the file is neither stranded in
                                # 'processing' nor silently unindexed.
                                logger.info(
                                    "Re-embed skipped for file_id=%d in vault_id=%d: "
                                    "ingest cancelled by user; restoring prior "
                                    "status %r",
                                    file_id,
                                    vault_id_file,
                                    prior_status,
                                )
                                try:
                                    if prior_status in ("indexed", "partial", "error"):

                                        def _restore_prior_status():
                                            with self.processor.pool.connection() as _conn:
                                                _rc = _conn.execute(
                                                    "UPDATE files SET status = ? "
                                                    "WHERE id = ? "
                                                    "AND status = 'processing'",
                                                    (prior_status, file_id),
                                                ).rowcount
                                                # Commit explicitly: pool
                                                # connections keep Python's
                                                # deferred-transaction default
                                                # and release_connection
                                                # ROLLS BACK an open
                                                # transaction (issue #548) —
                                                # without this commit the
                                                # restore was a silent no-op
                                                # and the file stranded in
                                                # 'processing' (found by the
                                                # #963 cancel-after-promotion
                                                # frozen leg).
                                                _conn.commit()
                                                return _rc

                                        await asyncio.to_thread(_restore_prior_status)
                                    self.processor.clear_cancel(file_id)
                                except Exception:  # noqa: BLE001 — never mask the skip
                                    logger.warning(
                                        "reindex cancel state restore failed for "
                                        "file_id=%d",
                                        file_id,
                                        exc_info=True,
                                    )
                                cancelled_files += 1
                                continue
                            except (
                                DocumentProcessingError,
                                FileNotFoundError,
                                OSError,
                                RuntimeError,
                                Exception,
                            ) as exc:
                                # Feedback FB-001: the exception text is a
                                # user-derived path carrier — render only the
                                # stable redacted code at default level, no
                                # exc_info; full detail goes to DEBUG.
                                logger.error(
                                    "Re-embed failed for file_id=%d in vault_id=%d: %s",
                                    file_id,
                                    vault_id_file,
                                    _redact_reindex_error(exc),
                                )
                                logger.debug(
                                    "Re-embed failure detail for file_id=%d: %r",
                                    file_id,
                                    exc,
                                )
                                failed_files += 1
                                # Issue #957 hygiene: compose the detail
                                # from the redacted code (the persist
                                # boundary maps any remnant anyway).
                                failed_details.append(
                                    f"file_id={file_id}: {_redact_reindex_error(exc)}"
                                )
                                # Issue #1112: duplicate-hash collisions are
                                # deterministic — tracked separately so the
                                # job settlers never fold them into the
                                # retry scope (a retry would stop at the
                                # pre-vector duplicate guard again).
                                if (
                                    isinstance(exc, BaseException)
                                    and classify_ingest_error(exc)
                                    == INGEST_ERROR_DUPLICATE_FILE
                                ):
                                    duplicate_ids.append(file_id)
                                    # FB-005 / Stage B final: capture at the
                                    # moment of discovery. A later watchdog
                                    # cancellation can land on the per-file
                                    # lock awaits BEFORE the CancelledError
                                    # handler copies the ledger; without this
                                    # the settle would persist an empty one.
                                    self._stall_duplicate_ids = list(duplicate_ids)
                                failed_ids.append(file_id)
                                if first_failure is None:
                                    first_failure = exc
                                continue

                # A staged rebuild (dimension OR same-dimension identity
                # change, issue #696) swaps only on full success.
                if rebuild_handle is not None:
                    if failed_files > 0:
                        # ReindexOperatorGuidance (issue #702): operator
                        # constant — persists verbatim at the boundary.
                        # issue #1131 RP-001: mark the abort so the outer
                        # except composes this attempt's per-file ledger.
                        staged_aborted = True
                        raise ReindexOperatorGuidance(
                            f"dimension rebuild aborted: {failed_files}/{total_files} "
                            f"file(s) failed to re-embed at dimension {probe_dim}"
                        )
                    if _job_identity() != job_start_identity:
                        # R1 guard (#696 comment 5946440228): the live
                        # identity moved underneath this job (an admin saved a
                        # new embedding model mid-run). Rows already staged
                        # were embedded under the old identity and later ones
                        # under the new — committing would build a
                        # mixed-generation table. Abort so the previous
                        # generation stays fully intact and intact-detectable.
                        # issue #1131 RP-001: mark the abort (see above).
                        staged_aborted = True
                        raise ReindexOperatorGuidance(
                            "embedding identity changed during reindex; the "
                            "staged rebuild was aborted so no mixed-generation "
                            "table is committed. Re-run the reindex job."
                        )
                    commit_attempted = True
                    await vector_store.commit_dimension_rebuild(rebuild_handle)
                    rebuild_handle = None
            except BaseException:
                # Old index preserved: drop the temp table, then let the outer
                # handler fail the job. EXCEPT when the failure came from
                # commit_dimension_rebuild itself (#696): after the live-table
                # drop the temp table is the RECOVERY artifact the commit's
                # CRITICAL log names — dropping it would destroy the only
                # complete replacement copy. It must be promoted manually
                # before any re-run (the next begin drops it as stale).
                # BaseException (not Exception) so cancellation (shutdown)
                # also aborts an open rebuild instead of leaking the flag and
                # stranding the staged table until process exit.
                if rebuild_handle is not None:
                    if commit_attempted:
                        logger.critical(
                            "Reindex job %d: dimension rebuild commit failed; "
                            "temp table '%s' is PRESERVED as the recovery "
                            "artifact (promote it manually before re-running "
                            "the reindex).",
                            job_id,
                            getattr(rebuild_handle, "table_name", "?"),
                        )
                    else:
                        await vector_store.abort_dimension_rebuild(rebuild_handle)
                        rebuild_handle = None
                raise

            # Determine final job status and result. A zero-file job does NOT
            # early-return (final-critic round 1, issue #736): an all-vault
            # reindex on an emptied index must still run the guarded
            # identity-record + readiness lift below — otherwise the gate
            # stays down forever now that uploads are refused while gated
            # (the fresh-install path: set the model before uploading
            # anything). The embed loop above is a no-op with zero files
            # (probe_dim stays None, so the record uses settings.embedding_dim),
            # and the failed_files>0 path is unreachable with zero files.
            # Feedback FB-016 (review 6985516412 F-008) / Stage B r4: a
            # narrowed retry scope can be PARTLY or entirely duplicate-settled
            # by an EXTERNAL writer between attempts; the four ABSORB
            # predicates drop those rows. Recount the excluded terminal ids
            # for the requested scope BEFORE the zero/nonzero decision (and
            # keep the vault filter so a shared retry id in another vault is
            # never attributed to this job).
            if retry_scope_json is not None:
                async with self.processor.pool.connection_async() as zconn:
                    scope_sql = (
                        "SELECT id FROM files WHERE status = 'error' "
                        "AND error_message IS NOT NULL "
                        "AND error_message LIKE 'DUPLICATE_FILE:%' "
                        "AND id IN (SELECT value FROM json_each(?))"
                    )
                    scope_args: list = [retry_scope_json]
                    if vault_id is not None:
                        scope_sql += " AND vault_id = ?"
                        scope_args.append(vault_id)
                    settled = zconn.execute(scope_sql, scope_args).fetchall()
                for srow in settled:
                    sid = int(srow["id"] if hasattr(srow, "keys") else srow[0])
                    if sid not in duplicate_ids:
                        duplicate_ids.append(sid)
                # FB-005: these were just discovered, so a later watchdog
                # cancellation must find them in the stall state too.
                if duplicate_ids:
                    self._stall_duplicate_ids = list(duplicate_ids)

            def _with_absorbed_ledger(payload_result: dict) -> dict:
                """FB-016 / Stage B r5: every terminal return after the
                recount must carry the externally duplicate-settled ids,
                including the two readiness-skip early returns below."""
                if duplicate_ids:
                    payload_result["duplicate_file_ids"] = sorted(set(duplicate_ids))
                    payload_result["failed"] = len(set(duplicate_ids))
                return payload_result

            if total_files == 0:
                logger.info(
                    "Reindex job %d has no files to reindex; running the "
                    "guarded identity record and readiness lift.",
                    job_id,
                )
            if failed_files > 0:
                result = {
                    "processed": processed_files,
                    "failed": failed_files,
                    "details": failed_details[:10],
                    # Transport metadata for the lease caller's retry-scope
                    # narrowing (issue #702): popped before any persistence.
                    "failed_ids": failed_ids,
                    # issue #1112: deterministic duplicate-hash failures —
                    # the settlers exclude these from every retry scope and
                    # compose them into the terminal result so the
                    # operator-visible outcomes survive mixed retries.
                    "duplicate_file_ids": duplicate_ids,
                }
                logger.error(
                    "Reindex job %d failed for %d/%d files; stored model identity left unchanged.",
                    job_id,
                    failed_files,
                    total_files,
                )
                return "failed", result, first_failure

            # Update stored model identity and readiness BEFORE reporting
            # completion. If this fails, the job is failed so the app is not
            # left in a mismatched state on restart (metadata not persisted
            # but job reported as completed). After a committed dimension
            # rebuild (W13) the recorded dim is the probe-observed dim the
            # new index was actually built at. Issue #696 adds the R1
            # completion guard: if the live identity moved underneath the
            # job (in-flight settings save), skip BOTH the metadata write and
            # the readiness lift — the sidecar stays uncorrupted so the
            # mismatch remains detectable, and a re-run rebuilds cleanly.
            try:
                vector_store = self.processor.vector_store
                if vector_store is not None:
                    # [issue #736, implementation-review R1] Capture the
                    # readiness epoch BEFORE the R1 identity check below: a
                    # settings save landing between the identity comparison
                    # and a later epoch snapshot would hand the snapshot the
                    # ALREADY-BUMPED epoch, letting the stale job lift
                    # readiness over the invalidation. With the capture
                    # first, every interleaving EXCEPT a same-run A->B->A
                    # identity round-trip is covered (pre-existing at base;
                    # review2 F-26) — a save before the identity check trips
                    # R1 (identity moved, job failed), a save after it drifts
                    # the epoch and suppresses the lift.
                    epoch_at_completion_entry = readiness_epoch(vector_store)
                    if _job_identity() != job_start_identity:
                        # Identity moved between job start and completion. On
                        # the staged path the (old-identity) drain snapshot is
                        # now stale relative to the COMMITTED table — clear it
                        # so an automatic retry cannot pin the OLD model
                        # against the NEW table (PRR-009's chain, sibling of
                        # the 3852 branch). On the in-place path there is no
                        # snapshot; the table may hold a mixed in-place
                        # rewrite, which the surfaced 503 state already gates.
                        if commit_attempted:
                            # [issue #706] The dimension-rebuild commit already
                            # persisted THIS job's start identity to the
                            # sidecar as part of the swap, so the sidecar
                            # already holds the committed table's true build
                            # identity; the skip-write/skip-lift behavior below
                            # is unchanged and still correct (a live-identity
                            # write here would corrupt it).
                            try:
                                clear_moved = getattr(
                                    vector_store,
                                    "clear_draining_embedding_config",
                                    None,
                                )
                                if callable(clear_moved):
                                    await clear_moved()
                            except Exception:  # noqa: BLE001 - best-effort
                                logger.warning(
                                    "Reindex job %d: could not clear the "
                                    "draining snapshot after the mid-run "
                                    "identity change; manually delete the "
                                    "'embedding_draining_config' settings_kv "
                                    "row before re-running.",
                                    job_id,
                                    exc_info=True,
                                )
                            logger.error(
                                "Reindex job %d: embedding identity changed "
                                "during the run; stored model identity left "
                                "unchanged and readiness NOT lifted (re-run "
                                "the reindex job). The staged generation was "
                                "already committed and is live; the recorded "
                                "identity/readiness are stale until a reindex "
                                "completes, and the draining snapshot was "
                                "just cleared (delete the "
                                "'embedding_draining_config' settings_kv row "
                                "manually if that clear failed).",
                                job_id,
                            )
                        else:
                            logger.error(
                                "Reindex job %d: embedding identity changed "
                                "during the run; stored model identity left "
                                "unchanged and readiness NOT lifted (re-run "
                                "the reindex job). The in-place re-embed may "
                                "have written a mixed table; the recorded "
                                "identity/readiness are stale until a reindex "
                                "completes.",
                                job_id,
                            )
                        # Issue #702: carry the operator guidance as the
                        # failure channel so jobs.error keeps the actionable
                        # text (verbatim guidance class) instead of None.
                        # Identity failures keep their original GLOBAL shape
                        # (full-scope retry). The externally recounted ledger
                        # travels via self._stall_duplicate_ids, unioned by
                        # the runner below — adding it to the result would
                        # mis-trigger the duplicate-only terminal arm.
                        return (
                            "failed",
                            {"processed": processed_files, "failed": 0},
                            ReindexOperatorGuidance(
                                "embedding identity changed during the run; "
                                "stored model identity left unchanged and "
                                "readiness NOT lifted (re-run the reindex job)"
                            ),
                        )
                    # [issue #736] A vault-scoped reindex never records a
                    # validating identity or lifts a DOWN gate: other vaults
                    # still hold old-model vectors, so lifting here would
                    # deterministically serve a mixed index. When the gate is
                    # UP (steady state) scoped jobs keep today's full sequence
                    # — mark_ready(True) is a semantic no-op there and the
                    # metadata failure-injection suites depend on the write
                    # running.
                    # [review2 F-06] A retry-scoped all-vault job is partial
                    # too: its retry_file_ids select only the failed subset,
                    # so with the gate down a completion (in particular a
                    # ZERO-ROW scope after the files were deleted) must not
                    # record the identity or lift — the sidecar would then
                    # match the configured model and a restart would never
                    # re-detect the mismatch over the old-model vectors
                    # outside the scope.
                    job_scope_is_partial = (
                        vault_id is not None or bool(retry_file_ids)
                    )
                    if job_scope_is_partial and (
                        getattr(vector_store, "_ready", True) is False
                    ):
                        logger.warning(
                            "Reindex job %d (vault %r, retry-scoped %r) "
                            "completed while the readiness gate is down; "
                            "stored model identity and readiness left "
                            "unchanged — an ALL-VAULT reindex is required "
                            "to lift an embedding-mismatch gate.",
                            job_id,
                            vault_id,
                            bool(retry_file_ids),
                        )
                        return (
                            "completed",
                            _with_absorbed_ledger(
                                {
                                    "processed": processed_files,
                                    "failed": 0,
                                    "readiness_lifted": False,
                                    "readiness_skip_reason": (
                                        "vault_scoped_gate_down"
                                        if vault_id is not None
                                        else "retry_scope_gate_down"
                                    ),
                                }
                            ),
                            None,
                        )
                    # [issue #706] Record the JOB-START identity, not the live
                    # one: when the R1 guard above passed, job-start == live,
                    # so behavior is identical — and a settings save landing
                    # between the guard and this write can no longer record
                    # the wrong identity over a table embedded under the old
                    # one. On the staged path the same values were already
                    # persisted at commit; this re-write is idempotent.
                    epoch_at_record = epoch_at_completion_entry
                    await vector_store.record_embedding_metadata(
                        probe_dim or settings.embedding_dim,
                        raise_on_error=True,
                        model_id=job_identity_snapshot.get("model_id")
                        if commit_attempted and job_identity_snapshot
                        else None,
                        prefix_hash=job_identity_snapshot.get("prefix_hash")
                        if commit_attempted and job_identity_snapshot
                        else None,
                    )
                    # [issue #736] Epoch-guarded lift: a settings save that
                    # invalidated readiness during the metadata await bumped
                    # the epoch; the guarded compare + mark_ready(True) are
                    # mutually exclusive with the invalidation flip, so a
                    # stale lift can never reopen the gate over a mismatch.
                    # mark_ready's body has no suspension point, so awaiting
                    # it inside the guard never yields the event loop (see
                    # readiness_guard).
                    readiness_lifted = False
                    with readiness_guard(vector_store):
                        if readiness_epoch(vector_store) == epoch_at_record:
                            await vector_store.mark_ready(True)
                            readiness_lifted = True
                    if not readiness_lifted:
                        logger.warning(
                            "Reindex job %d: readiness was invalidated during "
                            "completion; the gate is left down — re-run the "
                            "reindex under the new identity.",
                            job_id,
                        )
                        return (
                            "completed",
                            _with_absorbed_ledger(
                                {
                                    "processed": processed_files,
                                    "failed": 0,
                                    "readiness_lifted": False,
                                    "readiness_skip_reason": (
                                        "invalidated_during_completion"
                                    ),
                                }
                            ),
                            None,
                        )
                    # Cutover complete: the draining snapshot that pinned
                    # query embedding to the old generation is obsolete (#696).
                    clear_drain = getattr(
                        vector_store, "clear_draining_embedding_config", None
                    )
                    if callable(clear_drain):
                        try:
                            await clear_drain()
                        except Exception:  # noqa: BLE001 - cutover already committed
                            logger.warning(
                                "Reindex job %d: failed to clear the draining "
                                "embedding config after cutover (a later "
                                "rebuild cross-checks it against the sidecar "
                                "and refuses to pin on mismatch).",
                                job_id,
                                exc_info=True,
                            )
                    logger.info(
                        "Vector store model identity updated and marked ready after reindex job %d.",
                        job_id,
                    )
                else:
                    logger.warning(
                        "Vector store unavailable; cannot update model identity after reindex job %d.",
                        job_id,
                    )
            except Exception as exc:
                logger.exception(
                    "Failed to update vector store model identity after reindex job %d",
                    job_id,
                )
                if commit_attempted:
                    # The staged generation was already COMMITTED: the drain
                    # snapshot no longer describes the live table. Clear it so
                    # an automatic retry's serving pin cannot resolve to the
                    # OLD model against the NEW table (silently wrong dense
                    # retrieval for the whole retry — issue #696 feedback
                    # round). The surfaced unpinned path takes over instead.
                    try:
                        clear_stale = getattr(
                            self.processor.vector_store,
                            "clear_draining_embedding_config",
                            None,
                        )
                        if callable(clear_stale):
                            await clear_stale()
                            logger.warning(
                                "Reindex job %d: cleared the draining snapshot "
                                "after the post-commit identity write failed; a "
                                "retry will serve WITHOUT a pin (degraded "
                                "dense retrieval) until it completes.",
                                job_id,
                            )
                    except Exception:  # noqa: BLE001 - best-effort cleanup
                        logger.error(
                            "Reindex job %d: could not clear the draining "
                            "snapshot after the post-commit identity write "
                            "failed; a retry may pin the OLD model against "
                            "the committed NEW table. Manually delete the "
                            "'embedding_draining_config' settings_kv row "
                            "before re-running.",
                            job_id,
                            exc_info=True,
                        )
                # Issue #702 (P02-SK2-10): hand the exception OBJECT to the
                # caller so the lease settlement redacts at the persist
                # boundary instead of receiving an already-stringified path
                # that bypasses the #562 guard.
                # GLOBAL failure (empty result => full-scope retry). The
                # externally recounted ledger rides on _stall_duplicate_ids
                # (unioned by the runner) instead of in this result, which
                # would mis-trigger the duplicate-only terminal arm.
                return "failed", {}, exc

            result = {"processed": processed_files, "failed": 0}
            if duplicate_ids:
                # FB-016: preserve the terminal duplicate outcome of a fully
                # absorbed retry scope in the persisted result.
                result["duplicate_file_ids"] = sorted(set(duplicate_ids))
                result["failed"] = len(set(duplicate_ids))
            logger.info(
                "Reindex job %d completed successfully for %d files.",
                job_id,
                processed_files,
            )
            return "completed", result, None

        except Exception as exc:
            logger.exception("Error processing reindex job %s", job_id)
            # Issue #702 (P02-SK2-10): same contract as the inner return —
            # the exception object, redacted at the persist boundary.
            # issue #1131 RP-001: a staged-rebuild abort that already
            # discovered per-file outcomes must not discard them — compose
            # the ledger (mirror of the normal composed shape, same
            # ten-entry details bound) so the runner's arms surface the
            # duplicates instead of the empty global shape. An identity-only
            # abort with empty ledgers keeps the exact ("failed", {}, exc)
            # shape the cap arm's error-only contract expects.
            # Review F-001 (pr1169-20261117): compose ONLY the duplicate
            # ledger. Including failed_ids made the runner persist a
            # narrowed $.retry_file_ids whose attempt-2 re-run can never
            # execute — a staged rebuild only exists under a dimension/
            # identity change, and that is exactly what the #702 refusal
            # guard rejects for a scoped attempt, so every retry raised
            # guidance to the attempt cap (base's empty shape kept the
            # full scope and could complete). With duplicates composed
            # alone, the duplicate-only terminal arm settles 'failed' on
            # the first attempt (#820 determinism: deterministic refusals
            # never burn the ladder) and the operator runs a fresh
            # reindex; a PURE-transient staged abort keeps the empty
            # shape so attempt 2 re-stages the FULL scope.
            # Delta-review r2 F-1: the transient failures of THIS attempt
            # ride along as transient_failed_ids — transport metadata the
            # runner pops before persistence (same contract as
            # duplicate_file_ids) and folds into the settled 'failed'
            # count WITHOUT entering the retry scope, so terminal
            # settlement keeps the distinct transient+duplicate
            # accounting instead of recounting duplicates alone.
            if staged_aborted and duplicate_ids:
                composed_abort = {
                    "duplicate_file_ids": sorted(set(duplicate_ids)),
                    "transient_failed_ids": sorted(
                        {int(i) for i in failed_ids} - set(duplicate_ids)
                    ),
                    "failed": len(
                        {int(i) for i in failed_ids} | set(duplicate_ids)
                    ),
                    "details": list(failed_details[:10]),
                }
                return "failed", composed_abort, exc
            return "failed", {}, exc

    async def _process_task_wrapper(self, task: TaskItem) -> None:
        """
        Wrapper for _process_task that ensures task_done() is always called.

        This wrapper guarantees queue.task_done() is called even if _process_task
        raises an exception or continues early. It also maintains the live-job
        lease (issue #513 W25): the file id is registered from dequeue until
        settle so the periodic orphan rescan never steals a row a worker is
        actively processing — even one stuck for hours in a long parse.
        """
        leased_id = task.file_id
        lease_registered = False
        if leased_id is None and task.lease is None:
            task.lease = _IngestLeaseHolder(self)
        try:
            if leased_id is not None:
                async with self._active_file_ids_lock:
                    # This dequeue consumes exactly one ownership count. Keep
                    # any sibling same-file task visible until it is dequeued.
                    self._unmark_file_queued_locked(leased_id)
                    # A route task already queued when recovery claimed this
                    # row must be consumed as a no-op; the recovery-owned task
                    # is the sole processor for the row.
                    if not task.recovery_claim and leased_id in self._recovery_file_ids:
                        return
                    self._acquire_file_lease(leased_id)
                    lease_registered = True
            if task.attempt_recorded is not None:
                await task.attempt_recorded.wait()
            await self._process_task(task)
        finally:
            try:
                if leased_id is not None and lease_registered:
                    async with self._active_file_ids_lock:
                        self._release_file_lease(leased_id)
                        if task.recovery_claim and not task.retry_scheduled:
                            self._recovery_file_ids.discard(leased_id)
                elif task.lease is not None and not task.retry_scheduled:
                    await task.lease.release_if_settled()
                    if task.recovery_claim and task.lease.file_id is not None:
                        await self._release_recovery_file(task.lease.file_id)
            finally:
                self.queue.task_done()

    async def _run_task_processing(
        self, task: TaskItem
    ) -> Optional[GenerationCleanupPending]:
        """Processing core shared by both transports (issue #559).

        Performs the work and the success-side enrichment fan-out and RAISES
        on failure — retry/lease settlement is the caller's decision. The
        legacy transport wraps this with in-memory retry handling; the lease
        transport settles the durable row from the raised outcome.
        """
        kwargs = {}
        if task.settle_cleanup_handoff is not None:
            kwargs["settle_cleanup_handoff"] = task.settle_cleanup_handoff
        if task.file_id is not None:
            # Async upload path: the row already exists with status='pending'
            # / phase='queued' and the duplicate check has already passed.
            # The route-computed content hash (issue #513 W8) is forwarded
            # when present so the file is hashed exactly once.
            if task.file_hash is not None:
                kwargs["file_hash"] = task.file_hash
            if task.recovery_claim and task.attempt <= 1:
                kwargs["require_pending_claim"] = True
            if task.user_attempt_id is not None:
                kwargs["ingest_attempt_id"] = task.user_attempt_id
            elif task.job_id is not None:
                kwargs["ingest_job_id"] = task.job_id
            result = await self.processor.process_existing_file(
                file_id=task.file_id,
                file_path=task.file_path,
                vault_id=task.vault_id,
                **kwargs,
            )
        else:
            # Legacy path (scan/email): processor handles dup check + insert.
            result = await self.processor.process_file(
                task.file_path,
                source=task.source,
                email_subject=task.email_subject,
                email_sender=task.email_sender,
                vault_id=task.vault_id,
                lease=task.lease.register if task.lease is not None else None,
                **kwargs,
            )
        if result is None:
            logger.debug(
                "Ingest processing claim or generation lost (file_id=%s); "
                "skipping success handling",
                task.file_id,
            )
            return
        if isinstance(result, GenerationCleanupPending):
            logger.info(
                "Ingest handed off with generation cleanup pending (file_id=%s)",
                result.file_id,
            )
            return result
        await self._enqueue_indexed_enrichment(result)
        logger.info(
            f"Successfully processed (file_id={task.file_id},"
            f" path_len={len(task.file_path)})"
        )
        logger.debug(f"Successfully processed: {task.file_path}")

    async def _enqueue_indexed_enrichment(
        self, result: ProcessedDocument, ingest_token: str | None = None,
    ) -> None:
        if self.processor.should_enqueue_enrichment(
            result.chunks, result.vault_id, result.file_id
        ):
            if ingest_token is None:
                await self.processor.set_enrichment_status(result.file_id, "pending")
            else:
                status = await self.processor.set_enrichment_status(
                    result.file_id, "pending", require_ingest_token=ingest_token
                )
                if status == ENRICHMENT_WRITE_NOT_CURRENT:
                    return
            await self.enqueue_enrichment(
                EnrichmentTaskItem(
                    file_id=result.file_id,
                    file_path=result.file_path,
                    vault_id=result.vault_id,
                    file_hash=result.file_hash,
                    chunks=result.chunks,
                    document_text=result.document_text,
                    attempt=0,
                )
            )
        if self.multimodal_service is not None:
            await asyncio.to_thread(
                self.enqueue_atom_enrichment,
                file_id=result.file_id,
                vault_id=result.vault_id,
                file_hash=result.file_hash,
                document_title=os.path.basename(result.file_path or ""),
                **({"require_ingest_token": ingest_token} if ingest_token is not None else {}),
            )

    async def _settle_memory_ingest_attempt(self, task: TaskItem, cancelled: bool = False) -> None:
        if task.user_attempt_id is None or self.processor.pool is None:
            return

        def settle() -> None:
            with self.processor.pool.connection() as conn:
                conn.execute(
                    "UPDATE file_ingest_attempts SET settled_status = CASE WHEN ? THEN 'cancelled' "
                    "ELSE (SELECT CASE WHEN status IN ('indexed', 'partial', 'error') THEN status END "
                    "FROM files WHERE files.id = file_ingest_attempts.file_id "
                    "AND files.vault_id = file_ingest_attempts.vault_id) END "
                    "WHERE id = ? AND file_id = ? AND vault_id = ? AND settled_status IS NULL "
                    "AND id = (SELECT MAX(id) FROM file_ingest_attempts WHERE file_id=? AND vault_id=?)",
                    (cancelled, task.user_attempt_id, task.file_id, task.vault_id, task.file_id, task.vault_id),
                )
                conn.commit()

        try:
            await asyncio.to_thread(settle)
        except Exception:
            logger.warning("Could not settle ingestion attempt %s", task.user_attempt_id, exc_info=True)

    async def _process_task(self, task: TaskItem) -> None:
        """
        Process a single task with retry logic.

        Args:
            task: TaskItem containing file path, attempt count, and optional email metadata

        On failure, requeues the task with incremented attempt count
        and exponential backoff delay if retries remain.
        """
        if task.cancelled:
            # Worker-skip contract (BackgroundProcessor.cancel_pending_jobs,
            # issue #516 / DRAFT-023): this item was cancelled while queued.
            # The enqueueing side has compensated — deleted the files row and
            # the bytes this task points at — so drop it instead of running
            # it into missing state. The queue's task_done() is still called
            # by _process_task_wrapper's finally block.
            logger.info(
                "Skipping cancelled ingestion task (file_id=%s, path_len=%d)",
                task.file_id,
                len(task.file_path),
            )
            logger.debug(
                "Skipping cancelled ingestion task for %s (file_id=%s)",
                task.file_path,
                task.file_id,
            )
            await self._settle_memory_ingest_attempt(task, cancelled=True)
            return
        logger.info(
            f"Processing file (attempt {task.attempt},"
            f" file_id={task.file_id}, path_len={len(task.file_path)})"
        )
        logger.debug(
            f"Processing file: {task.file_path} (attempt {task.attempt},"
            f" file_id={task.file_id})"
        )

        try:
            await self._run_task_processing(task)
        except IngestCancelledError as exc:
            # issue #783: user cancellation — unwind, never retry, never
            # land status='error'.
            await self._handle_cancellation(task, exc)
            await self._settle_memory_ingest_attempt(task, cancelled=True)
        except DocumentProcessingError as e:
            logger.error(
                f"Processing error (path_len={len(task.file_path)},"
                f" exc={type(e).__name__})"
            )
            logger.debug(f"Processing error for {task.file_path}: {e}")
            await self._handle_failure(task, e)

        except Exception as e:
            logger.error(
                f"Unexpected error processing"
                f" (path_len={len(task.file_path)}, exc={type(e).__name__})"
            )
            logger.debug(f"Unexpected error processing {task.file_path}: {e}")
            await self._handle_failure(task, e)
        else:
            await self._settle_memory_ingest_attempt(task)

    async def _handle_failure(self, task: TaskItem, error: BaseException | str) -> None:
        """
        Handle task failure with retry logic.

        Args:
            task: The failed task
            error: The caught exception, or an operator-constructed constant
                string. ``str`` is trusted verbatim (operator constants); only
                ``BaseException`` payloads are redacted before persistence,
                because the persisted error fields are user-facing (issue #562).

        Schedules a deferred retry with incremented attempt count if retries
        remain (issue #513 W11 / RC-6: the backoff sleeps in the dedicated
        retry scheduler, never in the worker's consume slot, and the requeue
        is delivered by the scheduler as a queue PRODUCER — a full bounded
        queue can no longer self-deadlock the sole consumer). When retries are
        exhausted (permanent failure), the retry backlog is full, or shutdown
        is in progress, and ``task.file_id`` is set, writes ``status='error'``,
        ``error_message``, and ``phase='error'`` to the corresponding ``files``
        row so the file is not left stuck in 'processing'.
        """
        # Don't requeue if shutdown is in progress
        if self.shutdown_event.is_set():
            logger.warning(
                f"Task failed during shutdown, not requeuing"
                f" (path_len={len(task.file_path)})"
            )
            logger.debug(
                f"Task failed for {task.file_path} during shutdown, not requeuing"
            )
            return

        # Issue #820: an ingest refused by the #691 dimension probe is
        # DETERMINISTICALLY non-retryable — the live index dimension cannot
        # change back between attempts, so the generic ladder would re-parse
        # and re-embed the whole document on every attempt before landing on
        # the same terminal refusal. Settle to the permanent-failure path on
        # the FIRST attempt (same terminal write the retries-exhausted path
        # uses, so the file row lands its DIMENSION_CHANGED stable code).
        # Only DIMENSION_CHANGED and #1112's DUPLICATE_FILE are
        # short-circuited: another indexed/partial row owning the hash
        # cannot un-own it between attempts, and every retry would stop at
        # the pre-vector duplicate guard anyway; contention keeps its
        # #1011 never-terminal predicate and every other class keeps the
        # ladder.
        if (
            isinstance(error, BaseException)
            and classify_ingest_error(error)
            in (INGEST_ERROR_DIMENSION_CHANGED, INGEST_ERROR_DUPLICATE_FILE)
        ):
            logger.warning(
                "Task failed with a deterministic refusal "
                "(%s); settling permanently on attempt %d "
                "without retry (issue #820, #1112) "
                "(path_len=%d)",
                classify_ingest_error(error),
                task.attempt,
                len(task.file_path),
            )
            logger.debug(
                "Task failed for %s with a deterministic refusal (%s)",
                task.file_path,
                classify_ingest_error(error),
            )
            self._mark_task_permanently_failed(task, error)
            await self._settle_memory_ingest_attempt(task)
            return

        if task.attempt < self.max_retries or (
            isinstance(error, BaseException)
            and classify_ingest_error(error) == INGEST_ERROR_VECTOR_STORE_LOCK_TIMEOUT
        ):
            # Calculate exponential backoff delay (exponent bounded so a
            # long contention sequence cannot overflow).
            delay = self.retry_delay * (2 ** min(task.attempt - 1, 6))
            if isinstance(error, (ParseDeadlineError, ParseInFlightError)):
                # Same floor as the lease transport (issue #703): wait
                # out the parse-timeout window before retrying.
                delay = max(delay, settings.document_parse_timeout)
            if (
                isinstance(error, BaseException)
                and classify_ingest_error(error)
                == INGEST_ERROR_VECTOR_STORE_LOCK_TIMEOUT
            ):
                # Issue #1011: contention is never terminal on this
                # transport either — same floored/capped backoff as the
                # lease settlement.
                lock_window = float(settings.write_lock_timeout_seconds)
                delay = min(delay, max(60.0, lock_window))
                delay = max(delay, lock_window)
            logger.warning(
                f"Task failed, "
                f"retrying in {delay}s (attempt {task.attempt + 1}/{self.max_retries},"
                f" path_len={len(task.file_path)})"
            )
            logger.debug(
                f"Task failed for {task.file_path}, "
                f"retrying in {delay}s (attempt {task.attempt + 1}/{self.max_retries})"
            )

            # Requeue with incremented attempt count, preserving metadata
            new_task = TaskItem(
                file_path=task.file_path,
                attempt=task.attempt + 1,
                source=task.source,
                email_subject=task.email_subject,
                email_sender=task.email_sender,
                vault_id=task.vault_id,
                file_id=task.file_id,
                file_hash=task.file_hash,
                recovery_claim=task.recovery_claim,
                user_attempt_id=task.user_attempt_id,
                lease=task.lease,
                retry_scheduled=False,
            )
            task.retry_scheduled = True
            retry_scheduled = self._schedule_retry(
                queue=self.queue, item=new_task, delay=delay
            )
            if not retry_scheduled:
                task.retry_scheduled = False
                if (
                    isinstance(error, BaseException)
                    and classify_ingest_error(error)
                    == INGEST_ERROR_VECTOR_STORE_LOCK_TIMEOUT
                ):
                    # Issue #1011: contention is never terminal even when
                    # the retry backlog is full. Hand the file to the real
                    # stranded-upload recovery sweep instead of the
                    # permanent-failure path: persist the exact eligibility
                    # predicate that sweep selects on (status='pending' AND
                    # phase='queued', fenced to in-flight states). NO
                    # in-memory queued reservation is created — without a
                    # retry ticket it would block _claim_recovery_file
                    # while creating no consumer — and no recovery_claim
                    # transfer happens; the wrapper's settle cleanup
                    # releases the active-file reservation.
                    if task.file_id is not None:

                        def _mark_sweep_eligible():
                            with self.processor.pool.connection() as conn:
                                conn.execute(
                                    "UPDATE files SET status = 'pending', "
                                    "phase = 'queued' WHERE id = ? "
                                    "AND status IN ('pending', 'processing')",
                                    (task.file_id,),
                                )
                                conn.commit()

                        await asyncio.to_thread(_mark_sweep_eligible)
                    logger.warning(
                        "Task retry for file_id=%s could not be scheduled "
                        "(retry backlog full) during write-lock contention; "
                        "file left pending/queued for the recovery sweep "
                        "(issue #1011) (path_len=%d)",
                        task.file_id,
                        len(str(task.file_path)),
                    )
                    logger.debug(
                        "Task retry could not be scheduled for %s",
                        task.file_path,
                    )
                else:
                    # Retry backlog full (or shutdown began between the
                    # checks): escalate to the permanent-failure path
                    # instead of blocking.
                    logger.error(
                        "Task retry for file_id=%s could not be scheduled "
                        "(retry backlog full); treating as permanent "
                        "failure: %s (path_len=%d)",
                        task.file_id,
                        # FB-017: a system-generated string error renders
                        # as the constant "str" under type(...).__name__.
                        error
                        if isinstance(error, str)
                        else type(error).__name__,
                        len(str(task.file_path)),
                    )
                    logger.debug(
                        "Task retry permanently failed for %s: %s",
                        task.file_path,
                        error,
                    )
                    self._mark_task_permanently_failed(task, error)
            elif task.file_id is not None:
                # The retry ticket owns a queue slot even while it waits in the
                # deferred scheduler. This prevents recovery from claiming the
                # same row after the active attempt settles.
                async with self._active_file_ids_lock:
                    self._mark_file_queued_locked(task.file_id)
                if task.recovery_claim:
                    # Transfer the reservation to the deferred recovery retry;
                    # the wrapper must not release it when this attempt settles.
                    task.recovery_claim = False
            elif task.recovery_claim:
                # Transfer the reservation to the deferred recovery retry;
                # the wrapper must not release it when this attempt settles.
                task.recovery_claim = False
        else:
            self._mark_task_permanently_failed(task, error)
            await self._settle_memory_ingest_attempt(task)

    def _mark_task_permanently_failed(
        self, task: TaskItem, error: BaseException | str
    ) -> None:
        # ``str`` is trusted verbatim (operator constants); only BaseException
        # payloads are redacted, because the persisted error fields are
        # user-facing (issue #562).
        safe_error = error if isinstance(error, str) else redact_ingest_error(error)
        # Mark file as error in database so it doesn't stay in 'processing'.
        # issue #704 (T1-25-S2-04, review R1): guarded like every other
        # terminal writer — a concurrently settled row (cancel, or an
        # AC3-style prior-status restore that already landed) must not be
        # demoted to 'error' by the attempt cap.
        if task.file_id is not None and self.processor.pool is not None:
            try:
                with self.processor.pool.connection() as conn:
                    # issue #1112: phase_message joins the terminal write so a
                    # capped row can never keep the last stage label (the
                    # two-user-facing-columns convention; documents.py's
                    # phase_message writer precedent).
                    conn.execute(
                        "UPDATE files SET status='error', "
                        "error_message=?, phase='error', phase_message=? "
                        "WHERE id = ? AND status IN ('pending', 'processing')",
                        (safe_error[:500], safe_error[:500], task.file_id),
                    )
                    conn.commit()
            except Exception:
                logger.warning(
                    "Failed to update file status to 'error' for file_id=%s",
                    task.file_id,
                )
        logger.error(
            f"Task permanently failed for file_id={task.file_id} "
            f"at attempt {task.attempt}/{self.max_retries}: "
            # FB-017/Stage B: system-generated string errors render as the
            # constant "str" under type(...).__name__; keep their text (it
            # is leak-free) and use the class only for real exceptions.
            f"{error if isinstance(error, str) else type(error).__name__} "
            f"(path_len={len(str(task.file_path))})"
        )
        logger.debug(
            "Task permanently failed for %s: %s", task.file_path, error
        )

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_alive(self) -> bool:
        """Task liveness of this processor (issues #902/#911).

        Distinguishes a mounted-but-not-running object from one with live
        ingestion consumers: lifespan's ``_safe_await`` swallows ``start()``
        failures and timeouts, which leaves the object mounted with
        ``_running=False`` and no worker tasks (while ``enqueue`` still
        accepts work nobody will consume). Task liveness, not forward
        progress — a live-but-wedged worker task still reports True.
        """
        return self._running and any(not task.done() for task in self._worker_tasks)

    @property
    def queue_size(self) -> int:
        """Backlog size for the ACTIVE transport (issue #702 / P02-SK2-02).

        Lease mode (the shipped default): the durable ``jobs`` rows ARE the
        queue, and the in-memory ``asyncio.Queue`` stays empty (enqueue
        returns before any put) — count non-terminal ingestion rows instead,
        served by ``idx_jobs_claim(queue, status, ...)``; a failed count
        RAISES rather than degrading to the structurally-empty in-memory
        reading (a fabricated 0 would mask exactly the distress this metric
        exists to expose). Legacy mode (or no pool): the in-memory queue's
        depth, as before.
        """
        if getattr(self, "_ingest_lease_enabled", False):
            if self.processor is None or self.processor.pool is None:
                return self.queue.qsize()
            # No degradation-to-qsize in lease mode (PR #858 feedback round,
            # PRR-012 / out-of-band F-008): the in-memory queue is
            # structurally empty here, so a failed durable COUNT would
            # surface an authoritative-looking 0 exactly when the DB is in
            # distress. Let the failure propagate — /health's probe wrapper
            # omits the key and logs it, which is the honest reading.
            with self.processor.pool.connection() as conn:
                return int(
                    conn.execute(
                        "SELECT COUNT(*) FROM jobs WHERE queue = ? "
                        "AND status IN ('pending', 'running')",
                        (INGESTION_QUEUE,),
                    ).fetchone()[0]
                )
        return self.queue.qsize()
