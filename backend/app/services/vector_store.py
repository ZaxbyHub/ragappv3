"""
LanceDB vector store service for semantic search.
"""

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, cast

import lancedb
import numpy as np
import pyarrow as pa
from lancedb.expr import col, lit
from lancedb.index import FTS, IvfPq

from app.config import settings
from app.models import migration_journal
from app.utils.fusion import cross_scale_span_ids, rrf_fuse


async def _list_table_names(db: object) -> list[str]:
    """List all table names via the non-deprecated paginated API.

    Replaces ``AsyncConnection.table_names()`` (deprecated in the pinned
    lancedb; issue #754). ``list_tables()`` returns a ``ListTablesResponse``
    with ``.tables`` (page of names) and ``.page_token`` (None or empty when
    exhausted). The loop stops on any falsy token and fails loudly on a
    repeated token (server-side pagination bug) instead of looping forever
    or truncating silently.
    """
    names: list[str] = []
    token: str | None = None
    seen: set[str] = set()
    while True:
        response = await db.list_tables(page_token=token)
        names.extend(response.tables)
        token = response.page_token
        if not token:
            return names
        if token in seen:
            raise RuntimeError(
                "lancedb list_tables returned a repeated page token; "
                "refusing to loop forever"
            )
        seen.add(token)


logger = logging.getLogger(__name__)

# Thread lock for FTS exceptions counter
_fts_lock = threading.Lock()

# Issue #715 (T1-32-S-06): request-scoped FTS failure attribution. The
# instance counter below is process-wide, so two concurrent requests could
# steal each other's counts via get_fts_exceptions()' read-and-reset. The
# engine brackets each retrieval with start/end_request_fts_attribution();
# increments inside that window append to the request's buffer (Task-created
# coroutines share the buffer object through their copied context), and
# get_fts_exceptions() prefers the buffer when one is active.
_request_fts_buffer: ContextVar[Optional[List[int]]] = ContextVar(
    "_request_fts_buffer", default=None
)


def start_request_fts_attribution():
    """Open a request-scoped FTS failure window; returns (token, buffer)."""
    buffer: List[int] = []
    token = _request_fts_buffer.set(buffer)
    return token, buffer


def end_request_fts_attribution(token) -> None:
    """Close the request-scoped FTS failure window opened by the matching start."""
    _request_fts_buffer.reset(token)

# Minimum rows before creating vector index (deferred creation)
VECTOR_INDEX_MIN_ROWS = 256


def _get_search_semaphore_timeout() -> float:
    """Return the configured search semaphore timeout, falling back to the default when settings is mocked."""
    value = settings.search_semaphore_timeout_seconds
    return value if isinstance(value, (int, float)) else 30.0


def _get_vector_search_concurrency() -> int:
    """Return the configured search semaphore concurrency, falling back to the default when settings is mocked."""
    value = settings.vector_search_concurrency
    return value if isinstance(value, int) else 32


async def has_index(table: Any, column: str, kind: str) -> bool:
    """Return True iff ``table`` carries an index of type ``kind`` on ``column``.

    Detection is by column and index type against a real LanceDB listing —
    never by index name. ``create_index`` is called without ``name=`` in this
    module, so LanceDB auto-derives names (``text_idx`` for FTS on ``text``,
    ``embedding_idx`` for IvfPq on ``embedding``); the name is an
    implementation detail of the engine version, and two name-based guards
    have already been always-False against real tables (issue #148 ANN,
    issue #557 FTS). Reads ``idx.columns`` / ``idx.index_type`` directly:
    a listing entry missing those attributes raises AttributeError /
    TypeError, which propagates to the caller's existing error policy
    (no silent per-entry swallowing). Raises whatever ``list_indices()``
    raises as well.
    """
    indices = await table.list_indices()
    return any(
        list(idx.columns) == [column] and idx.index_type == kind
        for idx in indices
    )


def _lance_escape(value) -> str:
    """Escape a value for use in LanceDB SQL-like where clauses.

    Uses SQL-standard doubled single-quote escaping consistently.

    Security note — vault_id injection surface:
        LanceDB's ``.where()`` method accepts only a string expression, not
        parameter-bound values. Vault IDs are interpolated into filter strings
        like ``f"vault_id = '{safe_vault_id}'"`` at multiple call sites in this
        module (search, dense search, delete). Without escaping, a crafted
        vault_id value containing a single quote could break out of the string
        literal and inject arbitrary filter predicates.

        This function mitigates that risk by doubling all single quotes,
        following the SQL-standard escaping convention. While LanceDB exposes
        Expr-based filtering via ``col()``/``lit()``, the ``.where()`` method used
        throughout this module accepts only string expressions, so string-level
        escaping is the required defense for this call pattern.

        FTS search paths have been migrated to use Expr API (``col("vault_id").eq(lit(vault_id))``)
        at ``_search_single_scale()`` (~line 897) and ``search()`` (~line 1160). Dense arms
        retain string interpolation as a fallback since ``.where()`` requires a single string
        predicate and cannot mix Expr objects with user-provided filter strings.

    See also: ``_search_single_scale()`` (dense arm ~line 857), ``search()`` (dense arm ~line 1131),
    ``delete_by_vault()`` (line ~1385) for remaining call sites.
    """
    return str(value).replace("'", "''")


def _scale_search_filter(
    scale: str, filter_expr: Optional[str], vault_id: Optional[str],
) -> str:
    scale_filter = f"chunk_scale = '{_lance_escape(scale)}'"
    if vault_id is not None:
        vault_filter = f"vault_id = '{_lance_escape(vault_id)}'"
        if filter_expr:
            return f"({filter_expr}) AND ({scale_filter}) AND ({vault_filter})"
        return f"{scale_filter} AND ({vault_filter})"
    if filter_expr:
        return f"({filter_expr}) AND ({scale_filter})"
    return scale_filter


class VectorStoreError(RuntimeError):
    """Custom exception for vector store errors.

    Subclasses ``RuntimeError`` so the "Table not initialized" guard (issue
    #704) keeps satisfying every ``except RuntimeError`` / ``assertRaises(
    RuntimeError)`` contract that predated the classification wrap.
    """

    pass


class StaleGenerationCleanupError(VectorStoreError):
    """A vector read or write failed during stale-generation cleanup.

    Kept distinct from general vector-store errors so ingest callers can
    retain the replacement generation and defer indexed publication.
    """

    pass


class VectorStoreConnectionError(VectorStoreError):
    """Exception raised when connection to LanceDB fails."""

    pass


class WriteLockTimeoutError(VectorStoreError):
    """The store write lock could not be acquired within the timeout.

    Issue #1011: maintenance (a vector-index build or churn rebuild) or a
    peer write holds the lock longer than
    ``settings.write_lock_timeout_seconds``. This is CONTENTION, not a
    store rejection: the subclass lets ``classify_ingest_error`` map it to
    its own stable code and the ingest retry ladder treat it as
    never-terminal, so a routine rebuild window can no longer permanently
    fail concurrent ingests.
    """

    pass


class VectorStoreValidationError(VectorStoreError):
    """Exception raised when record validation fails."""

    pass


class VectorIndexCreationError(VectorStoreError):
    """Exception raised when vector index creation fails."""

    pass


class SearchSemaphoreTimeoutError(VectorStoreError):
    """Exception raised when search semaphore acquisition times out."""

    pass


def publish_index_generation(
    *,
    store: str = "vector_store",
    table_name: str = "chunks",
    detail: str,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Publish the authoritative index generation to the recovery journal.

    Index-generation publication interface (issue #512 AC10): opens its own
    sqlite3 connection to ``settings.sqlite_path`` and appends one generation
    row via ``app.models.migration_journal.publish_index_generation``; the
    returned monotonic journal id is the authoritative generation for that
    (store, table). May raise on journal failure — callers on success paths
    guard the call so a journal problem never undoes a completed swap.
    """
    owns_connection = conn is None
    target = conn or sqlite3.connect(str(settings.sqlite_path))
    try:
        generation = migration_journal.publish_index_generation(
            target, store=store, table_name=table_name, detail=detail,
            commit=owns_connection,
        )
        if owns_connection:
            target.commit()
        return generation
    finally:
        if owns_connection:
            target.close()


# Staging table used by the non-destructive chunks rewrite swaps (issue #512
# VECTOR-001b). Shared by every migrate_add_* rewrite: written BEFORE the
# canonical table is dropped and deleted only after the replacement validates
# (see VectorStore._swap_chunks_table).
CHUNKS_STAGING_TABLE = "chunks_rebuild"

# Temp table used by the dimension-migrating reindex (issue #513 W13 / RC-8).
# Distinct from CHUNKS_STAGING_TABLE so a dimension rebuild never collides
# with the migration machinery's own staging reconciliation.
DIMENSION_REBUILD_TABLE = "chunks_dim_rebuild"
_SWAP_ARTIFACT_METADATA_KEY = b"index_swap_descriptor"


# How many overlapping chunk ids the recovery reconcile projects when comparing
# the two tables' vector GENERATION (issue #706). Ids and text already matched;
# this samples embeddings so a stale copy from a different model/dimension cannot
# pass as the same generation. Bounded so recovery stays cheap.
_RECONCILE_EMBEDDING_SAMPLE = 8


class DimensionRebuildHandle:
    """Opaque handle to an in-progress dimension-migrating table rebuild.

    Created by :meth:`VectorStore.begin_dimension_rebuild`. While open, all
    vector writes routed through ``target=handle`` land in the temp table; the
    live ``chunks`` table is untouched until ``commit_dimension_rebuild``
    performs the validated swap. ``abort_dimension_rebuild`` drops the temp
    table and leaves the old index fully intact.
    """

    __slots__ = ("table_name", "dim", "table", "staged_metadata")

    def __init__(
        self,
        table_name: str,
        dim: int,
        table: Any,
        staged_metadata: Optional[dict] = None,
    ) -> None:
        self.table_name = table_name
        self.dim = int(dim)
        self.table = table
        # Optional caller-supplied embedding-identity snapshot (issue #706):
        # commit_dimension_rebuild persists it to the settings_kv sidecar as
        # part of the swap so concurrent reindex jobs observe convergence
        # immediately instead of racing the job-completion metadata write.
        self.staged_metadata = staged_metadata




def _chunks_table_schema(embedding_dim: int) -> pa.Schema:
    """Build the canonical ``chunks`` table schema for an embedding dimension.

    Single source of schema truth shared by ``_init_table_unlocked`` (live
    table creation) and ``begin_dimension_rebuild`` (rebuild temp table), so a
    dimension-migrated table is schema-identical apart from the vector width.
    """
    import hashlib as _hashlib

    _creation_model_id = str(settings.embedding_model or "")
    _creation_prefix_hash = _hashlib.sha256(
        _creation_model_id.encode("utf-8")
    ).hexdigest()[:16]
    _schema_metadata = {
        b"embedding_model_id": _creation_model_id.encode("utf-8"),
        b"embedding_dim": str(embedding_dim).encode("utf-8"),
        b"embedding_prefix_hash": _creation_prefix_hash.encode("utf-8"),
    }
    return pa.schema(
        [
            ("id", pa.string()),
            ("text", pa.string()),
            ("file_id", pa.string()),
            ("vault_id", pa.string()),  # Vault isolation
            ("chunk_index", pa.int32()),
            (
                "chunk_scale",
                pa.string(),
            ),  # Scale label like "512", "1024", "default"
            (
                "sparse_embedding",
                pa.string(),
            ),  # JSON string for sparse vectors — retained for schema compat (unused post-Harrier migration)
            ("metadata", pa.string()),  # JSON string for flexibility
            # Parent-document retrieval columns (Issue #12) — nullable, backfilled by migration
            pa.field("parent_doc_id", pa.string(), nullable=True),
            pa.field("parent_window_start", pa.int32(), nullable=True),
            pa.field("parent_window_end", pa.int32(), nullable=True),
            pa.field("chunk_position", pa.int32(), nullable=True),
            ("embedding", pa.list_(pa.float32(), embedding_dim)),
        ],
        metadata=_schema_metadata,
    )


# Fallback readiness lock for duck-typed store doubles that do not inherit
# VectorStore (issue #736): test doubles carry only the attributes their
# suites exercise, so a double without ``_readiness_lock`` still needs the
# invalidation/completion critical sections to work — they share this
# module-level lock instead. A real store always uses its own instance lock;
# the fallback is only observable in tests, where both sides of a given
# interaction use the same module.
_FALLBACK_READINESS_LOCK = threading.Lock()


def readiness_epoch(store: object) -> int:
    """Read the store's readiness epoch with a safe default (issue #736)."""
    return getattr(store, "_readiness_epoch", 0)


@contextmanager
def readiness_guard(store: object):
    """Hold the store's readiness critical section (issue #736).

    Makes (settings invalidation: ``_ready = False`` + epoch bump) and
    (reindex completion: epoch recheck + ``mark_ready(True)``) mutually
    exclusive. The completion path awaits ``mark_ready`` inside the guard —
    sanctioned because that coroutine's body is a plain assignment with no
    suspension point, so the event loop is never yielded while the lock is
    held; never introduce a suspending await inside the guard. Stores without
    ``_readiness_lock`` (duck-typed doubles) share the module-level fallback
    lock.
    """
    lock = getattr(store, "_readiness_lock", None) or _FALLBACK_READINESS_LOCK
    with lock:
        yield


class VectorStore:
    """LanceDB-based vector store for document chunk embeddings."""

    def __init__(self, db_path: Optional[Path] = None):
        """
        Initialize the vector store.

        Args:
            db_path: Path to LanceDB database. Defaults to settings.lancedb_path.
        """
        self.db_path = db_path or settings.lancedb_path
        self.db: Optional[lancedb.AsyncConnection] = None
        self.table: Optional[lancedb.table.AsyncTable] = None
        self._embedding_dim: Optional[int] = None
        self._fts_exceptions: int = 0
        self._ready: bool = True
        # Readiness synchronization (issue #736): a monotonic epoch bumped by
        # the settings-save invalidation path, plus the lock that makes
        # (invalidation: flip + bump) and (reindex completion: epoch recheck +
        # mark_ready) mutually exclusive. The settings route runs synchronously
        # on a worker thread while reindex completion runs on the event loop,
        # so this is a threading.Lock held for microseconds on both sides and
        # NEVER across an await. Duck-typed test doubles that do not inherit
        # VectorStore resolve the module-level fallback through
        # readiness_guard() below.
        self._readiness_epoch: int = 0
        self._readiness_lock = threading.Lock()
        # True while a staged dimension rebuild is open on THIS store instance
        # (issue #696): the live table is still the previous, internally
        # consistent generation, so require_model_ready admits queries and
        # query embedding pins to the serving identity. Single-process flag —
        # the same per-process scope as the #695 readiness flip.
        self.rebuild_in_progress: bool = False
        # Serving pin, resolved ONCE at rebuild open (issue #696 review
        # round: gate/healthz/pin must agree from the first query, and the
        # begin-time warning must fire even for an idle rebuild — a lazy
        # per-query resolution was wrong in both directions for healthz and
        # logged nothing until the first query arrived).
        self._serving_pin = None
        self._serving_pin_resolved: bool = False
        # Track the row count at last IVF_PQ build to detect post-delete churn (Issue #13)
        self._last_index_build_row_count: int = 0
        self._index_mutation_generation: int = 0
        self._last_index_build_generation: int = 0
        # Track chunk count between optimize calls when mode is 'periodic'
        self._optimize_counter: int = 0
        # Serialize LanceDB table mutations, including deferred index creation that
        # may run before search, when callers share one VectorStore instance.
        self._write_lock = asyncio.Lock()
        # Dimension-rebuild admission serialization (issue #706): a DEDICATED
        # slot, deliberately separate from ``rebuild_in_progress`` (which
        # keeps its #696 serving-gate lifecycle: set at rebuild open, cleared
        # at commit/abort ENTRY). The slot is claimed atomically under the
        # condition before any await and held through FULL commit/abort
        # completion, so a concurrent begin can never observe a half-swapped
        # table or stale-drop the temp table another commit is swapping in.
        # Same-task re-entry keeps the #696 loud raise (programming error);
        # cross-task contention waits for the open rebuild's terminal state
        # and then re-checks convergence instead of failing the second job.
        self._rebuild_admission = asyncio.Condition()
        self._rebuild_slot_open: bool = False
        self._rebuild_owner_task: Optional[asyncio.Task] = None
        self._active_swap_claim = None
        # Shared semaphore limiting concurrent LanceDB search operations across all callers.
        # Lazily initialised on first use to avoid event-loop binding issues.
        self._search_semaphore: Optional[asyncio.Semaphore] = None

    def _get_search_semaphore(self) -> asyncio.Semaphore:
        """Return the shared search semaphore, creating it on first call."""
        if self._search_semaphore is None:
            self._search_semaphore = asyncio.Semaphore(_get_vector_search_concurrency())
        return self._search_semaphore

    def _compute_embedding_prefix_hash(self) -> str:
        """Compute a 16-char hex hash from the concatenation of doc and query prefix strings.

        Returns:
            First 16 characters of the SHA-256 hex digest of
            ``settings.embedding_doc_prefix + '|' + settings.embedding_query_prefix``.
            Falsy values (including ``None``) are treated as empty strings, and
            truthy non-string values are coerced via ``str()`` so the function is
            safe under partially-mocked settings.
        """
        doc_prefix = str(settings.embedding_doc_prefix or "")
        query_prefix = str(settings.embedding_query_prefix or "")
        combined = (doc_prefix + "|" + query_prefix).encode()
        return hashlib.sha256(combined).hexdigest()[:16]

    async def record_embedding_metadata(
        self,
        embedding_dim: int,
        raise_on_error: bool = False,
        model_id: Optional[str] = None,
        prefix_hash: Optional[str] = None,
    ) -> None:
        """Persist embedding model metadata to the SQLite settings_kv table.

        Stores three keys: embedding_model_id, embedding_dim, embedding_prefix_hash.
        Uses INSERT OR REPLACE so repeated calls are idempotent.

        Args:
            embedding_dim: The embedding vector dimension.
            raise_on_error: When True, re-raise sqlite3.Error instead of logging
                it as non-fatal. When False (default), errors are logged and
                swallowed so startup/validate_schema paths are unaffected.
            model_id: When supplied, persist THIS identity instead of the live
                ``settings.embedding_model`` (issue #706: the dimension-rebuild
                commit persists the job-start identity the swapped table was
                actually built under, so a concurrent waiter's convergence
                check cannot race an in-flight settings save).
            prefix_hash: When supplied, persist THIS prefix hash instead of
                recomputing it from live settings (same rationale).
        """
        resolved_model = (
            model_id if model_id is not None else (settings.embedding_model or "")
        )
        resolved_hash = (
            prefix_hash
            if prefix_hash is not None
            else self._compute_embedding_prefix_hash()
        )

        def _write() -> None:
            conn = sqlite3.connect(str(settings.sqlite_path))
            try:
                cursor = conn.cursor()
                keys_values = [
                    ("embedding_model_id", resolved_model),
                    ("embedding_dim", str(embedding_dim)),
                    ("embedding_prefix_hash", resolved_hash),
                ]
                for key, value in keys_values:
                    cursor.execute(
                        "INSERT OR REPLACE INTO settings_kv (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                        (key, value),
                    )
                conn.commit()
            finally:
                conn.close()

        try:
            await asyncio.to_thread(_write)
            logger.info(
                "Embedding metadata persisted: model=%s dim=%d hash=%s",
                resolved_model,
                embedding_dim,
                resolved_hash,
            )
        except sqlite3.Error as e:
            if raise_on_error:
                raise
            logger.warning("Failed to persist embedding metadata to settings_kv (non-fatal): %s", e)

    async def get_embedding_metadata(self) -> dict:
        """Retrieve embedding model metadata from the SQLite settings_kv table.

        Returns:
            Dict with keys: embedding_model_id (str | None), embedding_dim (int | None),
            embedding_prefix_hash (str | None).
        """
        def _read() -> list:
            conn = sqlite3.connect(str(settings.sqlite_path))
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT key, value FROM settings_kv WHERE key IN (?, ?, ?)",
                    ("embedding_model_id", "embedding_dim", "embedding_prefix_hash"),
                )
                return cursor.fetchall()
            finally:
                conn.close()

        try:
            rows = await asyncio.to_thread(_read)
        except sqlite3.Error as e:
            logger.warning("Failed to read embedding metadata from settings_kv (non-fatal): %s", e)
            return {
                "embedding_model_id": None,
                "embedding_dim": None,
                "embedding_prefix_hash": None,
            }

        result: dict = {
            "embedding_model_id": None,
            "embedding_dim": None,
            "embedding_prefix_hash": None,
        }
        for key, value in rows:
            if key == "embedding_model_id":
                result["embedding_model_id"] = value
            elif key == "embedding_dim":
                try:
                    result["embedding_dim"] = int(value)
                except (ValueError, TypeError):
                    result["embedding_dim"] = None
            elif key == "embedding_prefix_hash":
                result["embedding_prefix_hash"] = value
        return result

    async def mark_ready(self, ready: bool = True) -> None:
        """Set the vector store ready flag.

        Args:
            ready: True if the vector store is ready for queries, False otherwise.
        """
        self._ready = ready
        logger.debug("VectorStore readiness set to %s", ready)

    # ------------------------------------------------------------------
    # Draining embedding config (issue #696): the full config (model, URL,
    # RESOLVED prefixes) the live generation was built under, captured at the
    # identity-changing settings save so a staged rebuild can keep serving
    # the OLD generation with the OLD query embedder until cutover.
    # ------------------------------------------------------------------

    DRAINING_CONFIG_KEY = "embedding_draining_config"

    def register_draining_embedding_config(self, config: dict) -> bool:
        """Persist the draining config write-if-absent (SYNC, issue #696).

        Called from the settings-save readiness hook, which runs off the
        event loop — hence a plain sqlite write in the caller's thread. The
        first identity-changing flip wins: a later flip before cutover keeps
        the existing snapshot, because the snapshot must describe the config
        the LIVE table was built under (cleared only at cutover).

        Returns True when this call wrote the snapshot, False when an
        existing snapshot was kept. Raises sqlite3.Error to the caller (the
        hook treats the write as best-effort and never blocks the save).
        """
        conn = sqlite3.connect(str(settings.sqlite_path))
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT value FROM settings_kv WHERE key = ?",
                (self.DRAINING_CONFIG_KEY,),
            )
            existing = cursor.fetchone()
            if existing is not None:
                return False
            payload = json.dumps(config)
            cursor.execute(
                "INSERT INTO settings_kv (key, value, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP)",
                (self.DRAINING_CONFIG_KEY, payload),
            )
            conn.commit()
            from app.utils.secrets import redact_url

            logger.info(
                "Draining embedding config captured (model=%s url=%s); the "
                "previous generation stays queryable with its own embedder "
                "during the next staged rebuild",
                config.get("model"),
                redact_url(str(config.get("url") or "")),
            )
            return True
        finally:
            conn.close()

    async def clear_draining_embedding_config(self) -> None:
        """Drop the draining config (cutover complete, issue #696).

        Best-effort: a failure is logged loudly. A stale snapshot that
        survives this clear is refused by the begin-time pin resolution ONLY
        when the sidecar still records a DIFFERENT model than the snapshot;
        when the identity write itself failed at cutover (sidecar stale and
        equal to the snapshot), the cross-check passes and the row MUST be
        deleted manually before the next rebuild — see the reindex job's
        error log for that remediation.
        """

        def _delete() -> None:
            conn = sqlite3.connect(str(settings.sqlite_path))
            try:
                conn.execute(
                    "DELETE FROM settings_kv WHERE key = ?",
                    (self.DRAINING_CONFIG_KEY,),
                )
                conn.commit()
            finally:
                conn.close()

        try:
            await asyncio.to_thread(_delete)
            logger.info(
                "Draining embedding config cleared at cutover (new generation serving)."
            )
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to clear the draining embedding config at cutover "
                "(a later rebuild will cross-check it against the sidecar "
                "and fall back to unpinned serving on mismatch): %s",
                exc,
            )

    def _load_draining_config_sync(self) -> Optional[dict]:
        """Read the persisted draining config (sync sqlite read, caller's thread)."""
        conn = sqlite3.connect(str(settings.sqlite_path))
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT value FROM settings_kv WHERE key = ?",
                (self.DRAINING_CONFIG_KEY,),
            )
            row = cursor.fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        try:
            parsed = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    async def _resolve_serving_pin(self):
        """Resolve the serving pin ONCE at rebuild open (issue #696).

        Loads the persisted draining snapshot, cross-checks its model
        against the sidecar identity of the live table, and returns the
        :class:`EmbeddingIdentity` to pin query embedding to — or ``None``
        when no verified pin exists (no snapshot, unparsable snapshot, or
        stale model vs sidecar). Every unresolved outcome logs HERE, at
        rebuild open, so an idle rebuild still surfaces the degraded mode
        (the lazy per-query resolution this replaces logged nothing until a
        query arrived and made healthz's view wrong in both directions).
        """
        try:
            config = await asyncio.to_thread(self._load_draining_config_sync)
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to load the draining embedding config at rebuild "
                "open (%s); serving WITHOUT a pin — query embeddings run "
                "under the NEW model against the OLD index (degraded dense "
                "retrieval until cutover).",
                exc,
            )
            return None
        if not config:
            logger.warning(
                "Serving previous generation during rebuild without a "
                "draining snapshot (identity changed outside the settings "
                "API?): query embeddings run under the NEW model against the "
                "OLD index — degraded dense retrieval until cutover."
            )
            return None
        sidecar = await self.get_embedding_metadata()
        sidecar_model = sidecar.get("embedding_model_id")
        if sidecar_model and config.get("model") != sidecar_model:
            logger.warning(
                "Draining snapshot model (%s) does not match the sidecar "
                "identity of the live table (%s); refusing to pin query "
                "embedding to the stale snapshot — query embeddings run "
                "under the NEW model against the OLD index until cutover.",
                config.get("model"),
                sidecar_model,
            )
            return None
        from app.services.embeddings import EmbeddingIdentity

        return EmbeddingIdentity(
            model=str(config.get("model") or ""),
            url=str(config.get("url") or ""),
            doc_prefix=str(config.get("doc_prefix") or ""),
            query_prefix=str(config.get("query_prefix") or ""),
        )

    async def serving_embedding_identity(self):
        """The serving generation's embedding identity, or None (issue #696).

        Resolved ONCE at ``begin_dimension_rebuild`` (see
        :meth:`_resolve_serving_pin`) and stored on the instance, so the
        gate, healthz, and every query seam read one consistent value with
        no per-query sqlite reads. ``None`` while no rebuild is open, or
        when no verified draining snapshot existed at rebuild open (the
        begin-time warning names the degraded mode).
        """
        if self.rebuild_in_progress is not True:
            return None
        if not self._serving_pin_resolved:
            # Defensive: a store opened before this field existed, or a
            # begin that somehow skipped resolution. Resolve lazily rather
            # than serving an unverified default.
            self._serving_pin = await self._resolve_serving_pin()
            self._serving_pin_resolved = True
        return self._serving_pin

    @asynccontextmanager
    async def _acquire_write_lock(self):
        """Acquire the write lock with a configurable timeout.

        Yields:
            None

        Raises:
            WriteLockTimeoutError: If the lock acquisition times out (a
                subclass of ``VectorStoreError``, issue #1011).
            VectorStoreError: For other acquisition failures.
        """
        try:
            await asyncio.wait_for(
                self._write_lock.acquire(),
                timeout=settings.write_lock_timeout_seconds,
            )
        except asyncio.TimeoutError:
            raise WriteLockTimeoutError(
                f"Write lock acquisition timed out after {settings.write_lock_timeout_seconds}s"
            )
        try:
            yield
        finally:
            self._write_lock.release()

    @asynccontextmanager
    async def write_locked(self):
        """Public write-lock context (issue #1131 CC-001).

        Thin alias over ``_acquire_write_lock`` for callers that must hold
        the store's write lock across a SQLite claim — the Lance-first,
        SQLite-second lock order ``commit_dimension_rebuild`` already
        establishes. While held, call only ``*_locked`` primitives: the
        self-locking public methods would wait on the non-reentrant lock.
        """
        async with self._acquire_write_lock():
            yield

    @asynccontextmanager
    async def _acquire_search_semaphore(self):
        """Acquire the search semaphore with a configurable timeout.

        Yields:
            None

        Raises:
            VectorStoreError: If the semaphore acquisition times out.
        """
        semaphore = await self._acquire_search_slot()
        try:
            yield
        finally:
            semaphore.release()

    async def _acquire_search_slot(self) -> asyncio.Semaphore:
        semaphore = self._get_search_semaphore()
        try:
            await asyncio.wait_for(
                semaphore.acquire(),
                timeout=_get_search_semaphore_timeout(),
            )
        except asyncio.TimeoutError:
            raise SearchSemaphoreTimeoutError(
                f"Search semaphore acquisition timed out after {_get_search_semaphore_timeout()}s; "
                f"concurrency={getattr(semaphore, '_value', '?')}"
            )
        return semaphore

    async def _cross_scale_span_ids(
        self, result_lists: List[List[Dict[str, Any]]]
    ) -> Dict[str, str]:
        # Acquire before submitting, so canceled requests cannot accumulate an
        # unbounded queue of CPU jobs. A worker retains its slot until it exits,
        # even if the request awaiting it is canceled.
        semaphore = await self._acquire_search_slot()
        try:
            future = asyncio.get_running_loop().run_in_executor(
                None, cross_scale_span_ids, result_lists
            )
        except BaseException:
            semaphore.release()
            raise

        def release_slot(done: asyncio.Future) -> None:
            semaphore.release()
            if not done.cancelled():
                # Retrieve failures even when the request was canceled.
                done.exception()

        future.add_done_callback(release_slot)
        return await asyncio.shield(future)

    async def connect(self) -> "VectorStore":
        """Connect to LanceDB.

        Raises:
            VectorStoreConnectionError: If connection to LanceDB fails.
        """
        try:
            self.db = await lancedb.connect_async(str(self.db_path))
        except (OSError, RuntimeError, ValueError) as e:
            raise VectorStoreConnectionError(
                f"Failed to connect to LanceDB at {self.db_path}: {e}"
            ) from e
        return self

    async def init_table(
        self, embedding_dim: int, target: Optional[DimensionRebuildHandle] = None
    ) -> "VectorStore":
        """Initialize or open the live (or rebuild-target) 'chunks' table.

        Args:
            embedding_dim: Dimension of embedding vectors.
            target: When a dimension-rebuild handle is supplied, ensure the
                rebuild temp table is ready instead of touching the live table
                (the temp table is created by ``begin_dimension_rebuild``).
                ``None`` keeps the live-table behavior exactly as before.

        Returns:
            Self for method chaining.
        """
        if target is not None:
            if self.db is None:
                await self.connect()
            if target.table is None:
                raise VectorStoreConnectionError(
                    "Dimension rebuild target table is not available."
                )
            if embedding_dim != target.dim:
                raise VectorStoreValidationError(
                    f"Embedding dimension mismatch: rebuild target expects "
                    f"{target.dim}, got {embedding_dim}."
                )
            return self
        async with self._acquire_write_lock():
            return await self._init_table_unlocked(embedding_dim)

    async def _init_table_unlocked(self, embedding_dim: int) -> "VectorStore":
        """
        Initialize or open the 'chunks' table.

        Args:
            embedding_dim: Dimension of embedding vectors.

        Returns:
            Self for method chaining.

        Raises:
            VectorStoreConnectionError: If connection or table operations fail.
        """
        if self.db is None:
            await self.connect()

        if self.db is None:
            raise VectorStoreConnectionError("Database connection is not available.")

        self._embedding_dim = embedding_dim
        table_just_created = False

        # Persist the embedding model identity into the table schema metadata at
        # creation so validate_schema() can detect a same-dimension-but-different-
        # model reindex need (F2-2). LanceDB cannot update metadata on an existing
        # table, so this only applies to freshly-created tables — but it gives the
        # validate_schema model-id comparison a source of truth for new tables.
        # The schema itself is shared with the dimension-rebuild temp table
        # (issue #513 W13) via _chunks_table_schema.
        schema = _chunks_table_schema(embedding_dim)

        # Create or open table with error handling
        try:
            table_names = await _list_table_names(self.db)
            if "chunks" not in table_names and DIMENSION_REBUILD_TABLE in table_names:
                logger.info("Recovering vector table from retained dimension staging")
                await self._reconcile_dimension_rebuild_state(
                    migration_name="table initialization"
                )
                logger.info("Finished retained dimension staging reconciliation")
                table_names = await _list_table_names(self.db)
            if "chunks" in table_names:
                try:
                    self.table = await self.db.open_table("chunks")
                except (OSError, RuntimeError, ValueError) as e:
                    # Non-destructive init contract (issue #512 VECTOR-001a):
                    # an OSError/RuntimeError/ValueError from open_table is a
                    # TRANSIENT failure (I/O blip, lock, version skew), not
                    # evidence the authoritative table is stale. Never drop
                    # and recreate over it — report the failure so startup
                    # can retry or fail fast. The table is preserved on disk.
                    raise VectorStoreConnectionError(
                        f"Failed to open existing 'chunks' table: {e}. "
                        f"The existing table was preserved (no drop/recreate attempted)."
                    ) from e
                # Seed churn baseline so post-delete rebuild fires on existing indexes.
                # Without this, _last_index_build_row_count stays 0 after restart
                # and the churn-based rebuild path never triggers.
                try:
                    # Detect the existing ANN index by COLUMN and TYPE via the
                    # shared ``has_index`` helper. LanceDB reports the type as
                    # "IvfPq" (mixed-case, no underscore) and the columns as
                    # ["embedding"]; the index name is engine-derived
                    # ("embedding_idx") and must not be load-bearing — the
                    # earlier check that matched the literal "IVF_PQ" against
                    # idx.index_type was ALWAYS False, leaving
                    # _last_index_build_row_count at 0 and forcing a full
                    # IVF_PQ rebuild on the first search after every startup
                    # (issue #148). Name-based FTS detection (#557) repeated
                    # the same class.
                    #
                    # Issue #718: seed only on FIRST open. 0 is the
                    # never-seeded sentinel (the field is int-typed and
                    # compared numerically elsewhere) — re-seeding on every
                    # init_table call would mark a stale index fresh after a
                    # failed rebuild, suppressing search()'s retry.
                    if self._last_index_build_row_count == 0:
                        has_ivfpq = await has_index(self.table, "embedding", "IvfPq")
                        if has_ivfpq:
                            self._last_index_build_row_count = (
                                await self.table.count_rows()
                            )
                            self._last_index_build_generation = (
                                self._index_mutation_generation
                            )
                            logger.debug(
                                "Seeded _last_index_build_row_count=%d from existing IVF_PQ index",
                                self._last_index_build_row_count,
                            )
                except Exception as _seed_exc:
                    logger.debug("Could not seed index row count baseline: %s", _seed_exc)
            else:
                swap_state = self._read_swap_state()
                if swap_state["debts"]:
                    if CHUNKS_STAGING_TABLE in table_names:
                        logger.info(
                            "Leaving canonical 'chunks' absent for staging recovery before a validating successor"
                        )
                        return self
                    raise VectorStoreError(
                        "refusing to create canonical chunks over unresolved swap debt"
                    )
                self.table = await self.db.create_table("chunks", schema=schema)
                table_just_created = True
        except (OSError, RuntimeError, ValueError) as e:
            raise VectorStoreConnectionError(
                f"Failed to initialize 'chunks' table: {e}"
            ) from e

        # Persist embedding metadata to settings_kv on new table creation
        if table_just_created:
            await self.record_embedding_metadata(embedding_dim)

        # Defer vector index creation until sufficient rows (FR-013)
        if table_just_created:
            logger.info(
                "Table created; vector index deferred until ≥%d rows",
                VECTOR_INDEX_MIN_ROWS,
            )

        # Create FTS index only if missing (FR-014). Detection is by column
        # and index type (issue #557): the engine auto-names the index
        # ("text_idx"), so a name-based guard can never match.
        fts_index_exists = False
        try:
            fts_index_exists = await has_index(self.table, "text", "FTS")
        except (OSError, RuntimeError, ValueError):
            pass

        if not fts_index_exists:
            try:
                await self.table.create_index(
                    column="text",
                    config=FTS(),
                    replace=False,
                )
                logger.info("Full-text search index created on 'text' column")
            except (OSError, RuntimeError, ValueError) as e:
                logger.warning(
                    f"FTS index creation failed (hybrid search will be unavailable): {e}"
                )
        else:
            logger.debug("FTS index already exists, skipping creation")

        return self

    def get_fts_exceptions(self) -> int:
        """Return the number of FTS exceptions since last reset and reset counter.

        Issue #715 (T1-32-S-06): when a request-scoped attribution window is
        active, the count is that request's own failures (and the window's
        buffer is consumed), never another concurrent request's. Without an
        active window, this is the legacy process-wide read-and-reset.
        """
        buffer = _request_fts_buffer.get()
        if buffer is not None:
            with _fts_lock:
                count = len(buffer)
                buffer.clear()
                # Drain the legacy counter too: the increment sites write
                # both, and this is the only reset path left, so skipping it
                # leaves a stale monotonic value on the instance (Copilot
                # review, PR #969).
                self._fts_exceptions = 0
                return count
        with _fts_lock:
            count = self._fts_exceptions
            self._fts_exceptions = 0
            return count

    async def has_parent_window_text_sample(self) -> bool:
        """Return True if at least one indexed chunk's metadata contains a
        non-empty ``parent_window_text``.

        Used at startup to decide whether parent-window retrieval will
        actually deliver wider context or silently fall back to small-chunk
        rendering. Best-effort: returns False on any error so the lifespan
        check does not block startup.
        """
        try:
            if self.table is None:
                return False
            # LanceDB 0.36 AsyncTable.search() is a coroutine that requires a
            # query argument — the no-argument auto path raises
            # UnboundLocalError inside lancedb — so a metadata-only scan is
            # built from the synchronous query() builder instead. This keeps
            # the WHERE clause as a real prefilter scan; on the previous
            # `await self.table.search().where(...)` chain the .where/.limit
            # attribute lookups ran on the coroutine object itself and every
            # call degraded to the head(50) fallback below with a swallowed
            # RuntimeWarning (issue #558 C13).
            try:
                rows = await (
                    self.table.query()
                    .where(
                        "metadata LIKE '%\"parent_window_text\"%'",
                    )
                    .limit(1)
                    .to_list()
                )
            except Exception:
                # Older LanceDB API shapes — fall back to a row scan.
                rows = list(await self.table.head(50))
                for row in rows:
                    md = row.get("metadata") if isinstance(row, dict) else None
                    if md and "parent_window_text" in str(md):
                        return True
                return False
            return bool(rows)
        except Exception:
            return False

    async def _get_expected_embedding_dim(self) -> Optional[int]:
        """Get the expected embedding dimension from the table schema."""
        if self.table is None:
            return self._embedding_dim

        try:
            schema = await self.table.schema()
            embedding_field = schema.field("embedding")
            if hasattr(embedding_field.type, "list_size"):
                return embedding_field.type.list_size
        except (AttributeError, KeyError, IndexError):
            # Schema access or field lookup failed
            pass
        return self._embedding_dim

    async def _vector_index_needs_creation(self) -> bool:
        """Read-only fast check used to avoid taking the write lock on search.

        Returns False ONLY when we are confident the ANN index is fresh, so the
        hot search path can skip acquiring the write lock (and thus avoid
        blocking behind in-flight ingestion writes that hold the same lock).
        On any uncertainty or error, returns True so the authoritative,
        write-locked ``_maybe_create_vector_index`` makes the real decision.

        This performs only read-only LanceDB metadata reads and plain attribute
        comparisons; it never mutates the table.
        """
        if self.table is None:
            return False
        try:
            row_count = await self.table.count_rows()
            if row_count < VECTOR_INDEX_MIN_ROWS:
                return False
            has_embedding_idx = await has_index(self.table, "embedding", "IvfPq")
        except (OSError, RuntimeError, ValueError) as e:
            logger.debug("Vector index freshness probe failed (%s); will take lock", e)
            return True  # uncertain → let the locked path decide
        if (
            has_embedding_idx
            and self._last_index_build_row_count == row_count
            and self._last_index_build_generation == self._index_mutation_generation
        ):
            return False  # confidently fresh — safe to skip the write lock
        return True

    async def _maybe_create_vector_index(self, *, accept_existing: bool = False) -> None:
        """Conditionally create vector ANN index if conditions are met.

        Checks:
        1. Skip if row count < VECTOR_INDEX_MIN_ROWS (256)
        2. Skip when embedding_idx exists and was built for the current row count
           and generation (the three-conjunct freshness skip); with
           ``accept_existing=True`` an existing index is accepted unconditionally
           (issue #1065): appended rows are served by LanceDB's brute-force scan
           over un-indexed fragments, so a live append must not retrain the whole
           column with ``replace=True``. Full retrains still happen at the first
           create (>= 256 rows, no index) and at delete churn >=
           ``settings.index_rebuild_delta``.
        3. Create index with num_partitions=256, num_sub_vectors=embedding_dim//8

        This method re-validates freshness under the write lock, so it is the
        authoritative decision point even when a lock-free probe
        (``_vector_index_needs_creation``) reported that creation may be needed.
        ``accept_existing`` is passed only by the append path; the search path
        keeps the default so a failed churn rebuild still retries through here
        (issue #718's stale-index invariant). Known interleaving (disclosed,
        issue #1065): an append that lands AFTER a failed churn rebuild but
        BEFORE the next search accepts-and-records in this method, refreshing
        the bookkeeping the failed rebuild deliberately left stale — the
        search-time retry is subsumed until the next churn-qualifying event,
        and the recorded row count also becomes the churn denominator for the
        #13 floor (appended-but-never-indexed rows lower the effective churn
        ratio for the same delete count).
        """
        if self.table is None:
            return

        # Check row count
        try:
            row_count = await self.table.count_rows()
        except (OSError, RuntimeError, ValueError) as e:
            logger.debug("Could not get row count: %s", e)
            return

        if row_count < VECTOR_INDEX_MIN_ROWS:
            logger.debug(
                "Vector index deferred: %d rows < %d threshold",
                row_count,
                VECTOR_INDEX_MIN_ROWS,
            )
            return

        has_embedding_idx = False
        try:
            has_embedding_idx = await has_index(self.table, "embedding", "IvfPq")
        except (OSError, RuntimeError, ValueError) as e:
            logger.debug("Could not check existing indices: %s", e)

        if accept_existing and has_embedding_idx:
            # Issue #1065: the append path accepts an already-built index the
            # same way the below-threshold delete branch does — record the
            # decision so the next search() does not rebuild solely because
            # the mutation generation changed.
            self._last_index_build_row_count = row_count
            self._last_index_build_generation = self._index_mutation_generation
            logger.debug(
                "Vector index accepted for %d rows at generation %d (live append; "
                "appended rows served by brute-force delta scan)",
                row_count,
                self._index_mutation_generation,
            )
            return

        if (
            has_embedding_idx
            and self._last_index_build_row_count == row_count
            and self._last_index_build_generation == self._index_mutation_generation
        ):
            logger.debug(
                "Vector index already fresh for %d rows at generation %d, skipping creation",
                row_count,
                self._index_mutation_generation,
            )
            return

        # Create the index
        t0 = time.monotonic()
        try:
            num_sub_vectors = settings.embedding_dim // 8
            await self.table.create_index(
                column="embedding",
                config=IvfPq(
                    distance_type=cast(
                        "Literal['l2', 'cosine', 'dot']", settings.vector_metric
                    ),
                    num_partitions=256,
                    num_sub_vectors=num_sub_vectors,
                ),
                replace=True,
            )
            self._last_index_build_row_count = row_count  # Track for post-delete churn check
            self._last_index_build_generation = self._index_mutation_generation
            logger.info(
                "Vector index creation completed in %.2fs", time.monotonic() - t0
            )
            logger.info(
                "Vector index created with metric=%s (%d rows)",
                settings.vector_metric,
                row_count,
            )
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning("Vector index creation failed: %s", e)

    async def _maybe_rebuild_or_drop_vector_index(self, deleted_count: int) -> None:
        """Post-delete ANN index lifecycle management (Issue #13).

        After bulk deletes the IVF_PQ index may be stale because it was trained
        on rows that no longer exist, or we may have crossed the 256-row threshold
        downward and should fall back to brute-force search.

        Rules:
        - If current row count drops below VECTOR_INDEX_MIN_ROWS and an IVF_PQ
          index exists, drop the index so LanceDB falls back to brute-force.
        - If churn (deleted_count / last_build_row_count) >= INDEX_REBUILD_DELTA,
          rebuild the index on the remaining rows.
        """
        if self.table is None or deleted_count == 0:
            return

        try:
            current_rows = await self.table.count_rows()
        except (OSError, RuntimeError, ValueError) as e:
            logger.debug("Could not count rows for post-delete index check: %s", e)
            return

        # Check if index exists
        has_ivfpq = False
        try:
            has_ivfpq = await has_index(self.table, "embedding", "IvfPq")
        except (OSError, RuntimeError, ValueError):
            pass

        if not has_ivfpq:
            return  # No index to manage

        # Case 1: Dropped below brute-force threshold — drop the IVF_PQ index
        if current_rows < VECTOR_INDEX_MIN_ROWS:
            try:
                await self.table.drop_index("embedding_idx")
                self._last_index_build_row_count = 0
                self._last_index_build_generation = self._index_mutation_generation
                logger.info(
                    "Dropped IVF_PQ index: row count (%d) fell below %d threshold; "
                    "falling back to brute-force search.",
                    current_rows,
                    VECTOR_INDEX_MIN_ROWS,
                )
            except (OSError, RuntimeError, ValueError) as e:
                logger.warning("Failed to drop IVF_PQ index after threshold crossed: %s", e)
            return

        # Case 2: Churn threshold exceeded — rebuild the index
        if self._last_index_build_row_count > 0:
            churn = deleted_count / self._last_index_build_row_count
            if churn >= settings.index_rebuild_delta:
                t0 = time.monotonic()
                try:
                    num_sub_vectors = settings.embedding_dim // 8
                    await self.table.create_index(
                        column="embedding",
                        config=IvfPq(
                            distance_type=cast(
                                "Literal['l2', 'cosine', 'dot']", settings.vector_metric
                            ),
                            num_partitions=256,
                            num_sub_vectors=num_sub_vectors,
                        ),
                        replace=True,
                    )
                    self._last_index_build_row_count = current_rows
                    self._last_index_build_generation = (
                        self._index_mutation_generation
                    )
                    logger.info(
                        "IVF_PQ index rebuilt after %.0f%% row churn (%d deleted, %d remaining) "
                        "in %.2fs",
                        churn * 100,
                        deleted_count,
                        current_rows,
                        time.monotonic() - t0,
                    )
                    return
                except (OSError, RuntimeError, ValueError) as e:
                    logger.warning("IVF_PQ index rebuild after delete churn failed: %s", e)
                    return

            # Below-threshold churn: keep the existing IVF_PQ index by design.
            # Record that decision so the next search() does not force a rebuild
            # solely because the mutation generation changed.
            self._last_index_build_row_count = current_rows
            self._last_index_build_generation = self._index_mutation_generation
            logger.debug(
                "Kept existing IVF_PQ index after %.2f%% row churn (%d deleted, %d remaining)",
                churn * 100,
                deleted_count,
                current_rows,
            )

    async def add_chunks(
        self,
        records: List[Dict[str, Any]],
        target: Optional[DimensionRebuildHandle] = None,
        generation_prefix: Optional[str] = None,
    ) -> Dict[str, float]:
        """Serialize chunk writes and related LanceDB maintenance.

        When ``target`` is a dimension-rebuild handle the records are written
        into the rebuild temp table (expected dim taken from the handle) and
        the live table's index bookkeeping is left untouched; the validated
        swap happens only at ``commit_dimension_rebuild``.

        When ``generation_prefix`` is set (``{file_id}_{hash8}_``, the same
        string ``delete_old_generation_by_file`` derives), the write is
        idempotent per generation (issue #693): a complete same-generation
        re-add is re-written IN PLACE via an id-keyed upsert — so changed
        embeddings/text under the same chunk ids (a same-dimension re-embed)
        are stored, not silently skipped (PR #828 review F-001) — and any
        partial/duplicated/stale state under the prefix is reset before the
        append so the file ends with exactly one row per chunk id. The guard
        runs against the selected table (live or rebuild target).
        """
        async with self._acquire_write_lock():
            # Kwargs are passed only when set: test doubles commonly replace
            # ``_add_chunks_unlocked`` with a bare ``*args`` coroutine, and
            # an unconditional keyword would raise on those (and the guarded
            # wrappers in issue513 checks assert call shapes).
            kwargs: Dict[str, Any] = {}
            if target is not None:
                kwargs["target"] = target
            if generation_prefix is not None:
                kwargs["generation_prefix"] = generation_prefix
            return await self._add_chunks_unlocked(records, **kwargs)

    async def add_chunks_then_delete_ids(
        self, records: List[Dict[str, Any]], old_ids: List[str]
    ) -> int:
        """Add replacement chunks before deleting exact old row IDs.

        Used by optional post-index enrichment so a failed enriched write cannot
        remove the already-searchable base index. If cleanup fails after the add,
        callers may temporarily see duplicate rows, but not zero rows.
        """
        async with self._acquire_write_lock():
            await self._add_chunks_unlocked(records)
            return await self._delete_ids_unlocked(old_ids)

    async def _delete_ids_unlocked(self, ids: List[str]) -> int:
        """Delete exact chunk row IDs. Caller must hold _write_lock."""
        if not ids:
            return 0
        if self.db is None:
            await self.connect()
        if self.table is None:
            if self.db is None:
                return 0
            try:
                table_names = await _list_table_names(self.db)
                if "chunks" not in table_names:
                    return 0
                self.table = await self.db.open_table("chunks")
            except (OSError, RuntimeError, ValueError):
                return 0
        if self.table is None:
            return 0

        clauses = [f"id = '{_lance_escape(chunk_id)}'" for chunk_id in ids]
        where = "(" + " OR ".join(clauses) + ")"
        try:
            count_before = await self.table.count_rows(where)
        except (OSError, RuntimeError, ValueError):
            count_before = 0
        await self.table.delete(where)
        if count_before > 0:
            self._index_mutation_generation += 1
            await self._maybe_rebuild_or_drop_vector_index(count_before)
        return count_before

    async def _add_chunks_unlocked(
        self,
        records: List[Dict[str, Any]],
        target: Optional[DimensionRebuildHandle] = None,
        generation_prefix: Optional[str] = None,
        skip_maintenance: bool = False,
    ) -> Dict[str, float]:
        """
        Add chunk records to the vector store.

        Args:
            records: List of records with keys: id, text, file_id, chunk_index,
                     embedding, vault_id (required, caller must provide).
            target: Optional dimension-rebuild handle; writes go to the rebuild
                    temp table instead of the live table.
            generation_prefix: Optional ``{file_id}_{hash8}_`` prefix enabling
                    the same-generation idempotency guard (issue #693). Must
                    only be supplied when every record belongs to one file.

        Raises:
            RuntimeError: If table is not initialized.
            VectorStoreValidationError: If records validation fails.
        """
        if target is not None:
            table = target.table
            if table is None:
                raise RuntimeError(
                    "Dimension rebuild target table unavailable. Call "
                    "begin_dimension_rebuild() first."
                )
            expected_dim = target.dim
        else:
            if self.table is None:
                raise VectorStoreError(
                    "Table not initialized. Call init_table() first."
                )
            table = self.table
            # Get expected embedding dimension from table schema
            expected_dim = await self._get_expected_embedding_dim()

        # Handle empty records
        timings = {"vector_write_ms": 0.0, "optimize_ms": 0.0}
        if not records:
            return timings

        # Required fields for validation
        required_fields = ["id", "text", "file_id", "chunk_index", "embedding"]

        # Convert records to arrow-compatible format
        processed_records = []
        for record in records:
            # Validate required fields
            missing_fields = [field for field in required_fields if field not in record]
            if missing_fields:
                raise VectorStoreValidationError(
                    f"Record missing required fields: {', '.join(missing_fields)}"
                )

            # Ensure embedding is a list (convert from numpy if needed)
            embedding = record["embedding"]
            if isinstance(embedding, np.ndarray):
                embedding = embedding.tolist()
            elif not isinstance(embedding, list):
                raise VectorStoreValidationError(
                    f"Embedding must be a list or numpy array, got {type(embedding).__name__}"
                )

            # Validate embedding dimension matches table schema
            actual_dim = len(embedding)
            if expected_dim is not None and actual_dim != expected_dim:
                raise VectorStoreValidationError(
                    f"Embedding dimension mismatch: expected {expected_dim} dimensions, "
                    f"got {actual_dim}. The table was created with a different embedding model. "
                    f"Delete the lancedb directory at {self.db_path} and restart to use the new model."
                )

            processed_record = {
                "id": record["id"],
                "text": record["text"],
                "file_id": record["file_id"],
                "vault_id": record["vault_id"],  # Caller must provide vault_id
                "chunk_index": record["chunk_index"],
                "chunk_scale": record.get("chunk_scale", "default"),  # Scale label
                "sparse_embedding": record.get(
                    "sparse_embedding"
                ),  # Retained for schema compat — unused post-Harrier migration
                "metadata": record.get("metadata", "{}"),
                # Parent-document retrieval fields (Issue #12) — None for legacy chunks
                "parent_doc_id": record.get("parent_doc_id"),
                "parent_window_start": record.get("parent_window_start"),
                "parent_window_end": record.get("parent_window_end"),
                "chunk_position": record.get("chunk_position"),
                "embedding": embedding,
            }

            # Validate sparse_embedding JSON format if provided
            sparse_emb = processed_record.get("sparse_embedding")
            if sparse_emb is not None:
                try:
                    json.loads(sparse_emb)  # Validate it's valid JSON
                except json.JSONDecodeError:
                    raise VectorStoreValidationError(
                        "sparse_embedding must be valid JSON"
                    )
            processed_records.append(processed_record)

        # Same-generation idempotency guard (issue #693): LanceDB appends are
        # not upserts, so a same-hash reprocess would duplicate every row —
        # the deterministic ids share the {file_id}_{hash8}_ prefix, so the
        # post-insert delete-by-prefix in delete_old_generation_by_file
        # matches nothing. Runs against the SELECTED table (live or rebuild
        # target) so a dimension-rebuild add is guarded on the rebuild temp
        # table and can never be silenced by the live table's state.
        #
        # A COMPLETE generation (same ids, same count) is re-written IN PLACE
        # via an id-keyed upsert rather than skipped: the ids carry no model
        # or parser identity, so a same-dimension re-embed (or any reparse
        # preserving the chunk layout) produces the same ids with different
        # vectors/text — skipping the write would leave stale content served
        # under the new identity (PR #828 review F-001). The upsert updates
        # matched ids and inserts unmatched ones, so the file still ends with
        # exactly one row per chunk id.
        upserted = False
        if generation_prefix and processed_records:
            file_ids = {str(r["file_id"]) for r in processed_records}
            if len(file_ids) == 1:
                incoming_ids = [str(r["id"]) for r in processed_records]
                if len(set(incoming_ids)) != len(incoming_ids):
                    raise VectorStoreValidationError(
                        "add_chunks: duplicate record ids within one generation"
                    )
                safe_file_id = _lance_escape(file_ids.pop())
                safe_prefix = _lance_escape(generation_prefix)
                guard_pred = (
                    f"file_id = '{safe_file_id}' AND id LIKE '{safe_prefix}%'"
                )
                total = 0
                complete = False
                guard_read_failed = False
                try:
                    total = await table.count_rows(guard_pred)
                    if total == len(incoming_ids):
                        rows = (
                            await table.query()
                            .where(guard_pred)
                            .select(["id"])
                            .limit(len(incoming_ids) + 1)
                            .to_list()
                        )
                        existing_ids = {str(row["id"]) for row in rows}
                        complete = existing_ids == set(incoming_ids)
                except (OSError, RuntimeError, ValueError) as e:
                    # Only the preliminary reads retain the compatibility
                    # fallback to append. Storage mutations below must fail
                    # closed and report their write error.
                    logger.warning("add_chunks generation guard failed: %s", e)
                    guard_read_failed = True

                if not guard_read_failed and complete:
                    logger.info(
                        "add_chunks: complete same-generation re-add for "
                        "file_id=%s (%d rows); re-writing rows in place "
                        "via id upsert so changed embeddings/text are not "
                        "silently skipped",
                        safe_file_id,
                        len(incoming_ids),
                    )
                    t0 = time.monotonic()
                    try:
                        await (
                            table.merge_insert(on="id")
                            .when_matched_update_all()
                            .when_not_matched_insert_all()
                            .execute(processed_records)
                        )
                    except Exception as e:
                        raise VectorStoreError(
                            f"lancedb upsert failed: {e}"
                        ) from e
                    timings["vector_write_ms"] += (
                        time.monotonic() - t0
                    ) * 1000
                    upserted = True
                elif not guard_read_failed and total > 0:
                    logger.info(
                        "add_chunks: resetting %d generation rows for "
                        "file_id=%s whose ids differ from the incoming "
                        "chunks (chunk layout changed under the same "
                        "hash) before re-add",
                        total,
                        safe_file_id,
                    )
                    try:
                        await table.delete(guard_pred)
                    except Exception as e:
                        raise VectorStoreError(
                            f"lancedb generation reset failed: {e}"
                        ) from e
                    if target is None:
                        self._index_mutation_generation += 1

        if not upserted:
            t0 = time.monotonic()
            try:
                await table.add(processed_records)
            except Exception as e:
                # issue #704 (PRR-001): a raw lance write failure classified
                # as PARSE_FAILED downstream; raise the store's own error
                # family so classify_ingest_error maps it to
                # VECTOR_STORE_FAILED.
                raise VectorStoreError(f"lancedb add failed: {e}") from e
            timings["vector_write_ms"] += (time.monotonic() - t0) * 1000

        if target is not None:
            # Rebuild temp-table writes: no live index bookkeeping and no
            # optimize — the temp table is swapped in (with fresh indices) at
            # commit_dimension_rebuild and dropped on abort.
            return timings

        self._index_mutation_generation += 1
        if not skip_maintenance:
            await self._maintain_after_add_unlocked(len(processed_records), timings)
        return timings

    async def _maintain_after_add_unlocked(
        self, record_count: int, timings: Dict[str, float]
    ) -> None:
        """Run optional add-side compaction/index work under the vector lock."""
        if self.table is None:
            return
        optimize_mode = settings.optimize_mode
        if optimize_mode == "after_every_write":
            try:
                t0 = time.monotonic()
                await self.table.optimize()
                timings["optimize_ms"] += (time.monotonic() - t0) * 1000
            except Exception as e:
                logger.warning("table.optimize() after add_chunks failed (non-fatal): %s", e)
        elif optimize_mode == "periodic":
            self._optimize_counter += record_count
            if self._optimize_counter >= settings.optimize_interval_chunks:
                try:
                    t0 = time.monotonic()
                    await self.table.optimize()
                    timings["optimize_ms"] += (time.monotonic() - t0) * 1000
                    self._optimize_counter = 0
                except Exception as e:
                    logger.warning(
                        "Periodic table.optimize() failed (non-fatal, counter reset): %s", e
                    )
                    self._optimize_counter = 0
        # optimize_mode == "manual": never optimize during ingestion.
        await self._maybe_create_vector_index(accept_existing=True)

    async def _maintain_after_delete_unlocked(self, deleted_count: int) -> None:
        """Run optional delete-side ANN maintenance under the vector lock."""
        if deleted_count > 0:
            await self._maybe_rebuild_or_drop_vector_index(deleted_count)

    async def flush_optimize(self) -> None:
        """Serialize an explicit LanceDB optimize call."""
        async with self._acquire_write_lock():
            return await self._flush_optimize_unlocked()

    async def _flush_optimize_unlocked(self) -> None:
        """
        Force an immediate table.optimize() for final compaction.

        Called by BackgroundProcessor.stop() when optimize_on_shutdown is True.
        Ensures all pending chunk writes are compacted before shutdown.
        """
        if self.table is None:
            return
        try:
            await self.table.optimize()
            self._optimize_counter = 0
            logger.info("flush_optimize: table compaction completed")
        except Exception as e:
            logger.warning("flush_optimize failed (non-fatal): %s", e)

    async def count_by_file(
        self, file_id: str, target: Optional[DimensionRebuildHandle] = None
    ) -> int:
        """Return the number of visible LanceDB rows for a file_id.

        With a ``target`` rebuild handle the count is taken against the rebuild
        temp table instead of the live table (issue #513 W13).
        """
        if target is not None:
            if target.table is None:
                return 0
            safe_file_id = _lance_escape(file_id)
            return await target.table.count_rows(f"file_id = '{safe_file_id}'")

        if self.db is None:
            await self.connect()

        if self.db is None:
            raise VectorStoreConnectionError("Database connection is not available.")

        if self.table is None:
            try:
                table_names = await _list_table_names(self.db)
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to list table names: {e}"
                ) from e

            if "chunks" not in table_names:
                return 0

            try:
                self.table = await self.db.open_table("chunks")
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to open 'chunks' table: {e}"
                ) from e

        if self.table is None:
            return 0

        safe_file_id = _lance_escape(file_id)
        return await self.table.count_rows(f"file_id = '{safe_file_id}'")

    async def _search_single_scale(
        self,
        embedding: List[float],
        scale: str,
        fetch_k: int,
        filter_expr: Optional[str] = None,
        vault_id: Optional[str] = None,
        query_text: str = "",
        hybrid: bool = True,
        hybrid_alpha: float = 0.5,
        bypass_vector_index: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Search within a single chunk scale.

        Args:
            embedding: Query embedding vector.
            scale: The chunk_scale value to filter by (e.g., "512", "1024", "default").
            fetch_k: Number of results to fetch per search type.
            filter_expr: Optional additional filter expression.
            vault_id: Optional vault ID to filter results.
            query_text: Raw query text for BM25 FTS search.
            hybrid: If True, combine dense vector search with BM25 FTS using RRF.

        Returns:
            List of matching records for this scale with RRF scores.
        """
        if self.table is None:
            return []

        # Build scale filter
        safe_scale = _lance_escape(scale)
        scale_filter = f"chunk_scale = '{safe_scale}'"

        # Dense and default-presence paths share the same escaping/predicate.
        combined_filter = _scale_search_filter(scale, filter_expr, vault_id)

        # Dense vector search with scale filter
        # NOTE: Using query_type="vector" to bypass LanceDB's buggy auto-detection
        # which can cause UnboundLocalError when embedding_conf is None
        embedding_np = np.array(embedding, dtype=np.float32)

        async def _run_dense() -> List[Dict[str, Any]]:
            query = await self.table.search(embedding_np, query_type="vector")
            # Explicit distance type on EVERY dense query (issue #510
            # VECTOR-004): flat/brute-force scans otherwise default to L2 even
            # when vector_metric is cosine, so cosine-calibrated thresholds
            # discard valid matches. Must agree with ANN index creation.
            if hasattr(query, "distance_type"):
                query = query.distance_type(settings.vector_metric)
            if bypass_vector_index and hasattr(query, "bypass_vector_index"):
                query = query.bypass_vector_index()
            elif hasattr(type(query), "refine_factor"):
                # Class-level check (not hasattr(query, ...)): MagicMock
                # test doubles auto-create instance attributes, which
                # would trip an instance-level check.
                # Re-score IvfPq candidates against full vectors so
                # neighbours and distances are true (issue #1516).
                query = query.refine_factor(settings.vector_refine_factor)
            if combined_filter:
                query = query.where(combined_filter)
            return await query.limit(fetch_k).to_list()

        # If hybrid disabled, return dense results only (skip the FTS round-trip).
        if not hybrid or not query_text:
            return await _run_dense()

        async def _run_fts():
            # Returns (results, fts_status). Self-contained try/except so a
            # concurrent gather degrades to dense-only on FTS failure and the
            # _fts_exceptions counter is still incremented (preserving the
            # original sequential semantics) rather than aborting the search.
            try:
                fts_query = await self.table.search(query_text, query_type="fts")
                fts_filter_parts = [scale_filter]
                if vault_id:
                    # Use Expr API for type-safe vault_id filtering instead of
                    # string interpolation. lit() handles type conversion safely.
                    # .to_sql() is required before joining with string parts below.
                    fts_filter_parts.append(col("vault_id").eq(lit(vault_id)).to_sql())
                if filter_expr:
                    fts_filter_parts.append(f"({filter_expr})")
                fts_combined_filter = " AND ".join(f"({f})" for f in fts_filter_parts)
                fts_query = fts_query.where(fts_combined_filter)
                results = await fts_query.limit(fetch_k).to_list()
                if results:
                    logger.info(
                        f"Hybrid search (BM25 FTS) succeeded for scale {scale}: {len(results)} FTS results (alpha={hybrid_alpha})"
                    )
                    return results, 'ok'
                return results, 'empty'
            except Exception as e:
                logger.warning(
                    f"FTS search failed for scale {scale}: {type(e).__name__}: {e}"
                )
                with _fts_lock:
                    self._fts_exceptions += 1
                    _buffer = _request_fts_buffer.get()
                    if _buffer is not None:
                        _buffer.append(1)
                return [], 'failed'

        # Run the dense (ANN) and BM25 FTS arms concurrently — independent
        # LanceDB queries feeding an order-insensitive RRF fusion. Use
        # return_exceptions=True (consistent with the multi-scale path) so a
        # transient dense failure still permits a weighted FTS arm instead of
        # aborting the whole hybrid search; _run_fts already self-handles errors.
        dense_raw, fts_pair = await asyncio.gather(
            _run_dense(), _run_fts(), return_exceptions=True
        )
        if isinstance(dense_raw, BaseException):
            logger.warning(
                f"Dense search failed for scale {scale}: "
                f"{type(dense_raw).__name__}: {dense_raw}"
            )
            dense_results = []
        else:
            dense_results = dense_raw
        if isinstance(fts_pair, BaseException):
            # _run_fts swallows its own errors; this is defense-in-depth only.
            fts_results, fts_status = [], 'failed'
        else:
            fts_results, fts_status = fts_pair

        # RRF Fusion for this scale
        k_rrf = 60 if settings.rrf_legacy_mode else settings.hybrid_rrf_k
        clamped_alpha = max(0.0, min(1.0, hybrid_alpha))
        result_list = rrf_fuse(
            [dense_results, fts_results],
            k=k_rrf,
            weights=[clamped_alpha, 1.0 - clamped_alpha],
        )
        # Attach FTS status to each result
        for record in result_list:
            record["_fts_status"] = fts_status
        return result_list

    async def search(
        self,
        embedding: List[float],
        limit: int = 10,
        filter_expr: Optional[str] = None,
        vault_id: Optional[str] = None,
        query_text: str = "",
        hybrid: bool = True,
        hybrid_alpha: float = 0.5,
        bypass_vector_index: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Search for similar chunks by embedding.

        Args:
            embedding: Query embedding vector.
            limit: Maximum number of results.
            filter_expr: Optional filter expression (LanceDB syntax).
            vault_id: Optional vault ID to filter results. If provided, only returns
                      chunks from the specified vault.
            query_text: Raw query text for BM25 FTS search (used in hybrid search).
            hybrid: If True, combine dense vector search with BM25 FTS using RRF.
            hybrid_alpha: Weight for dense vs BM25 scores in RRF (0.0 = pure BM25, 1.0 = pure dense).
            bypass_vector_index: If True and the LanceDB query API supports it,
                run the dense search as a flat scan instead of using ANN.

        Returns:
            List of matching records with similarity scores. Each record includes:
            - All original fields (id, text, file_id, chunk_index, metadata, etc.)
            - _distance: Cosine distance from query embedding (lower = more similar)
            - _rrf_score: Reciprocal Rank Fusion score (when hybrid=True)
            Empty list if no table exists.

        Note:
            For cosine distance metric:
            - Distance of 0 = identical vectors (perfect match)
            - Distance of 1 = orthogonal vectors
            - Distance of 2 = opposite vectors (perfect mismatch)
            The _distance field is provided by LanceDB's vector search.
        """
        # Ensure DB connection exists
        if self.db is None:
            await self.connect()

        # Try to open existing table if not already loaded
        if self.table is None:
            try:
                table_names = await _list_table_names(self.db)
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to list table names: {e}"
                ) from e

            if "chunks" not in table_names:
                # No table exists yet - graceful no-docs behavior
                return []

            # Table exists, try to open it
            try:
                self.table = await self.db.open_table("chunks")
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to open 'chunks' table: {e}"
                ) from e

            # Set embedding_dim from table schema if available
            if self._embedding_dim is None:
                try:
                    schema = await self.table.schema()
                    embedding_field = schema.field("embedding")
                    # Extract dimension from fixed size list type
                    if hasattr(embedding_field.type, "list_size"):
                        self._embedding_dim = embedding_field.type.list_size
                except (AttributeError, KeyError, IndexError, TypeError):
                    # If we can't determine embedding_dim, leave it as None
                    pass

        # Deferred index creation can mutate LanceDB even on this read path, so
        # it must be serialized with ingestion/delete via the write lock. To
        # avoid blocking EVERY search behind that lock (and behind in-flight
        # ingestion writes that hold it for up to write_lock_timeout_seconds),
        # first do a lock-free freshness probe and only acquire the write lock
        # when creation may actually be needed. _maybe_create_vector_index
        # re-validates freshness under the lock (double-checked locking), so a
        # concurrent builder cannot cause a duplicate rebuild.
        if await self._vector_index_needs_creation():
            async with self._acquire_write_lock():
                await self._maybe_create_vector_index()

        # Check for multi-scale search
        fetch_k = limit * 2

        if settings.multi_scale_indexing_enabled and settings.multi_scale_chunk_sizes:
            scale_strs = list(dict.fromkeys(
                size.strip()
                for size in settings.multi_scale_chunk_sizes.split(",")
                if size.strip()
            ))

            if scale_strs:
                if "default" not in scale_strs:
                    scale_strs.append("default")

                async def _sem_search_single_scale(scale: str) -> List[Dict[str, Any]]:
                    """Semaphore-guarded wrapper for _search_single_scale."""
                    async with self._acquire_search_semaphore():
                        table = self.table
                        if scale == "default" and table is not None:
                            try:
                                rows = await (
                                    table.query()
                                    .where(_scale_search_filter(scale, filter_expr, vault_id))
                                    .select(["id"])
                                    .limit(1)
                                    .to_list()
                                )
                            except SearchSemaphoreTimeoutError:
                                raise
                            except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
                                # The probe is only an optimization. A failed
                                # probe cannot prove the scope has no rows.
                                logger.debug("Default scale probe failed (%s)", type(exc).__name__)
                            else:
                                if not rows:
                                    return []
                        return await self._search_single_scale(
                            embedding=embedding,
                            scale=scale,
                            fetch_k=fetch_k,
                            filter_expr=filter_expr,
                            vault_id=vault_id,
                            query_text=query_text,
                            hybrid=hybrid,
                            hybrid_alpha=hybrid_alpha,
                            bypass_vector_index=bypass_vector_index,
                        )

                # Create tasks for parallel execution (concurrency limited by semaphore)
                search_tasks = [_sem_search_single_scale(scale) for scale in scale_strs]

                # Execute all scale searches with limited concurrency
                scale_results_list = await asyncio.gather(
                    *search_tasks, return_exceptions=True
                )

                # Keep each successful scale's ranked list separate for RRF.
                per_scale_lists: List[List[Dict[str, Any]]] = []
                for i, scale_results in enumerate(scale_results_list):
                    if isinstance(scale_results, SearchSemaphoreTimeoutError):
                        # OPS-006 (issue #494/#715 T1-32-S-01): a search-capacity
                        # timeout is a server-busy signal for the whole turn —
                        # propagate it so the outer handlers surface the 503
                        # contract instead of fusing the surviving scales into a
                        # silently ungrounded answer. Generic per-scale failures
                        # keep the graceful degrade below.
                        raise scale_results
                    if isinstance(scale_results, list):
                        per_scale_lists.append(scale_results)
                    else:
                        logger.warning(
                            f"Search failed for scale {scale_strs[i]}: {scale_results}"
                        )
                        per_scale_lists.append([])

                # Scale-specific public IDs stay on the returned records.
                # The aliases let overlapping spans accumulate rank evidence.
                fused = rrf_fuse(
                    per_scale_lists,
                    k=settings.multi_scale_rrf_k,
                    limit=limit,
                    canonical_ids=await self._cross_scale_span_ids(per_scale_lists),
                )

                logger.info(
                    f"Multi-scale search: evaluated {len(scale_strs)} scale legs, "
                    f"returning {len(fused)} results (multi_scale_rrf_k={settings.multi_scale_rrf_k})"
                )
                return fused

        # Multi-scale disabled or no configured scale: use the unscaled path.

        if self.table is None:
            return []

        async with self._acquire_search_semaphore():
            # Dense vector search
            # NOTE: Using query_type="vector" to bypass LanceDB's buggy auto-detection
            # which can cause UnboundLocalError when embedding_conf is None
            embedding_np = np.array(embedding, dtype=np.float32)

            # Apply vault filter if specified (pure string building — cheap, done
            # once and shared by the dense arm).
            # Dense arm fallback: LanceDB's .where() requires a single string predicate;
            # parameter binding is not available for the dense path. The vault_id is
            # already a string column so integer behaviour is unaffected.
            _filter_expr = filter_expr
            if vault_id is not None:
                safe_vault_id = _lance_escape(vault_id)
                vault_filter = f"vault_id = '{safe_vault_id}'"
                if _filter_expr:
                    _filter_expr = f"({_filter_expr}) AND ({vault_filter})"
                else:
                    _filter_expr = vault_filter

            async def _run_dense() -> List[Dict[str, Any]]:
                query = await self.table.search(embedding_np, query_type="vector")
                # Explicit distance type on EVERY dense query (issue #510
                # VECTOR-004) — see the comment on the single-scale path.
                if hasattr(query, "distance_type"):
                    query = query.distance_type(settings.vector_metric)
                if bypass_vector_index and hasattr(query, "bypass_vector_index"):
                    query = query.bypass_vector_index()
                elif hasattr(type(query), "refine_factor"):
                    # Class-level check (not hasattr(query, ...)):
                    # MagicMock test doubles auto-create instance
                    # attributes, which would trip an instance-level
                    # check.
                    # Re-score IvfPq candidates against full vectors so
                    # neighbours and distances are true (issue #1516).
                    query = query.refine_factor(settings.vector_refine_factor)
                if _filter_expr:
                    query = query.where(_filter_expr)
                return await query.limit(fetch_k).to_list()

            # If hybrid disabled, return dense results only (skip FTS round-trip).
            if not hybrid or not query_text:
                logger.debug(
                    "Dense-only search (hybrid disabled or no query text)"
                )
                return await _run_dense()

            async def _run_fts():
                # Returns (results, fts_status). Self-contained try/except so a
                # concurrent gather degrades to dense-only on FTS failure and the
                # _fts_exceptions counter is still incremented (preserving the
                # original sequential semantics) rather than aborting the search.
                try:
                    fts_query = await self.table.search(query_text, query_type="fts")
                    if vault_id:
                        # Use Expr API for type-safe vault_id filtering instead of
                        # string interpolation. lit() handles type conversion safely.
                        # Fallback to string interpolation when filter_expr is also
                        # present (requires string concatenation).
                        if filter_expr:
                            vault_id_filter = col("vault_id").eq(lit(vault_id)).to_sql()
                            fts_query = fts_query.where(
                                f"({vault_id_filter}) AND ({filter_expr})"
                            )
                        else:
                            fts_query = fts_query.where(col("vault_id").eq(lit(vault_id)))
                    elif filter_expr:
                        fts_query = fts_query.where(filter_expr)
                    results = await fts_query.limit(fetch_k).to_list()
                    if results:
                        logger.info(
                            f"Hybrid search (BM25 FTS) succeeded: {len(results)} FTS results (alpha={hybrid_alpha})"
                        )
                        return results, 'ok'
                    return results, 'empty'
                except Exception as e:
                    logger.warning(f"FTS search failed: {type(e).__name__}: {e}")
                    with _fts_lock:
                        self._fts_exceptions += 1
                        _buffer = _request_fts_buffer.get()
                        if _buffer is not None:
                            _buffer.append(1)
                    return [], 'failed'

            # Run the dense (ANN) and BM25 FTS arms concurrently — independent
            # LanceDB queries feeding an order-insensitive RRF fusion. Use
            # return_exceptions=True (consistent with the multi-scale path) so a
            # transient dense failure still permits a weighted FTS arm instead of
            # aborting the whole hybrid search; _run_fts already self-handles errors.
            dense_raw, fts_pair = await asyncio.gather(
                _run_dense(), _run_fts(), return_exceptions=True
            )
            if isinstance(dense_raw, BaseException):
                logger.warning(
                    f"Dense search failed: "
                    f"{type(dense_raw).__name__}: {dense_raw}"
                )
                dense_results = []
            else:
                dense_results = dense_raw
            if isinstance(fts_pair, BaseException):
                # _run_fts swallows its own errors; this is defense-in-depth only.
                fts_results, fts_status = [], 'failed'
            else:
                fts_results, fts_status = fts_pair

            # RRF Fusion using shared utility
            k_rrf = 60 if settings.rrf_legacy_mode else settings.hybrid_rrf_k
            clamped_alpha = max(0.0, min(1.0, hybrid_alpha))
            fused = rrf_fuse(
                [dense_results, fts_results],
                k=k_rrf,
                limit=limit,
                weights=[clamped_alpha, 1.0 - clamped_alpha],
            )
            # Attach FTS status to each result
            for record in fused:
                record["_fts_status"] = fts_status
            return fused

    async def vector_search_bypass_index_diagnostic(
        self,
        embedding: List[float],
        limit: int = 10,
        filter_expr: Optional[str] = None,
        vault_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compare normal dense search with a flat-scan bypass when supported.

        LanceDB exposes ``bypass_vector_index()`` on vector queries in versions
        that support flat-scan ANN recall diagnostics. Older installed versions
        may not have that method, so this helper reports support explicitly.
        """
        normal = await self.search(
            embedding=embedding,
            limit=limit,
            filter_expr=filter_expr,
            vault_id=vault_id,
            hybrid=False,
            bypass_vector_index=False,
        )
        bypass = await self.search(
            embedding=embedding,
            limit=limit,
            filter_expr=filter_expr,
            vault_id=vault_id,
            hybrid=False,
            bypass_vector_index=True,
        )

        def _ids(rows: List[Dict[str, Any]]) -> List[str]:
            return [str(row.get("id", "")) for row in rows]

        normal_ids = _ids(normal)
        bypass_ids = _ids(bypass)
        overlap = len(set(normal_ids) & set(bypass_ids))

        return {
            "supported": await self._supports_bypass_vector_index(),
            "normal_results": normal,
            "bypass_results": bypass,
            "normal_ids": normal_ids,
            "bypass_ids": bypass_ids,
            "overlap_count": overlap,
            "limit": limit,
        }

    async def _supports_bypass_vector_index(self) -> bool:
        """Best-effort check for LanceDB flat-scan bypass support."""
        if self.table is None:
            return False
        try:
            expected_dim = await self._get_expected_embedding_dim()
            if expected_dim is None:
                return False
            probe = np.zeros(expected_dim, dtype=np.float32)
            query = await self.table.search(probe, query_type="vector")
            return hasattr(query, "bypass_vector_index")
        except Exception:
            return False

    async def delete_by_file(
        self, file_id: str, target: Optional[DimensionRebuildHandle] = None
    ) -> int:
        """Serialize deletion of all chunks for a file.

        With a ``target`` rebuild handle the delete runs against the rebuild
        temp table; the live table is untouched (issue #513 W13).
        """
        async with self._acquire_write_lock():
            if target is not None:
                return await self._delete_by_file_unlocked(file_id, target=target)
            return await self._delete_by_file_unlocked(file_id)

    async def delete_generation_by_file_locked(
        self,
        file_id: str,
        file_hash: str,
        target: Optional[DimensionRebuildHandle] = None,
        skip_index_maintenance: bool = False,
    ) -> int:
        """Delete exactly one generation of a file's chunks (issue #1131 CC-001).

        Caller MUST already hold ``write_locked()`` — this primitive never
        acquires the store lock itself (the self-locking ``delete_by_file``
        inside that context would deadlock on the non-reentrant lock).

        Mode-aware (issue #1131): with ``REUPLOAD_SAFE_ORDER`` chunk ids are
        ``{file_id}_{hash8}_{scale}_{idx}``, so the delete is scoped to the
        named generation via the id prefix; without it ids are legacy
        ``{file_id}_{idx}`` (whole-file delete-then-add semantics) and the
        file's rows — all orphans once the files row is terminally
        duplicate-settled — are removed via ``_delete_by_file_unlocked``.

        Args:
            file_id: Numeric files-row id (validated).
            file_hash: Full hex sha256 of the generation (validated; the
                first 8 characters form the id prefix).
            target: Optional dimension-rebuild handle to delete from the
                rebuild temp table instead of the live table.

        Returns:
            Number of generation records deleted.
        """
        file_id_str = str(file_id)
        if not file_id_str.isdigit():
            raise ValueError(
                "delete_generation_by_file_locked: file_id must be numeric"
            )
        if not file_hash or any(
            c not in "0123456789abcdefABCDEF" for c in file_hash
        ):
            raise ValueError(
                "delete_generation_by_file_locked: file_hash must be hex"
            )
        safe_file_id = _lance_escape(file_id_str)
        if not settings.reupload_safe_order:
            # Legacy ids carry no generation prefix; the terminal row's
            # whole-file rows are the orphans.
            return await self._delete_by_file_unlocked(
                file_id_str, target=target,
                skip_index_maintenance=skip_index_maintenance,
            )
        safe_hash = _lance_escape(file_hash[:8])
        prefix = f"{safe_file_id}_{safe_hash}_"
        if target is not None:
            if target.table is None:
                return 0
            table = target.table
        else:
            if self.db is None:
                await self.connect()
            if self.table is None:
                try:
                    table_names = await _list_table_names(self.db)
                except (OSError, RuntimeError, ValueError) as e:
                    raise VectorStoreConnectionError(
                        f"Failed to list table names: {e}"
                    ) from e
                if "chunks" not in table_names:
                    return 0
                try:
                    self.table = await self.db.open_table("chunks")
                except (OSError, RuntimeError, ValueError) as e:
                    raise VectorStoreConnectionError(
                        f"Failed to open 'chunks' table: {e}"
                    ) from e
            if self.table is None:
                return 0
            table = self.table
        # Feedback FB-007: the old count-probe swallow turned a failing probe
        # into a silent 0-row no-op while the caller reported a successful
        # unwind. The scoped delete predicate is identical for the probe and
        # the delete; if the probe fails, still attempt the bounded delete
        # (a delete of zero rows is harmless). Never skip it on probe error.
        try:
            count_before = await table.count_rows(
                f"file_id = '{safe_file_id}' AND id LIKE '{prefix}%'"
            )
        except (OSError, RuntimeError, ValueError):
            count_before = -1
        if count_before == 0:
            return 0
        await table.delete(f"file_id = '{safe_file_id}' AND id LIKE '{prefix}%'")
        if target is None:
            self._index_mutation_generation += 1
            if not skip_index_maintenance:
                await self._maintain_after_delete_unlocked(max(count_before, 1))
        return max(count_before, 1)

    async def _delete_by_file_unlocked(
        self,
        file_id: str,
        target: Optional[DimensionRebuildHandle] = None,
        skip_index_maintenance: bool = False,
    ) -> int:
        """
        Delete all chunks for a given file_id.

        Args:
            file_id: The file ID to delete chunks for.
            target: Optional dimension-rebuild handle to delete from the
                rebuild temp table instead of the live table.

        Returns:
            Number of records deleted.
        """
        if target is not None:
            if target.table is None:
                return 0
            safe_file_id = _lance_escape(file_id)
            try:
                count_before = await target.table.count_rows(
                    f"file_id = '{safe_file_id}'"
                )
            except (OSError, RuntimeError, ValueError):
                count_before = 0
            await target.table.delete(f"file_id = '{safe_file_id}'")
            return count_before
        # Ensure DB connection exists
        if self.db is None:
            await self.connect()

        # Try to open existing table if not already loaded
        if self.table is None:
            try:
                table_names = await _list_table_names(self.db)
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to list table names: {e}"
                ) from e

            if "chunks" not in table_names:
                # No table exists yet - nothing to delete
                return 0

            # Table exists, try to open it
            try:
                self.table = await self.db.open_table("chunks")
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to open 'chunks' table: {e}"
                ) from e

            # Set embedding_dim from table schema if available
            if self._embedding_dim is None:
                try:
                    schema = await self.table.schema()
                    embedding_field = schema.field("embedding")
                    # Extract dimension from fixed size list type
                    if hasattr(embedding_field.type, "list_size"):
                        self._embedding_dim = embedding_field.type.list_size
                except (AttributeError, KeyError, IndexError, TypeError):
                    # If we can't determine embedding_dim, leave it as None
                    pass

        if self.table is None:
            return 0

        # Query count before delete to return accurate deletion count
        safe_file_id = _lance_escape(file_id)
        try:
            count_before = await self.table.count_rows(f"file_id = '{safe_file_id}'")
        except (OSError, RuntimeError, ValueError):
            # If count_rows fails, safely default to 0
            count_before = 0

        # LanceDB delete using filter expression
        await self.table.delete(f"file_id = '{safe_file_id}'")
        if count_before > 0:
            self._index_mutation_generation += 1

        if not skip_index_maintenance:
            await self._maintain_after_delete_unlocked(count_before)

        return count_before

    async def delete_by_vault(self, vault_id: str) -> int:
        """Serialize deletion of all chunks for a vault."""
        async with self._acquire_write_lock():
            return await self._delete_by_vault_unlocked(vault_id)

    async def _delete_by_vault_unlocked(self, vault_id: str) -> int:
        """
        Delete all chunks for a given vault_id.

        Args:
            vault_id: The vault ID to delete all chunks for.

        Returns:
            Number of records deleted.
        """
        # Ensure DB connection exists
        if self.db is None:
            await self.connect()

        # Try to open existing table if not already loaded
        if self.table is None:
            try:
                table_names = await _list_table_names(self.db)
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to list table names: {e}"
                ) from e

            if "chunks" not in table_names:
                return 0

            try:
                self.table = await self.db.open_table("chunks")
            except (OSError, RuntimeError, ValueError) as e:
                raise VectorStoreConnectionError(
                    f"Failed to open 'chunks' table: {e}"
                ) from e

        if self.table is None:
            return 0

        safe_vault_id = _lance_escape(vault_id)
        try:
            count_before = await self.table.count_rows(f"vault_id = '{safe_vault_id}'")
        except (OSError, RuntimeError, ValueError):
            count_before = 0

        await self.table.delete(f"vault_id = '{safe_vault_id}'")
        if count_before > 0:
            self._index_mutation_generation += 1

        await self._maintain_after_delete_unlocked(count_before)

        return count_before

    @staticmethod
    def _canonical_cleanup_prefix(
        file_id: str, prefix_or_hash: str
    ) -> tuple[str, str]:
        file_id_text = str(file_id)
        if not file_id_text.isdigit():
            raise VectorStoreValidationError(
                "stale generation cleanup requires a numeric file_id"
            )
        supplied = str(prefix_or_hash)
        file_marker = f"{file_id_text}_"
        if supplied.startswith(file_marker) and supplied.endswith("_"):
            generation_hash = supplied[len(file_marker):-1]
        else:
            generation_hash = supplied
        if len(generation_hash) != 8 or any(
            character not in "0123456789abcdefABCDEF"
            for character in generation_hash
        ):
            raise VectorStoreValidationError(
                "stale generation cleanup requires an 8-character hex hash"
            )
        canonical_prefix = f"{file_id_text}_{generation_hash}_"
        if supplied.startswith(file_marker) and supplied != canonical_prefix:
            raise VectorStoreValidationError(
                "stale generation cleanup prefix is not canonical"
            )
        return file_id_text, canonical_prefix

    async def _open_live_cleanup_table(self):
        """Open the current canonical chunks table, or return None if absent."""
        try:
            if self.db is None:
                await self.connect()
            if self.db is None:
                raise RuntimeError("LanceDB connection is unavailable")
            table_names = await _list_table_names(self.db)
            if "chunks" not in table_names:
                return None
            table = await self.db.open_table("chunks")
            self.table = table
            return table
        except Exception as e:
            raise StaleGenerationCleanupError(
                f"Failed to open canonical chunks table for stale cleanup: {e}"
            ) from e

    async def _generation_cleanup_keep_proof(
        self, table, file_id: str, keep_prefix: str, expected_count: int
    ) -> str:
        """Stream a bounded keep-prefix query into an order-independent proof."""
        safe_file_id = _lance_escape(file_id)
        safe_prefix = _lance_escape(keep_prefix)
        predicate = (
            f"file_id = '{safe_file_id}' AND id LIKE '{safe_prefix}%'"
        )
        digest_modulus = 1 << 256
        digest_sum = 0
        digest_xor = 0
        row_count = 0
        try:
            batches = await (
                table.query()
                .where(predicate)
                .select(["id", "file_id", "text", "embedding"])
                .limit(expected_count + 1)
                .to_batches(max_batch_length=128)
            )
            async for batch in batches:
                for row in batch.to_pylist():
                    if (
                        str(row.get("file_id")) != file_id
                        or not str(row.get("id", "")).startswith(keep_prefix)
                    ):
                        raise StaleGenerationCleanupError(
                            "canonical keep-prefix query returned an out-of-scope row"
                        )
                    encoded = json.dumps(
                        {
                            "id": str(row["id"]),
                            "file_id": str(row["file_id"]),
                            "text": row.get("text"),
                            "embedding": row.get("embedding"),
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                    row_digest = int.from_bytes(
                        hashlib.sha256(encoded).digest(), "big"
                    )
                    digest_sum = (digest_sum + row_digest) % digest_modulus
                    digest_xor ^= row_digest
                    row_count += 1
            if row_count != expected_count:
                raise StaleGenerationCleanupError(
                    "canonical keep-prefix count changed during proof"
                )
        except StaleGenerationCleanupError:
            raise
        except Exception as e:
            raise StaleGenerationCleanupError(
                f"Failed to read canonical keep-generation proof: {e}"
            ) from e

        aggregate = json.dumps(
            {
                "count": row_count,
                "sum": f"{digest_sum:064x}",
                "xor": f"{digest_xor:064x}",
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(aggregate).hexdigest()

    async def probe_generation_cleanup(
        self, file_id: str, keep_prefix: str, conn: sqlite3.Connection
    ) -> tuple[str | None, int | None]:
        """Return a stable live-generation identity and stale-row count.

        Caller must hold the VectorStore write lock and the SQLite writer
        fence. A None identity with a zero count means the count proved all
        visible file rows are the keep generation. A None count means the
        keep generation itself was absent or could not be counted.
        Vector read failures raise StaleGenerationCleanupError.
        """
        file_id_text, canonical_prefix = self._canonical_cleanup_prefix(
            file_id, keep_prefix
        )
        table = await self._open_live_cleanup_table()
        if table is None:
            raise StaleGenerationCleanupError(
                "Live chunk table is unavailable; generation cleanup cannot be proven"
            )

        safe_file_id = _lance_escape(file_id_text)
        safe_prefix = _lance_escape(canonical_prefix)
        file_predicate = f"file_id = '{safe_file_id}'"
        keep_predicate = (
            f"{file_predicate} AND id LIKE '{safe_prefix}%'"
        )
        try:
            total_count = await table.count_rows(file_predicate)
            keep_count = await table.count_rows(keep_predicate)
        except Exception as e:
            raise StaleGenerationCleanupError(
                f"Failed to count live vectors for stale cleanup: {e}"
            ) from e
        if keep_count > total_count:
            raise StaleGenerationCleanupError(
                "canonical keep-generation count exceeds the file row count"
            )
        stale_count = total_count - keep_count
        if total_count == 0:
            return None, None

        try:
            journal_table = conn.execute(
                "SELECT type FROM sqlite_master "
                "WHERE name = 'migration_journal'"
            ).fetchone()
            if journal_table is None or journal_table[0] != "table":
                return None, stale_count
            generation_row = conn.execute(
                "SELECT id, detail FROM migration_journal "
                "WHERE migration_name = "
                "'index_generation:vector_store:chunks' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            generation = (
                None if generation_row is None else int(generation_row[0])
            )
            embedding_identity = self._embedding_identity_from_connection(conn)
            swap_state = migration_journal.read_index_swap_state(
                conn, store="vector_store", table_name="chunks"
            )
            markers = swap_state.get("markers")
            debts = swap_state.get("debts")
            if not isinstance(markers, list) or not isinstance(debts, list):
                return None, stale_count
            if any(
                not isinstance(marker, dict) or marker.get("active")
                for marker in markers
            ) or debts:
                return None, stale_count
        except Exception as e:
            logger.warning(
                "probe_generation_cleanup could not prove journal identity: %s",
                e,
            )
            return None, stale_count

        keep_digest = await self._generation_cleanup_keep_proof(
            table, file_id_text, canonical_prefix, keep_count
        )
        identity = json.dumps(
            {
                "format": 1,
                "journal_generation": generation,
                "journal_detail": str(generation_row[1] or "") if generation_row else "",
                "embedding_identity": embedding_identity,
                "keep_prefix": canonical_prefix,
                "keep_count": keep_count,
                "keep_sha256": keep_digest,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return identity, stale_count

    @staticmethod
    def _generation_cleanup_identity_payload(identity: str) -> dict | None:
        if not isinstance(identity, str):
            return None
        try:
            payload = json.loads(identity)
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("format") != 1:
            return None
        if not isinstance(payload.get("keep_prefix"), str):
            return None
        if not isinstance(payload.get("keep_count"), int):
            return None
        if not isinstance(payload.get("keep_sha256"), str):
            return None
        if not isinstance(payload.get("embedding_identity"), dict):
            return None
        generation = payload.get("journal_generation")
        if generation is not None and not isinstance(generation, int):
            return None
        return payload

    @staticmethod
    def generation_cleanup_identity_compatible(
        old_identity: str, new_identity: str
    ) -> bool:
        """Compare cleanup identity, allowing only absent-to-present metadata."""
        old = VectorStore._generation_cleanup_identity_payload(old_identity)
        new = VectorStore._generation_cleanup_identity_payload(new_identity)
        if old is None or new is None:
            return False
        stable_keys = (
            "journal_generation",
            "keep_prefix",
            "keep_count",
            "keep_sha256",
        )
        if any(old.get(key) != new.get(key) for key in stable_keys):
            return False
        old_embedding = old["embedding_identity"]
        new_embedding = new["embedding_identity"]
        if old_embedding:
            return old_embedding == new_embedding
        return True

    @staticmethod
    def generation_cleanup_identity_is_proven_rebuild(
        old_identity: str, new_identity: str
    ) -> bool:
        old = VectorStore._generation_cleanup_identity_payload(old_identity)
        new = VectorStore._generation_cleanup_identity_payload(new_identity)
        return (
            old is not None
            and new is not None
            and new.get("journal_generation") is not None
            and old.get("journal_generation") != new.get("journal_generation")
            and str(new.get("journal_detail", "")).startswith("dimension rebuild:")
        )

    @staticmethod
    def generation_cleanup_identity_has_keep(identity: str) -> bool:
        payload = VectorStore._generation_cleanup_identity_payload(identity)
        return payload is not None and payload["keep_count"] > 0

    async def generation_embeddings(
        self, file_id: str, keep_prefix: str
    ) -> list[list[float]]:
        """Return a bounded sample of saved embeddings for an exact generation."""
        file_id_text, canonical_prefix = self._canonical_cleanup_prefix(
            file_id, keep_prefix
        )
        table = await self._open_live_cleanup_table()
        if table is None:
            return []
        safe_file_id = _lance_escape(file_id_text)
        safe_prefix = _lance_escape(canonical_prefix)
        predicate = f"file_id = '{safe_file_id}' AND id LIKE '{safe_prefix}%'"
        try:
            rows = (
                await table.query()
                .where(predicate)
                .select(["embedding"])
                .limit(256)
                .to_list()
            )
            vectors = []
            for row in rows:
                embedding = row.get("embedding")
                if isinstance(embedding, np.ndarray):
                    embedding = embedding.tolist()
                if not isinstance(embedding, list):
                    raise StaleGenerationCleanupError(
                        "saved generation row has no embedding vector"
                    )
                vectors.append([float(value) for value in embedding])
            return vectors
        except StaleGenerationCleanupError:
            raise
        except Exception as e:
            raise StaleGenerationCleanupError(
                f"Failed to read saved generation embeddings: {e}"
            ) from e

    async def delete_old_generation_by_file(
        self,
        file_id: str,
        new_hash_short: str,
        target: Optional[DimensionRebuildHandle] = None,
    ) -> int:
        """Serialize stale-generation cleanup for a safe re-upload.

        With a ``target`` rebuild handle the cleanup runs against the rebuild
        temp table; the live table is untouched (issue #513 W13).
        """
        async with self._acquire_write_lock():
            if target is not None:
                return await self._delete_old_generation_by_file_unlocked(
                    file_id, new_hash_short, target=target
                )
            return await self._delete_old_generation_by_file_unlocked(
                file_id, new_hash_short
            )

    async def _delete_old_generation_by_file_unlocked(
        self,
        file_id: str,
        new_hash_short: str,
        target: Optional[DimensionRebuildHandle] = None,
        skip_index_maintenance: bool = False,
    ) -> int:
        """Delete stale file rows while preserving a proven keep generation.

        Caller must hold the VectorStore write lock. Live generation retries
        validate the canonical table with probe_generation_cleanup first.
        """
        file_id_text = str(file_id)
        keep_prefix = f"{file_id_text}_{new_hash_short}_"
        if target is not None:
            table = target.table
            if table is None:
                return 0
        else:
            table = self.table
            if table is None:
                table = await self._open_live_cleanup_table()
                if table is None:
                    return 0

        safe_file_id = _lance_escape(file_id_text)
        safe_prefix = _lance_escape(keep_prefix)
        file_predicate = f"file_id = '{safe_file_id}'"
        keep_predicate = (
            f"{file_predicate} AND id LIKE '{safe_prefix}%'"
        )
        stale_predicate = (
            f"{file_predicate} AND NOT (id LIKE '{safe_prefix}%')"
        )
        try:
            total_count = await table.count_rows(file_predicate)
            keep_count = await table.count_rows(keep_predicate)
        except Exception as e:
            raise StaleGenerationCleanupError(
                f"Failed to count rows before stale cleanup: {e}"
            ) from e
        if total_count == 0:
            return 0
        if keep_count > total_count:
            raise StaleGenerationCleanupError(
                "canonical keep-generation count exceeds the file row count"
            )
        if keep_count == 0:
            raise StaleGenerationCleanupError(
                "cannot remove stale rows without a canonical keep generation"
            )
        stale_count = total_count - keep_count
        if stale_count == 0:
            return 0

        try:
            await table.delete(stale_predicate)
        except Exception as e:
            raise StaleGenerationCleanupError(
                f"Failed to delete stale generation rows: {e}"
            ) from e

        if target is None:
            self._index_mutation_generation += 1
            if not skip_index_maintenance:
                await self._maintain_after_delete_unlocked(stale_count)
        return stale_count

    async def _safe_table_to_pandas(self, table, operation_name: str):
        """Load a LanceDB table into pandas with OOM protection.

        Checks row count first and warns for large tables. For very large
        tables (>500k rows), raises an error instead of risking OOM.
        For tables up to 500k rows, proceeds with the load but logs a
        warning above 100k rows.
        """
        try:
            row_count = await table.count_rows()
        except Exception:
            row_count = -1  # Unknown — proceed cautiously

        if row_count > 500_000:
            raise VectorStoreError(
                f"{operation_name}: table has {row_count} rows. "
                f"Loading into memory would risk OOM. "
                f"Please run this migration with a dedicated script that processes in batches."
            )
        if row_count > 100_000:
            logger.warning(
                "%s: loading %d rows into memory. This may use significant RAM.",
                operation_name,
                row_count,
            )
        elif row_count > 0:
            logger.info(
                "%s: loading %d rows for migration.",
                operation_name,
                row_count,
            )

        return await table.to_pandas()

    async def _count_null_rows(self, table, column: str, operation_name: str) -> int:
        """Count rows whose ``column`` is null WITHOUT a full-table load.

        Real LanceDB answers ``count_rows(filter=...)`` server-side (issue
        #706: the no-op boot path must not materialize the whole table,
        embeddings included, just to count nulls). Test doubles and
        alternative backends may only implement ``count_rows(where=...)`` or
        a naive filter parser — on ``TypeError`` this falls back to the
        guarded pandas probe, which preserves the previous semantics exactly.
        """
        try:
            return await table.count_rows(filter=f"{column} IS NULL")
        except TypeError:
            df = await self._safe_table_to_pandas(table, operation_name)
            return int(df[column].isna().sum())

    async def _restore_default_indices(self, *, migration_name: str) -> None:
        """Recreate FTS (always) and ANN (rows >= threshold) on ``self.table``.

        Mirrors the staging swap's index step: a table recovered from the
        staging copy must not stay index-degraded until the next write or
        search happens to self-heal it (PRR-001, PR #526 review). Raises on
        failure so the caller preserves the staging table for another
        recovery attempt instead of dropping it.
        """
        await self.table.create_index(column="text", config=FTS(), replace=True)
        row_count = await self.table.count_rows()
        if row_count >= VECTOR_INDEX_MIN_ROWS:
            num_sub_vectors = (self._embedding_dim or settings.embedding_dim) // 8
            await self.table.create_index(
                column="embedding",
                config=IvfPq(
                    distance_type=cast(
                        "Literal['l2', 'cosine', 'dot']", settings.vector_metric
                    ),
                    num_partitions=256,
                    num_sub_vectors=num_sub_vectors,
                ),
                replace=True,
            )

    async def _reconcile_table_ids(self, table, label: str) -> set:
        """Read a reconcile-side table's chunk-id set, cheaply when possible.

        Real LanceDB answers an ``id``-column projection server-side; test
        doubles and alternative backends may not implement ``query()`` at all
        (issue #706), so the fallback is the guarded full load. This only runs
        on the recovery path — a boot with no leftover staging table never
        reaches it.
        """
        try:
            df = await table.query().select(["id"]).to_pandas()
        except (AttributeError, TypeError, ValueError):
            df = await self._safe_table_to_pandas(table, label)
        if "id" not in getattr(df, "columns", ()):
            raise VectorStoreError(
                f"{label}: table has no 'id' column; refusing to reconcile a "
                f"generation whose row identity cannot be read."
            )
        return set(df["id"].astype(str))

    @staticmethod
    async def _schema_embedding_dim(table) -> Optional[int]:
        """Read a table's fixed embedding width from its schema (no data load).

        ``AsyncTable.schema`` is a coroutine on real LanceDB, so this must be
        awaited; an un-awaited call would leak a never-awaited coroutine (which
        the repo's session-warning gate fails) and silently read as "no width".
        """
        schema_fn = getattr(table, "schema", None)
        if schema_fn is None:
            return None
        try:
            schema = schema_fn()
            if inspect.isawaitable(schema):
                schema = await schema
            field = schema.field("embedding")
            size = getattr(field.type, "list_size", None)
            return int(size) if size is not None else None
        except (KeyError, TypeError, ValueError, AttributeError):
            return None

    async def _reconcile_generation_matches(
        self, canonical, staging, overlap_ids: set[str], migration_name: str
    ) -> bool:
        """Verify the two tables carry the same VECTOR GENERATION.

        ``id`` and ``text`` equality does not imply embedding equality: chunk ids
        are deterministic, so a stale ``chunks_rebuild`` left over from an
        earlier generation can match on every id and every text cell while
        holding previous-model (or previous-width) vectors — swapping it back
        would serve wrong-generation vectors under a sidecar that already
        records the new one (issue #706, PR review PRR-002).

        Bounded by design: the width check reads only the schema, and the value
        check projects a small deterministic sample of overlapping ids. When
        either side cannot answer (older table, backend without the projection,
        the fakes used in tests) the check reports "no evidence of difference"
        and the id/text comparison stands alone.
        """
        if not overlap_ids:
            return True
        canonical_dim = await self._schema_embedding_dim(canonical)
        staging_dim = await self._schema_embedding_dim(staging)
        if (
            canonical_dim is not None
            and staging_dim is not None
            and canonical_dim != staging_dim
        ):
            return False
        sample = sorted(overlap_ids)[:_RECONCILE_EMBEDDING_SAMPLE]
        for chunk_id in sample:
            canonical_vector = await self._reconcile_sample_embedding(
                canonical, chunk_id, migration_name
            )
            staging_vector = await self._reconcile_sample_embedding(
                staging, chunk_id, migration_name
            )
            if canonical_vector is None or staging_vector is None:
                continue
            if canonical_vector != staging_vector:
                return False
        return True

    async def _reconcile_sample_embedding(self, table, chunk_id: str, label: str):
        """Project one row's embedding vector, or None when unanswerable."""
        try:
            df = await table.query().where(f"id = '{chunk_id}'").select(
                ["embedding"]
            ).to_pandas()
        except (AttributeError, TypeError, ValueError, KeyError):
            return None
        if "embedding" not in getattr(df, "columns", ()) or df.empty:
            return None
        return list(df["embedding"].iloc[0])

    @staticmethod
    def _reconcile_texts_by_id(df) -> dict:
        """Map id → text without the ambiguous-truth crash duplicates cause.

        ``Series.get`` on a duplicate-indexed Series returns a Series, so the
        comparison used to raise ``ValueError`` (issue #706, PR review PRR-006).
        Duplicate ids also mean neither table is a clean generation pair, which
        the caller treats as unverifiable.
        """
        if "text" not in getattr(df, "columns", ()):
            return {}
        ids = df["id"].astype(str)
        if ids.duplicated().any():
            return {}
        return dict(zip(ids, df["text"]))

    async def _reconcile_overlap_content_matches(
        self, canonical, staging, overlap_ids: set[str], migration_name: str
    ) -> bool:
        """Verify overlapping chunk ids carry identical ``text`` on both sides.

        Chunk ids are deterministic (``{file_id}[_scale]_{chunk_index}``), so a
        post-cancel re-ingest collides with the stale staging copy; a subset
        test alone would silently swap stale content back in. A missing
        ``text`` column on either side, or a duplicate id, counts as
        unverifiable → mismatch (conservative: raise rather than silently
        choose a generation). Two null cells on the SAME id are equal content,
        not divergence. Loads both frames only when an overlap actually exists
        (recovery path only).
        """
        if not overlap_ids:
            return True
        canonical_df = await self._safe_table_to_pandas(
            canonical, f"{migration_name} (reconcile canonical check)"
        )
        staging_df = await self._safe_table_to_pandas(
            staging, f"{migration_name} (reconcile staging check)"
        )
        if "text" not in canonical_df.columns or "text" not in staging_df.columns:
            return False
        canonical_texts = self._reconcile_texts_by_id(canonical_df)
        staging_texts = self._reconcile_texts_by_id(staging_df)
        if not canonical_texts or not staging_texts:
            return False
        for chunk_id in overlap_ids:
            c_text = canonical_texts.get(chunk_id)
            s_text = staging_texts.get(chunk_id)
            if chunk_id not in canonical_texts or chunk_id not in staging_texts:
                return False
            # Two nulls are the same content; one null is a real difference.
            c_is_null = c_text is None or (
                isinstance(c_text, float) and c_text != c_text
            )
            s_is_null = s_text is None or (
                isinstance(s_text, float) and s_text != s_text
            )
            if c_is_null and s_is_null:
                continue
            if c_is_null or s_is_null or c_text != s_text:
                return False
        return True

    def _raise_reconcile_divergence(
        self, migration_name: str, reason: str, canonical_rows: int, staging_rows: int
    ) -> None:
        """Fail closed on divergent canonical/staging generations (#706).

        Neither table is modified: the live canonical keeps serving, staging
        stays on disk for manual recovery, and the boot-time caller
        warn-and-continues (fail-soft) while the CRITICAL points the operator
        at both recoverable copies.
        """
        logger.critical(
            "%s: divergent 'chunks' (%d rows) and '%s' (%d rows) generations "
            "detected (%s). NEITHER table was modified — both are preserved "
            "for manual recovery. Resolve the divergence (merge or delete one "
            "side) before restarting.",
            migration_name,
            canonical_rows,
            CHUNKS_STAGING_TABLE,
            staging_rows,
            reason,
        )
        raise VectorStoreError(
            f"{migration_name}: 'chunks' and '{CHUNKS_STAGING_TABLE}' hold "
            f"divergent row sets ({reason}); refusing to silently discard "
            f"either generation."
        )

    def _swap_db_connection(self):
        return sqlite3.connect(str(settings.sqlite_path))

    def _swap_marker_for_this_store(self, marker: dict) -> bool:
        proof = marker.get("owner_proof")
        if not isinstance(proof, dict):
            return True
        expected = str((Path(self.db_path).resolve() / "index_swap.lock"))
        return proof.get("sidecar_path") == expected

    def _read_swap_state(self) -> dict:
        return migration_journal.read_index_swap_state_path(
            settings.sqlite_path, store="vector_store", table_name="chunks"
        )

    def _begin_index_swap(self, claim, *, required_facts, detail) -> int:
        conn = self._swap_db_connection()
        try:
            return migration_journal.begin_index_swap(
                conn, store="vector_store", table_name="chunks", detail=detail,
                required_facts=required_facts, owner_claim=claim,
            )
        finally:
            conn.close()

    def _record_swap_intent(self, swap_id: int, descriptor: dict) -> None:
        conn = self._swap_db_connection()
        try:
            migration_journal.record_index_swap_intent(
                conn, swap_id=swap_id, descriptor=descriptor
            )
        finally:
            conn.close()

    def _end_index_swap(self, swap_id: int, outcome: str) -> None:
        conn = self._swap_db_connection()
        try:
            migration_journal.end_index_swap(conn, swap_id=swap_id, outcome=outcome)
        finally:
            conn.close()

    def _has_index_swap_debt(self, swap_id: int) -> bool:
        state = self._read_swap_state()
        return any(debt["swap_id"] == swap_id for debt in state["debts"])

    def _swap_artifact_references(
        self, table_name: str, *, excluding_swap_id: int | None = None
    ) -> list[dict]:
        state = self._read_swap_state()
        debt_ids = {debt["swap_id"] for debt in state["debts"]}
        return [
            marker for marker in state["markers"]
            if marker["swap_id"] != excluding_swap_id
            and isinstance(marker.get("intent"), dict)
            and marker["intent"].get("stage_table") == table_name
            and (
                marker["active"]
                or marker["swap_id"] in debt_ids
                or (
                    marker.get("old_intact") is not None
                    and (
                        not marker.get("artifact_retired", False)
                        or marker.get("artifact_pending", False)
                    )
                )
            )
        ]

    @staticmethod
    def _canonical_schema_digest(schema: pa.Schema) -> str:
        metadata = dict(schema.metadata or {})
        metadata.pop(_SWAP_ARTIFACT_METADATA_KEY, None)
        payload = {
            "fields": [
                {
                    "name": field.name,
                    "type": str(field.type),
                    "nullable": field.nullable,
                    "metadata": {
                        key.decode("utf-8", errors="replace"): value.decode("utf-8", errors="replace")
                        for key, value in (field.metadata or {}).items()
                        if key != _SWAP_ARTIFACT_METADATA_KEY
                    },
                }
                for field in schema
            ],
            "metadata": {
                key.decode("utf-8", errors="replace"): value.decode("utf-8", errors="replace")
                for key, value in metadata.items()
            },
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _arrow_proof(self, arrow: pa.Table, table_version: int) -> dict:
        digest = hashlib.sha256()
        digest.update(self._canonical_schema_digest(arrow.schema).encode("ascii"))
        # Limit Python row materialization even when Arrow has one large chunk.
        for batch in arrow.to_reader(max_chunksize=32):
            for row in batch.to_pylist():
                encoded = json.dumps(
                    row, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
                digest.update(len(encoded).to_bytes(8, "big"))
                digest.update(encoded)
        return {
            "row_count": arrow.num_rows,
            "schema": base64.b64encode(arrow.schema.serialize().to_pybytes()).decode("ascii"),
            "schema_sha256": self._canonical_schema_digest(arrow.schema),
            "content_sha256": digest.hexdigest(),
            "table_version": table_version,
        }

    async def _table_proof(self, table) -> tuple[dict, pa.Table]:
        arrow = await table.to_arrow()
        table_version = int(await table.version())
        proof = await asyncio.to_thread(self._arrow_proof, arrow, table_version)
        return proof, arrow

    @staticmethod
    async def _swap_artifact_id(table) -> str | None:
        schema = table.schema
        schema = await schema() if callable(schema) else schema
        metadata = (schema.field("id").metadata or {}).get(
            _SWAP_ARTIFACT_METADATA_KEY
        )
        if metadata is None:
            return None
        try:
            value = json.loads(metadata)
        except (TypeError, json.JSONDecodeError):
            return None
        artifact_id = value.get("artifact_id") if isinstance(value, dict) else None
        return artifact_id if isinstance(artifact_id, str) and artifact_id else None

    async def _stamp_swap_artifact(self, table, artifact_id: str) -> None:
        await table.update_field_metadata(
            {
                "path": "id",
                "metadata": {
                    _SWAP_ARTIFACT_METADATA_KEY.decode("ascii"): json.dumps(
                        {"artifact_id": artifact_id}, sort_keys=True,
                        separators=(",", ":"),
                    )
                },
            }
        )

    @staticmethod
    def _validate_preintent_artifact_proof(schema, artifact_id: str, reservation: dict) -> bool:
        # The reservation binds the UUID stamped in the native table metadata.
        # Schema and content proofs are recorded separately before mutation intent.
        return (
            isinstance(schema, pa.Schema)
            and isinstance(artifact_id, str)
            and isinstance(reservation, dict)
            and reservation.get("stage_table") == CHUNKS_STAGING_TABLE
            and reservation.get("artifact_id") == artifact_id
            and reservation.get("schema_sha256")
            == VectorStore._canonical_schema_digest(schema)
        )

    @classmethod
    def _canonical_proofs_match(cls, expected: dict, actual: dict) -> bool:
        proof_keys = {
            "row_count", "schema", "schema_sha256", "content_sha256", "table_version"
        }
        if (
            not isinstance(expected, dict)
            or not isinstance(actual, dict)
            or set(expected) != proof_keys
            or set(actual) != proof_keys
        ):
            return False
        for key in ("row_count", "table_version"):
            if type(expected.get(key)) is not int or type(actual.get(key)) is not int:
                return False
            if expected[key] != actual[key]:
                return False
        for key in ("schema_sha256", "content_sha256"):
            if not isinstance(expected.get(key), str) or expected[key] != actual.get(key):
                return False
        try:
            expected_schema = pa.ipc.read_schema(
                pa.BufferReader(base64.b64decode(expected["schema"], validate=True))
            )
            actual_schema = pa.ipc.read_schema(
                pa.BufferReader(base64.b64decode(actual["schema"], validate=True))
            )
        except Exception:
            return False
        expected_digest = cls._canonical_schema_digest(expected_schema)
        return (
            expected_schema.equals(actual_schema, check_metadata=True)
            and expected["schema_sha256"] == expected_digest
            and actual["schema_sha256"] == expected_digest
        )

    def _preintent_stage_schema(self, schema, artifact_id: str) -> pa.Schema:
        metadata = dict(schema.metadata or {})
        metadata.pop(_SWAP_ARTIFACT_METADATA_KEY, None)
        schema = schema.with_metadata(metadata)
        field = schema.field("id")
        field_metadata = dict(field.metadata or {})
        field_metadata[_SWAP_ARTIFACT_METADATA_KEY] = json.dumps(
            {"artifact_id": artifact_id}, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return schema.set(schema.get_field_index("id"), field.with_metadata(field_metadata))

    async def _reserve_preintent_stage(
        self, claim, swap_id: int, schema: pa.Schema, *, migration_name: str
    ) -> dict:
        artifact_id = uuid.uuid4().hex
        schema = self._preintent_stage_schema(schema, artifact_id)
        schema_payload = base64.b64encode(schema.serialize().to_pybytes()).decode("ascii")
        schema_sha256 = self._canonical_schema_digest(schema)
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            current_state = migration_journal.read_index_swap_state(
                conn, store="vector_store", table_name="chunks"
            )
            if any(
                    marker["swap_id"] != swap_id
                    and (
                        (isinstance(marker.get("intent"), dict)
                         and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE)
                        or isinstance(marker.get("preintent_artifact"), dict)
                    )
                    and not marker.get("artifact_retired", False)

                and (marker["active"] or marker.get("artifact_pending", False))
                for marker in current_state["markers"]
            ):
                raise VectorStoreError(
                    f"{migration_name}: pre-intent schema stage name has another owner"
                )
            marker = next(
                item for item in current_state["markers"]
                if item["swap_id"] == swap_id
            )
            migration_journal.record_index_swap_preintent_artifact(
                conn,
                swap_id=swap_id,
                store_path=self.db_path,
                owner_claim=claim,
                expected_marker=marker,
                artifact_id=artifact_id,
                stage_table=CHUNKS_STAGING_TABLE,
                schema_sha256=schema_sha256,
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        return {
            "artifact_id": artifact_id,
            "stage_table": CHUNKS_STAGING_TABLE,
            "schema": schema_payload,
            "schema_sha256": schema_sha256,
            "schema_object": schema,
        }

    async def _create_reserved_preintent_stage(
        self,
        claim,
        swap_id: int,
        data,
        schema: pa.Schema,
        *,
        migration_name: str,
    ):
        reservation = await self._reserve_preintent_stage(
            claim, swap_id, schema, migration_name=migration_name
        )
        table = await self.db.create_table(
            CHUNKS_STAGING_TABLE,
            data=data,
            schema=reservation["schema_object"],
        )
        artifact_id = await self._swap_artifact_id(table)
        if not self._validate_preintent_artifact_proof(
            await table.schema(), artifact_id, reservation
        ):
            raise VectorStoreError(
                f"{migration_name}: created stage differs from pre-create reservation"
            )
        return table, reservation

    async def _reserve_stage_artifact(
        self, claim, stage, *, stage_name: str, migration_name: str
    ) -> None:
        references = self._swap_artifact_references(stage_name)
        blocking = [
            marker for marker in references
            if not marker.get("old_intact")
            or not isinstance(marker.get("intent"), dict)
            or not marker["intent"].get("artifact_id")
        ]
        if blocking:
            raise VectorStoreError(
                f"{migration_name}: stage is owned by an unsettled index swap"
            )
        await self._retire_old_intact_stage_references(
            claim,
            stage_name=stage_name,
            stage=stage,
            migration_name=migration_name,
        )
    async def _stage_descriptor(self, stage, *, stage_name: str, mutation_kind: str, identity=None) -> dict:
        artifact_id = await self._swap_artifact_id(stage)
        if artifact_id is None:
            artifact_id = uuid.uuid4().hex
            await self._stamp_swap_artifact(stage, artifact_id)
        proof, arrow = await self._table_proof(stage)
        prior_identity = {}
        store_identity = {}
        prior_canonical = None
        prior_generation = None
        generation_known = False
        conn = self._swap_db_connection()
        try:
            try:
                prior_identity = dict(conn.execute(
                    "SELECT key, value FROM settings_kv WHERE key LIKE 'embedding_%'"
                ).fetchall())
                store_identity = dict(prior_identity)
                generation_row = conn.execute(
                    "SELECT id FROM migration_journal "
                    "WHERE migration_name = 'index_generation:vector_store:chunks' "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
                prior_generation = None if generation_row is None else int(generation_row[0])
                generation_known = True
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).casefold():
                    raise
                if "migration_journal" in str(exc).casefold():
                    generation_known = True
        finally:
            conn.close()
        names = await _list_table_names(self.db)
        if "chunks" in names:
            canonical = await self.db.open_table("chunks")
            prior_canonical, _ = await self._table_proof(canonical)
        return {
            "version": 1,
            "artifact_id": artifact_id,
            "stage_table": stage_name,
            "stage_version": proof["table_version"],
            "row_count": proof["row_count"],
            "schema": proof["schema"],
            "schema_sha256": proof["schema_sha256"],
            "content_sha256": proof["content_sha256"],
            "mutation_kind": mutation_kind,
            "identity": identity,
            "preintent_schema_sha256": self._canonical_schema_digest(arrow.schema),
            "store_identity": store_identity,
            "prior_identity": prior_identity,
            "prior_generation": prior_generation if generation_known else "unknown",
            "prior_canonical": prior_canonical,
        }

    async def _validate_stage_descriptor(self, table, descriptor: dict) -> pa.Table | None:
        arrow = None
        valid = False
        proof = {}
        schema_matches = False
        try:
            stage_version = int(descriptor["stage_version"])
            await table.checkout(stage_version)
            proof, arrow = await self._table_proof(table)
            schema = pa.ipc.read_schema(pa.BufferReader(base64.b64decode(descriptor["schema"])))
            schema_matches = arrow.schema.equals(schema, check_metadata=True)
            valid = (
                proof["table_version"] == stage_version
                and proof["row_count"] == descriptor["row_count"]
                and proof["content_sha256"] == descriptor["content_sha256"]
                and schema_matches
            )
            if not valid:
                logger.warning(
                    "Pinned staging proof mismatch: rows=%s/%s content=%s/%s schema=%s",
                    proof["row_count"], descriptor["row_count"],
                    proof.get("content_sha256"), descriptor.get("content_sha256"),
                    schema_matches,
                )
        except Exception as exc:
            logger.warning("Could not prove pinned staging version: %s", exc)
        try:
            await table.checkout_latest()
        except Exception as exc:
            logger.warning("Could not restore staging table version after proof: %s", exc)
            return None
        return arrow if valid else None

    def _finalize_index_swap(
        self, *, swap_id: int, detail: str, table_proof: dict, claim, identity=None
    ) -> int | None:
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                generation = publish_index_generation(
                    store="vector_store", table_name="chunks", detail=detail, conn=conn
                )
            except Exception as exc:
                conn.rollback()
                conn.execute("BEGIN IMMEDIATE")
                migration_journal.end_index_swap_transactional(
                    conn, swap_id=swap_id, outcome="failed"
                )
                conn.commit()
                logger.warning(
                    "%s: index-generation publication failed after replacement; "
                    "retaining swap debt and recovery artifact: %s",
                    detail,
                    exc,
                )
                return None

            migration_journal.record_index_swap_fact(
                conn, swap_id=swap_id, fact="table", value=table_proof, commit=False
            )
            migration_journal.record_index_swap_fact(
                conn, swap_id=swap_id, fact="generation", value=generation, commit=False
            )
            if identity is not None:
                migration_journal.record_index_swap_fact(
                    conn, swap_id=swap_id, fact="identity", value=identity, commit=False
                )
            state = migration_journal.read_index_swap_state(
                conn, store="vector_store", table_name="chunks"
            )
            markers = {marker["swap_id"]: marker for marker in state["markers"]}
            debts = {debt["swap_id"]: debt for debt in state["debts"]}
            for old_id, debt in debts.items():
                if old_id == swap_id or not self._swap_marker_for_this_store(markers[old_id]):
                    continue
                predecessor = markers[old_id]
                if predecessor["active"]:
                    if predecessor["owner_proof"] is not None:
                        valid = migration_journal.validate_stale_index_swap_owner(
                            conn, swap_id=old_id, store_path=self.db_path,
                            owner_claim=claim,
                            expected_marker=predecessor,
                            preflight_token=self._swap_preflight[old_id],
                        )
                    else:
                        valid = migration_journal.validate_stale_replacement_successor(
                            conn, swap_id=old_id, store_path=self.db_path,
                            owner_claim=claim,
                            expected_marker=predecessor,
                            preflight_token=self._swap_preflight[old_id],
                        )
                    if not valid:
                        raise VectorStoreError("predecessor swap ownership is not proven")
                elif predecessor["owner_proof"] is not None:
                    if not migration_journal.validate_terminal_index_swap_owner(
                        conn,
                        swap_id=old_id,
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=predecessor,
                        expected_facts=set(debt["facts"]),
                    ):
                        raise VectorStoreError("terminal predecessor proof is not exact")
                elif (
                    predecessor["stage"] != "replacement_started"
                    or "identity" in predecessor["required_facts"]
                    or "identity" in debt["facts"]
                ):
                    raise VectorStoreError("bare terminal debt cannot be cleared by a newer swap")
                facts_to_settle = (
                    ("table", "generation")
                    if identity is not None or "identity" not in predecessor["required_facts"]
                    else ()
                )
                for fact in facts_to_settle:
                    if fact in debt["facts"]:
                        migration_journal.settle_index_swap_fact(
                            conn, swap_id=old_id, fact=fact, store="vector_store",
                            table_name="chunks",
                            evidence=f"validated successor generation {generation}: {fact}",
                            commit=False,
                        )
                updated = migration_journal.read_index_swap_state(
                    conn, store="vector_store", table_name="chunks"
                )
                remains = any(item["swap_id"] == old_id for item in updated["debts"])
                if predecessor["active"] and not remains:
                    migration_journal.end_index_swap_transactional(
                        conn, swap_id=old_id, outcome="recovered"
                    )
            migration_journal.end_index_swap_transactional(
                conn, swap_id=swap_id, outcome="succeeded"
            )
            conn.commit()
            return generation
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _read_embedding_identity_binding(self) -> dict:
        conn = self._swap_db_connection()
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_kv'"
            ).fetchone()
            if exists is None:
                return {}
            return dict(conn.execute(
                "SELECT key, value FROM settings_kv WHERE key LIKE 'embedding_%'"
            ).fetchall())
        finally:
            conn.close()

    def _read_published_generation(self) -> int | None:
        conn = self._swap_db_connection()
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='migration_journal'"
            ).fetchone()
            if exists is None:
                return None
            row = conn.execute(
                "SELECT id FROM migration_journal "
                "WHERE migration_name = 'index_generation:vector_store:chunks' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return None if row is None else int(row[0])
        finally:
            conn.close()

    def _validate_managed_repair_owner(
        self, conn, *, marker: dict, claim, preflight_token: str | None
    ) -> tuple[bool, dict | None]:
        if claim.store_path != Path(self.db_path).resolve() or not migration_journal._lock_is_held(
            claim.file_descriptor
        ):
            return False, None
        state = migration_journal.read_index_swap_state(
            conn, store="vector_store", table_name="chunks"
        )
        current = next(
            (item for item in state["markers"] if item["swap_id"] == marker["swap_id"]),
            None,
        )
        debt = next(
            (item for item in state["debts"] if item["swap_id"] == marker["swap_id"]),
            None,
        )
        if current != marker or debt is None:
            return False, debt
        if marker["active"]:
            valid = preflight_token is not None and migration_journal.validate_stale_index_swap_owner(
                conn,
                swap_id=marker["swap_id"],
                store_path=self.db_path,
                owner_claim=claim,
                expected_marker=marker,
                preflight_token=preflight_token,
            )
        else:
            valid = migration_journal.validate_terminal_index_swap_owner(
                conn,
                swap_id=marker["swap_id"],
                store_path=self.db_path,
                owner_claim=claim,
                expected_marker=marker,
                expected_facts=set(debt["facts"]),
            )
        return valid, debt

    def _validate_pending_old_intact_artifact(
        self,
        conn,
        *,
        claim,
        marker: dict,
        allowed_retiring_ids: set[int] | None = None,
    ) -> bool:
        if (
            claim.store_path != Path(self.db_path).resolve()
            or not migration_journal._lock_is_held(claim.file_descriptor)
        ):
            return False
        state = migration_journal.read_index_swap_state(
            conn, store="vector_store", table_name="chunks"
        )
        current = next(
            (item for item in state["markers"] if item["swap_id"] == marker["swap_id"]),
            None,
        )
        if (
            current != marker
            or not marker.get("artifact_pending", False)
            or marker.get("artifact_retired", False)
            or marker["active"]
            or marker.get("debt")
        ):
            return False
        evidence = marker["old_intact"]
        identity = self._embedding_identity_from_connection(conn)
        generation = self._published_generation_from_connection(conn)
        if identity != evidence["identity"] or generation != evidence["generation"]:
            return False
        stage_name = marker["intent"]["stage_table"]
        allowed = allowed_retiring_ids or set()
        debt_ids = {item["swap_id"] for item in state["debts"]}
        return not any(
            item["swap_id"] != marker["swap_id"]
            and item["swap_id"] not in allowed
            and isinstance(item.get("intent"), dict)
            and item["intent"].get("stage_table") == stage_name
            and (
                item["active"]
                or item["swap_id"] in debt_ids
                or (
                    item.get("old_intact") is not None
                    and not item.get("artifact_retired", False)
                )
            )
            for item in state["markers"]
        )

    async def _validate_pending_old_intact_native(
        self, claim, marker: dict, stage, *, migration_name: str
    ) -> bool:
        connection = self._swap_db_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if not self._validate_pending_old_intact_artifact(
                connection, claim=claim, marker=marker
            ):
                connection.rollback()
                return False
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        descriptor = marker["intent"]
        if await self._swap_artifact_id(stage) != descriptor.get("artifact_id"):
            return False
        proof = await self._validate_stage_descriptor(stage, descriptor)
        return proof is not None

    @staticmethod
    def _embedding_identity_from_connection(conn) -> dict:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_kv'"
        ).fetchone()
        if exists is None:
            return {}
        return dict(conn.execute(
            "SELECT key, value FROM settings_kv WHERE key LIKE 'embedding_%'"
        ).fetchall())

    @staticmethod
    def _published_generation_from_connection(conn) -> int | None:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='migration_journal'"
        ).fetchone()
        if exists is None:
            return None
        row = conn.execute(
            "SELECT id FROM migration_journal "
            "WHERE migration_name = 'index_generation:vector_store:chunks' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return None if row is None else int(row[0])

    def _validate_old_intact_cleanup_state(
        self, conn, *, claim, marker: dict
    ) -> bool:
        if (
            claim.store_path != Path(self.db_path).resolve()
            or not migration_journal._lock_is_held(claim.file_descriptor)
        ):
            return False
        state = migration_journal.read_index_swap_state(
            conn, store="vector_store", table_name="chunks"
        )
        current = next(
            (item for item in state["markers"] if item["swap_id"] == marker["swap_id"]),
            None,
        )
        if (
            current != marker
            or not self._validate_old_intact_artifact_reference(marker)
            or marker.get("artifact_pending", False)
            or any(item["swap_id"] == marker["swap_id"] for item in state["debts"])
        ):
            return False
        stage_name = marker["intent"]["stage_table"]
        debt_ids = {item["swap_id"] for item in state["debts"]}
        if any(
            item["swap_id"] != marker["swap_id"]
            and isinstance(item.get("intent"), dict)
            and item["intent"].get("stage_table") == stage_name
            and (item["active"] or item["swap_id"] in debt_ids)
            for item in state["markers"]
        ):
            return False
        evidence = marker["old_intact"]
        descriptor = marker["intent"]
        if evidence != {
            "canonical_proof": descriptor.get("prior_canonical"),
            "identity": descriptor.get("prior_identity"),
            "generation": descriptor.get("prior_generation"),
        }:
            return False
        identity_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_kv'"
        ).fetchone()
        identity = (
            dict(conn.execute(
                "SELECT key, value FROM settings_kv WHERE key LIKE 'embedding_%'"
            ).fetchall())
            if identity_table is not None
            else {}
        )
        if identity != evidence["identity"]:
            return False
        latest = conn.execute(
            "SELECT id FROM migration_journal"
            " WHERE migration_name = 'index_generation:vector_store:chunks'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        generation = None if latest is None else int(latest[0])
        return generation == evidence["generation"]

    def _validate_old_intact_artifact_reference(
        self, marker: dict
    ) -> bool:
        if (
            not self._swap_marker_for_this_store(marker)
            or marker.get("artifact_retired", False)
            or marker.get("old_intact") is None
            or not isinstance(marker.get("intent"), dict)
            or marker["intent"].get("artifact_id") is None
            or marker["intent"].get("stage_table") not in {
                CHUNKS_STAGING_TABLE, DIMENSION_REBUILD_TABLE
            }
            or marker["active"]
            or marker.get("debt")
            or marker.get("artifact_pending", False)
        ):
            return False
        evidence = marker["old_intact"]
        descriptor = marker["intent"]
        return evidence == {
            "canonical_proof": descriptor.get("prior_canonical"),
            "identity": descriptor.get("prior_identity"),
            "generation": descriptor.get("prior_generation"),
        }

    async def _complete_old_intact_artifact_retirement(
        self, claim, marker: dict, *, migration_name: str
    ) -> None:
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            migration_journal.complete_old_intact_artifact_retirement(
                conn,
                swap_id=marker["swap_id"],
                store_path=self.db_path,
                owner_claim=claim,
                expected_marker=marker,
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    async def _retire_old_intact_stage_references_obsolete(
        self, claim, *, stage_name: str, stage=None, migration_name: str
    ) -> None:
        state = self._read_swap_state()
        references = [
            marker for marker in state["markers"]
            if self._swap_marker_for_this_store(marker)
            and marker.get("old_intact") is not None
            and isinstance(marker.get("intent"), dict)
            and marker["intent"].get("stage_table") == stage_name
            and not marker.get("artifact_retired", False)
        ]
        if not references:
            return
        if stage is not None and len(references) > 1:
            artifact_ids = {
                intent.get("artifact_id")
                for item in references
                if isinstance((intent := item.get("intent")), dict)
            }
            if len(artifact_ids) > 1:
                raise VectorStoreError(
                    f"{migration_name}: stacked old-intact references describe different artifacts"
                )
            artifact_id = await self._swap_artifact_id(stage)
            stage_schema = stage.schema
            if callable(stage_schema):
                stage_schema = await stage_schema()
            stage_proof, _ = await self._table_proof(stage)
            for reference in references:
                descriptor = reference["intent"]
                if (
                    descriptor.get("artifact_id") != artifact_id
                    or await self._validate_stage_descriptor(stage, descriptor) is None
                ):
                    raise VectorStoreError(
                        f"{migration_name}: stacked old-intact artifact identity differs"
                    )
                if (
                    stage_proof["schema_sha256"]
                    != reference["old_intact"]["canonical_proof"]["schema_sha256"]
                    and descriptor.get("mutation_kind") == "dimension"
                ):
                    # Dimension stages are expected to differ from the old canonical
                    # vector width; their own pinned descriptor is validated above.
                    pass
            names = await _list_table_names(self.db)
            if "chunks" not in names:
                raise VectorStoreError(f"{migration_name}: old-intact canonical table is missing")
            canonical = await self.db.open_table("chunks")
            canonical_proof, _ = await self._table_proof(canonical)
            for reference in references:
                evidence = reference["old_intact"]
                if not self._canonical_proofs_match(
                    evidence.get("canonical_proof"), canonical_proof
                ):
                    raise VectorStoreError(
                        f"{migration_name}: stacked old-intact canonical proof changed"
                    )
        retirement_ids = tuple(item["swap_id"] for item in references)
        ordered_references = sorted(
            references,
            key=lambda item: (item.get("artifact_pending", False), item["swap_id"]),
            reverse=True,
        )
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for reference in ordered_references:
                current = next(
                    item for item in migration_journal.read_index_swap_state(
                        conn, store="vector_store", table_name="chunks"
                    )["markers"]
                    if item["swap_id"] == reference["swap_id"]
                )
                if current.get("artifact_retired", False):
                    continue
                if current.get("artifact_pending", False):
                    valid = self._validate_pending_old_intact_artifact(
                        conn, claim=claim, marker=current
                    )
                else:
                    valid = self._validate_old_intact_cleanup_state(
                        conn, claim=claim, marker=current
                    )
                if not valid:
                    raise VectorStoreError(
                        f"{migration_name}: stacked old-intact retirement proof changed"
                    )
                if not current.get("artifact_pending", False):
                    migration_journal.retire_old_intact_artifact(
                        conn,
                        swap_id=current["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=current,
                        expected_retiring_ids=retirement_ids,
                    )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        if stage is not None:
            await self.db.drop_table(stage_name)
        for reference in references:
            latest = next(
                item for item in self._read_swap_state()["markers"]
                if item["swap_id"] == reference["swap_id"]
            )
            if latest.get("artifact_pending", False):
                conn = self._swap_db_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if not self._validate_pending_old_intact_artifact(
                        conn, claim=claim, marker=latest
                    ):
                        raise VectorStoreError(
                            f"{migration_name}: stacked retirement completion proof changed"
                        )
                    migration_journal.complete_old_intact_artifact_retirement(
                        conn,
                        swap_id=latest["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=latest,
                    )
                    conn.commit()
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                finally:
                    conn.close()

    async def _retire_old_intact_stage_references(
        self, claim, *, stage_name: str, stage, migration_name: str
    ) -> None:
        state = self._read_swap_state()
        references = [
            marker for marker in state["markers"]
            if marker.get("old_intact") is not None
            and isinstance(marker.get("intent"), dict)
            and marker["intent"].get("stage_table") == stage_name
            and not marker.get("artifact_retired", False)
            and self._swap_marker_for_this_store(marker)
        ]
        if not references:
            return
        artifact_id = await self._swap_artifact_id(stage)
        canonical_names = await _list_table_names(self.db)
        if "chunks" not in canonical_names:
            raise VectorStoreError(f"{migration_name}: old-intact canonical table is missing")
        canonical = await self.db.open_table("chunks")
        canonical_proof, _ = await self._table_proof(canonical)
        artifact_ids = set()
        for item in references:
            intent = item.get("intent")
            if isinstance(intent, dict):
                artifact_ids.add(intent.get("artifact_id"))
            reservation = item.get("preintent_artifact")
            if isinstance(reservation, dict):
                artifact_ids.add(reservation.get("artifact_id"))
        if len(artifact_ids) != 1:
            raise VectorStoreError(
                f"{migration_name}: stacked old-intact references describe different artifacts"
            )
        retirement_ids = {item["swap_id"] for item in references}
        ordered_references = sorted(
            references,
            key=lambda item: (item.get("artifact_pending", False), item["swap_id"]),
            reverse=True,
        )
        for reference in ordered_references:
            descriptor = reference["intent"]
            if (
                descriptor.get("artifact_id") != artifact_id
                or await self._validate_stage_descriptor(stage, descriptor) is None
                or not self._canonical_proofs_match(
                    reference["old_intact"].get("canonical_proof"), canonical_proof
                )
                or self._read_embedding_identity_binding()
                != reference["old_intact"].get("identity")
                or self._read_published_generation()
                != reference["old_intact"].get("generation")
            ):
                raise VectorStoreError(
                    f"{migration_name}: stacked old-intact artifact proof differs"
                )
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for reference in ordered_references:
                current = next(
                    item for item in migration_journal.read_index_swap_state(
                        conn, store="vector_store", table_name="chunks"
                    )["markers"]
                    if item["swap_id"] == reference["swap_id"]
                )
                expected_current = dict(reference)
                expected_current["artifact_pending"] = current["artifact_pending"]
                expected_current["artifact_retired"] = current["artifact_retired"]
                if current != expected_current:
                    raise VectorStoreError(
                        f"{migration_name}: stacked old-intact marker changed"
                    )
                if current.get("artifact_pending", False):
                    if not self._validate_pending_old_intact_artifact(
                        conn,
                        claim=claim,
                        marker=current,
                        allowed_retiring_ids=set(retirement_ids),
                    ):
                        raise VectorStoreError(
                            f"{migration_name}: pending stacked retirement proof changed"
                        )
                else:
                    if not self._validate_old_intact_cleanup_state(
                        conn, claim=claim, marker=current
                    ):
                        raise VectorStoreError(
                            f"{migration_name}: stacked retirement proof changed"
                        )
                    migration_journal.retire_old_intact_artifact(
                        conn,
                        swap_id=current["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=current,
                        expected_retiring_ids=tuple(
                            item["swap_id"] for item in references
                        ),
                    )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        await self.db.drop_table(stage_name)
        for reference in references:
            latest = next(
                item for item in self._read_swap_state()["markers"]
                if item["swap_id"] == reference["swap_id"]
            )
            if not latest.get("artifact_pending", False):
                continue
            conn = self._swap_db_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not self._validate_pending_old_intact_artifact(
                    conn,
                    claim=claim,
                    marker=latest,
                    allowed_retiring_ids=set(retirement_ids),
                ):
                    raise VectorStoreError(
                        f"{migration_name}: stacked retirement completion proof changed"
                    )
                migration_journal.complete_old_intact_artifact_retirement(
                    conn,
                    swap_id=latest["swap_id"],
                    store_path=self.db_path,
                    owner_claim=claim,
                    expected_marker=latest,
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    async def _cleanup_old_intact_artifact(
        self, claim, marker: dict, *, migration_name: str
    ) -> bool:
        descriptor = marker.get("intent")
        if not isinstance(descriptor, dict):
            raise VectorStoreError(f"{migration_name}: old-intact marker has no descriptor")
        stage_name = descriptor.get("stage_table")
        table_names = await _list_table_names(self.db)
        if stage_name not in table_names:
            if marker.get("artifact_pending", False):
                conn = self._swap_db_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if not self._validate_pending_old_intact_artifact(
                        conn, claim=claim, marker=marker
                    ):
                        raise VectorStoreError(
                            f"{migration_name}: pending old-intact cleanup proof changed"
                        )
                    migration_journal.complete_old_intact_artifact_retirement(
                        conn,
                        swap_id=marker["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=marker,
                    )
                    conn.commit()
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                finally:
                    conn.close()
            elif marker.get("artifact_retired", False):
                return True
            else:
                conn = self._swap_db_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if not self._validate_old_intact_cleanup_state(
                        conn, claim=claim, marker=marker
                    ):
                        raise VectorStoreError(
                            f"{migration_name}: old-intact absent-artifact proof changed"
                        )
                    migration_journal.retire_old_intact_artifact(
                        conn,
                        swap_id=marker["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=marker,
                    )
                    conn.commit()
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                finally:
                    conn.close()
                retired_marker = next(
                    item for item in self._read_swap_state()["markers"]
                    if item["swap_id"] == marker["swap_id"]
                )
                await self._complete_old_intact_artifact_retirement(
                    claim, retired_marker, migration_name=migration_name
                )
            return True
        stage = await self.db.open_table(stage_name)
        actual_artifact_id = await self._swap_artifact_id(stage)
        if marker.get("artifact_pending", False) and actual_artifact_id == descriptor.get("artifact_id"):
            if not await self._validate_pending_old_intact_native(
                claim, marker, stage, migration_name=migration_name
            ):
                raise VectorStoreError(
                    f"{migration_name}: pending old-intact cleanup proof changed"
                )
        stage_schema = stage.schema
        if callable(stage_schema):
            stage_schema = await stage_schema()
        actual_stage_proof, _stage_arrow = await self._table_proof(stage)
        if marker.get("artifact_pending", False) and actual_artifact_id != descriptor.get("artifact_id"):
            state = self._read_swap_state()
            debt_ids = {item["swap_id"] for item in state["debts"]}
            newer_owner = any(
                item["swap_id"] > marker["swap_id"]
                and item["owner_proof"] is not None
                and item["active"]
                and self._swap_marker_for_this_store(item)
                and (
                    item.get("intent") is None
                    or (
                        isinstance(item.get("intent"), dict)
                        and item["intent"].get("stage_table") == stage_name
                        and item["intent"].get("artifact_id") == actual_artifact_id
                    )
                )
                for item in state["markers"]
                if item["active"] or item["swap_id"] in debt_ids
            )
            if not newer_owner:
                raise VectorStoreError(
                    f"{migration_name}: pending old-intact artifact identity differs"
                )
            newer_markers = [
                item for item in state["markers"]
                if item["swap_id"] > marker["swap_id"]
                and item["owner_proof"] is not None
                and item["active"]
                and self._swap_marker_for_this_store(item)
                and item.get("intent") is None
                and isinstance(item.get("preintent_artifact"), dict)
                and item["preintent_artifact"].get("artifact_id")
                == actual_artifact_id
            ]
            if not any(
                self._validate_preintent_artifact_proof(
                    stage_schema, actual_artifact_id, item["preintent_artifact"]
                )
                and actual_stage_proof["schema_sha256"]
                == item["preintent_artifact"]["schema_sha256"]
                for item in newer_markers
            ):
                raise VectorStoreError(
                    f"{migration_name}: newer pre-intent artifact proof does not match native stage"
                )
            await self._complete_old_intact_artifact_retirement(
                claim, marker, migration_name=migration_name
            )
            return False
        if actual_artifact_id != descriptor.get("artifact_id"):
            if marker.get("artifact_retired", False):
                state = self._read_swap_state()
                debt_ids = {item["swap_id"] for item in state["debts"]}
                newer_owners = [
                    item for item in state["markers"]
                    if item["swap_id"] > marker["swap_id"]
                    and item.get("owner_proof") is not None
                    and item["active"]
                    and self._swap_marker_for_this_store(item)
                    and (
                        (isinstance(item.get("intent"), dict)
                         and item["intent"].get("stage_table") == stage_name
                         and item["intent"].get("artifact_id") == actual_artifact_id)
                        or (isinstance(item.get("preintent_artifact"), dict)
                            and item["preintent_artifact"].get("stage_table") == stage_name
                            and item["preintent_artifact"].get("artifact_id") == actual_artifact_id)
                    )
                    for item in state["markers"]
                    if item["active"] or item["swap_id"] in debt_ids
                ]
                if newer_owners:
                    return False
                raise VectorStoreError(
                    f"{migration_name}: retired old-intact staging name was reused unexpectedly"
                )
            if marker.get("artifact_pending", False):
                raise VectorStoreError(
                    f"{migration_name}: pending old-intact artifact identity differs"
                )
            state = self._read_swap_state()
            debt_ids = {item["swap_id"] for item in state["debts"]}
            newer_owner = any(
                item["swap_id"] > marker["swap_id"]
                and self._swap_marker_for_this_store(item)
                and item["owner_proof"] is not None
                and item["active"]
                and (
                    item.get("intent") is None
                    or (
                        isinstance(item.get("intent"), dict)
                        and item["intent"].get("stage_table") == stage_name
                        and item["intent"].get("artifact_id") == actual_artifact_id
                    )
                )
                and (item["active"] or item["swap_id"] in debt_ids)
                for item in state["markers"]
            )
            if newer_owner:
                if marker.get("artifact_pending", False):
                    conn = self._swap_db_connection()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        if not self._validate_pending_old_intact_artifact(
                            conn, claim=claim, marker=marker
                        ):
                            raise VectorStoreError(
                                f"{migration_name}: pending retirement owner changed"
                            )
                        migration_journal.complete_old_intact_artifact_retirement(
                            conn,
                            swap_id=marker["swap_id"],
                            store_path=self.db_path,
                            owner_claim=claim,
                            expected_marker=marker,
                        )
                        conn.commit()
                    except BaseException:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                    finally:
                        conn.close()
                    return False
                if marker.get("artifact_pending", False):
                    raise VectorStoreError(
                        f"{migration_name}: pending old-intact artifact must validate its exact instance before completion"
                    )
                else:
                    conn = self._swap_db_connection()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        if not self._validate_old_intact_cleanup_state(
                            conn, claim=claim, marker=marker
                        ):
                            raise VectorStoreError(
                                f"{migration_name}: old-intact cleanup proof changed"
                            )
                        migration_journal.retire_old_intact_artifact(
                            conn,
                            swap_id=marker["swap_id"],
                            store_path=self.db_path,
                            owner_claim=claim,
                            expected_marker=marker,
                        )
                        conn.commit()
                    except BaseException:
                        if conn.in_transaction:
                            conn.rollback()
                        raise
                    finally:
                        conn.close()
                    retired_marker = next(
                        item for item in self._read_swap_state()["markers"]
                        if item["swap_id"] == marker["swap_id"]
                    )
                    await self._complete_old_intact_artifact_retirement(
                        claim, retired_marker, migration_name=migration_name
                    )
                return True
            raise VectorStoreError(
                f"{migration_name}: old-intact staging artifact identity differs"
            )
        if await self._validate_stage_descriptor(stage, descriptor) is None:
            raise VectorStoreError(
                f"{migration_name}: old-intact staging artifact failed validation"
            )
        canonical_names = await _list_table_names(self.db)
        if "chunks" not in canonical_names:
            raise VectorStoreError(
                f"{migration_name}: old-intact canonical table is missing"
            )
        canonical = await self.db.open_table("chunks")
        canonical_proof, _ = await self._table_proof(canonical)
        evidence = marker["old_intact"]
        if (
            not self._canonical_proofs_match(evidence.get("canonical_proof"), canonical_proof)
            or self._read_embedding_identity_binding() != evidence.get("identity")
            or self._read_published_generation() != evidence.get("generation")
        ):
            raise VectorStoreError(
                f"{migration_name}: old-intact canonical binding changed"
            )
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if marker.get("artifact_pending", False):
                if not self._validate_pending_old_intact_artifact(
                    conn, claim=claim, marker=marker
                ):
                    raise VectorStoreError(
                        f"{migration_name}: pending old-intact cleanup proof changed"
                    )
            else:
                if not self._validate_old_intact_cleanup_state(
                    conn, claim=claim, marker=marker
                ):
                    raise VectorStoreError(
                        f"{migration_name}: old-intact cleanup proof changed or artifact is referenced"
                    )
                migration_journal.retire_old_intact_artifact(
                    conn,
                    swap_id=marker["swap_id"],
                    store_path=self.db_path,
                    owner_claim=claim,
                    expected_marker=marker,
                )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        retired_marker = next(
            item for item in self._read_swap_state()["markers"]
            if item["swap_id"] == marker["swap_id"]
        )
        await self.db.drop_table(stage_name)
        for pending_marker in self._read_swap_state()["markers"]:
            if (
                pending_marker.get("artifact_pending", False)
                and isinstance(pending_marker.get("intent"), dict)
                and pending_marker["intent"].get("stage_table") == stage_name
                and pending_marker.get("old_intact") is not None
                and self._swap_marker_for_this_store(pending_marker)
            ):
                pending_conn = self._swap_db_connection()
                try:
                    pending_conn.execute("BEGIN IMMEDIATE")
                    if not self._validate_pending_old_intact_artifact(
                        pending_conn, claim=claim, marker=pending_marker
                    ):
                        raise VectorStoreError(
                            f"{migration_name}: stacked pending retirement proof changed"
                        )
                    migration_journal.complete_old_intact_artifact_retirement(
                        pending_conn,
                        swap_id=pending_marker["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=pending_marker,
                    )
                    pending_conn.commit()
                except BaseException:
                    if pending_conn.in_transaction:
                        pending_conn.rollback()
                    raise
                finally:
                    pending_conn.close()
        return True

    async def _repair_managed_swap(
        self, claim, marker: dict, *, migration_name: str, preflight_token: str | None
    ) -> None:
        descriptor = marker.get("intent")
        if not isinstance(descriptor, dict):
            raise VectorStoreError(f"{migration_name}: managed swap has no descriptor")
        stage_name = descriptor.get("stage_table")
        if stage_name not in await _list_table_names(self.db):
            raise VectorStoreError(f"{migration_name}: retained swap artifact is missing")
        stage = await self.db.open_table(stage_name)
        if await self._swap_artifact_id(stage) != descriptor.get("artifact_id"):
            raise VectorStoreError(f"{migration_name}: retained artifact identity differs")
        pinned_arrow = await self._validate_stage_descriptor(stage, descriptor)
        if pinned_arrow is None:
            raise VectorStoreError(f"{migration_name}: retained swap artifact failed validation")
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN")
            valid, debt = self._validate_managed_repair_owner(
                conn,
                marker=marker,
                claim=claim,
                preflight_token=preflight_token,
            )
            if not valid:
                reason = (
                    "owner proof changed"
                    if marker["owner_proof"] is not None
                    else "owner proof is missing"
                )
                raise VectorStoreError(f"{migration_name}: retained swap {reason}")
            conn.rollback()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        has_canonical = "chunks" in await _list_table_names(self.db)
        if has_canonical:
            canonical = await self.db.open_table("chunks")
            canonical_proof, _ = await self._table_proof(canonical)
            current_identity = self._read_embedding_identity_binding()
            current_generation = self._read_published_generation()
            old_intact = (
                descriptor.get("mutation_kind") in {"schema", "dimension"}
                and descriptor.get("prior_generation") != "unknown"
                and self._canonical_proofs_match(
                    descriptor.get("prior_canonical"), canonical_proof
                )
                and descriptor.get("prior_identity") == current_identity
                and descriptor.get("prior_generation") == current_generation
            )
            if old_intact:
                conn = self._swap_db_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    valid, debt = self._validate_managed_repair_owner(
                        conn,
                        marker=marker,
                        claim=claim,
                        preflight_token=preflight_token,
                    )
                    if not valid:
                        raise VectorStoreError(f"{migration_name}: old-intact owner proof changed")
                    migration_journal.resolve_index_swap_old_intact(
                        conn,
                        swap_id=marker["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=marker,
                        descriptor=descriptor,
                        evidence={
                            "canonical_proof": descriptor["prior_canonical"],
                            "identity": current_identity,
                            "generation": current_generation,
                        },
                    )
                    conn.commit()
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                finally:
                    conn.close()
                marker = next(
                    item for item in self._read_swap_state()["markers"]
                    if item["swap_id"] == marker["swap_id"]
                )
                await self._cleanup_old_intact_artifact(
                    claim, marker, migration_name=migration_name
                )
                return

        # Prepare replacement data before rechecking ownership and dropping chunks.
        frame = await asyncio.to_thread(pinned_arrow.to_pandas)
        if has_canonical:
            conn = self._swap_db_connection()
            try:
                conn.execute("BEGIN")
                valid, _debt = self._validate_managed_repair_owner(
                    conn,
                    marker=marker,
                    claim=claim,
                    preflight_token=preflight_token,
                )
                if not valid:
                    raise VectorStoreError(f"{migration_name}: final pre-drop owner proof changed")
                conn.rollback()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()
            await self.db.drop_table("chunks")
        schema = pa.ipc.read_schema(pa.BufferReader(base64.b64decode(descriptor["schema"])))
        self.table = await self.db.create_table("chunks", data=frame, schema=schema)
        if await self.table.count_rows() != descriptor["row_count"]:
            raise VectorStoreError(f"{migration_name}: recovered row count differs")
        await self._restore_default_indices(migration_name=migration_name)
        proof, _ = await self._table_proof(self.table)
        if proof["content_sha256"] != descriptor["content_sha256"]:
            raise VectorStoreError(f"{migration_name}: recovered content differs")
        identity = descriptor.get("identity")
        identity_persisted = isinstance(identity, dict)
        if identity_persisted:
            try:
                await self.record_embedding_metadata(
                    identity["dim"], model_id=identity["model_id"],
                    prefix_hash=identity["prefix_hash"], raise_on_error=True,
                )
            except sqlite3.Error as exc:
                logger.critical(
                    "%s: recovered embedding identity could not be persisted; "
                    "retaining debt and artifact: %s",
                    migration_name,
                    exc,
                )
                return
        conn = self._swap_db_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            valid, debt = self._validate_managed_repair_owner(
                conn,
                marker=marker,
                claim=claim,
                preflight_token=preflight_token,
            )
            if not valid:
                raise VectorStoreError(f"{migration_name}: final retained owner proof changed")
            generation = migration_journal.publish_index_generation(
                conn, store="vector_store", table_name="chunks",
                detail=f"{migration_name}: retained swap recovery", commit=False,
            )
            valid, debt = self._validate_managed_repair_owner(
                conn,
                marker=marker,
                claim=claim,
                preflight_token=preflight_token,
            )
            if not valid:
                raise VectorStoreError(f"{migration_name}: final settlement owner proof changed")
            for fact in ("table", "generation"):
                if fact in debt["facts"]:
                    migration_journal.settle_index_swap_fact(
                        conn, swap_id=marker["swap_id"], fact=fact,
                        store="vector_store", table_name="chunks",
                        evidence=f"retained artifact validated at generation {generation}:{fact}",
                        commit=False,
                    )
            if identity_persisted and "identity" in debt["facts"]:
                migration_journal.settle_index_swap_fact(
                    conn, swap_id=marker["swap_id"], fact="identity",
                    store="vector_store", table_name="chunks",
                    evidence=f"retained identity persisted at generation {generation}",
                    commit=False,
                )
            updated = migration_journal.read_index_swap_state(
                conn, store="vector_store", table_name="chunks"
            )
            if marker["active"] and not any(
                item["swap_id"] == marker["swap_id"] for item in updated["debts"]
            ):
                migration_journal.end_index_swap_transactional(
                    conn, swap_id=marker["swap_id"], outcome="recovered"
                )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()
        await self.db.drop_table(stage_name)

    async def _reconcile_dimension_rebuild_state(self, *, migration_name: str) -> None:
        """Recover a managed dimension artifact before dimension-table reclaim."""
        if self.db is None:
            return
        state = self._read_swap_state()
        old_intact = [
            marker for marker in state["markers"]
            if marker.get("old_intact") is not None
            and marker.get("artifact_pending", False)
            and isinstance(marker.get("intent"), dict)
            and self._swap_marker_for_this_store(marker)
            and marker["intent"].get("stage_table") == DIMENSION_REBUILD_TABLE
        ]
        candidates = [
            marker for marker in state["markers"]
            if isinstance(marker.get("intent"), dict)
            and self._swap_marker_for_this_store(marker)
            and marker["intent"].get("stage_table") == DIMENSION_REBUILD_TABLE
            and not marker.get("old_intact")
            and any(debt["swap_id"] == marker["swap_id"] and debt["facts"] for debt in state["debts"])
        ]
        if not candidates and not old_intact:
            settled_old = [
                marker for marker in state["markers"]
                if marker.get("old_intact") is not None
                and not marker.get("artifact_retired", False)
                and isinstance(marker.get("intent"), dict)
                and marker["intent"].get("stage_table") == DIMENSION_REBUILD_TABLE
                and self._swap_marker_for_this_store(marker)
            ]
            if not settled_old:
                return
            with migration_journal.index_swap_owner_claim(
                self.db_path, timeout=0
            ) as claim:
                for marker in settled_old:
                    await self._cleanup_old_intact_artifact(
                        claim, marker, migration_name=migration_name
                    )
            return

        if not candidates:
            with migration_journal.index_swap_owner_claim(
                self.db_path, timeout=0
            ) as claim:
                for marker in old_intact:
                    await self._cleanup_old_intact_artifact(
                        claim, marker, migration_name=migration_name
                    )
            return
        active = [marker for marker in candidates if marker["active"]]
        conn = self._swap_db_connection()
        try:
            tokens = {
                marker["swap_id"]: migration_journal.index_swap_preflight_token(
                    conn, swap_id=marker["swap_id"]
                )
                for marker in active
            }
        finally:
            conn.close()
        with migration_journal.index_swap_owner_claim(self.db_path, timeout=0) as claim:
            for marker in active:
                conn = self._swap_db_connection()
                try:
                    if not migration_journal.validate_stale_index_swap_owner(
                        conn,
                        swap_id=marker["swap_id"],
                        store_path=self.db_path,
                        owner_claim=claim,
                        expected_marker=marker,
                        preflight_token=tokens[marker["swap_id"]],
                    ):
                        raise VectorStoreError(
                            f"{migration_name}: dimension swap owner cannot be recovered safely"
                        )
                finally:
                    conn.close()
            cleaned_old = False
            for marker in old_intact:
                cleaned = await self._cleanup_old_intact_artifact(
                    claim, marker, migration_name=migration_name
                )
                cleaned_old = cleaned_old or cleaned
                if not cleaned:
                    newest_candidate = max(
                        candidates, key=lambda item: item["swap_id"]
                    )
                    if newest_candidate["swap_id"] < marker["swap_id"]:
                        return
            if cleaned_old:
                return
            await self._repair_managed_swap(
                claim,
                candidates[-1],
                migration_name=migration_name,
                preflight_token=tokens.get(candidates[-1]["swap_id"]),
            )
            for old_marker in self._read_swap_state()["markers"]:
                if (
                    old_marker.get("artifact_pending", False)
                    and isinstance(old_marker.get("intent"), dict)
                    and old_marker["intent"].get("stage_table") == DIMENSION_REBUILD_TABLE
                    and old_marker["old_intact"] is not None
                ):
                    await self._complete_old_intact_artifact_retirement(
                        claim, old_marker, migration_name=migration_name
                    )


    async def _recover_legacy_chunks_from_staging(
        self, staging, staging_df, *, migration_name: str, canonical_exists: bool
    ) -> None:
        """Journal legacy recovery and retain ownership through async completion."""
        owner = asyncio.create_task(
            self._recover_legacy_chunks_from_staging_owned(
                staging,
                staging_df,
                migration_name=migration_name,
                canonical_exists=canonical_exists,
            )
        )
        try:
            await asyncio.shield(owner)
        except asyncio.CancelledError:
            try:
                await owner
            finally:
                raise

    async def _recover_legacy_chunks_from_staging_owned(
        self, staging, staging_df, *, migration_name: str, canonical_exists: bool
    ) -> None:
        """Journal a data-bearing legacy recovery before replacing canonical."""
        claim = self._active_swap_claim or migration_journal.index_swap_owner_claim(
            self.db_path, timeout=0
        )
        owns_claim = claim is not self._active_swap_claim
        self._active_swap_claim = claim
        swap_id = None
        self._swap_preflight = {}
        try:
            conn = self._swap_db_connection()
            try:
                for marker in self._read_swap_state()["markers"]:
                    if marker["active"]:
                        self._swap_preflight[marker["swap_id"]] = (
                            migration_journal.index_swap_preflight_token(
                                conn, swap_id=marker["swap_id"]
                            )
                        )
                swap_id = migration_journal.begin_index_swap(
                    conn,
                    store="vector_store",
                    table_name="chunks",
                    detail=f"{migration_name}: legacy staging recovery",
                    required_facts=("table", "generation"),
                    owner_claim=claim,
                )
                self._active_swap_claim = claim
                self._dimension_swap_id = swap_id

            finally:
                conn.close()
            descriptor = await self._stage_descriptor(
                staging,
                stage_name=CHUNKS_STAGING_TABLE,
                mutation_kind="schema",
            )
            self._record_swap_intent(swap_id, descriptor)
            conn = self._swap_db_connection()
            try:
                migration_journal.mark_index_swap_replacement_started(
                    conn, swap_id=swap_id
                )
            finally:
                conn.close()
            if canonical_exists:
                await self.db.drop_table("chunks")
            self.table = await self.db.create_table("chunks", data=staging_df)
            recovered_rows = await self.table.count_rows()
            if recovered_rows != len(staging_df):
                raise VectorStoreError(
                    f"{migration_name}: canonical 'chunks' rebuild from "
                    f"'{CHUNKS_STAGING_TABLE}' failed row parity "
                    f"({len(staging_df)} -> {recovered_rows})."
                )
            await self._restore_default_indices(migration_name=migration_name)
            proof, _ = await self._table_proof(self.table)
            generation = self._finalize_index_swap(
                swap_id=swap_id,
                detail=f"{migration_name}: legacy staging recovery validated",
                table_proof=proof,
                claim=claim,
            )
            if generation is None or self._has_index_swap_debt(swap_id):
                return
            await self.db.drop_table(CHUNKS_STAGING_TABLE)
        except BaseException:
            if swap_id is not None:
                try:
                    self._end_index_swap(swap_id, "failed")
                except Exception:
                    logger.warning(
                        "%s: failed to end legacy recovery marker", migration_name,
                        exc_info=True,
                    )
            raise
        finally:
            self._swap_preflight = None
            if owns_claim:
                self._active_swap_claim = None
                claim.release()

    async def _reconcile_chunks_rebuild_state(self, *, migration_name: str) -> None:
        """Recovery-first reconciliation of a crashed ``chunks`` table swap.

        A prior failed run of any ``migrate_add_*`` rewrite may have left the
        staging table (``chunks_rebuild``) on disk. Re-entry NEVER assumes a
        clean state; every migration calls this before probing the canonical
        table (issue #512 VECTOR-001b):

        - staging absent → nothing to do;
        - canonical present, staging empty or a subset of canonical (ids and
          overlap content) → drop the stale staging table;
        - canonical present, canonical a subset of staging (ids and overlap
          content) → the staging copy is authoritative: rebuild canonical
          from it, validate row parity, then drop staging;
        - any other combination (divergent generations — the state a
          cancelled swap plus post-boot ingestion leaves) → log CRITICAL and
          RAISE without touching either table (issue #706): a row-count
          majority must never silently choose which generation survives;
        - canonical absent → the staging table holds the last durable copy of
          the data: rebuild the canonical table from its data, validate row
          parity, then drop staging.

        Any failure logs CRITICAL naming the recoverable table and raises —
        this helper never reports success on failure.
        """
        if self.db is None:
            return
        swap_state = self._read_swap_state()
        active_markers = [marker for marker in swap_state["markers"] if marker["active"]]
        old_intact_markers = [
            marker for marker in swap_state["markers"]
            if marker.get("old_intact") is not None
            and not marker.get("artifact_retired", False)
            and isinstance(marker.get("intent"), dict)
            and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE
            and self._swap_marker_for_this_store(marker)
        ]
        managed = [
            marker
            for marker in swap_state["markers"]
            if isinstance(marker.get("intent"), dict)
            and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE
            and (
                any(
                    debt["swap_id"] == marker["swap_id"]
                    for debt in swap_state["debts"]
                )
                or (
                    marker.get("old_intact") is not None
                    and not marker.get("artifact_retired", False)
                )
            )
            and marker["owner_proof"] is not None
            and self._swap_marker_for_this_store(marker)
        ]
        if active_markers or swap_state["debts"] or old_intact_markers:
            conn = self._swap_db_connection()
            try:
                preflight = {
                    marker["swap_id"]: migration_journal.index_swap_preflight_token(
                        conn, swap_id=marker["swap_id"]
                    )
                    for marker in active_markers
                }
            finally:
                conn.close()
            with migration_journal.index_swap_owner_claim(self.db_path, timeout=0) as claim:
                for marker in active_markers:
                    conn = self._swap_db_connection()
                    try:
                        if marker["owner_proof"] is not None:
                            valid = migration_journal.validate_stale_index_swap_owner(
                                conn, swap_id=marker["swap_id"], store_path=self.db_path,
                                owner_claim=claim, expected_marker=marker,
                                preflight_token=preflight[marker["swap_id"]],
                            )
                        elif marker["stage"] == "replacement_started":
                            valid = migration_journal.validate_stale_replacement_successor(
                                conn, swap_id=marker["swap_id"], store_path=self.db_path,
                                owner_claim=claim, expected_marker=marker,
                                preflight_token=preflight[marker["swap_id"]],
                            )
                        else:
                            valid = migration_journal.close_stale_index_swap(
                                conn, swap_id=marker["swap_id"], store_path=self.db_path,
                                expected_marker=marker,
                                preflight_token=preflight[marker["swap_id"]],
                                owner_claim=claim,
                            )
                    finally:
                        conn.close()
                    if not valid:
                        raise VectorStoreError(
                            f"{migration_name}: active index swap cannot be safely recovered."
                        )
                pre_intent_schema_markers = [
                    marker for marker in active_markers
                    if marker["owner_proof"] is not None
                    and marker["stage"] == "swap_started"
                    and marker.get("intent") is None
                    and isinstance(marker.get("preintent_artifact"), dict)
                    and self._swap_marker_for_this_store(marker)
                ]
                unreserved_pre_intent_markers = [
                    marker for marker in active_markers
                    if marker["owner_proof"] is not None
                    and marker["stage"] == "swap_started"
                    and marker.get("intent") is None
                    and marker.get("preintent_artifact") is None
                    and self._swap_marker_for_this_store(marker)
                ]
                if unreserved_pre_intent_markers and CHUNKS_STAGING_TABLE in await _list_table_names(self.db):
                    raise VectorStoreError(
                        f"{migration_name}: pre-intent stage identity is not durably proven"
                    )
                pre_intent_schema_markers.extend(unreserved_pre_intent_markers)
                if pre_intent_schema_markers:
                    if len(pre_intent_schema_markers) > 1:
                        raise VectorStoreError(
                            f"{migration_name}: stacked pre-intent schema references require independent recovery"
                        )
                    current_names = await _list_table_names(self.db)
                    if CHUNKS_STAGING_TABLE in current_names:
                        current_state = self._read_swap_state()
                        debt_ids = {item["swap_id"] for item in current_state["debts"]}
                        reservations = [
                            marker.get("preintent_artifact")
                            for marker in pre_intent_schema_markers
                            if isinstance(marker.get("preintent_artifact"), dict)
                        ]
                        stage = await self.db.open_table(CHUNKS_STAGING_TABLE)
                        stage_schema = stage.schema
                        if callable(stage_schema):
                            stage_schema = await stage_schema()
                        stage_artifact_id = await self._swap_artifact_id(stage)
                        stage_proof, _stage_arrow = await self._table_proof(stage)
                        exact_owner = any(
                            self._validate_preintent_artifact_proof(
                                stage_schema, stage_artifact_id, reservation
                            )
                            and stage_proof["schema_sha256"]
                            == reservation["schema_sha256"]
                            for reservation in reservations
                        )
                        has_other_reference = any(
                            marker["swap_id"] not in {
                                item["swap_id"] for item in pre_intent_schema_markers
                            }
                            and (
                                (isinstance(marker.get("intent"), dict)
                                 and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE
                                 and (marker["active"] or marker["swap_id"] in debt_ids))
                                or (marker.get("artifact_pending", False)
                                    and isinstance(marker.get("intent"), dict)
                                    and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE)
                            )
                            for marker in current_state["markers"]
                        )
                        if not exact_owner:
                            raise VectorStoreError(
                                f"{migration_name}: pre-intent stage identity is not durably proven"
                            )
                        if has_other_reference:
                            raise VectorStoreError(
                                f"{migration_name}: pre-intent staging has another durable owner"
                            )
                        await self.db.drop_table(CHUNKS_STAGING_TABLE)
                        for pending_marker in current_state["markers"]:
                            if (
                                pending_marker.get("artifact_pending", False)
                                and isinstance(pending_marker.get("intent"), dict)
                                and pending_marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE
                                and pending_marker.get("old_intact") is not None
                                and self._swap_marker_for_this_store(pending_marker)
                            ):
                                await self._complete_old_intact_artifact_retirement(
                                    claim,
                                    pending_marker,
                                    migration_name=migration_name,
                                )
                    for marker in pre_intent_schema_markers:
                        conn = self._swap_db_connection()
                        try:
                            closed = migration_journal.close_stale_index_swap(
                                conn,
                                swap_id=marker["swap_id"],
                                store_path=self.db_path,
                                expected_marker=marker,
                                preflight_token=preflight[marker["swap_id"]],
                                owner_claim=claim,
                            )
                        finally:
                            conn.close()
                        if not closed:
                            raise VectorStoreError(
                                f"{migration_name}: pre-intent schema marker changed during cleanup"
                            )
                    for marker in self._read_swap_state()["markers"]:
                        if (
                            marker.get("artifact_pending", False)
                            and isinstance(marker.get("intent"), dict)
                            and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE
                            and marker.get("old_intact") is not None
                        ):
                            await self._complete_old_intact_artifact_retirement(
                                claim, marker, migration_name=migration_name
                            )
                    return
                still_protects_table = False
                if old_intact_markers:
                    for marker in old_intact_markers:
                        cleaned = await self._cleanup_old_intact_artifact(
                            claim, marker, migration_name=migration_name
                        )
                        still_protects_table = still_protects_table or not cleaned
                refreshed = {
                    item["swap_id"]: item
                    for item in self._read_swap_state()["markers"]
                }
                managed = [
                    refreshed.get(marker["swap_id"], marker)
                    for marker in managed
                ]
                managed = [
                    marker for marker in managed
                    if (
                        not marker.get("artifact_pending", False)
                        and not marker.get("artifact_retired", False)
                        and not self._validate_old_intact_artifact_reference(marker)
                    )
                ]
                if still_protects_table:
                    return
                if managed:
                    managed_marker = managed[-1]
                    await self._repair_managed_swap(
                        claim,
                        managed_marker,
                        migration_name=migration_name,
                        preflight_token=preflight.get(managed_marker["swap_id"]),
                    )
                    for marker in self._read_swap_state()["markers"]:
                        if (
                            marker.get("artifact_pending", False)
                            and isinstance(marker.get("intent"), dict)
                            and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE
                            and marker.get("old_intact") is not None
                        ):
                            await self._complete_old_intact_artifact_retirement(
                                claim, marker, migration_name=migration_name
                            )
                    return


                if any(
                    marker["stage"] == "replacement_started"
                    for marker in active_markers
                ):
                    return
            if any(
                marker["stage"] == "replacement_started"
                and marker.get("intent") is None
                and any(debt["swap_id"] == marker["swap_id"] for debt in swap_state["debts"])
                for marker in swap_state["markers"]
                if self._swap_marker_for_this_store(marker)
            ):
                return
        table_names = await _list_table_names(self.db)
        if CHUNKS_STAGING_TABLE not in table_names:
            return
        if any(
            marker.get("artifact_pending", False)
            and isinstance(marker.get("intent"), dict)
            and marker["intent"].get("stage_table") == CHUNKS_STAGING_TABLE
            and marker.get("old_intact") is not None
            for marker in self._read_swap_state()["markers"]
        ):
            raise VectorStoreError(
                f"{migration_name}: pending old-intact artifact is awaiting retirement"
            )

        if "chunks" not in table_names:
            swap_state = self._read_swap_state()
            bare_replacement_debt = any(
                marker["stage"] == "replacement_started"
                and marker.get("intent") is None
                and "identity" not in marker["required_facts"]
                and any(
                    debt["swap_id"] == marker["swap_id"]
                    and set(debt["facts"]) <= {"table", "generation"}
                    for debt in swap_state["debts"]
                )
                and self._swap_marker_for_this_store(marker)
                for marker in swap_state["markers"]
            )
            if bare_replacement_debt:
                return

        if "chunks" in table_names:
            canonical = await self.db.open_table("chunks")
            staging = await self.db.open_table(CHUNKS_STAGING_TABLE)
            canonical_rows = await canonical.count_rows()
            staging_rows = await staging.count_rows()
            canonical_ids = await self._reconcile_table_ids(
                canonical, f"{migration_name} (reconcile canonical ids)"
            )
            staging_ids = await self._reconcile_table_ids(
                staging, f"{migration_name} (reconcile staging ids)"
            )
            overlap = canonical_ids & staging_ids
            # The subset checks run DROP-STAGING FIRST: when both tables hold
            # the same ids (the routine crash window between the swap's final
            # create and its staging drop) canonical is already complete, and
            # base resolved that state with a single cheap drop. Rebuilding
            # there cost a full-table load plus a destructive drop+recreate of
            # a healthy live table (#706, PR review PRR-001). The rebuild leg
            # therefore requires a STRICT subset.
            if staging_ids <= canonical_ids and await self._reconcile_overlap_content_matches(
                canonical, staging, overlap, migration_name
            ) and await self._reconcile_generation_matches(
                canonical, staging, overlap, migration_name
            ):
                # Staging holds nothing canonical lacks — a stale leftover
                # from a completed swap (the swap validates the final create
                # BEFORE deleting staging, so a surviving canonical table is
                # complete).
                await self.db.drop_table(CHUNKS_STAGING_TABLE)
                logger.info(
                    "%s: dropped stale staging table '%s' (canonical 'chunks' "
                    "holds every staging row: %d rows vs staging %d)",
                    migration_name,
                    CHUNKS_STAGING_TABLE,
                    canonical_rows,
                    staging_rows,
                )
                return
            if (
                canonical_ids < staging_ids
                and await self._reconcile_overlap_content_matches(
                    canonical, staging, overlap, migration_name
                )
                # The generation gate applies to BOTH dispositions: rebuilding
                # from a staging copy staged under a different embedding
                # model/dimension would replace new-generation vectors with
                # previous-generation ones (#706, final-critic finding — the
                # drop leg alone left this half-open).
                and await self._reconcile_generation_matches(
                    canonical, staging, overlap, migration_name
                )
            ):
                # Canonical incomplete (a STRICT subset of staging) — the
                # staging copy is authoritative; rebuild from it.
                staging_df = await self._safe_table_to_pandas(
                    staging, f"{migration_name} (staging recovery)"
                )
                # Recovery runs during startup. Keep the retained artifact
                # until the replacement and its durable marker facts are settled.
                await self._recover_legacy_chunks_from_staging(
                    staging,
                    staging_df,
                    migration_name=migration_name,
                    canonical_exists=True,
                )
                logger.warning(
                    "%s: restored incomplete 'chunks' from staging table '%s'",
                    migration_name,
                    CHUNKS_STAGING_TABLE,
                )
                return
            self._raise_reconcile_divergence(
                migration_name,
                "row sets or content/generation differ",
                canonical_rows,
                staging_rows,
            )

        # Canonical absent: the staging table is the only durable copy.
        staging = await self.db.open_table(CHUNKS_STAGING_TABLE)
        staging_df = await self._safe_table_to_pandas(
            staging, f"{migration_name} (staging recovery)"
        )
        # Rebind outside _write_lock — see the sibling recovery path above.
        await self._recover_legacy_chunks_from_staging(
            staging,
            staging_df,
            migration_name=migration_name,
            canonical_exists=False,
        )
        recovered_rows = await self.table.count_rows()
        logger.warning(
            "%s: recovered canonical 'chunks' (%d rows) from staging table '%s'",
            migration_name,
            recovered_rows,
            CHUNKS_STAGING_TABLE,
        )

    async def _swap_chunks_table(self, df, *, migration_name: str) -> None:
        """Non-destructive rewrite of the ``chunks`` table (issue #512 VECTOR-001b).

        State machine — every entry begins with reconciliation, never assumes
        an already-migrated or clean state:

        (a) recovery-first: reconcile any leftover ``chunks_rebuild`` from a
            prior failed run (see ``_reconcile_chunks_rebuild_state``);
        (b) write the replacement to the staging table ``chunks_rebuild``
            FIRST — BEFORE any drop — and validate its row count equals
            ``len(df)`` (this is the load-bearing non-destructive invariant);
        (c) validated swap: drop ``chunks`` → create ``chunks`` from the same
            in-memory df → validate row parity → restore the FTS (always) and
            ANN (≥ VECTOR_INDEX_MIN_ROWS) indices → drop staging → publish the
            new index generation to the recovery journal;
        (d) any failure at any point logs CRITICAL naming the recoverable
            table — the original before the drop, or the staging table after
            it — and RAISES. Failures are never reported as success-as-zero.

        API surface is strictly the db-level ``table_names / open_table /
        drop_table / create_table(schema=|data=)`` and table-level
        ``schema / count_rows / to_pandas`` calls (via
        ``_safe_table_to_pandas``): no rename_table, which the recovery
        contract does not provide.
        """
        if self.db is None:
            raise VectorStoreConnectionError("Database connection is not available.")

        # (a) recovery-first.
        await self._reconcile_chunks_rebuild_state(migration_name=migration_name)

        # The writer claim spans staging creation, canonical replacement, and terminal journal handling.
        claim = migration_journal.index_swap_owner_claim(self.db_path, timeout=0)
        try:
            swap_id = self._begin_index_swap(
                claim, required_facts=("table", "generation"), detail=migration_name
            )
        except BaseException:
            claim.release()
            raise
        try:
            self._swap_preflight = {}
            conn = self._swap_db_connection()
            try:
                for marker in self._read_swap_state()["markers"]:
                    if marker["active"]:
                        self._swap_preflight[marker["swap_id"]] = migration_journal.index_swap_preflight_token(
                            conn, swap_id=marker["swap_id"]
                        )
            finally:
                conn.close()
            owner = asyncio.create_task(
                self._swap_chunks_table_owned(
                    df, migration_name=migration_name, swap_id=swap_id, claim=claim
                )
            )
        except BaseException:
            self._swap_preflight = None
            try:
                self._end_index_swap(swap_id, "failed")
            except BaseException:
                logger.warning(
                    "%s: failed to end swap marker after preflight error",
                    migration_name,
                    exc_info=True,
                )
            finally:
                try:
                    claim.release()
                except BaseException:
                    logger.warning(
                        "%s: failed to release writer claim after preflight error",
                        migration_name,
                        exc_info=True,
                    )
            raise
        try:
            await asyncio.shield(owner)
        except asyncio.CancelledError:
            try:
                await owner
            finally:
                raise

    async def _swap_chunks_table_owned(self, df, *, migration_name: str, swap_id: int, claim) -> None:
        """Run data-bearing mutation in a shielded owner task through END."""
        try:
            await self._swap_chunks_table_body(df, migration_name=migration_name, swap_id=swap_id, claim=claim)
        except BaseException:
            try:
                self._end_index_swap(swap_id, "failed")
            except Exception:
                logger.warning("%s: failed to end swap marker after error", migration_name, exc_info=True)
            raise
        finally:
            self._swap_preflight = None
            claim.release()

    async def _swap_chunks_table_body(self, df, *, migration_name: str, swap_id: int, claim) -> None:
        # (b) staging FIRST — before any drop.
        try:
            existing = await _list_table_names(self.db)
            if CHUNKS_STAGING_TABLE in existing:
                references = self._swap_artifact_references(
                    CHUNKS_STAGING_TABLE, excluding_swap_id=swap_id
                )
                blocking = [
                    marker for marker in references
                    if not marker.get("old_intact")
                    or not isinstance(marker.get("intent"), dict)
                    or not marker["intent"].get("artifact_id")
                ]
                if blocking:
                    raise VectorStoreError("refusing to reclaim referenced swap debt artifact")
                await self._reserve_stage_artifact(
                    claim, await self.db.open_table(CHUNKS_STAGING_TABLE),
                    stage_name=CHUNKS_STAGING_TABLE, migration_name=migration_name,
                )
                await self.db.drop_table(CHUNKS_STAGING_TABLE)
            base_schema = pa.Schema.from_pandas(df)
            staging, reservation = await self._create_reserved_preintent_stage(
                claim,
                swap_id,
                df,
                base_schema,
                migration_name=migration_name,
            )
            staging_rows = await staging.count_rows()
            if staging_rows != len(df):
                raise VectorStoreError(
                    f"{migration_name}: staging table row count {staging_rows} "
                    f"!= expected {len(df)} — aborting before any drop."
                )
            descriptor = await self._stage_descriptor(
                staging,
                stage_name=CHUNKS_STAGING_TABLE,
                mutation_kind="schema",
            )
            if (
                descriptor["artifact_id"] != reservation["artifact_id"]
                or descriptor["preintent_schema_sha256"]
                != reservation["schema_sha256"]
            ):
                raise VectorStoreError(
                    f"{migration_name}: created stage differs from pre-create reservation"
                )
            descriptor["preintent_schema_sha256"] = reservation["schema_sha256"]
            self._record_swap_intent(swap_id, descriptor)
            conn = self._swap_db_connection()
            try:
                migration_journal.mark_index_swap_replacement_started(
                    conn, swap_id=swap_id
                )
            finally:
                conn.close()
        except Exception as exc:
            logger.critical(
                "%s: staging table '%s' create/validate failed BEFORE any "
                "drop — the original 'chunks' table is intact (%s).",
                migration_name,
                CHUNKS_STAGING_TABLE,
                exc,
            )
            raise

        # (c) validated swap. From here on, a failure leaves the replacement
        # data durably recoverable in the staging table.
        try:
            await self.db.drop_table("chunks")
            # Rebind outside _write_lock: swaps run during lifespan startup
            # before the app serves requests (see the recovery paths above).
            self.table = await self.db.create_table("chunks", data=df)
            final_rows = await self.table.count_rows()
            if final_rows != len(df):
                raise VectorStoreError(
                    f"{migration_name}: final 'chunks' row count {final_rows} "
                    f"!= expected {len(df)}."
                )
            await self.table.create_index(column="text", config=FTS(), replace=True)
            num_sub_vectors = (self._embedding_dim or settings.embedding_dim) // 8
            if final_rows >= VECTOR_INDEX_MIN_ROWS:
                await self.table.create_index(
                    column="embedding",
                    config=IvfPq(
                        distance_type=cast(
                            "Literal['l2', 'cosine', 'dot']", settings.vector_metric
                        ),
                        num_partitions=256,
                        num_sub_vectors=num_sub_vectors,
                    ),
                    replace=True,
                )
                self._last_index_build_row_count = final_rows
                self._last_index_build_generation = self._index_mutation_generation
            proof, _ = await self._table_proof(self.table)
            generation = self._finalize_index_swap(
                swap_id=swap_id,
                detail=f"{migration_name}: chunks replacement validated",
                table_proof=proof,
                claim=claim,
            )
            if generation is None:
                return

        except Exception as exc:

            logger.critical(
                "%s: 'chunks' swap failed after the original table was dropped "
                "(%s). The replacement data is durably preserved in the "
                "recoverable staging table '%s' — re-running the migration "
                "restores 'chunks' from it.",
                migration_name,
                exc,
                CHUNKS_STAGING_TABLE,
            )
            raise

        await self.db.drop_table(CHUNKS_STAGING_TABLE)

    async def get_live_embedding_dim(self) -> Optional[int]:
        """Public read of the live ``chunks`` table's embedding dimension.

        Returns None when no live table exists. Used by the reindex job (and
        the ingest path) to decide whether a re-embed requires a
        dimension-migrating rebuild (issue #513 W13 / RC-8).
        """
        if self.db is None:
            await self.connect()
        if self.db is None:
            return None
        if self.table is None:
            try:
                table_names = await _list_table_names(self.db)
            except (OSError, RuntimeError, ValueError):
                return None
            if "chunks" not in table_names:
                return None
            try:
                self.table = await self.db.open_table("chunks")
            except (OSError, RuntimeError, ValueError):
                return None
        return await self._get_expected_embedding_dim()

    async def _live_dim_equals(self, new_dim: int) -> bool:
        """Default convergence check for a waited rebuild begin (#706)."""
        live_dim = await self.get_live_embedding_dim()
        return live_dim is not None and int(live_dim) == int(new_dim)

    async def begin_dimension_rebuild(
        self,
        new_dim: int,
        *,
        converged: Optional[Any] = None,
        staged_metadata: Optional[dict] = None,
    ) -> Optional[DimensionRebuildHandle]:
        """Open a dimension-migrating rebuild of the ``chunks`` table (W13).

        Creates a temp table (``chunks_dim_rebuild``) with the FULL canonical
        schema at ``new_dim``. While the handle is open, callers route vector
        writes through ``target=handle``; the live table is untouched. A stale
        temp table from a previously aborted/crashed run is dropped first — it
        was never committed, so the live table remains the only authority.

        Admission (issue #706): the admission slot is claimed atomically under
        ``_rebuild_admission`` before any await. SAME-TASK re-entry raises
        (the #696 guard — a second begin from the same task would destroy the
        first job's temp table mid-build). CROSS-TASK contention WAITS for the
        open rebuild to reach its terminal state (commit or abort, including
        the commit-time metadata write) and then re-checks convergence:

        - ``converged`` — optional async callable run ONLY after actually
          blocking; returns True when the live index has already converged to
          what this caller wanted (default: live dimension equals ``new_dim``).
          While it runs, the admission condition's lock is held: the callback
          must not acquire the store's write lock nor call begin/commit/abort.
          True → this method returns ``None`` and the caller proceeds WITHOUT
          a rebuild (bare writes against the already-migrated live table).
        - ``staged_metadata`` — optional embedding-identity snapshot the
          caller captured at job start; commit persists it to the settings_kv
          sidecar as part of the swap.

        Single-process serialization (same per-process scope as the readiness
        flip); multi-worker/lease-mode overlap remains a documented limitation.
        A caller that neither commits nor aborts (a leaked handle) strands
        cross-task waiters until process exit — the production reindex flow
        aborts on every BaseException path.

        Raises VectorStoreConnectionError when the connection or table
        creation fails (the admission slot is released on any failure).
        """
        waited = False
        async with self._rebuild_admission:
            while self._rebuild_slot_open:
                if asyncio.current_task() is self._rebuild_owner_task:
                    raise VectorStoreError(
                        "a dimension rebuild is already in progress on this "
                        "vector store; wait for it to commit or abort before "
                        "opening another (a second rebuild would destroy the "
                        "first one's staged table)"
                    )
                waited = True
                await self._rebuild_admission.wait()
            if waited:
                conv = converged or (lambda: self._live_dim_equals(new_dim))
                if await conv():
                    logger.info(
                        "Dimension rebuild admission: live index already "
                        "converged to dim=%d after waiting for the previous "
                        "rebuild; proceeding WITHOUT a new rebuild",
                        new_dim,
                    )
                    return None
            # Claim BEFORE releasing the condition's lock: a concurrent begin
            # can never observe a slot-free state mid-claim.
            self._rebuild_slot_open = True
            self._rebuild_owner_task = asyncio.current_task()
        try:
            async with self._acquire_write_lock():
                if self.db is None:
                    await self.connect()
                if self.db is None:
                    raise VectorStoreConnectionError(
                        "Database connection is not available."
                    )
                try:
                    await self._reconcile_chunks_rebuild_state(
                        migration_name="dimension rebuild entry"
                    )
                    await self._reconcile_dimension_rebuild_state(
                        migration_name="dimension rebuild entry"
                    )
                    claim = migration_journal.index_swap_owner_claim(
                        self.db_path, timeout=0
                    )
                    self._active_swap_claim = claim
                    try:
                        table_names = await _list_table_names(self.db)
                        if DIMENSION_REBUILD_TABLE not in table_names:
                            swap_state = self._read_swap_state()
                            active_dimensions = [
                                marker for marker in swap_state["markers"]
                                if marker["active"]
                                and isinstance(marker.get("intent"), dict)
                                and marker["intent"].get("stage_table") == DIMENSION_REBUILD_TABLE
                            ]
                            if active_dimensions:
                                raise VectorStoreError(
                                    "refusing to replace dimension staging owned by an active swap"
                                )
                        if DIMENSION_REBUILD_TABLE in table_names:
                            references = self._swap_artifact_references(
                                DIMENSION_REBUILD_TABLE
                            )
                            blocking = [
                                marker for marker in references
                                if not marker.get("old_intact")
                                or not isinstance(marker.get("intent"), dict)
                                or not marker["intent"].get("artifact_id")
                            ]
                            if blocking:
                                raise VectorStoreError(
                                    "refusing to reclaim dimension staging referenced by swap debt"
                                )
                            await self._reserve_stage_artifact(
                                claim,
                                await self.db.open_table(DIMENSION_REBUILD_TABLE),
                                stage_name=DIMENSION_REBUILD_TABLE,
                                migration_name="dimension rebuild entry",
                            )
                            await self.db.drop_table(DIMENSION_REBUILD_TABLE)
                            logger.warning(
                                "Dropped stale dimension-rebuild table '%s' from a "
                                "prior aborted run (live 'chunks' untouched)",
                                DIMENSION_REBUILD_TABLE,
                            )
                        table = await self.db.create_table(
                            DIMENSION_REBUILD_TABLE,
                            schema=_chunks_table_schema(new_dim),
                        )
                    finally:
                        self._active_swap_claim = None
                        claim.release()
                except (OSError, RuntimeError, ValueError) as e:
                    raise VectorStoreConnectionError(
                        f"Failed to create dimension-rebuild table: {e}"
                    ) from e
                # FTS on the temp table so the post-swap index is immediately
                # hybrid-searchable; a failure here is non-fatal (commit recreates
                # indices on the swapped-in table anyway).
                try:
                    await table.create_index(column="text", config=FTS(), replace=False)
                except (OSError, RuntimeError, ValueError) as e:
                    logger.warning(
                        "FTS index creation on dimension-rebuild table failed "
                        "(non-fatal; recreated at commit): %s",
                        e,
                    )
                # From here the live table is the previous, fully consistent
                # generation being served while the staged one builds (#696).
                self.rebuild_in_progress = True
                # Resolve the serving pin ONCE, at open: gate, healthz, and the
                # query funnel all read this single value, and an unresolved pin
                # is logged here (not lazily at first query). Two failure legs:
                # an Exception (sqlite lock, read failure) is SOFT — the rebuild
                # opens unpinned and loudly logged; a BaseException beyond that
                # (cancellation at shutdown) rolls the flag back and drops the
                # just-created staged table (we still hold the write lock, so
                # abort_dimension_rebuild cannot be used here) instead of leaking
                # both until process exit.
                try:
                    self._serving_pin = await self._resolve_serving_pin()
                except Exception:  # noqa: BLE001 - pin must never fail the begin
                    self._serving_pin = None
                    self._serving_pin_resolved = True
                    logger.warning(
                        "Serving-pin resolution failed at rebuild open; serving "
                        "WITHOUT a pin (degraded dense retrieval until cutover).",
                        exc_info=True,
                    )
                except BaseException:
                    self._serving_pin = None
                    self._serving_pin_resolved = False
                    self.rebuild_in_progress = False
                    if self._swap_artifact_references(DIMENSION_REBUILD_TABLE):
                        logger.critical(
                            "Retaining dimension staging '%s' because swap debt references it",
                            DIMENSION_REBUILD_TABLE,
                        )
                        raise
                    try:
                        await self.db.drop_table(DIMENSION_REBUILD_TABLE)
                    except Exception:  # noqa: BLE001 - best-effort rollback
                        logger.warning(
                            "Failed to drop the staged table '%s' after "
                            "cancellation at rebuild open (the next begin's "
                            "stale-reclaim will reclaim it).",
                            DIMENSION_REBUILD_TABLE,
                        )
                    raise
                self._serving_pin_resolved = True
                logger.info(
                    "Opened dimension rebuild into '%s' at dim=%d (live 'chunks' untouched)",
                    DIMENSION_REBUILD_TABLE,
                    new_dim,
                )
                return DimensionRebuildHandle(DIMENSION_REBUILD_TABLE, new_dim, table, staged_metadata=staged_metadata)
        except BaseException:
            # Release the admission slot on ANY failure (including
            # cancellation) so cross-task waiters are not stranded (#706).
            async with self._rebuild_admission:
                self._rebuild_slot_open = False
                self._rebuild_owner_task = None
                self._rebuild_admission.notify_all()
            raise


    async def commit_dimension_rebuild(self, handle: DimensionRebuildHandle) -> None:
        task = asyncio.create_task(self._commit_dimension_rebuild_owned(handle))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            finally:
                raise

    async def _commit_dimension_rebuild_owned(self, handle: DimensionRebuildHandle) -> None:
        """Atomically swap the rebuild temp table in as the live ``chunks``.

        Mirrors the validated staging-swap guarantees of
        ``_swap_chunks_table``: the temp table holds the complete replacement
        data durably; the old ``chunks`` table is dropped only then, the new
        table is created from the temp data with the EXPLICIT new-dim schema
        (fixed-size embedding list), row parity is validated, and FTS/ANN
        indices are restored — all before the temp table is dropped. Any
        failure logs CRITICAL naming the still-recoverable temp table and
        RAISES; it is never reported as success.

        Serving admission (``rebuild_in_progress``) is cleared at ENTRY
        (issue #696): once the swap begins, the gate must stop admitting over
        a table being swapped, and a raised failure must not leave the flag
        admitting over a half-swapped table. The resolved serving pin is
        reset with it (the swapped table is a NEW generation; the old pin no
        longer describes it).
        """
        self.rebuild_in_progress = False
        self._serving_pin = None
        self._serving_pin_resolved = False
        claim = None
        owns_claim = False
        swap_id = None
        try:
            async with self._acquire_write_lock():
                if self.db is None:
                    raise VectorStoreConnectionError(
                        "Database connection is not available."
                    )
                if handle is None or handle.table is None:
                    raise VectorStoreError(
                        "Dimension rebuild handle has no temp table to commit."
                    )
                df = await self._safe_table_to_pandas(
                    handle.table, "dimension rebuild commit"
                )
                expected_rows = len(df)
                claim = self._active_swap_claim or migration_journal.index_swap_owner_claim(
                    self.db_path, timeout=0
                )
                owns_claim = claim is not self._active_swap_claim
                swap_id = self._begin_index_swap(
                    claim,
                    required_facts=("table", "generation", "identity"),
                    detail="dimension rebuild",
                )
                self._active_swap_claim = claim
                self._dimension_swap_id = swap_id
                previous_swap_id = swap_id
                self._swap_preflight = {}
                conn = self._swap_db_connection()
                try:
                    for marker in self._read_swap_state()["markers"]:
                        if marker["active"]:
                            self._swap_preflight[marker["swap_id"]] = migration_journal.index_swap_preflight_token(
                                conn, swap_id=marker["swap_id"]
                            )
                finally:
                    conn.close()
                metadata = getattr(handle, "staged_metadata", None)
                identity = None
                if isinstance(metadata, dict):
                    model_id = metadata.get("model_id")
                    prefix_hash = metadata.get("prefix_hash")
                    if isinstance(model_id, str) and model_id and isinstance(prefix_hash, str) and prefix_hash:
                        identity = {"model_id": model_id, "prefix_hash": prefix_hash, "dim": handle.dim}
                if identity is None:
                    raise VectorStoreError(
                        "dimension rebuild requires the staged embedding identity; "
                        "refusing an unbound canonical replacement"
                    )
                if self._swap_artifact_references(
                    handle.table_name, excluding_swap_id=swap_id
                ):
                    raise VectorStoreError(
                        "refusing to commit dimension rebuild over referenced swap artifact"
                    )
                descriptor = await self._stage_descriptor(
                    handle.table,
                    stage_name=handle.table_name,
                    mutation_kind="dimension",
                    identity=identity,
                )
                if descriptor["prior_generation"] == "unknown":
                    raise VectorStoreError(
                        "dimension rebuild lacks a durable prior generation binding"
                    )
                self._record_swap_intent(swap_id, descriptor)
                conn = self._swap_db_connection()
                try:
                    migration_journal.mark_index_swap_replacement_started(
                        conn, swap_id=swap_id
                    )
                finally:
                    conn.close()
                try:

                    await self.db.drop_table("chunks")
                    # Explicit schema keeps the fixed-size embedding list type at
                    # the NEW dimension (create-from-data alone would infer a
                    # variable-width list and lose the schema dim).
                    self.table = await self.db.create_table(
                        "chunks", data=df, schema=_chunks_table_schema(handle.dim)
                    )
                    final_rows = await self.table.count_rows()
                    if final_rows != expected_rows:
                        raise VectorStoreError(
                            f"dimension rebuild: final 'chunks' row count "
                            f"{final_rows} != expected {expected_rows}."
                        )
                    self._embedding_dim = handle.dim
                    await self.table.create_index(
                        column="text", config=FTS(), replace=True
                    )
                    if final_rows >= VECTOR_INDEX_MIN_ROWS:
                        await self.table.create_index(
                            column="embedding",
                            config=IvfPq(
                                distance_type=cast(
                                    "Literal['l2', 'cosine', 'dot']", settings.vector_metric
                                ),
                                num_partitions=256,
                                num_sub_vectors=handle.dim // 8,
                            ),
                            replace=True,
                        )
                        self._last_index_build_row_count = final_rows
                        self._last_index_build_generation = (
                            # Issue #718 review: the generation increments
                            # AFTER the swap below (the swap itself is a
                            # mutation); recording the baseline with the
                            # pre-increment generation left it stale-by-one,
                            # so the first /search after every dimension
                            # rebuild re-ran a full IVF_PQ build under the
                            # write lock.
                            self._index_mutation_generation + 1
                        )
                except Exception as exc:
                    logger.critical(
                        "dimension rebuild: 'chunks' swap failed after the old table "
                        "was dropped (%s). The replacement data is durably preserved "
                        "in the recoverable temp table '%s'.",
                        exc,
                        handle.table_name,
                    )
                    raise
                self._index_mutation_generation += 1
                self._optimize_counter = 0
                logger.info(
                    "Committed dimension rebuild: 'chunks' now dim=%d (%d rows)",
                    handle.dim,
                    expected_rows,
                )
                # Persist the caller's job-start embedding identity as part of
                # the swap (issue #706): a concurrent reindex job waiting on the
                # admission slot re-checks convergence only after this write, so
                # the commit-to-completion window cannot trick it into opening a
                # partial same-dimension rebuild whose commit would wipe this
                # one's rows. The swap is already durable — a sidecar failure is
                # logged CRITICAL (the waiter window reopens loudly) and the
                # R1-guarded job-completion write remains the second chance.
                try:
                    await self.record_embedding_metadata(
                        handle.dim,
                        model_id=identity["model_id"],
                        prefix_hash=identity["prefix_hash"],
                        raise_on_error=True,
                    )
                except sqlite3.Error as exc:
                    logger.critical(
                        "dimension rebuild commit: embedding-metadata "
                        "write failed after the swap (%s). The swapped "
                        "table is durable; the admission-waiter "
                        "convergence window is REOPENED until the "
                        "job-completion metadata write - do not start "
                        "another reindex until it completes.",
                        exc,
                    )
                    self._swap_preflight = None
                    try:
                        self._end_index_swap(swap_id, "failed")
                    except Exception:
                        logger.warning(
                            "dimension rebuild: failed to end marker after metadata failure",
                            exc_info=True,
                        )
                    return
                proof, _ = await self._table_proof(self.table)
                generation = self._finalize_index_swap(
                    swap_id=swap_id,
                    detail=(
                        f"dimension rebuild: 'chunks' swapped via temp table "
                        f"'{handle.table_name}' at dim={handle.dim} ({expected_rows} rows)"
                    ),
                    table_proof=proof,
                    claim=claim,
                    identity=identity,
                )
                if self._has_index_swap_debt(swap_id):
                    return
                if generation is None:
                    return
                if self._swap_artifact_references(
                    handle.table_name, excluding_swap_id=swap_id
                ):
                    logger.warning(
                        "dimension rebuild: retaining referenced artifact '%s'",
                        handle.table_name,
                    )
                    return
                if self._swap_artifact_references(
                    handle.table_name, excluding_swap_id=previous_swap_id
                ):
                    logger.warning(
                        "dimension rebuild: retaining artifact claimed by another swap '%s'",
                        handle.table_name,
                    )
                    return
                if self._active_swap_claim is not claim:
                    raise VectorStoreError("dimension swap writer claim changed before cleanup")
                await self.db.drop_table(handle.table_name)
                self._swap_preflight = None
        except BaseException:
            if swap_id is not None:
                try:
                    self._end_index_swap(swap_id, "failed")
                except Exception:
                    logger.warning("dimension rebuild: failed to end swap marker", exc_info=True)
            raise
        finally:
            if owns_claim and claim is not None:
                if self._active_swap_claim is claim:
                    self._active_swap_claim = None
                self._swap_preflight = None
                claim.release()
            # Release the admission slot once the swap (and metadata write)
            # are complete, so waiters wake on the terminal state (#706).
            async with self._rebuild_admission:
                self._rebuild_slot_open = False
                self._rebuild_owner_task = None
                self._rebuild_admission.notify_all()

    async def abort_dimension_rebuild(self, handle: DimensionRebuildHandle) -> None:
        """Drop the rebuild temp table; the old index is left fully intact.

        Serving admission (``rebuild_in_progress``) is cleared at ENTRY
        (issue #696). NOTE for callers: a failure raised by
        ``commit_dimension_rebuild`` after the live-table drop must NOT be
        followed by this abort — the temp table is the RECOVERY artifact the
        commit's CRITICAL log names (it must be manually promoted before any
        re-run, because the next ``begin`` drops it as stale). The resolved
        serving pin is reset with the flag.
        """
        self.rebuild_in_progress = False
        self._serving_pin = None
        self._serving_pin_resolved = False
        try:
            if handle is None:
                return
            async with self._acquire_write_lock():
                if self.db is None:
                    return
                try:
                    claim = self._active_swap_claim or migration_journal.index_swap_owner_claim(
                        self.db_path, timeout=0
                    )
                    try:
                        table_names = await _list_table_names(self.db)
                        retained = self._swap_artifact_references(handle.table_name)
                        if handle.table_name in table_names and not retained:
                            await self.db.drop_table(handle.table_name)
                            logger.info(
                                "Aborted dimension rebuild: dropped temp table '%s' "
                                "(live 'chunks' untouched)",
                                handle.table_name,
                            )
                    finally:
                        if claim is not self._active_swap_claim:
                            claim.release()
                except (OSError, RuntimeError, ValueError) as e:
                    logger.warning(
                        "Failed to drop dimension-rebuild temp table '%s': %s "
                        "(left for the next begin_dimension_rebuild to reclaim)",
                        handle.table_name,
                        e,
                    )
                finally:
                    handle.table = None
        finally:
            # Release the admission slot on abort too, so cross-task waiters
            # wake and re-check convergence (#706).
            async with self._rebuild_admission:
                self._rebuild_slot_open = False
                self._rebuild_owner_task = None
                self._rebuild_admission.notify_all()

    async def migrate_add_vault_id(self) -> int:
        """
        Migration: Assign vault_id to legacy chunks that lack it.

        LanceDB doesn't support ALTER TABLE or UPDATE, so this reads all data,
        adds the vault_id field, and rewrites the table through the validated
        staging swap (``_swap_chunks_table`` — non-destructive, restart-safe;
        issue #512 VECTOR-001b). Idempotent — safe to call multiple times
        (no-op if all records already have vault_id). Failures RAISE; only
        genuine no-ops (no connection, no table, nothing to backfill) return 0.

        Returns:
            Number of records migrated. 0 if no migration was needed.
        """
        if self.db is None:
            await self.connect()

        if self.db is None:
            logger.info("LanceDB vault_id migration: no connection available")
            return 0

        # Recovery-first: reconcile any crashed swap from a prior run before
        # probing the canonical table (issue #512).
        await self._reconcile_chunks_rebuild_state(migration_name="LanceDB vault_id migration")

        try:
            table_names = await _list_table_names(self.db)
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB vault_id migration failed: {e}")
            raise

        if "chunks" not in table_names:
            logger.info("LanceDB vault_id migration: no table exists")
            return 0

        try:
            table = await self.db.open_table("chunks")
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB vault_id migration failed: {e}")
            raise

        # Check if vault_id column exists in schema
        schema = await table.schema()
        field_names = [schema.field(i).name for i in range(len(schema))]

        if "vault_id" in field_names:
            # Column exists — answer the no-op check server-side; the whole
            # table (embeddings included) is materialized only when a
            # backfill is actually required (issue #706).
            null_count = await self._count_null_rows(
                table, "vault_id", "vault_id migration"
            )
            if null_count == 0:
                logger.info("LanceDB vault_id migration: no migration needed")
                return 0  # All records already have vault_id

            # Backfill null vault_ids with empty string (truly unassigned)
            df = await self._safe_table_to_pandas(table, "vault_id migration")
            df["vault_id"] = df["vault_id"].fillna("")
            count = int(null_count)

            await self._swap_chunks_table(df, migration_name="LanceDB vault_id migration")
            logger.info(f"LanceDB vault_id migration: backfilled {count} records")
            return count

        # Column doesn't exist — add it to all records
        df = await self._safe_table_to_pandas(
            table, "vault_id migration (add column)"
        )
        if len(df) == 0:
            # Empty table — just drop and recreate with new schema
            # (zero rows: no data at risk). Try to get embedding_dim from
            # the existing schema before dropping.
            if self._embedding_dim is None:
                try:
                    schema = await table.schema()
                    embedding_field = schema.field("embedding")
                    if hasattr(embedding_field.type, "list_size"):
                        self._embedding_dim = embedding_field.type.list_size
                except (AttributeError, KeyError, IndexError, TypeError):
                    # If we can't determine embedding_dim, leave it as None
                    pass

            await self.db.drop_table("chunks")
            if self._embedding_dim:
                await self.init_table(self._embedding_dim)
            logger.info(
                "LanceDB vault_id migration: empty table, recreated with new schema"
            )
            return 0

        # Add vault_id column — legacy chunks are unassigned (vault unknown)
        df["vault_id"] = ""
        migrated_count = len(df)

        await self._swap_chunks_table(df, migration_name="LanceDB vault_id migration")
        logger.info(
            f"LanceDB vault_id migration: backfilled {migrated_count} records"
        )
        return migrated_count

    async def migrate_add_chunk_scale(self) -> int:
        """
        Migration: Backfill chunk_scale='default' on existing chunks that lack it.

        LanceDB doesn't support ALTER TABLE or UPDATE, so this reads all data,
        adds the chunk_scale field, and rewrites the table through the validated
        staging swap (``_swap_chunks_table`` — non-destructive, restart-safe;
        issue #512 VECTOR-001b). Idempotent — safe to call multiple times
        (no-op if all records already have chunk_scale). Failures RAISE; only
        genuine no-ops return 0.

        Returns:
            Number of records migrated. 0 if no migration was needed.
        """
        if self.db is None:
            await self.connect()

        if self.db is None:
            logger.info("LanceDB chunk_scale migration: no connection available")
            return 0

        # Recovery-first: reconcile any crashed swap from a prior run.
        await self._reconcile_chunks_rebuild_state(migration_name="LanceDB chunk_scale migration")

        try:
            table_names = await _list_table_names(self.db)
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB chunk_scale migration failed: {e}")
            raise

        if "chunks" not in table_names:
            logger.info("LanceDB chunk_scale migration: no table exists")
            return 0

        try:
            table = await self.db.open_table("chunks")
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB chunk_scale migration failed: {e}")
            raise

        # Check if chunk_scale column exists in schema
        schema = await table.schema()
        field_names = [schema.field(i).name for i in range(len(schema))]

        if "chunk_scale" in field_names:
            # Column exists — server-side no-op check (issue #706); the full
            # load happens only on the backfill path.
            null_count = await self._count_null_rows(
                table, "chunk_scale", "chunk_scale migration"
            )
            if null_count == 0:
                logger.info("LanceDB chunk_scale migration: no migration needed")
                return 0  # All records already have chunk_scale

            # Backfill null chunk_scales with "default"
            df = await self._safe_table_to_pandas(table, "chunk_scale migration")
            df["chunk_scale"] = df["chunk_scale"].fillna("default")
            count = int(null_count)

            await self._swap_chunks_table(df, migration_name="LanceDB chunk_scale migration")
            logger.info(
                f"LanceDB chunk_scale migration: backfilled {count} records"
            )
            return count

        # Column doesn't exist — add it to all records
        df = await self._safe_table_to_pandas(
            table, "chunk_scale migration (add column)"
        )
        if len(df) == 0:
            # Empty table — just drop and recreate with new schema
            # (zero rows: no data at risk). Try to get embedding_dim from
            # the existing schema before dropping.
            if self._embedding_dim is None:
                try:
                    schema = await table.schema()
                    embedding_field = schema.field("embedding")
                    if hasattr(embedding_field.type, "list_size"):
                        self._embedding_dim = embedding_field.type.list_size
                except (AttributeError, KeyError, IndexError, TypeError):
                    # If we can't determine embedding_dim, leave it as None
                    pass

            await self.db.drop_table("chunks")
            if self._embedding_dim:
                await self.init_table(self._embedding_dim)
            logger.info(
                "LanceDB chunk_scale migration: empty table, recreated with new schema"
            )
            return 0

        # Add chunk_scale column with default "default"
        df["chunk_scale"] = "default"
        migrated_count = len(df)

        await self._swap_chunks_table(df, migration_name="LanceDB chunk_scale migration")
        logger.info(
            f"LanceDB chunk_scale migration: backfilled {migrated_count} records"
        )
        return migrated_count

    async def migrate_add_sparse_embedding(self) -> int:
        """
        Migration: Add sparse_embedding column to existing chunks table.

        LanceDB doesn't support ALTER TABLE, so this reads all data,
        adds the sparse_embedding field (default null), and rewrites the table
        through the validated staging swap (``_swap_chunks_table`` —
        non-destructive, restart-safe; issue #512 VECTOR-001b). Idempotent —
        safe to call multiple times. Failures RAISE; only genuine no-ops
        return 0.

        Returns:
            Number of records migrated. 0 if no migration was needed.
        """
        if self.db is None:
            await self.connect()

        if self.db is None:
            logger.info("LanceDB sparse_embedding migration: no connection available")
            return 0

        # Recovery-first: reconcile any crashed swap from a prior run.
        await self._reconcile_chunks_rebuild_state(migration_name="LanceDB sparse_embedding migration")

        try:
            table_names = await _list_table_names(self.db)
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB sparse_embedding migration failed: {e}")
            raise

        if "chunks" not in table_names:
            logger.info("LanceDB sparse_embedding migration: no table exists")
            return 0

        try:
            table = await self.db.open_table("chunks")
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB sparse_embedding migration failed: {e}")
            raise

        # Check if sparse_embedding column exists in schema
        schema = await table.schema()
        field_names = [schema.field(i).name for i in range(len(schema))]

        if "sparse_embedding" in field_names:
            logger.info("LanceDB sparse_embedding migration: column already exists")
            return 0

        # Column doesn't exist — add it to all records (default None/null)
        df = await self._safe_table_to_pandas(table, "sparse_embedding migration")
        if len(df) == 0:
            # Empty table — just drop and recreate with new schema
            if self._embedding_dim is None:
                try:
                    schema = await table.schema()
                    embedding_field = schema.field("embedding")
                    if hasattr(embedding_field.type, "list_size"):
                        self._embedding_dim = embedding_field.type.list_size
                except (AttributeError, KeyError, IndexError, TypeError):
                    # If we can't determine embedding_dim, leave it as None
                    pass

            # Explicit error if embedding_dim cannot be determined
            if self._embedding_dim is None:
                raise VectorStoreError(
                    "Cannot determine embedding dimension for migration"
                )

            await self.db.drop_table("chunks")
            if self._embedding_dim:
                await self.init_table(self._embedding_dim)
            logger.info(
                "LanceDB sparse_embedding migration: empty table, recreated with new schema"
            )
            return 0

        # Add sparse_embedding column with default None (null)
        df["sparse_embedding"] = None
        migrated_count = len(df)

        # Validated staging swap: recreate the table AND restore the FTS/ANN
        # indices (ANN only at ≥ VECTOR_INDEX_MIN_ROWS, matching the deferred
        # index-creation policy FR-013).
        await self._swap_chunks_table(df, migration_name="LanceDB sparse_embedding migration")
        logger.info(
            f"LanceDB sparse_embedding migration: added column to {migrated_count} records"
        )
        return migrated_count

    async def migrate_add_parent_window(self, dry_run: bool = False) -> int:
        """Migration: Add parent_doc_id, parent_window_start, parent_window_end, and
        chunk_position columns to existing chunks that lack them (Issue #12).

        Idempotent — safe to run multiple times. Existing rows receive:
        - parent_doc_id = file_id (denormalized for query-time access)
        - parent_window_start = None (backfilled to 0 for first chunk of each file)
        - parent_window_end = None
        - chunk_position = chunk_index (sequential index already stored)

        The rewrite goes through the validated staging swap
        (``_swap_chunks_table`` — non-destructive, restart-safe; issue #512
        VECTOR-001b). An EMPTY legacy table gets the current schema applied
        immediately via ``init_table`` instead of being skipped (issue #512
        VECTOR-005 — "applied on first ingest" left the legacy schema in
        place and the next new-format write failed). Failures RAISE; only
        genuine no-ops return 0.

        Args:
            dry_run: If True, report rows that would be updated but make no changes.

        Returns:
            Number of rows that were (or would be, in dry-run) updated.
        """
        if self.db is None:
            await self.connect()

        if self.db is None:
            logger.info("LanceDB parent_window migration: no connection available")
            return 0

        # Recovery-first: reconcile any crashed swap from a prior run.
        await self._reconcile_chunks_rebuild_state(migration_name="LanceDB parent_window migration")

        try:
            table_names = await _list_table_names(self.db)
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB parent_window migration failed: {e}")
            raise

        if "chunks" not in table_names:
            logger.info("LanceDB parent_window migration: no table exists — nothing to migrate")
            return 0

        try:
            table = await self.db.open_table("chunks")
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"LanceDB parent_window migration failed to open table: {e}")
            raise

        schema = await table.schema()
        field_names = [schema.field(i).name for i in range(len(schema))]
        new_cols = {"parent_doc_id", "parent_window_start", "parent_window_end", "chunk_position"}
        missing_cols = new_cols - set(field_names)

        if not missing_cols:
            # All columns present — server-side no-op check (issue #706); the
            # full load happens only when a backfill is actually required
            # (and never for a dry run, which only reports the count).
            null_count = await self._count_null_rows(
                table, "parent_doc_id", "parent_window migration (check)"
            )
            if null_count == 0:
                logger.info("LanceDB parent_window migration: all rows already backfilled")
                return 0
            if dry_run:
                logger.info(
                    "[DRY RUN] parent_window migration: %d rows would be backfilled "
                    "(parent_doc_id is null)", null_count
                )
                return null_count
            # Backfill rows where parent_doc_id is null
            df = await self._safe_table_to_pandas(table, "parent_window migration (check)")
            mask = df["parent_doc_id"].isna()
            df.loc[mask, "parent_doc_id"] = df.loc[mask, "file_id"]
            df.loc[mask, "chunk_position"] = df.loc[mask, "chunk_index"]
            # parent_window_start/end remain null — populated on next re-ingest
            await self._swap_chunks_table(df, migration_name="LanceDB parent_window migration")
            logger.info(
                "LanceDB parent_window migration: backfilled parent_doc_id on %d rows",
                null_count,
            )
            return null_count

        # Some columns are missing — add them all
        df = await self._safe_table_to_pandas(table, "parent_window migration (add columns)")
        if len(df) == 0:
            # Empty table: apply the CURRENT schema now instead of deferring to
            # first ingest (issue #512 VECTOR-005). Zero rows means no data at
            # risk. Read the embedding dim from the legacy schema first and
            # recreate via init_table, mirroring the sibling empty-branches in
            # migrate_add_vault_id / chunk_scale / sparse_embedding.
            if self._embedding_dim is None:
                try:
                    schema = await table.schema()
                    embedding_field = schema.field("embedding")
                    if hasattr(embedding_field.type, "list_size"):
                        self._embedding_dim = embedding_field.type.list_size
                except (AttributeError, KeyError, IndexError, TypeError):
                    # If we can't determine embedding_dim, fall back to the
                    # configured dim below (existing behavior).
                    pass

            await self.db.drop_table("chunks")
            if self._embedding_dim:
                await self.init_table(self._embedding_dim)
            elif settings.embedding_dim:
                await self.init_table(settings.embedding_dim)
            logger.info(
                "LanceDB parent_window migration: empty table — recreated with "
                "the current schema (parent-window columns applied)"
            )
            return 0

        migrated_count = len(df)
        if dry_run:
            logger.info(
                "[DRY RUN] parent_window migration: %d rows would receive new columns: %s",
                migrated_count,
                ", ".join(sorted(missing_cols)),
            )
            return migrated_count

        # Add missing columns with sensible defaults
        if "parent_doc_id" in missing_cols:
            df["parent_doc_id"] = df["file_id"]
        if "chunk_position" in missing_cols:
            df["chunk_position"] = df["chunk_index"]
        # parent_window_start / end remain null — populated on next re-ingest
        for _pw_col in ("parent_window_start", "parent_window_end"):
            if _pw_col in missing_cols:
                df[_pw_col] = None

        await self._swap_chunks_table(df, migration_name="LanceDB parent_window migration")
        logger.info(
            "LanceDB parent_window migration: added columns to %d rows", migrated_count
        )
        return migrated_count

    async def get_chunks_by_uid(self, chunk_uids: List[str]) -> List[Dict[str, Any]]:
        """
        Fetch chunks by their unique IDs.

        Args:
            chunk_uids: List of chunk UIDs in format "{file_id}_{chunk_index}"

        Returns:
            List of matching chunk records from LanceDB.
        """
        if self.table is None:
            return []

        if not chunk_uids:
            return []

        try:
            # Build IN clause for chunk_uids
            # Each uid is in format "{file_id}_{chunk_index}"
            # Escape single quotes in uids for SQL-like syntax
            escaped_uids = [_lance_escape(uid) for uid in chunk_uids]
            quoted_uids = [f"'{uid}'" for uid in escaped_uids]
            uid_list = ", ".join(quoted_uids)

            # Query chunks where id is in the list of chunk_uids
            query = f"id IN ({uid_list})"
            results = await self.table.query().where(query).to_list()

            return results
        except (OSError, RuntimeError, ValueError) as e:
            # Issue #718: a transient store failure is NOT absence. Swallowing
            # it into [] made the chunk-context route answer 404 "Chunk not
            # found" for an unavailable store; raise the module's typed error
            # so routes can distinguish "absent" ([]) from "unavailable".
            raise VectorStoreError(
                f"failed to fetch chunks by uid: {e}"
            ) from e

    async def get_chunks_by_file_range(
        self,
        file_id: str,
        chunk_index: int,
        before: int,
        after: int,
        chunk_scale: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch neighbor chunks of a target chunk within the same file (Issue #396).

        Used by the configurable context-window endpoint to build structured
        before/match/after context. ``file_id`` is the LanceDB string column
        (escaped via ``_lance_escape``); ``chunk_index`` selects the center; the
        range ``[chunk_index - before, chunk_index + after]`` is fetched and
        returned sorted by ``chunk_index`` (client-side — LanceDB ``orderby`` is
        not relied on elsewhere in this codebase). Non-contiguous indices (gaps
        from failed-chunk retries) are handled naturally: only existing rows
        return.

        ``chunk_scale`` (issue #718 review F-018): multi-scale indexing numbers
        every scale from 0, so without this filter the window mixes scales and
        returns wrong-region rows. Callers should pass the center chunk's
        scale; ``None`` keeps the legacy unfiltered behavior.
        """
        if self.table is None:
            return []
        if before <= 0 and after <= 0:
            return []
        lo = int(chunk_index) - max(0, before)
        hi = int(chunk_index) + max(0, after)
        esc_file = _lance_escape(str(file_id))
        query = (
            f"file_id = '{esc_file}' "
            f"AND chunk_index BETWEEN {int(lo)} AND {int(hi)}"
        )
        if chunk_scale is not None:
            query += f" AND chunk_scale = '{_lance_escape(str(chunk_scale))}'"
        try:
            rows = await self.table.query().where(query).to_list()
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"Failed to fetch neighbor chunks: {e}")
            return []
        rows.sort(key=lambda r: r.get("chunk_index", 0) if isinstance(r, dict) else 0)
        return rows

    async def get_stats(self) -> Dict[str, Any]:
        """
        Get statistics about the vector store.

        Returns:
            Dictionary with stats like total chunks, embedding dimension.
        """
        if self.table is None:
            return {"total_chunks": 0, "embedding_dim": self._embedding_dim}

        return {
            "total_chunks": await self.table.count_rows(),
            "embedding_dim": self._embedding_dim,
        }

    def close(self) -> None:
        """Close the database connection."""
        # LanceDB connections are typically stateless
        self.db = None
        self.table = None

    async def get_stored_metadata(self) -> Optional[Dict[str, Any]]:
        """
        Get stored metadata from the table's metadata.

        Returns:
            Dictionary with stored metadata (embedding_model_id, embedding_dim, embedding_prefix_hash)
            or None if table doesn't exist or no metadata is stored.
        """
        if self.table is None:
            return None

        try:
            # Try to get table metadata
            schema = await self.table.schema()
            table_metadata = schema.metadata
            if table_metadata:
                # Convert bytes keys/values to strings if needed
                metadata = {}
                for key, value in table_metadata.items():
                    if isinstance(key, bytes):
                        key = key.decode("utf-8")
                    if isinstance(value, bytes):
                        value = value.decode("utf-8")
                    metadata[key] = value

                # Extract our stored fields
                result = {}
                if (
                    b"embedding_model_id" in table_metadata
                    or "embedding_model_id" in metadata
                ):
                    result["embedding_model_id"] = metadata.get("embedding_model_id")
                if b"embedding_dim" in table_metadata or "embedding_dim" in metadata:
                    result["embedding_dim"] = int(metadata.get("embedding_dim", 0))
                if (
                    b"embedding_prefix_hash" in table_metadata
                    or "embedding_prefix_hash" in metadata
                ):
                    result["embedding_prefix_hash"] = metadata.get(
                        "embedding_prefix_hash"
                    )

                if result:
                    return result
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
            logger.debug(f"Failed to read table metadata: {e}")

        return None

    async def validate_schema(
        self, embedding_model_id: str, embedding_dim: int
    ) -> Dict[str, Any]:
        """
        Validate that the table schema matches the current embedding configuration.

        Compares the stored embedding model identity from the SQLite settings_kv sidecar
        against the configured model and sets vector_store._ready = False on mismatch.

        Args:
            embedding_model_id: The embedding model identifier
            embedding_dim: The expected embedding dimension

        Returns:
            Dictionary with validation results including ready flag, stored/expected metadata,
            mismatch flag, mismatch details, and actual dimension.
        """
        # Generate a probe embedding for "dimension_probe" text (kept for diagnostic purposes)
        probe_text = "dimension_probe"
        try:
            probe_embedding = self._generate_probe_embedding(probe_text, embedding_dim)
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Failed to generate probe embedding: {e}")
            probe_embedding = None

        # Check if table exists
        if self.db is None:
            self._ready = True
            logger.debug("validate_schema: db is None, marking ready=True")
            return {
                "table_exists": False,
                "ready": True,
                "stored_metadata": None,
                "expected_metadata": None,
                "mismatch": False,
                "mismatch_details": [],
                "actual_dim": None,
                "probe_embedding_generated": probe_embedding is not None,
            }

        try:
            table_names = await _list_table_names(self.db)
            table_exists = "chunks" in table_names
        except (OSError, RuntimeError, ValueError) as e:
            logger.warning(f"Failed to check table existence: {e}")
            self._ready = True
            return {
                "table_exists": False,
                "ready": True,
                "stored_metadata": None,
                "expected_metadata": None,
                "mismatch": False,
                "mismatch_details": [],
                "actual_dim": None,
                "probe_embedding_generated": probe_embedding is not None,
            }

        if not table_exists:
            self._ready = True
            logger.debug("validate_schema: chunks table does not exist, marking ready=True")
            return {
                "table_exists": False,
                "ready": True,
                "stored_metadata": None,
                "expected_metadata": None,
                "mismatch": False,
                "mismatch_details": [],
                "actual_dim": None,
                "probe_embedding_generated": probe_embedding is not None,
            }

        # Table exists - open it and read schema
        if self.table is None:
            self.table = await self.db.open_table("chunks")

        # Get schema and extract actual embedding dimension
        actual_dim: Optional[int] = None
        try:
            schema = await self.table.schema()
            embedding_field = schema.field("embedding")
            if hasattr(embedding_field.type, "list_size"):
                actual_dim = embedding_field.type.list_size
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
            logger.warning(f"Failed to read embedding dimension from table schema: {e}")

        # Read stored model identity from sidecar
        stored_metadata = await self.get_embedding_metadata()

        # Build expected metadata
        expected_metadata = {
            "embedding_model_id": embedding_model_id,
            "embedding_dim": embedding_dim,
            "embedding_prefix_hash": self._compute_embedding_prefix_hash(),
        }

        # Check if sidecar has a stored identifier
        has_stored_identifier = (
            stored_metadata.get("embedding_model_id") is not None
            and stored_metadata.get("embedding_model_id") != ""
        )

        if not has_stored_identifier:
            self._ready = False
            logger.warning(
                "No stored embedding model identifier found in settings_kv; "
                "vector store marked not ready. Reindex required."
            )
            return {
                "table_exists": True,
                "ready": False,
                "stored_metadata": stored_metadata,
                "expected_metadata": expected_metadata,
                "mismatch": True,
                "mismatch_details": ["no_stored_identifier"],
                "actual_dim": actual_dim,
                "probe_embedding_generated": probe_embedding is not None,
            }

        # Compare all three components
        mismatch_details: List[str] = []

        # Compare embedding_model_id
        stored_model_id = stored_metadata.get("embedding_model_id")
        if stored_model_id != embedding_model_id:
            mismatch_details.append("embedding_model_id")

        # Compare embedding_dim (treat None stored_dim as mismatch; compare as strings)
        stored_dim = stored_metadata.get("embedding_dim")
        if stored_dim is None:
            mismatch_details.append("embedding_dim")
        elif str(stored_dim) != str(embedding_dim):
            mismatch_details.append("embedding_dim")

        # Compare embedding_prefix_hash
        stored_hash = stored_metadata.get("embedding_prefix_hash")
        expected_hash = expected_metadata["embedding_prefix_hash"]
        if stored_hash != expected_hash:
            mismatch_details.append("embedding_prefix_hash")

        if mismatch_details:
            self._ready = False
            logger.warning(
                "Embedding model identity mismatch detected; vector store marked not ready. "
                "Mismatched fields: %s. Stored: %s, Expected: %s",
                mismatch_details,
                stored_metadata,
                expected_metadata,
            )
            return {
                "table_exists": True,
                "ready": False,
                "stored_metadata": stored_metadata,
                "expected_metadata": expected_metadata,
                "mismatch": True,
                "mismatch_details": mismatch_details,
                "actual_dim": actual_dim,
                "probe_embedding_generated": probe_embedding is not None,
            }

        # Everything matches
        self._ready = True
        logger.info(
            "Vector store embedding model identity matches configured model (model=%s dim=%d).",
            embedding_model_id,
            embedding_dim,
        )
        return {
            "table_exists": True,
            "ready": True,
            "stored_metadata": stored_metadata,
            "expected_metadata": expected_metadata,
            "mismatch": False,
            "mismatch_details": [],
            "actual_dim": actual_dim,
            "probe_embedding_generated": probe_embedding is not None,
        }

    def _generate_probe_embedding(self, text: str, dim: int) -> List[float]:
        """
        Generate a probe embedding for dimension validation.

        Args:
            text: The text to generate embedding for
            dim: Expected dimension

        Returns:
            Generated embedding vector
        """
        # Use a deterministic hash-based approach for probe embedding
        import hashlib
        import random

        # Create a deterministic seed from the text
        seed_value = int(hashlib.md5(text.encode("utf-8")).hexdigest(), 16) % (2**32)
        random.seed(seed_value)

        # Generate a random vector of expected dimension
        # This simulates what a real embedding would look like
        probe = [random.gauss(0, 1) for _ in range(dim)]

        # Normalize the vector (typical for embeddings)
        magnitude = sum(x * x for x in probe) ** 0.5
        if magnitude > 0:
            probe = [x / magnitude for x in probe]

        return probe
