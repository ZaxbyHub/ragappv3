"""Memory storage service.

Storage layers:
  * SQLite + FTS5 — durable lexical index (always-on).
  * Optional dense embeddings stored as JSON in ``memories.embedding``.

Retrieval flow:
  1. FTS5 lexical search returns the top-K lexical matches (always works).
  2. If an embedding service is wired in and the memory rows have stored
     embeddings, dense search returns the top-K cosine-similar memories.
  3. Both lists are fused via Reciprocal Rank Fusion. Result records
     carry both ``score`` and ``score_type`` ("rrf" when fused, "fts" when
     fallback only).

Embedding generation is opportunistic: if the embedding service is
unavailable when a memory is added or updated, the row is still
persisted and indexed lexically. A later background pass (or a fresh
a caller-driven ``embed_and_store`` pass) can populate the embedding
without reindexing.
"""

import asyncio
import json
import logging
import re
import sqlite3
import threading
import weakref
from dataclasses import dataclass
from typing import Any, List, Optional

import numpy as np

from app.config import settings
from app.models.database import SQLiteConnectionPool
from app.services.admission import (
    AdmissionClass,
    bounded_embedding_deadline,
    embedding_admission_held,
    get_admission_controller,
    mark_embedding_admission,
)
from app.services.fts_query import build_fts_match_query
from app.services.store_utils import cosine_similarity as _cosine_similarity_shared
from app.utils.fusion import rrf_fuse
from app.utils.retry import with_retry

logger = logging.getLogger(__name__)


# Sentinel distinguishing "caller never attempted a query-embedding precompute"
# (WARNING — API misuse signal) from "caller attempted and passed None because
# the precompute failed" (embed_query already logged the failure; issue #712).
_UNSET_QUERY_EMBEDDING: Any = object()


# Memory scopes (issue #1168). ``personal`` memories are used only for their
# author (``created_by``); ``vault`` memories for every reader of their vault;
# ``global`` memories (``vault_id IS NULL``) stay admin-only (issue #404). A
# NULL ``scope`` is a legacy row not yet backfilled by migrate_add_memory_scope
# and is read by vault_id (vault when set, global otherwise), so every SQL
# predicate below tests ``scope = 'personal'`` / ``scope IS NOT 'personal'``
# and never relies on the vault/global label alone.
MEMORY_SCOPES = ("personal", "vault", "global")


def resolve_memory_scope(
    scope: Optional[str], vault_id: Optional[int], created_by: Optional[int]
) -> str:
    """Return the effective scope for a new row, or raise MemoryStoreError.

    An omitted scope keeps the pre-#1168 meaning of ``vault_id``: a vault id
    means a vault memory, none means a global memory. Personal memories need
    an author; vault memories need a vault; global memories must have none.
    """
    resolved = scope or ("global" if vault_id is None else "vault")
    if resolved not in MEMORY_SCOPES:
        raise MemoryStoreError(f"Unknown memory scope: {resolved}")
    if resolved == "personal" and created_by is None:
        raise MemoryStoreError("Personal memories require an author")
    if resolved == "vault" and vault_id is None:
        raise MemoryStoreError("Vault memories require a vault_id")
    if resolved == "global" and vault_id is not None:
        raise MemoryStoreError("Global memories cannot carry a vault_id")
    return resolved


# Stop words stripped before building the FTS5 AND query. Natural-language
# questions ("who is the afomis chief?") contain these tokens, which are not
# in memory content and cause implicit-AND matches to fail entirely.
_FTS_STOP_WORDS = frozenset(
    "who what when where why how is are was were the a an of for to in on about".split()
)


class MemoryStoreError(Exception):
    """General memory store error."""


class MemoryDetectionError(MemoryStoreError):
    """Raised when a memory pattern cannot be parsed."""


@dataclass
class MemoryRecord:
    id: int
    content: str
    category: Optional[str]
    tags: Optional[str]
    source: Optional[str]
    vault_id: Optional[int] = None
    importance: float = 0.5
    expires_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    score: Optional[float] = None
    # "fts" — pure lexical match
    # "dense" — pure embedding similarity
    # "rrf" — Reciprocal Rank Fusion of the two
    score_type: Optional[str] = None
    # Issue #1168: effective scope ("personal" | "vault" | "global"; None
    # only on legacy rows not yet backfilled) and the author user id.
    scope: Optional[str] = None
    created_by: Optional[int] = None


def _cosine_similarity(a: List[float], b: List[float]) -> float:
    """Cosine similarity between two equal-length float vectors.

    Delegates to the shared helper (store_utils.cosine_similarity) so the
    implementation is not duplicated across memory_store/context_distiller/
    chunking (F3-5).
    """
    return _cosine_similarity_shared(a, b)


def _numpy_cosine_to_rows(query_vec: "np.ndarray", mat: "np.ndarray") -> "np.ndarray":
    """Vectorized cosine similarity of ``query_vec`` against each row of ``mat``.

    ``mat`` is assumed homogeneous (the caller drops dimension-mismatched rows
    before assembling it), since np.asarray(..., dtype=float64) raises on a
    ragged list. Zero-norm rows yield 0.0 (matching the shared scalar helper's
    zero-vector guard).
    """
    if mat.ndim != 2 or mat.shape[0] == 0:
        return np.zeros(mat.shape[0] if mat.ndim == 2 else 0)
    query_norm = np.linalg.norm(query_vec)
    row_norms = np.linalg.norm(mat, axis=1)
    if query_norm == 0.0:
        return np.zeros(mat.shape[0])
    # Avoid division by zero for zero-norm rows.
    safe_norms = np.where(row_norms == 0.0, 1.0, row_norms)
    sims = (mat @ query_vec) / (safe_norms * query_norm)
    sims[row_norms == 0.0] = 0.0
    return sims


class MemoryStore:
    """Provides memory storage and retrieval backed by SQLite + FTS5."""

    # Each entry's regex captures the memory body in the named group
    # ``memory``. Patterns terminate at one of:
    #   * ``.``, ``!``, ``?`` (sentence-final punctuation)
    #   * end of string
    #
    # The list is anchored with ``^`` and a soft start-of-line lookbehind
    # (using a leading word-boundary clause) so we only match phrases the
    # user issued *as the imperative* — not embedded incidentally inside
    # quoted text such as "the document says, 'note that ...'".
    MEMORY_PATTERNS = [
        re.compile(
            r"(?:^|\s)(?:please\s+)?remember\s+(?:that|to)\s+(?P<memory>.+?)(?:[.!?](?:\s|$)|$)",
            re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"(?:^|\s)don'?t\s+forget\s+(?:that\s+)?(?P<memory>.+?)(?:[.!?](?:\s|$)|$)",
            re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"(?:^|\s)keep\s+in\s+mind\s+(?:that\s+)?(?P<memory>.+?)(?:[.!?](?:\s|$)|$)",
            re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"(?:^|\s)(?:please\s+)?note\s+that\s+(?P<memory>.+?)(?:[.!?](?:\s|$)|$)",
            re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"(?:^|\s)save\s+(?:this\s+)?(?:as\s+(?:a\s+)?memory)\s*[:\-]?\s*(?P<memory>.+?)(?:[.!?](?:\s|$)|$)",
            re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"(?:^|\s)my\s+preference\s+is\s+(?:that\s+)?(?P<memory>.+?)(?:[.!?](?:\s|$)|$)",
            re.IGNORECASE | re.DOTALL,
        ),
    ]

    # Phrases that strongly suggest the text is *quoting* or *describing*
    # someone else's note rather than issuing a memory directive.
    _QUOTE_GUARD_RE = re.compile(
        r"(the\s+(document|article|paper|source|author|report)|they\s+(say|noted|wrote)|according\s+to|"
        r"the\s+text\s+(says|reads|notes))",
        re.IGNORECASE,
    )

    def __init__(
        self,
        pool: Optional[SQLiteConnectionPool] = None,
        embedding_service: Optional[Any] = None,
    ) -> None:
        if pool is None:
            pool = SQLiteConnectionPool(str(settings.sqlite_path), max_size=settings.memory_store_pool_size)
        self.pool = pool
        # Optional. When None or when its calls fail, we silently fall back
        # to FTS-only retrieval so memory features still work in
        # environments without a live embedding server.
        self.embedding_service = embedding_service
        # Issue #937: per-process single-flight for backfill runs (all
        # callers inside one process share it; multi-worker deployments
        # each run their own loop — duplicate embed work is idempotent and
        # revision-guarded, so the cost is provider spend only). A
        # module-level asyncio.Lock binds to the first loop that acquires it
        # and raises on later loops (TestClient spins a fresh loop per
        # request), so locks are keyed by the running loop via a weakref
        # map — the same pattern the memories.py route module used before
        # the lock moved here. All three backfill callers (startup task,
        # periodic heal loop, superadmin route) share it. Known wart (r2
        # review RP-5, documented residual): an asyncio.Lock/Semaphore pins
        # its event loop via _LoopBoundMixin's strong _loop ref, so once a
        # primitive bound to a loop is stored here that map entry (and the
        # loop) is immortal for the store's lifetime. Production impact is
        # one lock + one semaphore per worker process (a single loop per
        # worker); only multi-loop hosts (per-request test loops)
        # accumulate more, bounded by the process lifetime.
        self._backfill_locks_guard = threading.Lock()
        self._backfill_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
            weakref.WeakKeyDictionary()
        )
        # Issue #937: store-level embedding-batch semaphore (one bound shared
        # by every backfill run, keyed per loop like the lock).
        self._embed_semaphores_guard = threading.Lock()
        self._embed_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
            weakref.WeakKeyDictionary()
        )
        # Heal-tick work cap (r2 review F-006): the periodic tick holds the
        # single-flight backfill lock for its entire run, so its per-tick
        # row count bounds the lock hold (see backfill_missing_embeddings
        # max_rows). 200 rows x 10s budget / 4 concurrency ~= 500s worst
        # case per tick — bounded, and remaining rows retry on later ticks.
        self._heal_max_rows_per_tick = 200
        # Rotating-window cursor (final-critic FB-006 round 2): with a
        # plain prefix slice, 200 persistently failing NULL rows would
        # occupy every tick's window forever and a healthy row behind
        # them would NEVER be attempted. Each tick starts its window at
        # this cursor and advances it by the window size, so the whole
        # candidate set is eventually covered even when the head of the
        # selection never succeeds.
        self._heal_tick_cursor = 0

    def get_backfill_lock(self) -> asyncio.Lock:
        """Per-event-loop single-flight lock for backfill runs (issue #937).

        Shared by the lifespan startup task, the periodic embed-heal loop,
        and the superadmin backfill route so at most one backfill run is in
        flight per loop.
        """
        loop = asyncio.get_running_loop()
        with self._backfill_locks_guard:
            lock = self._backfill_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._backfill_locks[loop] = lock
            return lock

    def _embed_batch_semaphore(self) -> asyncio.Semaphore:
        """Per-event-loop embed-batch semaphore (issue #937).

        Binds every backfill run on a loop to ONE shared concurrency bound
        of ``embedding_concurrent_batches`` instead of each run minting its
        own semaphore.
        """
        loop = asyncio.get_running_loop()
        with self._embed_semaphores_guard:
            sem = self._embed_semaphores.get(loop)
            if sem is None:
                sem = asyncio.Semaphore(
                    max(1, getattr(settings, "embedding_concurrent_batches", 4))
                )
                self._embed_semaphores[loop] = sem
            return sem

    async def periodic_embed_heal_loop(self, interval: int = 600) -> None:
        """Periodically re-embed NULL-embedding memories (issue #937).

        The third healer for degraded rows (besides the one-shot startup
        backfill task and the superadmin backfill route): a bounded schedule
        that runs ``backfill_missing_embeddings(null_only=True,
        admitted=True)`` once per interval, so a runtime embed failure heals
        itself once the provider recovers — no restart, no superadmin
        action. NULL-only selection keeps a staged embedding rebuild from
        re-embedding valid old-generation rows every tick, and per-row
        EMBEDDING admission (issue #939) keeps the healer inside the shared
        embedding budget. A tick whose single-flight lock is held skips
        quietly (bounded 5s acquire wait); a failing tick logs at WARNING and
        the loop continues; CancelledError breaks the loop for shutdown.
        """
        logger.info(
            "Starting periodic memory embed-heal task (interval: %ds)", interval
        )
        while True:
            try:
                await asyncio.sleep(interval)
                if self.embedding_service is None:
                    continue
                try:
                    async with asyncio.timeout(5):
                        lock = self.get_backfill_lock()
                        await lock.acquire()
                except asyncio.TimeoutError:
                    logger.info(
                        "Memory embed-heal tick skipped: backfill in flight"
                    )
                    continue
                try:
                    summary = await self.backfill_missing_embeddings(
                        null_only=True,
                        admitted=True,
                        # Row cap (r2 review F-006): the tick holds the
                        # single-flight backfill lock for its whole run;
                        # capping the per-tick work bounds the lock hold
                        # (200 rows x 10s budget / 4 concurrency ~= 500s
                        # worst case) so the superadmin route and the
                        # startup task are not excluded for hours. Rows
                        # beyond the cap stay NULL for later ticks.
                        max_rows=self._heal_max_rows_per_tick,
                    )
                    if summary.get("total", 0) > 0:
                        logger.info(
                            "Memory embed-heal tick summary: %s", summary
                        )
                finally:
                    lock.release()
            except asyncio.CancelledError:
                logger.info("Periodic memory embed-heal task cancelled")
                break
            except Exception as exc:  # noqa: BLE001 — keep the loop alive
                logger.warning(
                    "Periodic memory embed-heal failed (will retry next "
                    "tick): %s",
                    exc,
                )

    async def memory_embedding_is_null(self, memory_id: int) -> bool:
        """Return True when the row exists and its embedding is NULL.

        Issue #937: the remember-directive found-existing branch needs the
        embedding status ``find_memory_by_content`` does not select
        (``MemoryRecord`` carries no embedding field). The whole read runs
        on a worker thread via ``asyncio.to_thread`` (final-critic finding
        6: this sits on the chat hot path and the execute must not run on
        the event loop); returns False (no re-embed needed) when the row is
        missing or the embedding columns are absent.
        """

        def _read_sync() -> bool:
            conn = self.pool.get_connection()
            try:
                if not self._has_embedding_columns(conn):
                    return False
                cursor = conn.execute(
                    "SELECT embedding IS NULL FROM memories WHERE id = ?",
                    (memory_id,),
                )
                row = cursor.fetchone()
            finally:
                self.pool.release_connection(conn)
            return bool(row is not None and row[0])

        return await asyncio.to_thread(_read_sync)

    def _has_embedding_columns(self, conn: sqlite3.Connection) -> bool:
        """Detect whether the optional ``embedding`` column is present.

        Cheap and idempotent; SQLite caches table_info results internally.
        """
        cursor = conn.execute("PRAGMA table_info(memories)")
        return any(row[1] == "embedding" for row in cursor.fetchall())

    def evict_expired_memories(self) -> int:
        """Delete expired memories and return the number removed."""
        conn = self.pool.get_connection()
        try:
            cursor = conn.execute(
                "DELETE FROM memories WHERE expires_at IS NOT NULL AND datetime(expires_at) <= datetime('now')"
            )
            conn.commit()
            return int(cursor.rowcount or 0)
        finally:
            self.pool.release_connection(conn)

    async def periodic_eviction_loop(self, interval: int = 300) -> None:
        """Run evict_expired_memories on a fixed interval.

        Designed to be spawned as a background asyncio task at application
        startup so expired-memory cleanup no longer runs on the search hot
        path.  Catches and logs its own errors so the loop never silently
        dies; CancelledError breaks the loop for clean shutdown.
        """
        logger.info("Starting periodic memory eviction task (interval: %ds)", interval)
        while True:
            try:
                await asyncio.sleep(interval)
                removed = await asyncio.to_thread(self.evict_expired_memories)
                if removed:
                    logger.info(
                        "Periodic eviction removed %d expired memories", removed
                    )
            except asyncio.CancelledError:
                logger.info("Periodic memory eviction task cancelled")
                break
            except Exception as exc:  # noqa: BLE001 — keep the loop alive
                logger.warning(
                    "Periodic memory eviction failed (will retry next cycle): %s",
                    exc,
                )

    async def _embed_text_with_outcome(
        self, text: str
    ) -> "tuple[Optional[List[float]], str, str]":
        """Best-effort embed; never raises.

        Returns ``(embedding, outcome, model_used)`` where outcome is
        (issue #515, OBS-004):

          * ``"ok"``      — the provider returned a vector;
          * ``"skipped"`` — no embedding service is wired in or text is empty;
          * ``"failed"``  — the provider raised or returned None.

        ``model_used`` is the model id whose space the vector actually
        lands in — the serving generation's pinned model while a staged
        rebuild is open, live settings otherwise (issue #696). Callers must
        label the stored row with THIS id, not live settings, or the label
        contradicts the vector space and the cutover backfill can neither
        find nor repair the row.
        """
        if not self.embedding_service or not text:
            return None, "skipped", ""
        # Preferred path: ONE pin read feeds both the embed and the label
        # (embed and label cannot straddle a cutover — issue #696 feedback
        # round). Test doubles and older service shapes without the bound
        # method fall back to embed_passage + a separate label read.
        with_label = getattr(self.embedding_service, "embed_passage_with_label", None)

        async def embed():
            if callable(with_label):
                return await with_label(text)
            return await self.embedding_service.embed_passage(text), None

        try:
            if embedding_admission_held():
                embedding, model_used = await embed()
            else:
                async with get_admission_controller().admit(
                    AdmissionClass.EMBEDDING,
                    deadline=bounded_embedding_deadline(
                        settings.admission_deadline_seconds
                    ),
                    foreground=False,
                ) as lease:
                    with mark_embedding_admission(lease):
                        embedding, model_used = await embed()
        except Exception as exc:  # noqa: BLE001 — defensive, optional path
            logger.debug("Memory embedding failed (continuing FTS-only): %s", exc)
            return None, "failed", ""
        if embedding is None:
            return None, "failed", ""
        if model_used is not None:
            return embedding, "ok", model_used
        try:
            model_used = await self.embedding_service.effective_embedding_model()
        except Exception:  # noqa: BLE001 - stub/alternative embedders
            model_used = getattr(settings, "embedding_model", None) or ""
        return embedding, "ok", model_used

    async def embed_query(self, query: str) -> Optional[List[float]]:
        """Compute the QUERY embedding on the CALLER's event loop (issue #712).

        Async callers (RAG engine, memories routes) await this before
        dispatching the synchronous :meth:`search_memories` to a worker
        thread, so no fresh event loop is ever spun against the process-wide
        embedding service's main-loop-bound ``httpx.AsyncClient`` — the
        cross-loop pool corruption that stalled 30-40s on a quarter to half
        of chat turns.

        Best-effort: returns None with an operator-visible WARNING when the
        service raises OR returns a falsy (empty) embedding — both branches
        log, so no dense-memory degradation is silent; never raises.
        """
        if self.embedding_service is None or not query or not query.strip():
            return None
        try:
            if embedding_admission_held():
                query_emb = await self.embedding_service.embed_single(query)
            else:
                async with get_admission_controller().admit(
                    AdmissionClass.EMBEDDING,
                    deadline=bounded_embedding_deadline(
                        settings.admission_deadline_seconds
                    ),
                ) as lease:
                    with mark_embedding_admission(lease):
                        query_emb = await self.embedding_service.embed_single(query)
        except Exception as exc:  # noqa: BLE001 — best effort, observable
            logger.warning(
                "Memory query embedding failed; dense memory search "
                "degraded to FTS-only: %s",
                exc,
            )
            return None
        if not query_emb:
            # A provider that returns an empty vector without raising is the
            # silent half of the dense-degradation class (#712 review PRR-002 /
            # C19): the callers pass query_embedding=None (the "attempted"
            # encoding), so the store's never-attempted tripwire stays quiet —
            # this log is the only operator signal on that path.
            logger.warning(
                "Memory query embedding returned empty; dense memory search "
                "degraded to FTS-only"
            )
            return None
        return query_emb

    def _store_embedding(
        self,
        memory_id: int,
        embedding: Optional[List[float]],
        expected_content: Optional[str] = None,
        model_used: Optional[str] = None,
    ) -> bool:
        """Persist the embedding JSON for a single memory row.

        Returns True when a row was written, False otherwise (nothing to
        store, embedding columns absent, no matching row, or a storage
        error — all logged at debug level).

        Revision guard (issue #515, MEM-001): when ``expected_content`` is
        provided, the UPDATE only matches while the row's content still
        equals the content the embedding was computed from. A
        late-arriving embedding for since-replaced content updates 0 rows
        and cannot clobber the current row state. When ``expected_content``
        is None the write is unguarded (legacy/administrative callers).
        """
        if embedding is None:
            return False
        try:
            payload = json.dumps(embedding)
            # Label with the model whose space the vector actually occupies
            # (the serving pin during a staged rebuild — issue #696), NOT
            # live settings: a mismatched label makes the cutover backfill
            # (which selects embedding_model != current) unable to find or
            # repair the row. Callers that predate the pin pass None and
            # keep the live-settings label.
            model = model_used or getattr(settings, "embedding_model", None) or ""
            conn = self.pool.get_connection()
            try:
                if not self._has_embedding_columns(conn):
                    return False
                if expected_content is not None:
                    cursor = conn.execute(
                        "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ? AND content = ?",
                        (payload, model, memory_id, expected_content),
                    )
                else:
                    cursor = conn.execute(
                        "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ?",
                        (payload, model, memory_id),
                    )
                written = cursor.rowcount > 0
                conn.commit()
                return written
            finally:
                self.pool.release_connection(conn)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to store memory embedding (id=%s): %s", memory_id, exc)
            return False

    def close_all(self) -> None:
        """Close all connections in this MemoryStore's dedicated pool."""
        self.pool.close_all()

    async def embed_and_store(self, memory_id: int, content: str) -> str:
        """Public helper: compute and persist the embedding for an existing memory.

        Useful for backfilling memories that pre-date the embedding column,
        or for re-running after the embedding model changes. No-op (returns
        ``"skipped"``) if no embedding service is configured.

        ``content`` doubles as the revision guard: the computed embedding is
        only written while the row's content still equals ``content``
        (issue #515, MEM-001), so a late completion for old content cannot
        overwrite the embedding of an already-updated row.

        Returns the outcome string (issue #515, OBS-004):

          * ``"stored"`` — embedding computed and the row was written;
          * ``"failed"`` — the provider raised/returned None, or the row
            write did not commit (including the revision guard rejecting a
            late old-content write);
          * ``"skipped"`` — no embedding service is wired in or content is
            empty.
        """
        embedding, outcome, model_used = await self._embed_text_with_outcome(content)
        if embedding is None:
            return outcome
        written = await asyncio.to_thread(
            self._store_embedding, memory_id, embedding, content, model_used
        )
        return "stored" if written else "failed"

    async def backfill_missing_embeddings(
        self,
        batch_size: int = 50,
        null_only: bool = False,
        admitted: bool = False,
        max_rows: "int | None" = None,
    ) -> dict:
        """Idempotent backfill: embed memories that have no embedding or whose
        embedding was generated by a different model than the current one.

        Runs in the background; does not block startup. If the embedding service
        is unavailable the run is logged as skipped and FTS fallback remains intact.

        Returns a summary dict with counts of processed/skipped/failed rows.
        ``processed`` counts ONLY rows whose embedding was actually written
        (issue #515, OBS-004); provider exceptions, provider None results, and
        revision-guard-rejected writes count as ``failed``, and rows never
        attempted (no service / empty content) count as ``skipped``.

        Issue #937: ``null_only=True`` restricts the selection to rows whose
        embedding IS NULL (dropping the model-mismatch arm) — the periodic
        healer's path, so a staged embedding rebuild (live model NEW, serving
        pin OLD) can never make every tick re-embed the same valid
        old-generation rows forever. ``admitted=True`` (also the healer's
        path) wraps EACH row's embed in the #939 EMBEDDING admission +
        ``memory_embed_budget_seconds`` window — one lease per concurrent
        backfill run would let N simultaneous provider calls hold a single
        budget slot — and adds a ``deferred`` summary key for rows the
        budget turned away (a later tick retries them). The default
        ``admitted=False`` keeps the startup task's and the superadmin
        route's summary shape byte-identical (processed/skipped/failed/
        total only).

        ``max_rows`` (r2 review F-006): bounds how many selected rows ONE
        run processes. The periodic heal tick passes a cap because it holds
        the store-level single-flight backfill lock for its ENTIRE run and
        the other two callers (startup task, superadmin route) wait on that
        lock with no timeout of their own — an uncapped backlog against a
        slow provider held the lock for hours (5000 rows x 10s budget / 4
        concurrency ~= 3.5h). Rows beyond the cap stay NULL and are picked
        up by later ticks (the deferred-retry mechanism). The startup task
        and the route keep the default (uncapped) run shape.
        """
        from app.config import settings as _settings

        current_model = _settings.embedding_model
        summary: dict = {"processed": 0, "skipped": 0, "failed": 0, "total": 0}
        if admitted:
            summary["deferred"] = 0

        if self.embedding_service is None:
            logger.info("Memory embedding backfill skipped: no embedding service configured")
            return summary

        conn = await self.pool.get_connection_async()
        try:
            if not self._has_embedding_columns(conn):
                logger.info("Memory embedding backfill skipped: embedding columns not present")
                return summary

            if null_only:
                cursor = conn.execute(
                    "SELECT id, content FROM memories WHERE embedding IS NULL"
                )
            else:
                cursor = conn.execute(
                    "SELECT id, content FROM memories WHERE embedding IS NULL OR embedding_model IS NULL OR embedding_model != ?",
                    (current_model,),
                )
            rows = cursor.fetchall()
        finally:
            self.pool.release_connection(conn)

        if max_rows is not None and len(rows) > max_rows:
            # Rotating window (final-critic round 2): a plain prefix slice
            # lets persistently failing rows monopolize every tick (the
            # selection is unordered-NULL, so the same prefix would be
            # re-sliced forever and rows behind it starve). The window
            # starts at the cursor and wraps, and the cursor advances by
            # the window size each capped tick, so every selected row is
            # attempted within len(rows)/max_rows ticks regardless of how
            # many earlier rows keep failing.
            start = self._heal_tick_cursor % len(rows)
            window = rows[start:start + max_rows]
            if len(window) < max_rows:
                window = window + rows[: max_rows - len(window)]
            self._heal_tick_cursor = (start + len(window)) % len(rows)
            logger.info(
                "Memory embedding backfill capped to %d of %d selected rows "
                "(rotating window from offset %d; every row is attempted "
                "across successive ticks)",
                max_rows,
                len(rows),
                start,
            )
            rows = window

        summary["total"] = len(rows)
        if not rows:
            logger.info("Memory embedding backfill: nothing to do (all memories up to date)")
            return summary

        logger.info(
            "Memory embedding backfill starting: %d memories need embedding (model=%s)",
            len(rows),
            current_model,
        )

        for i in range(0, len(rows), batch_size):
            batch = rows[i : i + batch_size]
            # Gather embed_and_store coroutines concurrently within each batch
            # (E2-4): the previous sequential await issued one embedding HTTP
            # round-trip at a time. Bound concurrency with a Semaphore reusing
            # the embedding batch limit; return_exceptions preserves per-memory
            # error handling. The semaphore is store-level (issue #937) so
            # overlapping runs share one bound instead of each minting its
            # own.
            sem = self._embed_batch_semaphore()

            # Each row's content was read at selection time; embed_and_store
            # uses it as the revision guard's expected content (issue #515,
            # MEM-001). A row whose content changed after selection has its
            # write honestly rejected below — it keeps a NULL embedding and
            # is picked up again by the next backfill run with fresh content.
            async def _embed_one(mid: int, text: str) -> str:
                async with sem:
                    if not admitted:
                        return await self.embed_and_store(mid, text)
                    # Per-row admission (issue #937, #939 budget): the same
                    # pattern as the query-side precompute — ONE timeout
                    # window covers the admission acquire AND the embed
                    # await; a saturated budget or an expired window defers
                    # THIS row and the batch continues with the rest.
                    from app.services.admission import (
                        AdmissionClass,
                        AdmissionRejected,
                        get_admission_controller,
                    )

                    try:
                        async with asyncio.timeout(
                            _settings.memory_embed_budget_seconds
                        ):
                            async with get_admission_controller().admit(
                                AdmissionClass.EMBEDDING,
                                # Background-class lane (r2 review F-005):
                                # the healer is a periodic background task;
                                # every other background processor in the
                                # repo passes foreground=False here. With
                                # the default foreground=True the tick's
                                # leases queue in the foreground lane and
                                # contend with the interactive query
                                # precompute on the shared 4-slot budget.
                                foreground=False,
                            ) as lease:
                                with mark_embedding_admission(lease):
                                    return await self.embed_and_store(mid, text)
                    except asyncio.TimeoutError:
                        return "deferred:budget"
                    except AdmissionRejected:
                        return "deferred:admission"

            results = await asyncio.gather(
                *(_embed_one(memory_id, content) for memory_id, content in batch),
                return_exceptions=True,
            )
            for (memory_id, _content), res in zip(batch, results):
                if isinstance(res, (Exception, asyncio.CancelledError)):
                    logger.warning("Backfill failed for memory %d: %s", memory_id, res)
                    summary["failed"] += 1
                elif res == "stored":
                    summary["processed"] += 1
                elif res == "failed":
                    summary["failed"] += 1
                elif isinstance(res, str) and res.startswith("deferred:"):
                    # Landed-write re-check (r2 review F-009, probe-proven):
                    # asyncio.timeout can expire while the to_thread DB
                    # write is still in flight — the worker thread completes
                    # its commit after the awaiting coroutine was cancelled,
                    # so the row may be EMBEDDED even though the coroutine
                    # saw the timeout. Count it processed instead of
                    # deferred when the write landed; the "a later run
                    # retries it" log below is only true while the row is
                    # still NULL.
                    landed_write = not await self.memory_embedding_is_null(
                        memory_id
                    )
                    if landed_write:
                        summary["processed"] += 1
                    else:
                        # isinstance guard (final-critic finding 7): a mocked
                        # or wrapped embed helper returning a non-string must
                        # land in the skipped arm, never raise AttributeError
                        # here; .get tolerates an admitted-arm string
                        # surfacing under a default (non-admitted) summary
                        # shape.
                        summary["deferred"] = summary.get("deferred", 0) + 1
                        logger.info(
                            "Backfill deferred memory %d (%s); a later run retries it",
                            memory_id,
                            res.split(":", 1)[1],
                        )
                else:
                    # "skipped" (and any unexpected outcome from wrapped or
                    # mocked embed helpers) — nothing was written.
                    summary["skipped"] += 1

            logger.info(
                "Memory embedding backfill progress: %d/%d done",
                min(i + batch_size, len(rows)),
                len(rows),
            )
            # Yield control between batches so we don't starve other coroutines
            await asyncio.sleep(0)

        logger.info(
            "Memory embedding backfill complete: processed=%d failed=%d skipped=%d",
            summary["processed"],
            summary["failed"],
            summary["skipped"],
        )
        return summary

    @with_retry(max_attempts=3, retry_exceptions=(sqlite3.Error,), raise_last_exception=True)
    def find_memory_by_content(
        self,
        content: str,
        source: str,
        vault_id: Optional[int],
    ) -> Optional[MemoryRecord]:
        """Exact-match lookup for an already-stored memory (issue #688).

        The "remember ..." chat directive persists without an idempotency key;
        re-sending the same directive for the same vault must not duplicate the
        row. The key is (content, source, vault_id) with `IS ?` binds so a NULL
        vault compares NULL-safe. Only non-expiring rows dedupe: the directive
        itself never sets ``expires_at``, and an expired (or expiring) row is
        invisible to retrieval and swept by eviction, so confirming it would
        claim "Memory stored" for a memory the user can never retrieve.
        Read-only; no FTS involved.
        """
        if not content or not content.strip():
            return None
        # Personal rows never dedupe a directive (issue #1168): the directive
        # writes a vault/global memory, and confirming someone's personal row
        # would claim "Memory stored" for a memory no other reader can use.
        sql = (
            "SELECT id, content, category, tags, source, vault_id, importance, "
            "expires_at, created_at, updated_at, scope, created_by FROM memories "
            "WHERE content = ? AND source = ? AND vault_id IS ? "
            "AND scope IS NOT 'personal' "
            "AND expires_at IS NULL"
        )
        conn = self.pool.get_connection()
        try:
            row = conn.execute(sql, (content, source, vault_id)).fetchone()
        finally:
            self.pool.release_connection(conn)
        if row is None:
            return None
        return MemoryRecord(
            id=row[0],
            content=row[1],
            category=row[2],
            tags=row[3],
            source=row[4],
            vault_id=row[5],
            importance=float(0.5 if row[6] is None else row[6]),
            expires_at=row[7],
            created_at=row[8],
            updated_at=row[9],
            scope=row[10],
            created_by=row[11],
        )

    def add_memory(
        self,
        content: str,
        category: Optional[str] = None,
        tags: Optional[str] = None,
        source: Optional[str] = None,
        vault_id: Optional[int] = None,
        importance: float = 0.5,
        expires_at: Optional[str] = None,
        scope: Optional[str] = None,
        created_by: Optional[int] = None,
    ) -> MemoryRecord:
        if not content or not content.strip():
            raise MemoryStoreError("Memory content cannot be empty")
        resolved_scope = resolve_memory_scope(scope, vault_id, created_by)

        sql = """
        INSERT INTO memories (content, category, tags, source, vault_id, importance, expires_at, scope, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """

        @with_retry(max_attempts=3, retry_exceptions=(sqlite3.Error,), raise_last_exception=True)
        def _insert_and_commit(conn):
            cursor = conn.execute(
                sql,
                (
                    content, category, tags, source, vault_id, importance,
                    expires_at, resolved_scope, created_by,
                ),
            )
            conn.commit()
            return cursor.lastrowid

        conn = self.pool.get_connection()
        try:
            # Only the INSERT+commit is retried (A5-1): the post-commit
            # SELECT-back below is NOT inside @with_retry, so a sqlite3.Error
            # on the read cannot re-run the already-committed INSERT and
            # create a duplicate row + FTS entry.
            memory_id = _insert_and_commit(conn)
            if memory_id is None:
                raise MemoryStoreError("Failed to insert memory")
            # Fetch created_at, updated_at, and vault_id for the inserted row
            cursor = conn.execute(
                "SELECT created_at, updated_at, vault_id, importance, expires_at, scope, created_by "
                "FROM memories WHERE id = ?",
                (memory_id,),
            )
            row = cursor.fetchone()
            created_at = row[0] if row else None
            updated_at = row[1] if row else None
            retrieved_vault_id = row[2] if row else None
            retrieved_importance = row[3] if row else importance
            retrieved_expires_at = row[4] if row else expires_at
            retrieved_scope = row[5] if row else resolved_scope
            retrieved_created_by = row[6] if row else created_by
        finally:
            self.pool.release_connection(conn)

        # No inline embedding here (issue #712): computing one synchronously
        # would require spinning a fresh event loop on this (possibly worker)
        # thread against the main-loop-bound embedding client — the stall
        # vector this fix removes. Async callers embed via
        # ``embed_and_store`` right after the row write (memories.py routes,
        # the chat remember-directive path). A caller that misses it leaves a
        # FTS-only row; the startup backfill task, the periodic embed-heal
        # loop (issue #937), and the superadmin backfill route heal it.
        return MemoryRecord(
            id=memory_id,
            content=content,
            category=category,
            tags=tags,
            source=source,
            vault_id=retrieved_vault_id,
            # None-guard (not truthiness) so importance 0.0 round-trips
            # instead of being coerced to the 0.5 default (issue #515, MEM-002).
            importance=float(0.5 if retrieved_importance is None else retrieved_importance),
            expires_at=retrieved_expires_at,
            created_at=created_at,
            updated_at=updated_at,
            scope=retrieved_scope,
            created_by=retrieved_created_by,
        )

    @with_retry(max_attempts=3, retry_exceptions=(sqlite3.Error,), raise_last_exception=True)
    def update_memory_content(self, memory_id: int, new_content: str) -> None:
        """Update a memory's content and reset its embedding to NULL.

        No inline re-embed (issue #712): the old synchronous bridge span a
        fresh event loop against the main-loop-bound embedding client.
        Callers that care about dense recall for the updated row follow up
        with ``await embed_and_store(memory_id, new_content)`` on their own
        loop (the update route already does; FTS stays authoritative for
        un-embedded rows in the meantime).
        """
        if not new_content or not new_content.strip():
            raise MemoryStoreError("Memory content cannot be empty")
        conn = self.pool.get_connection()
        try:
            if self._has_embedding_columns(conn):
                conn.execute(
                    "UPDATE memories SET content = ?, embedding = NULL, embedding_model = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (new_content, memory_id),
                )
            else:
                conn.execute(
                    "UPDATE memories SET content = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (new_content, memory_id),
                )
            conn.commit()
        finally:
            self.pool.release_connection(conn)

    @with_retry(max_attempts=3, retry_exceptions=(sqlite3.Error,), raise_last_exception=True)
    def delete_memory(self, memory_id: int) -> None:
        """Delete a memory row. The embedding is implicitly removed via the
        same row delete; FTS5 cleanup is handled by the existing trigger.
        """
        conn = self.pool.get_connection()
        try:
            conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            conn.commit()
        finally:
            self.pool.release_connection(conn)

    @with_retry(max_attempts=3, retry_exceptions=(sqlite3.Error,), raise_last_exception=True)
    def _fts_search(
        self,
        query: str,
        limit: int,
        vault_id: Optional[int],
        include_global: bool = False,
        user_id: Optional[int] = None,
    ) -> List[MemoryRecord]:
        """FTS5 lexical search. Returns up to ``limit`` rows ordered by rank.

        Always works (no embedding service required). Used both as the
        primary path when no embedding service is configured and as one
        side of the hybrid fusion when one is.

        Vault scoping:
            ``vault_id=None`` — scan ALL vaults (admin/global mode, no filter).
            ``vault_id=<int>`` — filter to that vault. When
            ``include_global=True`` (admin caller), global memories
            (``vault_id IS NULL``) are also returned alongside the vault's
            own rows; when ``include_global=False`` (default — non-admin
            caller), only the vault's own rows are returned. This default
            prevents a non-admin member of vault N from reading global
            memories via the ``OR vault_id IS NULL`` union (issue #404,
            MEDIUM-11).

        Personal scope (issue #1168): a ``scope = 'personal'`` row is
        returned only when ``user_id`` is its author (``created_by``), and —
        in vault mode — only when it carries this vault or no vault. Its
        vault_id never makes it visible to other readers of that vault, and
        global mode excludes every personal row but the caller's own. A
        ``None`` user_id matches no personal row (fail-closed).
        """
        if not query or not query.strip():
            return []

        # Tokenize via the SHARED Unicode tokenizer (issue #515 convergence,
        # completed here by issue #712): CJK and accented query terms survive
        # (the old ASCII-only regex silently discarded them) and punctuation
        # plus bare FTS5 operator words are neutralized to literal prefix
        # terms. Since issue #940 the builder filters stop words BEFORE every
        # cap (we pass our set down), so a stop-word-heavy question is bounded
        # by its CONTENT terms — a query with arbitrarily many leading stop
        # words keeps every content term — and only then is the memory-search
        # term cap applied (the [:8] slice below, the deliberate
        # 8-content-term cap).
        match_tokens = build_fts_match_query(
            query, max_tokens=64, stop_words=_FTS_STOP_WORDS
        ).split()
        tokens = [
            t
            for t in match_tokens
            if t[:-1] not in _FTS_STOP_WORDS  # builder emits tok* (lowercased)
        ][:8]
        if not tokens:
            return []
        sanitized_query = " ".join(tokens)

        conn = self.pool.get_connection()
        try:
            try:
                if vault_id is None:
                    sql = """
                    SELECT m.id, m.content, m.category, m.tags, m.source, m.vault_id, m.importance, m.expires_at, m.created_at, m.updated_at, f.rank, m.scope, m.created_by
                    FROM memories_fts f
                    JOIN memories m ON f.rowid = m.id
                    WHERE memories_fts MATCH ?
                    AND (m.scope IS NOT 'personal' OR m.created_by = ?)
                    AND (m.expires_at IS NULL OR datetime(m.expires_at) > datetime('now'))
                    ORDER BY rank
                    LIMIT ?
                    """
                    params: tuple = (sanitized_query, user_id, limit)
                else:
                    # Two static SQL branches (no f-string interpolation) so
                    # bandit B608 does not flag string-based query building.
                    # The include_global flag toggles the same
                    # ``OR vault_id IS NULL`` clause in BOTH FTS and dense
                    # search (RRF fusion safety — mismatched candidate
                    # universes between the two arms would produce
                    # nonsensical fused rankings). When False (non-admin
                    # caller), only the vault's own rows are returned,
                    # preventing cross-tenant leakage of global memories
                    # (issue #404, MEDIUM-11).
                    if include_global:
                        sql = """
                        SELECT m.id, m.content, m.category, m.tags, m.source, m.vault_id, m.importance, m.expires_at, m.created_at, m.updated_at, f.rank, m.scope, m.created_by
                        FROM memories_fts f
                        JOIN memories m ON f.rowid = m.id
                        WHERE memories_fts MATCH ?
                        AND (
                            (m.scope IS NOT 'personal' AND (m.vault_id = ? OR m.vault_id IS NULL))
                            OR (m.scope = 'personal' AND m.created_by = ?
                                AND (m.vault_id = ? OR m.vault_id IS NULL))
                        )
                        AND (m.expires_at IS NULL OR datetime(m.expires_at) > datetime('now'))
                        ORDER BY rank
                        LIMIT ?
                        """
                    else:
                        sql = """
                        SELECT m.id, m.content, m.category, m.tags, m.source, m.vault_id, m.importance, m.expires_at, m.created_at, m.updated_at, f.rank, m.scope, m.created_by
                        FROM memories_fts f
                        JOIN memories m ON f.rowid = m.id
                        WHERE memories_fts MATCH ?
                        AND (
                            (m.scope IS NOT 'personal' AND m.vault_id = ?)
                            OR (m.scope = 'personal' AND m.created_by = ?
                                AND (m.vault_id = ? OR m.vault_id IS NULL))
                        )
                        AND (m.expires_at IS NULL OR datetime(m.expires_at) > datetime('now'))
                        ORDER BY rank
                        LIMIT ?
                        """
                    params = (sanitized_query, vault_id, user_id, vault_id, limit)

                cursor = conn.execute(sql, params)
                rows = cursor.fetchall()
            except sqlite3.Error as e:
                raise MemoryStoreError(f"FTS query failed: {e}")
        finally:
            self.pool.release_connection(conn)

        records: List[MemoryRecord] = []
        for row in rows:
            record = MemoryRecord(
                id=row[0],
                content=row[1],
                category=row[2],
                tags=row[3],
                source=row[4],
                vault_id=row[5],
                # None-guard (not truthiness) so importance 0.0 round-trips
                # instead of being coerced to the 0.5 default (issue #515,
                # MEM-002). float() still accepts str/bytes values from rows.
                importance=float(0.5 if row[6] is None else row[6]),
                expires_at=row[7],
                created_at=row[8],
                updated_at=row[9],
                score=row[10],
                score_type="fts",
                scope=row[11],
                created_by=row[12],
            )
            records.append(record)
        return records

    def _dense_search(
        self,
        query_embedding: List[float],
        limit: int,
        vault_id: Optional[int],
        candidate_ids: Optional[List[int]] = None,
        include_global: bool = False,
        user_id: Optional[int] = None,
    ) -> List[MemoryRecord]:
        """Cosine-similarity dense search across vault-scoped memories.

        Returns up to ``limit`` rows ordered by similarity descending.
        Memories without a stored embedding are skipped. Performs the
        comparison in Python to avoid a vector extension dependency —
        memory volume per vault is typically small (< 10k rows).

        When ``candidate_ids`` is provided, only memories with those IDs
        are considered (pre-filtered by FTS search). Otherwise all memories
        with embeddings are considered.

        Vault scoping:
            ``vault_id=None`` — scan ALL vaults (admin/global mode, no filter).
            ``vault_id=<int>`` — filter to that vault. When
            ``include_global=True`` (admin caller), global memories
            (``vault_id IS NULL``) are also returned; when
            ``include_global=False`` (default — non-admin caller), only the
            vault's own rows are returned (issue #404, MEDIUM-11). The flag
            toggles the identical ``OR vault_id IS NULL`` clause used by
            ``_fts_search`` so RRF fusion sees matching candidate universes.

        Personal scope (issue #1168): identical to ``_fts_search`` — a
        personal row surfaces only for its author (``user_id``), so both
        fusion arms see the same candidate universe.
        """
        if not query_embedding:
            return []

        conn = self.pool.get_connection()
        try:
            if not self._has_embedding_columns(conn):
                return []
            if vault_id is None:
                sql = """
                SELECT id, content, category, tags, source, vault_id, importance, expires_at, created_at, updated_at, embedding, scope, created_by
                FROM memories
                WHERE embedding IS NOT NULL
                  AND (scope IS NOT 'personal' OR created_by = ?)
                  AND (expires_at IS NULL OR datetime(expires_at) > datetime('now'))
                """
                params: tuple = (user_id,)
            else:
                # Two static SQL branches (no f-string interpolation) so bandit
                # B608 is not triggered. The include_global flag toggles the
                # identical ``OR vault_id IS NULL`` clause used by _fts_search
                # so RRF fusion sees matching candidate universes.
                if include_global:
                    sql = """
                    SELECT id, content, category, tags, source, vault_id, importance, expires_at, created_at, updated_at, embedding, scope, created_by
                    FROM memories
                    WHERE embedding IS NOT NULL
                      AND (
                          (scope IS NOT 'personal' AND (vault_id = ? OR vault_id IS NULL))
                          OR (scope = 'personal' AND created_by = ?
                              AND (vault_id = ? OR vault_id IS NULL))
                      )
                      AND (expires_at IS NULL OR datetime(expires_at) > datetime('now'))
                    """
                else:
                    sql = """
                    SELECT id, content, category, tags, source, vault_id, importance, expires_at, created_at, updated_at, embedding, scope, created_by
                    FROM memories
                    WHERE embedding IS NOT NULL
                      AND (
                          (scope IS NOT 'personal' AND vault_id = ?)
                          OR (scope = 'personal' AND created_by = ?
                              AND (vault_id = ? OR vault_id IS NULL))
                      )
                      AND (expires_at IS NULL OR datetime(expires_at) > datetime('now'))
                    """
                params = (vault_id, user_id, vault_id)
            if candidate_ids:
                placeholders = ','.join('?' * len(candidate_ids))
                sql += f" AND id IN ({placeholders})"
                params += tuple(candidate_ids)
                sql += " ORDER BY id DESC LIMIT ?"
                params += (limit * 3,)
            else:
                # Full scan: bounded by ``memory_dense_max_candidates`` (ordered by
                # recency before similarity ranking) to prevent unbounded Python-side
                # cosine work while giving semantic recall a wide pool. Dense is now
                # the sole semantic-recall path (no longer pre-filtered to FTS hits),
                # so this bound is the recall ceiling for very large vaults.
                sql += " ORDER BY id DESC LIMIT ?"
                params += (max(limit * 3, settings.memory_dense_max_candidates),)
            rows = conn.execute(sql, params).fetchall()
        finally:
            self.pool.release_connection(conn)

        # Vectorize the cosine scan with numpy (E1-2): the previous per-row
        # pure-Python scalar loop over up to memory_dense_max_candidates rows
        # ran on every RAG query. Parse vectors, drop malformed/missing ones,
        # then compute all similarities in a single matrix operation.
        min_sim = settings.memory_dense_min_similarity if settings.memory_relevance_filter_enabled else 0.0
        _expected_dim = len(query_embedding)
        candidate_rows = []
        candidate_vecs = []
        for row in rows:
            try:
                vec = json.loads(row[10]) if row[10] else None
            except (TypeError, json.JSONDecodeError):
                vec = None
            if not isinstance(vec, list) or not vec:
                continue
            # Drop dimension-mismatched vectors BEFORE assembling the matrix:
            # np.asarray(..., dtype=float64) would raise on a ragged list, and
            # a length-mismatched vector yields 0.0 similarity anyway (strict
            # length guard). Filtering here keeps the batch homogeneous and
            # restores the pre-vectorization graceful handling of a stale/odd
            # row (e.g. after an embedding-model migration).
            if len(vec) != _expected_dim:
                continue
            candidate_rows.append(row)
            candidate_vecs.append(vec)

        scored: List[MemoryRecord] = []
        if candidate_rows:
            query_vec = np.asarray(query_embedding, dtype=np.float64)
            mat = np.asarray(candidate_vecs, dtype=np.float64)
            sims = _numpy_cosine_to_rows(query_vec, mat)
            for row, sim in zip(candidate_rows, sims):
                if sim <= min_sim:
                    continue
                scored.append(
                    MemoryRecord(
                        id=row[0],
                        content=row[1],
                        category=row[2],
                        tags=row[3],
                        source=row[4],
                        vault_id=row[5],
                        # None-guard (not truthiness) so importance 0.0
                        # round-trips instead of being coerced to the 0.5
                        # default (issue #515, MEM-002). float() still
                        # accepts str/bytes values from rows.
                        importance=float(0.5 if row[6] is None else row[6]),
                        expires_at=row[7],
                        created_at=row[8],
                        updated_at=row[9],
                        score=float(sim),
                        score_type="dense",
                        scope=row[11],
                        created_by=row[12],
                    )
                )
        scored.sort(key=lambda r: (r.score or 0.0), reverse=True)
        return scored[:limit]

    def search_memories(
        self,
        query: str,
        limit: int = 5,
        vault_id: Optional[int] = None,
        include_global: bool = False,
        query_embedding: Optional[List[float]] = _UNSET_QUERY_EMBEDDING,
        user_id: Optional[int] = None,
    ) -> List[MemoryRecord]:
        """Hybrid memory retrieval: FTS5 lexical + dense semantic + RRF fusion.

        Dense arm (issue #712): the query embedding must be PRECOMPUTED by
        the caller on its own event loop (``await embed_query(query)``) and
        passed via ``query_embedding`` — this sync method never spins a
        fresh event loop against the main-loop-bound embedding client.
        Passing ``query_embedding=None`` records that the caller attempted
        the precompute and it failed (``embed_query`` already logged the
        WARNING); omitting the parameter entirely while an embedding
        service is configured logs a WARNING because the dense arm is being
        skipped without an attempt (API misuse signal).

        Falls back to FTS-only when:
          * no embedding service is configured;
          * no precomputed query embedding was supplied (or it failed);
          * no memory rows in the vault have stored embeddings.

        ``score_type`` on returned records reflects which path produced
        them: ``"rrf"`` when fusion happened, ``"fts"`` or ``"dense"``
        otherwise.

        ``include_global`` controls whether global (``vault_id IS NULL``)
        memories are returned alongside a vault's own rows when
        ``vault_id`` is set. Defaults to ``False`` (secure — non-admin
        callers must not see global memories). Admin code paths pass
        ``True``. The flag is applied identically to both FTS and dense
        arms so RRF fusion sees matching candidate universes (issue #404,
        MEDIUM-11). It has no effect when ``vault_id`` is None.

        ``user_id`` is the asking user (issue #1168): personal memories are
        returned only to their author, in both arms. Callers that answer for a
        user MUST pass it; omitting it (``None``) excludes every personal
        memory — fail-closed, never another user's.
        """
        # FTS results — always run.
        fts_records = self._fts_search(
            query, limit, vault_id, include_global, user_id=user_id
        )

        # Dense results — best-effort over the PRECOMPUTED query embedding,
        # run on the caller's chosen thread; never embeds here (issue #712).
        if query_embedding is _UNSET_QUERY_EMBEDDING:
            if (
                self.embedding_service is not None
                and query
                and query.strip()
            ):
                logger.warning(
                    "Memory dense search skipped: no precomputed query "
                    "embedding supplied (callers must await "
                    "MemoryStore.embed_query on their event loop)"
                )
            query_embedding = None
        dense_records: List[MemoryRecord] = []
        if query_embedding:
            # Run dense UNFILTERED (no candidate_ids restriction) so a
            # semantically-relevant memory sharing no lexical tokens with the
            # query can still surface. Previously dense was pre-filtered to the
            # FTS hit set, which made semantic-only recall impossible whenever
            # FTS returned any candidate. RRF fusion below still rewards
            # memories found by both arms.
            dense_records = self._dense_search(
                query_embedding,
                limit,
                vault_id,
                include_global=include_global,
                user_id=user_id,
            )

        # No dense path → return FTS as-is.
        if not dense_records:
            return fts_records[:limit]
        # No FTS path → return dense as-is.
        if not fts_records:
            return dense_records[:limit]

        # Both populated — fuse via RRF on memory id.
        fts_dicts = [{"id": str(r.id), "_rec": r} for r in fts_records]
        dense_dicts = [{"id": str(r.id), "_rec": r} for r in dense_records]
        fused = rrf_fuse(
            [fts_dicts, dense_dicts],
            k=settings.memory_rrf_k,
            limit=limit,
        )
        min_rrf = settings.memory_rrf_min_score if settings.memory_relevance_filter_enabled else 0.0
        out: List[MemoryRecord] = []
        for f in fused:
            rrf_score = float(f.get("_rrf_score", 0.0))
            if rrf_score <= min_rrf:
                continue
            rec: MemoryRecord = f["_rec"]
            # Replace the path-specific score with the fused RRF score so
            # callers see a single, ordering-meaningful value.
            rec.score = rrf_score
            rec.score_type = "rrf"
            out.append(rec)
        return out

    def detect_memory_intent(self, text: str) -> Optional[str]:
        """Detect a memory-store directive in user text.

        Recognises imperative phrasings ("remember that…", "don't forget
        to…", "keep in mind…", "note that…", "save as memory: …", "my
        preference is…"). Returns the captured body with trailing
        punctuation stripped, or ``None`` when no directive is present
        OR when the text is structured like a quotation/description of
        someone else's note (heuristic guard against false positives in
        document-content contexts).
        """
        if not text or not text.strip():
            return None

        # Heuristic quote-guard (A5-2): suppress capture when the text is
        # *quoting* or *describing* external content that contains a memory
        # directive. Two signals:
        #   (a) Quotation punctuation near a quote-guard phrase
        #       (colon/quote chars) — the original guard, kept.
        #   (b) An attribution-verb-+"that" construction immediately preceding
        #       the directive (e.g. "the report notes that, remember to…",
        #       "the document says that note that…"). This is the specific
        #       quoting-content signal the comma-attribution gap missed,
        #       without the over-suppression that adding bare "," would cause.
        # "According to my calendar, remember to call mom" is intentionally NOT
        # suppressed: "according to" without a following "that"-clause is the
        # user's own justification, not a quotation of external content.
        _ATTRIBUTION_PRECEDE_WINDOW = 80
        _ATTRIBUTION_THAT_RE = re.compile(
            r"\b(?:notes?|says|said|wrote|reads?|states?|mentions?)\s+that\b",
            re.IGNORECASE,
        )

        guard_match = self._QUOTE_GUARD_RE.search(text)
        if guard_match:
            window = text[max(0, guard_match.start() - 8) : guard_match.end() + 60]
            if any(ch in window for ch in (':', '"', "'", "“", "”")):
                return None

        # Try each pattern in declaration order; return the first hit so
        # earlier (more imperative) phrasings win when multiple match.
        for pattern in self.MEMORY_PATTERNS:
            match = pattern.search(text)
            if match and match.groupdict().get("memory"):
                memory_content = match.group("memory").strip()
                # Strip wrapping quotes / trailing punctuation that the
                # capture preserved.
                memory_content = memory_content.strip("\"'“”‘’ \t\n")
                memory_content = memory_content.rstrip(".!?,;:")
                memory_content = memory_content.strip()
                if not memory_content:
                    continue
                # Attribution-verb-+"that" preceding the directive within a
                # bounded window ⇒ the directive is embedded in described
                # external content, not a user directive.
                window_before = text[max(0, match.start() - _ATTRIBUTION_PRECEDE_WINDOW) : match.start()]
                if _ATTRIBUTION_THAT_RE.search(window_before):
                    return None
                return memory_content
        return None



