"""Issue #1220 follow-up (PR #1293 R-001): ``get_db`` releases off the loop.

``get_db`` is an ``async`` generator, so its ``finally`` runs on the event
loop. ``release_connection`` rolls back a connection left in a transaction,
and that rollback needs the connection's SQLite mutex. When a request is
cancelled while an ``asyncio.to_thread`` worker is still executing a write on
the connection (waiting on another writer's lock for up to ``busy_timeout``),
an on-loop rollback blocks the whole event loop until the worker gives up.

Both specs drive the REAL ``get_db`` through a real FastAPI app as a raw ASGI
call that the test cancels, so FastAPI's own dependency teardown runs:

1. a dirty release explicitly waiting for a real busy INSERT must not stall
   the loop, and the connection must still return to the pool. The test
   sequences rollback after the worker retrieves the SQLite error, so it
   measures release scheduling without racing rollback against sqlite3_step;
2. a second cancellation that lands while teardown is in progress must not
   leak the connection (the release is shielded and already scheduled).
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import pytest
from fastapi import Depends, FastAPI

from app.api import deps
from app.models.database import SQLiteConnectionPool

# The worker's write waits this long on the other writer's lock. A release run
# on the loop would stall it for most of this; off the loop it stalls ~0.
_BUSY_TIMEOUT_MS = 1000
# Max tolerated event-loop tick gap while the dirty release is blocked.
_MAX_LOOP_GAP_SECONDS = 0.2
# Cancellation gaps (in loop iterations) between the first and second cancel;
# spans the teardown window from its first step to after the release starts.
_TEARDOWN_CANCEL_GAPS = range(30)


class _SlowReleasePool(SQLiteConnectionPool):
    """Real pool whose release takes long enough for a cancel to land in it.

    ``release_entered`` is set as the release starts on its worker thread.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.release_entered = threading.Event()

    def release_connection(self, conn):
        self.release_entered.set()
        time.sleep(0.02)
        super().release_connection(conn)


def _make_pool(tmp_path, monkeypatch, cls=SQLiteConnectionPool):
    path = str(tmp_path / "get_db_release.db")
    pool = cls(path, max_size=2)
    conn = pool.get_connection()
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    pool.release_connection(conn)
    # get_db resolves the singleton through deps.get_pool at call time.
    monkeypatch.setattr(deps, "get_pool", lambda *a, **k: pool)
    return pool, path


def _scope(path: str) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
    }


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message):
    return None


def _all_returned(pool: SQLiteConnectionPool) -> bool:
    return pool._created_count > 0 and pool._pool.qsize() == pool._created_count


async def _wait_until(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_cancelled_dirty_release_does_not_stall_event_loop(tmp_path, monkeypatch):
    pool, path = _make_pool(tmp_path, monkeypatch)
    loop = asyncio.get_running_loop()
    insert_stepping = asyncio.Event()
    insert_outcome: list[BaseException | None] = []
    insert_finished = threading.Event()
    release_waited = threading.Event()
    release_finished = threading.Event()
    release = pool.release_connection

    def release_after_insert(conn):
        # Keep the real rollback from racing sqlite3_step's error retrieval
        # on Windows. Block the release itself for the real busy wait so an
        # on-loop teardown still stalls the ticker and fails this test.
        try:
            if not insert_finished.is_set() and insert_finished.wait(timeout=5):
                release_waited.set()
            release(conn)
        finally:
            release_finished.set()

    monkeypatch.setattr(pool, "release_connection", release_after_insert)

    def _trace(statement: str) -> None:
        # Called by sqlite3_step on the worker thread with the connection
        # mutex held, as the INSERT starts executing (before its lock wait).
        if statement.startswith("INSERT"):
            loop.call_soon_threadsafe(insert_stepping.set)

    def _insert(db) -> None:
        try:
            db.execute("INSERT INTO t VALUES (2)")
        except sqlite3.OperationalError as exc:
            insert_outcome.append(exc)
        else:
            insert_outcome.append(None)
        finally:
            insert_finished.set()

    app = FastAPI()

    @app.get("/write")
    async def write(db=Depends(deps.get_db)):
        db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        db.set_trace_callback(_trace)
        # Blocks in SQLite's busy handler (holding the connection mutex)
        # because ``other`` owns the write lock.
        await asyncio.to_thread(_insert, db)
        return {"ok": True}

    other = sqlite3.connect(path)
    other.execute("BEGIN IMMEDIATE")
    other.execute("INSERT INTO t VALUES (1)")
    gaps: list[float] = []

    async def ticker():
        while True:
            start = time.monotonic()
            await asyncio.sleep(0.01)
            gaps.append(time.monotonic() - start - 0.01)

    tick = asyncio.ensure_future(ticker())
    try:
        request = asyncio.ensure_future(app(_scope("/write"), _receive, _send))
        # The worker is inside sqlite3_step for the INSERT, holding the mutex.
        await asyncio.wait_for(insert_stepping.wait(), timeout=5)
        returned_before_cancel = bool(insert_outcome)
        gaps.clear()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        released = await _wait_until(lambda: _all_returned(pool), timeout=10)
        # Let the ticker record the tick that spans any stall.
        await asyncio.sleep(0.05)
    finally:
        tick.cancel()
        await asyncio.gather(tick, return_exceptions=True)
        other.rollback()
        other.close()
        if insert_stepping.is_set():
            await asyncio.to_thread(release_finished.wait, 6)
        pool.close_all()

    assert gaps, "loop ticker never ran"
    assert max(gaps) < _MAX_LOOP_GAP_SECONDS, (
        f"event loop stalled {max(gaps):.2f}s during the dirty release"
    )
    assert released, "cancelled request leaked its get_db connection"
    assert release_waited.is_set(), "release did not overlap the blocked INSERT"
    # The dirty release really raced a blocked write: the INSERT had not
    # returned at the cancel and then gave up in the busy wait ("database is
    # locked"), because ``other`` held the write lock throughout.
    assert not returned_before_cancel, "INSERT returned before the cancel"
    assert len(insert_outcome) == 1, insert_outcome
    assert isinstance(insert_outcome[0], sqlite3.OperationalError), insert_outcome
    assert "locked" in str(insert_outcome[0]), insert_outcome


async def test_cancel_during_teardown_still_releases(tmp_path, monkeypatch):
    pool, _path = _make_pool(tmp_path, monkeypatch, cls=_SlowReleasePool)

    yielded = asyncio.Event()
    handler_cancelled = asyncio.Event()

    app = FastAPI()

    @app.get("/hold")
    async def hold(db=Depends(deps.get_db)):
        yielded.set()  # get_db has checked out and yielded
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            # The first cancel reached the handler; unwinding into get_db's
            # teardown follows in this same task step.
            handler_cancelled.set()
            raise
        return {"ok": True}

    leaked_gap: int | None = None
    # Gaps whose second cancel landed inside get_db's teardown before the
    # release started on its thread: the window a bare ``await`` leaks in.
    pre_release_teardown_gaps: list[int] = []
    try:
        for gap in _TEARDOWN_CANCEL_GAPS:
            yielded.clear()
            handler_cancelled.clear()
            pool.release_entered.clear()
            request = asyncio.ensure_future(app(_scope("/hold"), _receive, _send))
            # Cancel only after the checkout finished, never during it.
            await asyncio.wait_for(yielded.wait(), timeout=5)
            request.cancel()
            for _ in range(gap):
                await asyncio.sleep(0)
            if handler_cancelled.is_set() and not pool.release_entered.is_set():
                pre_release_teardown_gaps.append(gap)
            # A second cancel arriving while get_db's teardown is running.
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            if not await _wait_until(lambda: _all_returned(pool), timeout=2):
                # The pool is now short a connection; later gaps would not
                # measure independently, so stop at the first leak.
                leaked_gap = gap
                break
    finally:
        pool.close_all()

    assert leaked_gap is None, f"connection leaked for second-cancel gap {leaked_gap}"
    assert pre_release_teardown_gaps, (
        "no second cancel landed in get_db's teardown before the release started"
    )
