"""Issue #1220 follow-up (PR #1293 R-001): ``get_db`` releases off the loop.

``get_db`` is an ``async`` generator, so its ``finally`` runs on the event
loop. ``release_connection`` rolls back a connection left in a transaction,
and that rollback needs the connection's SQLite mutex. The test holds that
mutex inside a SQLite function invoked by the INSERT on an
``asyncio.to_thread`` worker. An on-loop rollback would block the event loop
until the worker's synchronization wait expires.

Both specs drive the REAL ``get_db`` through a real FastAPI app as a raw ASGI
call that the test cancels, so FastAPI's own dependency teardown runs:

1. a dirty release blocked behind a busy worker must not stall the loop, and
   the connection must still return to the pool;
2. a second cancellation that lands while teardown is in progress must not
   leak the connection (the release is shielded and already scheduled).
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import suppress

import pytest
from fastapi import Depends, FastAPI

from app.api import deps
from app.models.database import SQLiteConnectionPool

# Cancellation gaps (in loop iterations) between the first and second cancel;
# spans the teardown window from its first step to after the release starts.
_TEARDOWN_CANCEL_GAPS = range(30)


class _ObservedReleasePool(SQLiteConnectionPool):
    """Real pool that signals when release starts."""

    release_delay = 0.0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.release_entered = threading.Event()

    def release_connection(self, conn):
        self.release_entered.set()
        if self.release_delay:
            time.sleep(self.release_delay)
        super().release_connection(conn)


class _SlowReleasePool(_ObservedReleasePool):
    """Delay release long enough for a second cancellation to land in it."""

    release_delay = 0.02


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
    pool, _path = _make_pool(tmp_path, monkeypatch, cls=_ObservedReleasePool)
    pool.release_entered.clear()
    loop = asyncio.get_running_loop()
    insert_stepping = asyncio.Event()
    finish_insert = threading.Event()
    insert_gate_expired = threading.Event()
    insert_worker: asyncio.Task[None] | None = None

    def _held_value() -> int:
        # SQLite invokes this function during the INSERT with the connection
        # mutex held. The finite wait also lets a broken on-loop rollback
        # finish so the ticker can report the stall.
        loop.call_soon_threadsafe(insert_stepping.set)
        if not finish_insert.wait(timeout=5):
            insert_gate_expired.set()
        return 2

    def _insert(db) -> None:
        db.execute("INSERT INTO t VALUES (held_value())")

    app = FastAPI()

    @app.get("/write")
    async def write(db=Depends(deps.get_db)):
        nonlocal insert_worker
        db.create_function("held_value", 0, _held_value)
        # Mark the connection dirty before the worker enters sqlite3_step.
        db.execute("BEGIN")
        insert_worker = asyncio.create_task(asyncio.to_thread(_insert, db))
        await asyncio.shield(insert_worker)
        return {"ok": True}

    request = asyncio.create_task(app(_scope("/write"), _receive, _send))
    try:
        await _wait_until(lambda: insert_stepping.is_set() or request.done(), timeout=5)
        if request.done():
            request.result()
        assert insert_stepping.is_set(), "request ended before the INSERT entered SQLite"
        assert insert_worker is not None and not insert_worker.done()

        request.cancel()
        release_started = await _wait_until(pool.release_entered.is_set, timeout=5)
        returned_while_blocked = _all_returned(pool)
        # The loop must reach this point while the release is still pending.
        # An on-loop rollback would wait for the mutex until the gate expires.
        finish_insert.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(request), timeout=5)
        released = await _wait_until(lambda: _all_returned(pool), timeout=10)
        await asyncio.wait_for(asyncio.shield(insert_worker), timeout=5)

        assert not insert_gate_expired.is_set(), "event loop stalled during the dirty release"
        assert release_started, "release did not begin while the INSERT was blocked"
        assert not returned_while_blocked, "dirty connection returned before the INSERT finished"
        assert released, "cancelled request leaked its get_db connection"
        returned = pool.get_connection()
        try:
            assert not returned.in_transaction, "returned connection is still dirty"
            assert returned.execute("SELECT x FROM t").fetchall() == []
        finally:
            pool.release_connection(returned)
    finally:
        finish_insert.set()
        try:
            if not request.done():
                request.cancel()
                with suppress(asyncio.CancelledError):
                    await asyncio.wait_for(request, timeout=5)
            if insert_worker is not None and not insert_worker.done():
                await asyncio.wait_for(asyncio.shield(insert_worker), timeout=5)
        finally:
            pool.close_all()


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
