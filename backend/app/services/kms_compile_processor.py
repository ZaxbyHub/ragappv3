"""
KMSCompileProcessor: asyncio background worker that drains kms_compile_jobs.

Single worker per process. Polls every POLL_INTERVAL seconds.
On startup, resets orphaned 'running' jobs back to 'pending' (crash recovery).
All DB work runs in threads via asyncio.to_thread() since SQLite is sync.

"Compiling" a KMS entry is deterministic: for an ingested document it creates
(or refreshes) a user-curatable kms_entries row from the file's parsed_text so
the document content becomes browsable and full-text searchable in the KMS
without going through the RAG pipeline.
"""

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Optional

from app.config import settings
from app.services.admission import AdmissionClass, get_admission_controller
from app.services.content_classifiers import (
    document_has_qualifying_items,
    entry_summary,
)
from app.services.job_lease import JobLease

if TYPE_CHECKING:
    from app.models.database import SQLiteConnectionPool

logger = logging.getLogger(__name__)

POLL_INTERVAL = 5  # seconds between polls when queue is empty
MAX_RETRIES = 3    # max automatic retries before a job is permanently failed

# Issue #792: the error code handed to _fail_job when a dispatch raises.
# GET /kms/jobs returns that column to any vault reader, so it carries this
# stable code only — the full exception text stays in the server log via
# logger.exception above (same convention as the #562 ingest error codes and
# draft_job_processor's CODE_* set; KMS has no SSE stream to fan out to, and
# the lease cap settles it as "attempt_cap_exceeded: <this code>").
FAILED_ERROR_CODE = "COMPILE_FAILED: KMS compile dispatch failed; see server logs"

# Issue #792 feedback: the error code for a claimed job whose payload_json
# degraded at claim (unparseable or non-object JSON). Such a row is settled
# terminally failed without dispatch; unlike a dispatch failure it is never
# requeued, so the lease cap composition does not apply.
PAYLOAD_MALFORMED_ERROR = (
    "PAYLOAD_MALFORMED: compile job payload is corrupt; see server logs"
)


def _lease_enabled() -> bool:
    """Stage-2 lease switch (issue #559): env-only, process-start-stable."""
    return bool(getattr(settings, "wiki_kms_job_lease_enabled", False))


class KMSCompileProcessor:
    """Background worker that processes kms_compile_jobs from the SQLite queue.

    One worker per process. A connection is acquired per-job and released
    before each sleep, so it never holds a connection across the idle period.
    """

    def __init__(self, pool: "SQLiteConnectionPool") -> None:
        self._pool = pool
        self._running = False
        self._stopped = False
        self._task: Optional[asyncio.Task] = None
        self._generation = 0
        self._startup_reset_task: Optional[asyncio.Task] = None
        # Lease-mode worker identity (issue #559 stage 2): every claim/
        # complete/fail is fenced on this id, so a reclaimed worker's late
        # write can never mutate the new owner's row.
        self._worker_id = f"kms-compile-{id(self)}"
        # Strong references to detached background tasks (e.g. delayed
        # auto-retry resets) so CPython does not garbage-collect them
        # mid-flight (issue #276 E2-3, mirrors the wiki processor).
        self._bg_tasks: set[asyncio.Task] = set()

    @property
    def is_running(self) -> bool:
        """True from a ``start()`` call until ``stop()`` or a failed start."""
        return self._running

    @property
    def is_stopped(self) -> bool:
        """True once ``stop()`` has been called (shutdown); never restarted live."""
        return self._stopped

    async def start(self) -> None:
        if self._running:
            return
        self._generation += 1
        generation = self._generation
        self._running = True
        try:
            # The startup reset task is created unconditionally in BOTH modes
            # so the lifecycle contract holds (reset task published first,
            # before the poll task — pinned by
            # tests/test_compile_processor_startup_lifecycle.py). In lease
            # mode the reset BODY no-ops: the janitor owns orphan
            # settlement, and the blanket orphan reset must not run.
            reset_task = self._startup_reset_task
            if reset_task is None or reset_task.done():
                reset_coro = asyncio.to_thread(self._reset_orphans)
                try:
                    reset_task = asyncio.create_task(reset_coro)
                except BaseException:
                    reset_coro.close()
                    raise
                self._startup_reset_task = reset_task
                reset_task.add_done_callback(self._consume_startup_reset)
            # A thread-backed reset cannot be cancelled; sharing this task
            # prevents a cancelled start from overlapping a later retry.
            await asyncio.shield(reset_task)
            if generation != self._generation or not self._running:
                return
            poll_coro = self._poll_loop()
            try:
                self._task = asyncio.create_task(poll_coro)
            except BaseException:
                # We own the coroutine until create_task accepts it. Closing
                # it here avoids a warning when publication itself fails.
                poll_coro.close()
                raise
        except BaseException:
            # A cancelled or failed orphan reset must not leave a false-running
            # processor that prevents the next startup attempt from retrying.
            if generation == self._generation:
                self._running = False
                self._task = None
            raise
        logger.info("KMSCompileProcessor started")

    async def stop(self) -> None:
        self._stopped = True
        self._generation += 1
        self._running = False
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        # Cancel any in-flight detached per-job reset tasks so they do not
        # outlive the processor (issue #276 E2-3). Startup reset ownership is
        # intentionally retained above so a retry cannot overlap its thread.
        for bg in list(self._bg_tasks):
            bg.cancel()
        for bg in list(self._bg_tasks):
            try:
                await bg
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug(
                    "KMSCompileProcessor: detached task failed during shutdown",
                    exc_info=True,
                )
        self._bg_tasks.clear()
        logger.info("KMSCompileProcessor stopped")

    def _consume_startup_reset(self, task: asyncio.Task) -> None:
        """Observe detached reset failures and clear only the owned task."""
        try:
            if not task.cancelled():
                error = task.exception()
                if error is not None:
                    logger.debug(
                        "KMSCompileProcessor startup reset failed",
                        exc_info=(type(error), error, error.__traceback__),
                    )
        except asyncio.CancelledError:
            pass
        except BaseException:
            logger.debug(
                "KMSCompileProcessor startup reset result could not be consumed",
                exc_info=True,
            )
        if getattr(self, "_startup_reset_task", None) is task:
            self._startup_reset_task = None

    # ------------------------------------------------------------------
    # Startup orphan recovery
    # ------------------------------------------------------------------

    def _reset_orphans(self) -> None:
        if _lease_enabled():
            # Lease mode (issue #559 stage 2): the janitor owns expired-lease
            # settlement; the blanket orphan reset must not strip live
            # leases. The task itself still exists so the startup lifecycle
            # (reset-before-poll ordering) is identical in both modes.
            logger.debug("KMSCompileProcessor: lease mode; startup orphan reset skipped")
            return
        from app.services.kms_store import KMSStore

        with self._pool.connection() as conn:
            n = KMSStore(conn).reset_running_jobs()
        if n:
            logger.warning("KMSCompileProcessor: reset %d orphaned running jobs to pending", n)

    # ------------------------------------------------------------------
    # Poll loop
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                job = await asyncio.to_thread(self._claim_next_job)
                if job is None:
                    await asyncio.sleep(POLL_INTERVAL)
                    continue

                # Issue #792 feedback: a row whose payload degraded to the
                # empty mapping at claim (unparseable or non-object
                # payload_json — every writer stores a dict carrying
                # vault_id) can never be dispatched meaningfully. Settle it
                # terminally failed instead of dispatching it as a
                # vault-less "manual" job, which would complete as a false
                # success.
                if job.vault_id is None:
                    logger.warning(
                        "KMSCompileProcessor: job id=%d has a malformed "
                        "payload (no vault_id); settling failed",
                        job.id,
                    )
                    await asyncio.to_thread(self._settle_malformed_payload, job)
                    continue

                logger.info(
                    "KMSCompileProcessor: claimed job id=%d type=%s vault=%s",
                    job.id,
                    job.trigger_type,
                    job.vault_id,
                )

                # Lease mode (issue #559 stage 2): renew the lease while the
                # dispatch runs so a slow-but-alive worker never looks dead;
                # every settlement write is fenced on the worker id either way.
                heartbeat_task: Optional[asyncio.Task] = None
                if _lease_enabled():
                    heartbeat_task = asyncio.create_task(
                        self._heartbeat_loop(job.id, self._worker_id),
                        name=f"kms-heartbeat-{job.id}",
                    )
                try:
                    # E3 admission (issue #518): background budget for compile
                    # work; rejection flows into the bounded retry handler.
                    async with get_admission_controller().admit(
                        AdmissionClass.BACKGROUND, foreground=False
                    ):
                        result = await asyncio.to_thread(self._dispatch, job)
                    completed = await asyncio.to_thread(
                        self._complete_job, job.id, result, self._worker_id
                    )
                    if not completed:
                        # The fenced complete was rejected: either the lease
                        # was lost (janitor reclaimed) or a cancel won the
                        # race — the row's terminal state belongs to whoever
                        # owns it now; publishing "completed" would be wrong.
                        logger.info(
                            "KMSCompileProcessor: job id=%d complete rejected "
                            "(lease lost or cancelled); no completion "
                            "published",
                            job.id,
                        )
                    else:
                        logger.info("KMSCompileProcessor: completed job id=%d", job.id)
                except Exception as exc:
                    logger.exception(
                        "KMSCompileProcessor: job id=%d failed: %s", job.id, exc
                    )
                    try:
                        new_retry_count = await asyncio.to_thread(
                            self._fail_job, job.id, FAILED_ERROR_CODE, self._worker_id
                        )
                        if _lease_enabled():
                            # fail_job already requeued the row with a durable
                            # ``run_after`` backoff, or settled it terminally
                            # at jobs_max_attempts — no detached reset here.
                            pass
                        elif new_retry_count < MAX_RETRIES:
                            backoff = 2.0 ** new_retry_count
                            logger.info(
                                "KMSCompileProcessor: job id=%d will auto-retry (%d/%d) in %.0fs",
                                job.id, new_retry_count, MAX_RETRIES, backoff,
                            )
                            # Detach the backoff+reset so the single poll loop
                            # can keep claiming other pending jobs instead of
                            # head-of-line blocking them for the full backoff
                            # (issue #276 E2-3). The task is retained in
                            # self._bg_tasks so it is not GC'd mid-flight; the
                            # A6-1 status guard makes a cancel-during-delay a
                            # safe no-op.
                            self._spawn_delayed_reset(job.id, backoff)
                        else:
                            logger.error(
                                "KMSCompileProcessor: job id=%d permanently failed after %d retries",
                                job.id, new_retry_count,
                            )
                    except Exception as e2:
                        logger.error(
                            "KMSCompileProcessor: could not mark job id=%d failed: %s", job.id, e2
                        )
                finally:
                    if heartbeat_task is not None:
                        heartbeat_task.cancel()
                        await asyncio.gather(heartbeat_task, return_exceptions=True)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("KMSCompileProcessor: poll loop error: %s", exc)
                await asyncio.sleep(POLL_INTERVAL)

    # ------------------------------------------------------------------
    # Synchronous helpers (run in thread)
    # ------------------------------------------------------------------

    def _claim_next_job(self):
        from app.services.kms_store import KMSStore

        with self._pool.connection() as conn:
            return KMSStore(conn).claim_next_pending_job(self._worker_id)

    def _complete_job(
        self, job_id: int, result: dict, worker_id: str
    ) -> bool:
        from app.services.kms_store import KMSStore

        with self._pool.connection() as conn:
            return KMSStore(conn).complete_job(job_id, result, worker_id=worker_id)

    def _settle_malformed_payload(self, job) -> bool:
        """Terminally fail a claimed job whose payload_json was degraded.

        Lease mode fences the terminal write on the claiming worker id;
        legacy mode's ``fail_job`` UPDATE is terminal by construction. The
        row is never requeued: a corrupt payload cannot succeed on retry.
        """
        from app.services.job_lease import JobLease
        from app.services.kms_store import KMSStore

        with self._pool.connection() as conn:
            if _lease_enabled():
                return bool(
                    JobLease(conn).fail(
                        job.id, self._worker_id, PAYLOAD_MALFORMED_ERROR
                    )
                )
            KMSStore(conn).fail_job(
                job.id, PAYLOAD_MALFORMED_ERROR, worker_id=self._worker_id
            )
            return True

    def _fail_job(self, job_id: int, error: str, worker_id: str) -> int:
        """Fail a job and return the durable attempt count.

        Lease mode: the store requeues with ``run_after`` backoff or settles
        terminally at the cap (fenced on ``worker_id``). Legacy mode: the
        old ``retry_count`` increment; the processor schedules the reset.
        """
        from app.services.kms_store import KMSStore

        with self._pool.connection() as conn:
            return KMSStore(conn).fail_job(job_id, error, worker_id=worker_id)

    async def _heartbeat_loop(self, job_id: int, worker_id: str) -> None:
        """Renew a held lease every heartbeat interval until it is lost.

        A compile dispatch can outlive the reclaim timeout on a slow store;
        the per-job renewal keeps a live worker's lease fresh. Exits when a
        renewal is rejected (lease lost) — the fenced settlement will be
        rejected too.
        """
        interval = max(1.0, float(settings.jobs_heartbeat_interval_seconds))

        while True:
            await asyncio.sleep(interval)

            def _renew():
                with self._pool.connection() as conn:
                    return JobLease(
                        conn,
                        reclaim_timeout_seconds=settings.jobs_lease_reclaim_timeout_seconds,
                        max_attempts=settings.jobs_max_attempts,
                    ).heartbeat(job_id, worker_id)

            try:
                renewed = await asyncio.to_thread(_renew)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — a missed beat is not fatal
                logger.debug(
                    "%s: heartbeat renewal failed for job %s",
                    KMSCompileProcessor,
                    job_id,
                )
                continue
            if not renewed:
                return
    def _reset_job_to_pending(self, job_id: int) -> None:
        from app.services.kms_store import KMSStore

        with self._pool.connection() as conn:
            KMSStore(conn).reset_job_to_pending(job_id)

    def _spawn_delayed_reset(self, job_id: int, backoff: float) -> None:
        """Schedule a delayed reset of a failed job as a detached background task.

        Keeps a strong reference in ``self._bg_tasks`` so the task is not
        garbage-collected mid-flight, and so ``stop()`` can cancel it cleanly
        (issue #276 E2-3). The poll loop returns immediately after spawning so
        it can keep claiming other pending jobs during the backoff window.
        """
        task = asyncio.create_task(self._delayed_reset(job_id, backoff))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _delayed_reset(self, job_id: int, backoff: float) -> None:
        """Sleep the backoff, then reset the failed job to pending for auto-retry."""
        try:
            await asyncio.sleep(backoff)
            await asyncio.to_thread(self._reset_job_to_pending, job_id)
        except asyncio.CancelledError:
            # Processor is shutting down; abandon the reset.
            raise
        except Exception as exc:  # noqa: BLE001 — detached task must not propagate
            logger.error(
                "KMSCompileProcessor: delayed reset of job id=%d failed: %s",
                job_id, exc,
            )

    def _dispatch(self, job) -> dict:
        """Dispatch a job to the appropriate handler. Runs in a thread."""
        from app.services.kms_store import KMSStore

        input_json: dict = {}
        if job.input_json:
            try:
                input_json = json.loads(job.input_json) if isinstance(job.input_json, str) else job.input_json
            except (json.JSONDecodeError, TypeError):
                input_json = {}

        with self._pool.connection() as conn:
            store = KMSStore(conn)

            # Issue #723 (T1-21-S-07): a job whose vault was deleted must
            # never re-persist KMS rows for a vault_id that no longer exists
            # (checked at dispatch; the _compile_* entry points re-check for
            # jobs already running when the vault delete committed).
            vault_row = conn.execute(
                "SELECT 1 FROM vaults WHERE id = ?", (job.vault_id,)
            ).fetchone()
            if vault_row is None:
                result = {
                    "cancelled": "vault_deleted",
                    "skipped": True,
                    "reason": f"vault {job.vault_id} no longer exists",
                }
                logger.info(
                    "KMSCompileProcessor: cancelling job id=%d type=%s — vault deleted",
                    job.id,
                    job.trigger_type,
                )
                store.cancel_job(job.id, job.vault_id)
                return result

            if job.trigger_type == "ingest":
                file_id = input_json.get("file_id")
                if not file_id:
                    return {"skipped": True, "reason": "no file_id in input_json"}
                return self._compile_file(conn, store, job.vault_id, int(file_id))

            if job.trigger_type in ("manual", "settings_reindex"):
                file_id = input_json.get("file_id")
                if file_id:
                    return self._compile_file(conn, store, job.vault_id, int(file_id))
                return self._compile_vault(conn, store, job.vault_id)

            logger.warning(
                "KMSCompileProcessor: unknown trigger_type %r for job id=%d",
                job.trigger_type, job.id,
            )
            return {"skipped": True, "reason": f"unknown trigger_type: {job.trigger_type}"}

    # ------------------------------------------------------------------
    # Compile handlers
    # ------------------------------------------------------------------

    @staticmethod
    def _compile_file(conn, store, vault_id: int, file_id: int) -> dict:
        """Create/refresh the document-sourced KMS entry for one file.

        Issue #1162 (owner decision, November 18 2026): the PURE
        deterministic qualification rule gates CREATION — an unqualifying
        document creates no entry (no wiki-evidence DB read; the
        curator-aware owner for ingest documents is the wiki compile
        worker, which upserts the same entry when the document qualifies).
        An EXISTING document entry is always refreshed: suppression gates
        creation only, and the recompute lifecycle keeps content current.
        """
        if not conn.execute(
            "SELECT 1 FROM vaults WHERE id = ?", (vault_id,)
        ).fetchone():
            return {
                "skipped": True,
                "reason": f"vault {vault_id} no longer exists",
            }
        row = conn.execute(
            "SELECT file_name, parsed_text FROM files WHERE id = ? AND vault_id = ?",
            (file_id, vault_id),
        ).fetchone()
        if not row:
            return {"skipped": True, "reason": f"file {file_id} not found in vault {vault_id}"}
        d = dict(row)
        body = d.get("parsed_text") or ""
        if not body.strip():
            return {"skipped": True, "reason": "no parsed_text to compile"}
        existing_id = store.get_entry_by_file(vault_id, file_id, source_type="document")
        if existing_id is None and not document_has_qualifying_items(body):
            return {"skipped": True, "reason": "no qualifying items"}
        # Issue #1162 AC4: boilerplate (licence/copyright/change-record/TOC)
        # blocks are excluded from the summary; the body stays complete.
        summary = entry_summary(body)
        entry = store.upsert_document_entry(
            vault_id=vault_id,
            file_id=file_id,
            title=d.get("file_name") or f"Document {file_id}",
            body=body,
            summary=summary,
        )
        return {"entry_id": entry.id, "file_id": file_id, "skipped": False}

    def _compile_vault(self, conn, store, vault_id: int) -> dict:
        """Recompile document entries for every eligible (indexed or partial) file.

        Eligibility matches the document retry/compile eligibility set:
        ``partial`` rows hold retrievable parsed text and compile exactly
        like ``indexed`` ones; every other status stays excluded. (The
        per-file path applies no status filter — this selection is a strict
        subset of it.)
        """
        if not conn.execute(
            "SELECT 1 FROM vaults WHERE id = ?", (vault_id,)
        ).fetchone():
            return {
                "compiled": 0,
                "skipped": 0,
                "total": 0,
                "skipped_reason": f"vault {vault_id} no longer exists",
            }
        rows = conn.execute(
            "SELECT id FROM files WHERE vault_id = ? AND status IN ('indexed', 'partial')",
            (vault_id,),
        ).fetchall()
        compiled = 0
        skipped = 0
        for r in rows:
            res = self._compile_file(conn, store, vault_id, dict(r)["id"])
            if res.get("skipped"):
                skipped += 1
            else:
                compiled += 1
        return {"compiled": compiled, "skipped": skipped, "total": len(rows)}


__all__ = ["KMSCompileProcessor"]
