"""Issue #1309 acceptance checks: the scan path must lease the row it creates.

Four frozen checks. Wording: RED at base 2aadf034, GREEN after the fix.

* AC1 ``test_scan_path_file_id_is_leased`` — a ``file_id=None`` task keeps
  the row it creates inside ``_active_file_ids`` for the whole
  ``process_file`` call and drops it once the task settles.
* AC2 ``test_rescan_leaves_live_scan_ingest_untouched`` — while that lease
  is held, the periodic rescan leaves the row's status alone and never
  pushes a recovery task for it. AC1 and AC2 are both required for green.
* AC3 ``test_pending_recovery_push_revalidates_ownership`` — a pending row
  that changes hands right after the recovery claim gets no second task, no
  job row, and its claim is released. Parametrized: the periodic leg
  (startup_cutoff=None) is RED at base because that arm has no fence; the
  startup leg is GREEN at base because the existing startup fence already
  catches the change-of-hands. Both legs are GREEN after the fix.
* AC4 ``test_processing_recovery_push_revalidates_ownership`` — same
  contract for the processing arm's demote-commit-then-push window.
"""

import asyncio
import inspect
import sqlite3

import pytest
from test_m03_ingest_cancel import VAULT_ID

from app.config import settings
from app.services import background_tasks as background_tasks_module
from app.services.background_tasks import BackgroundProcessor
from app.services.job_lease import ensure_jobs_schema

pytest_plugins = ("test_m03_ingest_cancel",)

# Far in the past: older than every stranded-row timeout these checks use.
OLD_TIMESTAMP = "2000-01-01 00:00:00"
CUTOFF = "2025-01-01T12:00:00+00:00"
PARK_TIMEOUT = 10
DRAIN_TIMEOUT = 5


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


def _reage_phase(db_path, file_id):
    """Restore the parse age that process_file's set_phase just refreshed."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE files SET phase_started_at = ? WHERE id = ?",
            (OLD_TIMESTAMP, file_id),
        )
        conn.commit()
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


def _recording_enqueue(processor, calls, *, recovery_only=True):
    """Count recovery pushes that reach the real enqueue, then delegate."""
    real_enqueue = processor.enqueue

    async def recording_enqueue(*_args, **kwargs):
        if not recovery_only or kwargs.get("_maintenance_checked"):
            calls.append(kwargs.get("file_id"))
        return await real_enqueue(*_args, **kwargs)

    return recording_enqueue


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


def _parking_parse(real_parse, db_path, file_path, reached, release, observed):
    """Park inside the real parse: record the row, restore its age, wait."""

    async def parking_parse(*_args, **_kwargs):
        ids = _rows_for_path(db_path, file_path)
        file_id = ids[0] if ids else None
        observed["file_id"] = file_id
        if file_id is not None:
            # process_file's set_phase just re-stamped the parse as fresh;
            # AC2 needs the age a long-running parse would really have.
            _reage_phase(db_path, file_id)
        reached.set()
        await release.wait()
        result = real_parse(*_args, **_kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    return parking_parse


async def test_scan_path_file_id_is_leased(env, monkeypatch):
    """AC1 — RED at base, GREEN after the fix.

    A file_id=None scan task must register the row it creates in
    ``_active_file_ids`` while ``process_file`` is still executing, and
    must drop that lease once the task settles. Kills: no registration at
    all (base), registration only after ``process_file`` returns,
    register-but-never-release, and registration in any other set.
    """
    route_env = env
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", False)
    file_path = _write_scan_file(route_env.tmp_path, "scan-lease.sql")
    processor = _make_processor(route_env.pool)
    assert processor.processor is not None
    # Attempt 2 re-runs process_file on the row attempt 1 created; the
    # duplicate-hash refusal would settle it permanently before the parse
    # seam. The lease contract under test is orthogonal to dup detection.
    monkeypatch.setattr(
        processor.processor, "_check_duplicate", lambda *a, **k: None
    )
    assert processor.processor.pool is not None

    reached = asyncio.Event()
    release = asyncio.Event()
    observed = {}
    monkeypatch.setattr(
        processor.processor,
        "_process_schema_file",
        _parking_parse(
            processor.processor._process_schema_file,
            route_env.db_path,
            file_path,
            reached,
            release,
            observed,
        ),
    )

    wrapper = await _start_scan_task(processor, file_path)
    try:
        try:
            await asyncio.wait_for(reached.wait(), timeout=PARK_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise AssertionError(
                "AC1: scan-path file_id must be leased; the "
                "_process_schema_file park seam was never reached "
                "(check harness problem, not the defect)"
            ) from exc
        file_id = observed.get("file_id")
        assert file_id is not None, (
            "AC1: scan-path file_id must be leased; process_file never "
            "created the files row"
        )
        assert file_id in processor._active_file_ids, (
            "AC1: scan-path file_id must be leased; row "
            f"{file_id} was not in _active_file_ids while process_file "
            "was executing"
        )
    finally:
        release.set()
        await _drain(wrapper)

    assert observed.get("file_id") not in processor._active_file_ids, (
        f"AC1: scan-path file_id must be leased; row {observed.get('file_id')} "
        "is still in _active_file_ids after the task settled"
    )


async def test_rescan_leaves_live_scan_ingest_untouched(env, monkeypatch):
    """AC2 — RED at base, GREEN after the fix.

    A scan ingest that adopted a stranded-looking row holds its lease (AC1's
    seam) while the periodic rescan runs; the sweep must leave status alone
    and must not push a recovery task. AC1 and AC2 are both required for
    green: AC1 discriminates the process_file lease seam, this check
    discriminates that the wrapper-held lease actually protects the row.
    """
    route_env = env
    monkeypatch.setattr(settings, "ingestion_job_lease_enabled", False)
    name = "live-scan.sql"
    file_path = _write_scan_file(route_env.tmp_path, name)
    file_id = _seed_stranded_row(
        route_env, name, status="processing", phase="parsing"
    )
    processor = _make_processor(route_env.pool)
    assert processor.processor is not None
    # Attempt 2 re-runs process_file on the row attempt 1 created; the
    # duplicate-hash refusal would settle it permanently before the parse
    # seam. The lease contract under test is orthogonal to dup detection.
    monkeypatch.setattr(
        processor.processor, "_check_duplicate", lambda *a, **k: None
    )

    reached = asyncio.Event()
    release = asyncio.Event()
    observed = {}
    monkeypatch.setattr(
        processor.processor,
        "_process_schema_file",
        _parking_parse(
            processor.processor._process_schema_file,
            route_env.db_path,
            file_path,
            reached,
            release,
            observed,
        ),
    )

    wrapper = await _start_scan_task(processor, file_path)
    enqueue_calls = []
    monkeypatch.setattr(
        processor, "enqueue", _recording_enqueue(processor, enqueue_calls)
    )
    try:
        try:
            await asyncio.wait_for(reached.wait(), timeout=PARK_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise AssertionError(
                "AC2: periodic rescan must not re-enqueue; the "
                "_process_schema_file park seam was never reached "
                "(check harness problem, not the defect)"
            ) from exc
        rows = _rows_for_path(route_env.db_path, file_path)
        assert rows == [file_id], (
            "AC2: periodic rescan must not re-enqueue; the scan task did "
            f"not adopt the seeded row (rows={rows})"
        )
        await asyncio.wait_for(
            processor._recover_stranded_pending_rows(),
            timeout=PARK_TIMEOUT,
        )
        status = route_env.file_status(file_id)
        assert status == "processing", (
            "AC2: periodic rescan must not re-enqueue; the live "
            f"scan-ingest row was reclaimed (status={status!r})"
        )
        assert enqueue_calls == [], (
            "AC2: periodic rescan must not re-enqueue; recovery pushed "
            f"{enqueue_calls}"
        )
    finally:
        release.set()
        await _drain(wrapper)


@pytest.mark.parametrize(
    "startup_cutoff",
    [None, CUTOFF],
    ids=["periodic", "startup"],
)
async def test_pending_recovery_push_revalidates_ownership(
    env, monkeypatch, startup_cutoff
):
    """AC3 — periodic leg RED at base, startup leg GREEN at base; both
    legs GREEN after the fix.

    The change-of-hands lands inside the recovery claim, i.e. after any
    claim-time check and before the fence or the push. At base the startup
    arm's existing fence catches it (GREEN); the periodic arm has no fence
    between its SELECT snapshot and the push, so the push lands (RED).
    """
    route_env = env
    name = "pending-push.sql"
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
    enqueue_calls = []
    monkeypatch.setattr(
        processor, "enqueue", _recording_enqueue(processor, enqueue_calls)
    )

    real_claim = processor._claim_recovery_file
    claimed = []
    flip_state = {"landed": False}

    async def claim_then_settle(row_id):
        ok = await real_claim(row_id)
        if not ok:
            return False
        claimed.append(int(row_id))
        if not flip_state["landed"]:
            # Change-of-hands right after the claim: the original worker
            # settles the row before the fence or the push can run.
            flip_conn = sqlite3.connect(route_env.db_path)
            try:
                flip_conn.execute(
                    "UPDATE files SET status = 'indexed' WHERE id = ?",
                    (int(row_id),),
                )
                flip_conn.commit()
            finally:
                flip_conn.close()
            flip_state["landed"] = True
        return True

    monkeypatch.setattr(processor, "_claim_recovery_file", claim_then_settle)

    if startup_cutoff is None:
        await asyncio.wait_for(
            processor._recover_stranded_pending_rows(),
            timeout=PARK_TIMEOUT,
        )
    else:
        await asyncio.wait_for(
            processor._recover_stranded_pending_rows(
                require_older_than_minutes=None,
                startup_cutoff=startup_cutoff,
            ),
            timeout=PARK_TIMEOUT,
        )

    assert claimed == [file_id], (
        "AC3: pending-arm push must be skipped; the sweep never claimed "
        f"row {file_id} (claimed={claimed})"
    )
    assert enqueue_calls == [], (
        "AC3: pending-arm push must be skipped; recovery pushed "
        f"{enqueue_calls}"
    )
    assert file_id not in processor._recovery_file_ids, (
        "AC3: pending-arm push must be skipped; the recovery claim for "
        f"row {file_id} was not released"
    )
    jobs = _jobs_rows_for(route_env.db_path, file_id)
    assert jobs == 0, (
        "AC3: pending-arm push must be skipped; recovery left "
        f"{jobs} job row(s) for row {file_id}"
    )
    status = _row_status(route_env.db_path, file_id)
    assert status == "indexed", (
        "AC3: pending-arm push must be skipped; the change-of-hands did "
        f"not land (status={status!r})"
    )


async def test_processing_recovery_push_revalidates_ownership(
    env, monkeypatch
):
    """AC4 — RED at base, GREEN after the fix.

    The processing arm demotes first and pushes second; the change-of-hands
    lands on the demote's own affected-row read, i.e. after the demote and
    before the push. At base the push lands anyway (RED); after the fix the
    push must be skipped and the claim released.
    """
    route_env = env
    name = "processing-push.sql"
    _write_scan_file(route_env.tmp_path, name)
    file_id = _seed_stranded_row(
        route_env, name, status="processing", phase=None
    )
    processor = _make_processor(route_env.pool)
    enqueue_calls = []
    monkeypatch.setattr(
        processor, "enqueue", _recording_enqueue(processor, enqueue_calls)
    )

    real_affected = background_tasks_module._affected_rows
    flip_state = {"landed": False}

    def demote_then_settle(cursor):
        result = real_affected(cursor)
        if not flip_state["landed"]:
            conn = cursor.connection
            row = conn.execute(
                "SELECT status FROM files WHERE id = ?", (file_id,)
            ).fetchone()
            if row is not None and row[0] == "pending":
                # Change-of-hands between the demote commit and the push:
                # the original worker settles the row the demote just
                # demoted, on the same connection, before the commit.
                conn.execute(
                    "UPDATE files SET status = 'indexed' WHERE id = ?",
                    (file_id,),
                )
                flip_state["landed"] = True
        return result

    monkeypatch.setattr(
        background_tasks_module, "_affected_rows", demote_then_settle
    )

    await asyncio.wait_for(
        processor._recover_stranded_pending_rows(),
        timeout=PARK_TIMEOUT,
    )

    assert flip_state["landed"] is True, (
        "AC4: processing-arm push must be skipped; the change-of-hands "
        "never landed (the sweep never demoted the row)"
    )
    assert enqueue_calls == [], (
        "AC4: processing-arm push must be skipped; recovery pushed "
        f"{enqueue_calls}"
    )
    assert file_id not in processor._recovery_file_ids, (
        "AC4: processing-arm push must be skipped; the recovery claim for "
        f"row {file_id} was not released"
    )
    status = _row_status(route_env.db_path, file_id)
    assert status == "indexed", (
        "AC4: processing-arm push must be skipped; the change-of-hands "
        f"did not land (status={status!r})"
    )
