"""Issue #1309 amendment-wave acceptance checks: recovery acceptance + lease lifecycle.

Five frozen checks. Wording: RED at base 2aadf034, GREEN after the fix.

* AC5 ``test_pending_acceptance_aborts_on_change_of_hands`` — a pending row
  that changes hands after the recovery claim but before durable acceptance
  gets no jobs row, its claim is released, and the settled status stands.
  RED at base: the durable insert has no files-row predicate.
* AC6 ``test_processing_acceptance_aborts_on_change_of_hands`` — same
  contract for the processing arm, landing after the demote commit.
  RED at base for the same missing predicate.
* AC7 ``test_lease_survives_retry_gap`` — a file_id=None scan task keeps the
  row it created inside ``_active_file_ids`` while its retry is parked, and
  drops the lease only after the retrying generation settles. RED at base
  (the wrapper never registers a file_id=None task).
* AC8 ``test_lease_released_after_cancellation`` — the scan-path lease is
  held while the parse runs and released when the wrapper settles by
  cancellation. RED at base (never registered).
* AC9 ``test_concurrent_same_id_holders_refcounted`` — two wrappers of the
  same file id hold a shared refcounted lease: settling the first must not
  drop the id while the second still runs. RED at base (plain set discard).
"""

import asyncio
import contextlib
import inspect
import json
import sqlite3

import pytest
from test_m03_ingest_cancel import VAULT_ID

from app.config import settings
from app.services.background_tasks import (
    _OWNERSHIP_LOST,
    INGESTION_QUEUE,
    BackgroundProcessor,
)
from app.services.document_processor import DocumentProcessingError
from app.services.job_lease import ensure_jobs_schema

pytest_plugins = ("test_m03_ingest_cancel",)

# Far in the past: older than every stranded-row timeout these checks use.
OLD_TIMESTAMP = "2000-01-01 00:00:00"
PARK_TIMEOUT = 10
DRAIN_TIMEOUT = 5
QUEUE_POLL_TIMEOUT = 5


@pytest.fixture()
def env(route_env):
    return route_env


def _make_processor(pool):
    processor = BackgroundProcessor(pool=pool, retry_delay=0.01)
    # The lease-sync boot fence must not gate anything these checks drive.
    processor._jobs_barrier.set()
    return processor


def _write_scan_file(tmp_path, name):
    path = tmp_path / name
    path.write_text("CREATE TABLE t (id INTEGER);\n", encoding="utf-8")
    return str(path)


def _seed_stranded_row(route_env, name, *, status, phase):
    """Seed the files row these checks hand to the recovery sweep."""
    file_id = route_env.seed_file(status, name=name)
    conn = route_env.pool.get_connection()
    try:
        conn.execute(
            "UPDATE files SET phase = ?, phase_started_at = ?, "
            "modified_at = ?, created_at = ? WHERE id = ?",
            (phase, OLD_TIMESTAMP, OLD_TIMESTAMP, OLD_TIMESTAMP, file_id),
        )
        conn.commit()
    finally:
        route_env.pool.release_connection(conn)
    return file_id


def _rows_for_path(db_path, file_path):
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM files WHERE file_path = ? ORDER BY id",
            (file_path,),
        ).fetchall()
        return [int(row[0]) for row in rows]
    finally:
        conn.close()


def _row_status(db_path, file_id):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM files WHERE id = ?", (file_id,)
        ).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def _jobs_rows_for(db_path, file_id):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM jobs "
            "WHERE CAST(json_extract(payload_json, '$.file_id') AS INTEGER) = ?",
            (file_id,),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def _recording_enqueue_seam(processor, calls):
    """Recording enqueue seam: count accepted pushes, then delegate.

    A recovery push that reaches the real enqueue records the file_id (the
    recovery caller sets ``_maintenance_checked``); the acceptance-time
    ownership assert under the fix refuses inside enqueue AFTER this
    recording, so a recorded call only proves function entry, not
    acceptance.
    """
    real_enqueue = processor.enqueue

    async def recording_enqueue(*_args, **kwargs):
        if kwargs.get("_maintenance_checked"):
            calls.append(kwargs.get("file_id"))
        return await real_enqueue(*_args, **kwargs)

    return recording_enqueue


def _install_flipping_pool_connection(monkeypatch, route_env, file_id):
    """Flip the row to 'indexed' when the durable insert opens its pool.

    The flip fires on the first ``pool.connection()`` entry inside
    ``_insert_job`` — after any pre-entry fence has run (the fence cannot
    see it) and before the acceptance transaction acquires its write lock.
    A pre-entry fence honored by the implementation still sees a pending
    row, passes, the flip lands, and an unchecked insert creates the job
    row (RED); only the in-transaction ownership assert sees the committed
    'indexed' state and aborts (GREEN). Kills: no acceptance assert, a
    pre-entry-only fence, and a split-transaction predicate whose result is
    not enforced inside the acceptance transaction.
    """
    flip_state = {"landed": False}
    real_pool_connection = route_env.pool.connection

    @contextlib.contextmanager
    def flipping_connection(*args, **kwargs):
        if not flip_state["landed"]:
            flip_state["landed"] = True
            # Competing settlement from a second, pool-independent
            # connection (raw sqlite3 on the DB file, mirroring the C3/C4
            # flip helpers) so the pool's own checkout state is untouched.
            flip_conn = sqlite3.connect(route_env.db_path)
            try:
                flip_conn.execute(
                    "UPDATE files SET status = 'indexed' WHERE id = ?",
                    (int(file_id),),
                )
                flip_conn.commit()
            finally:
                flip_conn.close()
        with real_pool_connection(*args, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(route_env.pool, "connection", flipping_connection)
    return flip_state


async def _start_scan_task(processor, file_path):
    """Queue a real file_id=None scan task and run it through the wrapper.

    ``enqueue`` puts the TaskItem on ``processor.queue``; taking it back
    keeps the queue's unfinished count balanced for the wrapper's
    ``task_done()`` call.
    """
    await processor.enqueue(file_path, VAULT_ID, source="scan")
    task = processor.queue.get_nowait()
    assert task.file_id is None, "expected a file_id=None scan task"
    recorded = getattr(task, "attempt_recorded", None)
    if recorded is not None and hasattr(recorded, "set") and not recorded.is_set():
        # The legacy transport never sets this; do not let it park the
        # wrapper before the parse seam is reached.
        recorded.set()
    return asyncio.create_task(processor._process_task_wrapper(task))


async def _drain(wrapper):
    """Let the wrapper settle; its own fallout is out of scope here."""
    try:
        await asyncio.wait_for(wrapper, timeout=DRAIN_TIMEOUT)
    except (AssertionError, asyncio.TimeoutError):
        raise
    except Exception:  # noqa: BLE001 - downstream parse fallout is out of scope
        pass


async def _wait_for_reached(reached, tag):
    try:
        await asyncio.wait_for(reached.wait(), timeout=PARK_TIMEOUT)
    except asyncio.TimeoutError as exc:
        raise AssertionError(
            f"{tag}: park seam was never reached "
            "(check harness problem, not the defect)"
        ) from exc


async def _await_retry_task(processor, tag):
    """Poll the queue for the retry scheduler's requeued task."""
    deadline = asyncio.get_running_loop().time() + QUEUE_POLL_TIMEOUT
    while asyncio.get_running_loop().time() < deadline:
        try:
            return processor.queue.get_nowait()
        except asyncio.QueueEmpty:
            await asyncio.sleep(0.01)
    raise AssertionError(
        f"{tag}: the retry scheduler never requeued the task "
        f"(within {QUEUE_POLL_TIMEOUT}s)"
    )


async def test_pending_acceptance_aborts_on_change_of_hands(env, monkeypatch):
    """AC5 — RED at base, GREEN after the fix.

    Kills: the base durable insert with no files-row predicate (a row
    settled between the recovery claim and the insert still gets a job
    row), an acceptance fence that never releases the claim, and any
    sweep-side state write that clobbers the settled status. The durable
    branch must run: ``ingestion_job_lease_enabled`` is left at its
    default (True) and ``ensure_jobs_schema`` makes the jobs table
    available.
    """
    route_env = env
    name = "pending-acceptance.sql"
    _write_scan_file(route_env.tmp_path, name)
    file_id = _seed_stranded_row(
        route_env, name, status="pending", phase="queued"
    )
    conn = sqlite3.connect(route_env.db_path)
    try:
        ensure_jobs_schema(conn)
    finally:
        conn.close()

    processor = _make_processor(route_env.pool)
    flip_state = _install_flipping_pool_connection(
        monkeypatch, route_env, file_id
    )
    monkeypatch.setattr(
        processor, "enqueue", _recording_enqueue_seam(processor, [])
    )

    await asyncio.wait_for(
        processor._recover_stranded_pending_rows(),
        timeout=PARK_TIMEOUT,
    )

    assert flip_state["landed"] is True, (
        "AC5: pending-arm acceptance must abort; the change-of-hands "
        "never landed (the durable insert never opened its pool "
        "connection)"
    )
    jobs = _jobs_rows_for(route_env.db_path, file_id)
    assert jobs == 0, (
        "AC5: pending-arm acceptance must abort on change-of-hands; the "
        f"sweep left {jobs} job row(s) for settled row {file_id}"
    )
    assert file_id not in processor._recovery_file_ids, (
        "AC5: pending-arm acceptance must abort on change-of-hands; the "
        f"recovery claim for row {file_id} was not released"
    )
    status = _row_status(route_env.db_path, file_id)
    assert status == "indexed", (
        "AC5: pending-arm acceptance must abort on change-of-hands; the "
        f"settled status was overwritten (status={status!r})"
    )


async def test_processing_acceptance_aborts_on_change_of_hands(
    env, monkeypatch
):
    """AC6 — RED at base, GREEN after the fix.

    Kills: the base durable insert with no files-row predicate on the
    processing arm's demote-commit-then-push window, an acceptance abort
    that leaks the recovery claim, and a sweep-side write that clobbers
    the settled status. The durable branch must run: the default
    ``ingestion_job_lease_enabled`` stays True and ``ensure_jobs_schema``
    creates the jobs table.
    """
    route_env = env
    name = "processing-acceptance.sql"
    _write_scan_file(route_env.tmp_path, name)
    file_id = _seed_stranded_row(
        route_env, name, status="processing", phase=None
    )
    conn = sqlite3.connect(route_env.db_path)
    try:
        ensure_jobs_schema(conn)
    finally:
        conn.close()

    processor = _make_processor(route_env.pool)
    flip_state = _install_flipping_pool_connection(
        monkeypatch, route_env, file_id
    )
    monkeypatch.setattr(
        processor,
        "enqueue",
        _recording_enqueue_seam(processor, []),
    )

    await asyncio.wait_for(
        processor._recover_stranded_pending_rows(),
        timeout=PARK_TIMEOUT,
    )

    assert flip_state["landed"] is True, (
        "AC6: processing-arm acceptance must abort; the change-of-hands "
        "never landed (the durable insert never opened its pool "
        "connection)"
    )
    jobs = _jobs_rows_for(route_env.db_path, file_id)
    assert jobs == 0, (
        "AC6: processing-arm acceptance must abort on change-of-hands; "
        f"the sweep left {jobs} job row(s) for settled row {file_id}"
    )
    assert file_id not in processor._recovery_file_ids, (
        "AC6: processing-arm acceptance must abort on change-of-hands; "
        f"the recovery claim for row {file_id} was not released"
    )
    status = _row_status(route_env.db_path, file_id)
    assert status == "indexed", (
        "AC6: processing-arm acceptance must abort on change-of-hands; "
        f"the settled status was overwritten (status={status!r})"
    )


async def test_lease_survives_retry_gap(env, monkeypatch):
    """AC7 — RED at base, GREEN after the fix. Three phases.

    Phase handoff: a failed attempt's scheduled retry keeps the created id
    leased across the requeue gap; the retrying generation settles and
    releases. Phase refusal: a refused schedule (backlog full) resets the
    retry flag so the wrapper settle releases. Phase abandoned: a
    shutdown-drained retry ticket releases the holder's id via the
    parked-ticket reset. Kills: no registration at all (base — the
    in-parse assertion fires first), a lease released at the first
    wrapper's exit while the retry is still queued, a lease that survives
    the settled generation, a refused schedule that leaks the preset flag,
    and an abandoned ticket that leaks the holder.
    """
    route_env = env

    # ---- Phase handoff -------------------------------------------------
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", False)
    file_path = _write_scan_file(route_env.tmp_path, "retry-gap.sql")
    processor = _make_processor(route_env.pool)
    assert processor.processor is not None
    monkeypatch.setattr(
        processor.processor, "_check_duplicate", lambda *a, **k: None
    )  # dup refusal is orthogonal to the lease contract (attempt 2 re-runs process_file on attempt 1's row)
    try:
        real_parse = processor.processor._process_schema_file
        state = {"calls": 0}

        async def failing_then_real(*args, **kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                raise DocumentProcessingError("boom")
            return await real_parse(*args, **kwargs)

        monkeypatch.setattr(
            processor.processor, "_process_schema_file", failing_then_real
        )

        wrapper = await _start_scan_task(processor, file_path)
        await _drain(wrapper)

        rows = _rows_for_path(route_env.db_path, file_path)
        assert rows, (
            "AC7 (handoff): process_file never created the files row"
        )
        file_id = rows[0]
        assert file_id in processor._active_file_ids, (
            "AC7 (handoff): lease must survive the retry gap; row "
            f"{file_id} was dropped from _active_file_ids while its retry "
            "was still queued"
        )

        retry_task = await _await_retry_task(processor, "AC7")
        assert retry_task.attempt > 1, (
            "AC7 (handoff): the queued task is not the scheduled retry "
            f"(attempt={retry_task.attempt})"
        )
        recorded = getattr(retry_task, "attempt_recorded", None)
        if recorded is not None and hasattr(recorded, "set") and not recorded.is_set():
            recorded.set()
        retry_wrapper = asyncio.create_task(
            processor._process_task_wrapper(retry_task)
        )
        await _drain(retry_wrapper)

        assert state["calls"] >= 2, (
            "AC7 (handoff): the retry never reached the parse seam"
        )
        assert file_id not in processor._active_file_ids, (
            "AC7 (handoff): row is still in _active_file_ids after the "
            "retrying generation settled"
        )
    finally:
        # The failing attempt spawns the retry-scheduler loop task; without a
        # bounded stop it would keep the event loop alive past the test — on
        # the RED leg too, where the assertions above never complete.
        processor.shutdown_event.set()
        scheduler_task = getattr(processor, "_retry_scheduler_task", None)
        if scheduler_task is not None and not scheduler_task.done():
            scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler_task

    # ---- Phase refusal -------------------------------------------------
    file_path2 = _write_scan_file(route_env.tmp_path, "refusal.sql")
    processor2 = _make_processor(route_env.pool)
    monkeypatch.setattr(
        processor2.processor, "_check_duplicate", lambda *a, **k: None
    )  # dup refusal orthogonal (see handoff phase)
    try:
        calls2 = {"n": 0}

        async def failing_parse2(*args, **kwargs):
            calls2["n"] += 1
            rows = _rows_for_path(route_env.db_path, file_path2)
            assert rows, "AC7 (refusal): process_file never created the row"
            file_id2 = rows[0]
            assert file_id2 in processor2._active_file_ids, (
                "AC7 (refusal): the created row must be leased while the "
                "failing attempt runs (base RED fires here)"
            )
            raise DocumentProcessingError("boom-refusal")

        monkeypatch.setattr(
            processor2.processor, "_process_schema_file", failing_parse2
        )
        monkeypatch.setattr(processor2, "retry_delay", 3600.0)
        monkeypatch.setattr(
            processor2,
            "_schedule_retry",
            lambda *a, **k: False,
        )

        wrapper2 = await _start_scan_task(processor2, file_path2)
        await _drain(wrapper2)

        assert calls2["n"] >= 1, "AC7 (refusal): the parse seam never ran"
        rows2 = _rows_for_path(route_env.db_path, file_path2)
        file_id2 = rows2[0] if rows2 else None
        assert file_id2 is not None
        assert file_id2 not in processor2._active_file_ids, (
            "AC7 (refusal): a refused schedule must release the holder's "
            f"lease at the wrapper settle (leaked: row {file_id2})"
        )
    finally:
        processor2.shutdown_event.set()
        scheduler_task2 = getattr(processor2, "_retry_scheduler_task", None)
        if scheduler_task2 is not None and not scheduler_task2.done():
            scheduler_task2.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler_task2

    # ---- Phase abandoned ----------------------------------------------
    file_path3 = _write_scan_file(route_env.tmp_path, "abandoned.sql")
    processor3 = _make_processor(route_env.pool)
    monkeypatch.setattr(
        processor3.processor, "_check_duplicate", lambda *a, **k: None
    )  # dup refusal orthogonal (see handoff phase)
    try:
        monkeypatch.setattr(processor3, "retry_delay", 3600.0)
        calls3 = {"n": 0}

        async def failing_parse3(*args, **kwargs):
            calls3["n"] += 1
            rows = _rows_for_path(route_env.db_path, file_path3)
            assert rows, "AC7 (abandoned): process_file never created the row"
            file_id3 = rows[0]
            assert file_id3 in processor3._active_file_ids, (
                "AC7 (abandoned): the created row must be leased while the "
                "failing attempt runs (base RED fires here)"
            )
            raise DocumentProcessingError("boom-abandoned")

        monkeypatch.setattr(
            processor3.processor, "_process_schema_file", failing_parse3
        )

        wrapper3 = await _start_scan_task(processor3, file_path3)
        await _drain(wrapper3)

        rows3 = _rows_for_path(route_env.db_path, file_path3)
        file_id3 = rows3[0] if rows3 else None
        assert file_id3 is not None
        assert calls3["n"] >= 1

        # Shutdown drains the parked retry ticket (due in 3600s): the
        # scheduler's cancellation path resets it; the fix releases the
        # holder's id for file_id=None tickets too.
        await processor3.stop()

        assert file_id3 not in processor3._active_file_ids, (
            "AC7 (abandoned): a shutdown-discarded retry ticket must "
            f"release the holder's lease (leaked: row {file_id3})"
        )
    finally:
        processor3.shutdown_event.set()
        scheduler_task3 = getattr(processor3, "_retry_scheduler_task", None)
        if scheduler_task3 is not None and not scheduler_task3.done():
            scheduler_task3.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler_task3


async def test_lease_released_after_cancellation(env, monkeypatch):
    """AC8 — RED at base, GREEN after the fix.

    Kills: no scan-path registration at all (base), a lease that leaks
    when the wrapper task is cancelled mid-parse, and release in any set
    other than ``_active_file_ids``.
    """
    route_env = env
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", False)
    file_path = _write_scan_file(route_env.tmp_path, "cancel-release.sql")
    processor = _make_processor(route_env.pool)
    assert processor.processor is not None

    reached = asyncio.Event()
    release = asyncio.Event()
    observed = {}
    real_parse = processor.processor._process_schema_file

    async def parking_parse(*_args, **_kwargs):
        ids = _rows_for_path(route_env.db_path, file_path)
        observed["file_id"] = ids[0] if ids else None
        reached.set()
        await release.wait()
        return await real_parse(*_args, **_kwargs)

    monkeypatch.setattr(processor.processor, "_process_schema_file", parking_parse)

    wrapper = await _start_scan_task(processor, file_path)
    try:
        await _wait_for_reached(reached, "AC8")
        file_id = observed.get("file_id")
        assert file_id is not None, (
            "AC8: lease must release after cancellation; process_file "
            "never created the files row"
        )
        assert file_id in processor._active_file_ids, (
            "AC8: lease must release after cancellation; row "
            f"{file_id} was not in _active_file_ids while the parse "
            "was parked"
        )
        wrapper.cancel()
        try:
            await asyncio.wait_for(wrapper, timeout=DRAIN_TIMEOUT)
        except asyncio.CancelledError:
            pass  # the wrapper task was cancelled — that is its settle
        except asyncio.TimeoutError as exc:
            raise AssertionError(
                "AC8: lease must release after cancellation; the wrapper "
                "never settled after cancel"
            ) from exc
    finally:
        release.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(wrapper, timeout=DRAIN_TIMEOUT)

    assert observed.get("file_id") not in processor._active_file_ids, (
        "AC8: lease must release after cancellation; row "
        f"{observed.get('file_id')} is still in _active_file_ids after "
        "the cancelled wrapper settled"
    )


async def test_concurrent_same_id_holders_refcounted(env, monkeypatch):
    """AC9 — RED at base, GREEN after the fix.

    Kills: the base plain-set discard at background_tasks.py:6885-6887
    (the first wrapper's settle drops the shared id while a sibling
    holder still runs), single-holder-only registration, a refcount
    that never decrements to zero, and a nondeterministic settle window
    (the old parking stub delegated to the real ``process_existing_file``
    inside the park, so wrapper A's settle raced the 5s drain
    cancellation and the observed set evolution did not match the
    scenario). Asserts against the wrapper path (file_id-carrying
    TaskItem) — the same refcount contract both the wrapper and the scan
    registrar share. The parked stubs return a canned ``_CannedResult``
    instead of delegating: the wrapper's success tail tolerates it
    without extra stubs because the enrichment gate evaluates False (no
    llm client on this processor) and the processor has no multimodal
    service, so neither ``enqueue_enrichment`` nor the atom fan-out
    runs.
    """
    route_env = env
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", False)
    file_id = route_env.seed_file("processing", name="same-id.sql")
    processor = _make_processor(route_env.pool)
    assert processor.processor is not None

    park_a, park_b = asyncio.Event(), asyncio.Event()
    reached_a, reached_b = asyncio.Event(), asyncio.Event()
    park_events = [park_a, park_b]
    reached_events = [reached_a, reached_b]

    class _CannedResult:
        file_id = None
        file_path = None
        vault_id = None
        file_hash = None
        chunks = 0
        document_text = ""

    async def parking_process(*args, **kwargs):
        index = 0 if not reached_a.is_set() else 1
        reached_events[index].set()
        await park_events[index].wait()
        return _CannedResult()

    monkeypatch.setattr(
        processor.processor, "process_existing_file", parking_process
    )

    file_path = _write_scan_file(route_env.tmp_path, "same-id.sql")

    async def _started_upload_task():
        # Route through the real enqueue and take the item back out so the
        # queue's unfinished count stays balanced for the wrapper's
        # task_done(): a hand-built TaskItem that never touched the queue
        # makes task_done() raise in the wrapper's finally, which aborts
        # the finally BEFORE the lease discard and fakes a stuck lease.
        await processor.enqueue(
            file_path, VAULT_ID, source="upload", file_id=file_id
        )
        task = processor.queue.get_nowait()
        assert task.file_id == file_id, (
            "AC9: expected the file_id-carrying upload task"
        )
        return task

    wrapper_a = asyncio.create_task(
        processor._process_task_wrapper(await _started_upload_task())
    )
    await _wait_for_reached(reached_a, "AC9 (holder A)")

    wrapper_b = asyncio.create_task(
        processor._process_task_wrapper(await _started_upload_task())
    )
    await _wait_for_reached(reached_b, "AC9 (holder B)")

    park_a.set()
    await _drain(wrapper_a)

    assert file_id in processor._active_file_ids, (
        "AC9: same-id holders must be refcounted; the first wrapper's "
        f"settle dropped shared row {file_id} while holder B still runs"
    )

    park_b.set()
    await _drain(wrapper_b)

    assert file_id not in processor._active_file_ids, (
        "AC9: same-id holders must be refcounted; row "
        f"{file_id} is still in _active_file_ids after both holders "
        "settled"
    )


async def test_durable_transport_scan_lease_lifecycle(env, monkeypatch):
    """AC10 — RED at base, GREEN after the fix.

    The production-default durable transport (ingestion_job_lease_enabled
    stays True) must lease the scan-path row the durable worker creates:
    the id is in ``_active_file_ids`` while the durable parse runs, it
    survives the confirmed durable requeue gap, and it is released at the
    terminal settle. Kills: durable-path tasks that never register (base),
    holders dropped at the first durable attempt's exit, and holders that
    leak past terminal settlement. RED at base: the during-parse assertion
    fires first because the wrapper-less durable path never registers.
    """
    route_env = env
    file_path = _write_scan_file(route_env.tmp_path, "durable-lease.sql")
    processor = _make_processor(route_env.pool)
    assert processor.processor is not None
    # The durable requeue attempt re-runs process_file on the row the
    # first attempt created; the duplicate-hash refusal would settle it
    # permanently before the parse seam. The lease contract under test is
    # orthogonal to dup detection.
    monkeypatch.setattr(
        processor.processor, "_check_duplicate", lambda *a, **k: None
    )
    conn = sqlite3.connect(route_env.db_path)
    try:
        ensure_jobs_schema(conn)
    finally:
        conn.close()
    try:
        state = {"calls": 0}
        real_parse = processor.processor._process_schema_file
        reached = asyncio.Event()
        release = asyncio.Event()

        async def durable_parse(*args, **kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                rows = _rows_for_path(route_env.db_path, file_path)
                if rows:
                    reached.set()
                    await release.wait()
                raise DocumentProcessingError("boom-durable")
            return await real_parse(*args, **kwargs)

        monkeypatch.setattr(
            processor.processor, "_process_schema_file", durable_parse
        )

        await processor.enqueue(file_path, VAULT_ID, source="scan")

        job = await processor._claim_next_ingest_job("w1")
        assert job is not None, (
            "AC10: the durable insert must produce a claimable job row"
        )
        worker_task = asyncio.create_task(
            processor._process_ingest_job_row(job, "w1")
        )
        await asyncio.wait_for(reached.wait(), timeout=PARK_TIMEOUT)
        rows = _rows_for_path(route_env.db_path, file_path)
        assert rows, "AC10: process_file never created the files row"
        file_id = rows[0]
        assert file_id in processor._active_file_ids, (
            "AC10 (during durable parse): the created row must be leased "
            "(base RED fires here)"
        )
        release.set()
        await asyncio.wait_for(worker_task, timeout=DRAIN_TIMEOUT)

        assert file_id in processor._active_file_ids, (
            "AC10 (requeue gap): the created row must stay leased across "
            "the confirmed durable requeue"
        )

        job2 = None
        deadline = asyncio.get_running_loop().time() + PARK_TIMEOUT
        while asyncio.get_running_loop().time() < deadline:
            job2 = await processor._claim_next_ingest_job("w1")
            if job2 is not None:
                break
            await asyncio.sleep(0.05)
        assert job2 is not None, (
            "AC10: the requeued durable job must be re-claimable"
        )
        await asyncio.wait_for(
            processor._process_ingest_job_row(job2, "w1"), timeout=PARK_TIMEOUT
        )
        assert state["calls"] >= 2, (
            "AC10: the requeued attempt never reached the parse seam"
        )
        assert file_id not in processor._active_file_ids, (
            "AC10: the holder must release at the terminal durable settle "
            f"(leaked: row {file_id})"
        )

        # ---- Phase overlap: janitor reclaim hands the job to a successor
        # while the old worker is still unwinding. The generation-keyed
        # holder must keep the successor's lease when the old worker
        # settles ownership-lost. Kills: a job_id-only holder key whose old
        # claimant releases the reused holder (base RED fires earlier; this
        # phase is the post-fix regression guard).
        file_path_o = _write_scan_file(route_env.tmp_path, "durable-overlap.sql")
        await processor.enqueue(file_path_o, VAULT_ID, source="scan")
        job_a = await processor._claim_next_ingest_job("w1")
        assert job_a is not None, "AC10 (overlap): the job must be claimable"
        gen_a = int(job_a["lease_generation"])
        oa = {
            "reached_a": asyncio.Event(),
            "release_a": asyncio.Event(),
            "reached_b": asyncio.Event(),
            "release_b": asyncio.Event(),
            "calls": 0,
        }

        async def overlap_parse(*args, **kwargs):
            oa["calls"] += 1
            rows = _rows_for_path(route_env.db_path, file_path_o)
            if rows:
                if oa["calls"] == 1:
                    oa["reached_a"].set()
                    await oa["release_a"].wait()
                else:
                    oa["reached_b"].set()
                    await oa["release_b"].wait()
            return await real_parse(*args, **kwargs)

        monkeypatch.setattr(
            processor.processor, "_process_schema_file", overlap_parse
        )
        worker_a = asyncio.create_task(
            processor._process_ingest_job_row(job_a, "w1")
        )
        await asyncio.wait_for(oa["reached_a"].wait(), timeout=PARK_TIMEOUT)
        rows_o = _rows_for_path(route_env.db_path, file_path_o)
        assert rows_o, "AC10 (overlap): the row must exist"
        file_id_o = rows_o[0]

        # Expire the lease and run the janitor reclaim; a successor claim
        # bumps lease_generation past the old worker's.
        def _expire_and_reclaim():
            with route_env.pool.connection() as conn:
                conn.execute(
                    "UPDATE jobs SET heartbeat_at = '2000-01-01 00:00:00' "
                    "WHERE id = ?",
                    (int(job_a["id"]),),
                )
                conn.commit()
                lease = processor._make_ingest_lease(conn)
                return lease.reclaim_expired(INGESTION_QUEUE)

        reclaimed = await asyncio.to_thread(_expire_and_reclaim)
        assert reclaimed >= 1, (
            "AC10 (overlap): the expired job must be reclaimable"
        )
        job_b = None
        deadline_o = asyncio.get_running_loop().time() + PARK_TIMEOUT
        while asyncio.get_running_loop().time() < deadline_o:
            job_b = await processor._claim_next_ingest_job("w1")
            if job_b is not None:
                break
            await asyncio.sleep(0.05)
        assert job_b is not None, (
            "AC10 (overlap): the reclaimed job must be re-claimable"
        )
        assert int(job_b["lease_generation"]) > gen_a, (
            "AC10 (overlap): the successor claim must carry a newer lease "
            "generation"
        )
        worker_b = asyncio.create_task(
            processor._process_ingest_job_row(job_b, "w1")
        )
        await asyncio.wait_for(oa["reached_b"].wait(), timeout=PARK_TIMEOUT)
        assert file_id_o in processor._active_file_ids, (
            "AC10 (overlap): the successor's holder must keep the row "
            "leased while both generations run"
        )
        oa["release_a"].set()
        await asyncio.wait_for(worker_a, timeout=DRAIN_TIMEOUT)
        assert file_id_o in processor._active_file_ids, (
            "AC10 (overlap): the old worker's ownership-lost settle must "
            "not release the successor's lease"
        )
        oa["release_b"].set()
        await asyncio.wait_for(worker_b, timeout=DRAIN_TIMEOUT)
        assert file_id_o not in processor._active_file_ids, (
            "AC10 (overlap): the lease must release when the successor "
            "settles"
        )
    finally:
        processor.shutdown_event.set()


async def test_stale_generation_complete_settle_is_fenced(env, monkeypatch):
    """A lease change after the precheck still fences complete settlement."""
    route_env = env
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", True)
    processor = _make_processor(route_env.pool)
    with route_env.pool.connection() as conn:
        ensure_jobs_schema(conn)
        job_id = processor._make_ingest_lease(conn).enqueue(
            INGESTION_QUEUE,
            {"file_path": "stale-complete.sql", "vault_id": VAULT_ID},
        )
        conn.commit()

    job = await processor._claim_next_ingest_job("same-worker")
    assert job is not None
    generation = int(job["lease_generation"])
    real_make_lease = processor._make_ingest_lease

    class _RacingLease:
        def __init__(self, conn):
            self.lease = real_make_lease(conn)
            self.conn = conn

        def complete(self, job_id, worker_id, result=None, *, lease_generation=None):
            # Simulate a successor generation appearing after _settle_ingest_job
            # reads the current generation but before complete performs its UPDATE.
            self.conn.execute(
                "UPDATE jobs SET lease_generation = lease_generation + 1 "
                "WHERE id = ?",
                (job_id,),
            )
            return self.lease.complete(
                job_id,
                worker_id,
                result,
                lease_generation=lease_generation,
            )

    monkeypatch.setattr(
        processor, "_make_ingest_lease", lambda conn: _RacingLease(conn)
    )
    settled = await processor._settle_ingest_job(
        int(job["id"]),
        "same-worker",
        "complete",
        lease_generation=generation,
    )
    assert settled == "ownership_lost"
    with sqlite3.connect(route_env.db_path) as check_conn:
        status = check_conn.execute(
            "SELECT status FROM jobs WHERE id = ?", (int(job["id"]),)
        ).fetchone()[0]
    assert status == "running"


async def test_lost_recovery_worker_releases_unowned_reservation(env, monkeypatch):
    route_env = env
    processor = _make_processor(route_env.pool)
    file_id = route_env.seed_file("pending", name="lost-reservation.sql")
    with route_env.pool.connection() as conn:
        ensure_jobs_schema(conn)
        conn.execute("UPDATE files SET phase = 'queued' WHERE id = ?", (file_id,))
        conn.commit()
    assert await processor._claim_recovery_file(file_id)
    assert await processor.enqueue(
        str(route_env.tmp_path / "lost-reservation.sql"),
        VAULT_ID,
        file_id=file_id,
        _recovery_claim=True,
        _maintenance_checked=True,
    )
    job = await processor._claim_next_ingest_job("reservation-worker")
    assert job is not None

    async def no_processing(_task):
        return None

    async def lose_ownership(*_args, **_kwargs):
        with route_env.pool.connection() as conn:
            conn.execute("UPDATE jobs SET status = 'completed' WHERE id = ?", (job["id"],))
            conn.commit()
        return _OWNERSHIP_LOST

    monkeypatch.setattr(processor, "_run_task_processing", no_processing)
    monkeypatch.setattr(processor, "_settle_ingest_job", lose_ownership)
    await processor._process_ingest_job_row(job, "reservation-worker")
    assert file_id not in processor._recovery_file_ids


async def test_lost_recovery_worker_preserves_successor_reservation(
    env, monkeypatch
):
    route_env = env
    processor = _make_processor(route_env.pool)
    file_id = route_env.seed_file("pending", name="successor-reservation.sql")
    with route_env.pool.connection() as conn:
        ensure_jobs_schema(conn)
        conn.execute("UPDATE files SET phase = 'queued' WHERE id = ?", (file_id,))
        conn.commit()
    assert await processor._claim_recovery_file(file_id)
    assert await processor.enqueue(
        str(route_env.tmp_path / "successor-reservation.sql"),
        VAULT_ID,
        file_id=file_id,
        _recovery_claim=True,
        _maintenance_checked=True,
    )
    job = await processor._claim_next_ingest_job("reservation-worker")
    assert job is not None

    async def no_processing(_task):
        return None

    async def ownership_lost(*_args, **_kwargs):
        # A janitor reclaim flips the same row back to pending. It is still a
        # live owner, so the real ownership guard must keep the reservation.
        with route_env.pool.connection() as conn:
            conn.execute("UPDATE jobs SET status = 'pending' WHERE id = ?", (job["id"],))
            conn.commit()
        return _OWNERSHIP_LOST

    monkeypatch.setattr(processor, "_run_task_processing", no_processing)
    monkeypatch.setattr(processor, "_settle_ingest_job", ownership_lost)
    await processor._process_ingest_job_row(job, "reservation-worker")
    assert file_id in processor._recovery_file_ids


async def test_durable_worker_cancellation_releases_scan_holder(env, monkeypatch):
    route_env = env
    file_path = _write_scan_file(route_env.tmp_path, "cancelled-durable-scan.sql")
    processor = _make_processor(route_env.pool)
    reached = asyncio.Event()
    release = asyncio.Event()
    real_parse = processor.processor._process_schema_file

    async def parked_parse(*args, **kwargs):
        reached.set()
        await release.wait()
        return await real_parse(*args, **kwargs)

    monkeypatch.setattr(processor.processor, "_process_schema_file", parked_parse)
    with route_env.pool.connection() as conn:
        ensure_jobs_schema(conn)
    await processor.enqueue(file_path, VAULT_ID, source="scan")
    job = await processor._claim_next_ingest_job("cancel-worker")
    assert job is not None
    worker = asyncio.create_task(processor._process_ingest_job_row(job, "cancel-worker"))
    await asyncio.wait_for(reached.wait(), timeout=PARK_TIMEOUT)
    rows = _rows_for_path(route_env.db_path, file_path)
    assert rows and rows[0] in processor._active_file_ids
    worker.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(worker, timeout=DRAIN_TIMEOUT)
    release.set()
    assert rows[0] not in processor._active_file_ids
    assert not processor._durable_scan_holders


async def test_terminal_parked_scan_holder_is_released(env, monkeypatch):
    route_env = env
    file_path = _write_scan_file(route_env.tmp_path, "terminal-parked-scan.sql")
    processor = _make_processor(route_env.pool)
    real_parse = processor.processor._process_schema_file
    calls = 0

    async def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DocumentProcessingError("retry once")
        return await real_parse(*args, **kwargs)

    monkeypatch.setattr(processor.processor, "_check_duplicate", lambda *a, **k: None)
    monkeypatch.setattr(processor.processor, "_process_schema_file", fail_once)
    with route_env.pool.connection() as conn:
        ensure_jobs_schema(conn)
    await processor.enqueue(file_path, VAULT_ID, source="scan")
    job = await processor._claim_next_ingest_job("terminal-worker")
    assert job is not None
    await processor._process_ingest_job_row(job, "terminal-worker")
    rows = _rows_for_path(route_env.db_path, file_path)
    assert rows and rows[0] in processor._active_file_ids
    with route_env.pool.connection() as conn:
        conn.execute("UPDATE jobs SET status = 'failed' WHERE id = ?", (job["id"],))
        conn.commit()
    await processor._release_terminal_durable_scan_holders()
    assert rows[0] not in processor._active_file_ids
    assert not processor._durable_scan_holders


async def test_durable_recovery_job_noop_on_settled_file(env, monkeypatch):
    """AC11 — RED at base, GREEN after the fix.

    Drives the REAL recovery path end to end: the recovery reservation is
    claimed, the recovery enqueue runs through the real durable insert with
    the recovery_claim payload, the competing original worker settles the
    file before the durable worker starts, and the fused processing-start
    gate refuses. Kills: the unguarded flip that re-ingests a settled file
    (base), a durable worker that never releases the recovery reservation
    at terminal settle, and a refusal that clobbers the settled status.
    RED at base: the real parse runs (no gate) and the reservation leaks.
    """
    route_env = env
    name = "durable-noop.sql"
    file_path = str(route_env.tmp_path / name)
    _write_scan_file(route_env.tmp_path, name)
    file_id = route_env.seed_file("pending", name=name)
    conn = route_env.pool.get_connection()
    try:
        conn.execute(
            "UPDATE files SET status = 'pending', phase = 'queued', "
            "phase_started_at = ? WHERE id = ?",
            (OLD_TIMESTAMP, file_id),
        )
        conn.commit()
    finally:
        route_env.pool.release_connection(conn)
    conn = sqlite3.connect(route_env.db_path)
    try:
        ensure_jobs_schema(conn)
    finally:
        conn.close()

    processor = _make_processor(route_env.pool)
    parse_calls = {"n": 0}
    real_parse = processor.processor._process_schema_file

    async def counting_parse(*args, **kwargs):
        parse_calls["n"] += 1
        return await real_parse(*args, **kwargs)

    monkeypatch.setattr(
        processor.processor, "_process_schema_file", counting_parse
    )

    assert await processor._claim_recovery_file(file_id) is True, (
        "AC11: the recovery reservation must be claimable"
    )
    enqueued = await processor.enqueue(
        file_path,
        VAULT_ID,
        source="upload",
        file_id=file_id,
        _recovery_claim=True,
        _maintenance_checked=True,
    )
    assert enqueued is True, (
        "AC11: the recovery enqueue through the real durable insert must "
        "be accepted"
    )

    # The competing original worker settles the file before the durable
    # worker starts (raw second connection, like the C3/C4 flips).
    flip_conn = sqlite3.connect(route_env.db_path)
    try:
        flip_conn.execute(
            "UPDATE files SET status = 'indexed', phase = 'error' "
            "WHERE id = ?",
            (file_id,),
        )
        flip_conn.commit()
    finally:
        flip_conn.close()

    job = await processor._claim_next_ingest_job("w1")
    assert job is not None, (
        "AC11: the recovery job row must be claimable"
    )
    await asyncio.wait_for(
        processor._process_ingest_job_row(job, "w1"), timeout=PARK_TIMEOUT
    )

    assert parse_calls["n"] == 0, (
        "AC11: a settled file must refuse the guarded flip with no parse "
        f"(base RED fires here; parse calls={parse_calls['n']})"
    )
    assert file_id not in processor._recovery_file_ids, (
        "AC11: the durable terminal settle must release the recovery "
        f"reservation (leaked: row {file_id})"
    )
    status = route_env.file_status(file_id)
    assert status == "indexed", (
        "AC11: the settled status must survive the refusal "
        f"(status={status!r})"
    )
