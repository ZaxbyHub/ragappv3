"""Issue #1220 follow-up (PR #1293 R-001): ``get_db`` releases off the loop.

``get_db`` is an ``async`` generator, so its ``finally`` runs on the event
loop. ``release_connection`` rolls back a connection left in a transaction,
and that rollback needs the connection's SQLite mutex. When a request is
cancelled while an ``asyncio.to_thread`` worker is still executing a write on
the connection (waiting on another writer's lock for up to ``busy_timeout``),
an on-loop rollback blocks the whole event loop until the worker gives up.

Both specs drive the REAL ``get_db`` through a real FastAPI app as a raw ASGI
call that the test cancels, so FastAPI's own dependency teardown runs:

1. a dirty release blocked behind a busy worker must not stall the loop, and
   the connection must still return to the pool;
2. a second cancellation that lands while teardown is in progress must not
   leak the connection (the release is shielded and already scheduled).
"""

from __future__ import annotations

import asyncio
import sqlite3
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
    """Real pool whose release takes long enough for a cancel to land in it."""

    def release_connection(self, conn):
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
    writing = asyncio.Event()

    app = FastAPI()

    @app.get("/write")
    async def write(db=Depends(deps.get_db)):
        db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        writing.set()
        # Blocks in SQLite's busy handler (holding the connection mutex)
        # because ``other`` owns the write lock.
        await asyncio.to_thread(db.execute, "INSERT INTO t VALUES (2)")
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
        await asyncio.wait_for(writing.wait(), timeout=5)
        # Let the worker enter the INSERT and its busy wait.
        await asyncio.sleep(0.1)
        gaps.clear()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        released = await _wait_until(lambda: _all_returned(pool), timeout=10)
        # Let the ticker record the tick that spans any stall.
        await asyncio.sleep(0.05)
    finally:
        tick.cancel()
        other.rollback()
        other.close()
        pool.close_all()

    assert gaps, "loop ticker never ran"
    assert max(gaps) < _MAX_LOOP_GAP_SECONDS, (
        f"event loop stalled {max(gaps):.2f}s during the dirty release"
    )
    assert released, "cancelled request leaked its get_db connection"


async def test_cancel_during_teardown_still_releases(tmp_path, monkeypatch):
    pool, _path = _make_pool(tmp_path, monkeypatch, cls=_SlowReleasePool)

    app = FastAPI()

    @app.get("/hold")
    async def hold(db=Depends(deps.get_db)):
        await asyncio.sleep(60)
        return {"ok": True}

    leaked: list[int] = []
    try:
        for gap in _TEARDOWN_CANCEL_GAPS:
            request = asyncio.ensure_future(app(_scope("/hold"), _receive, _send))
            assert await _wait_until(lambda: pool._pool.qsize() == pool._created_count - 1, 5)
            request.cancel()
            for _ in range(gap):
                await asyncio.sleep(0)
            # A second cancel arriving while get_db's teardown is running.
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            if not await _wait_until(lambda: _all_returned(pool), timeout=2):
                leaked.append(gap)
                # Recover so later gaps measure independently.
                pool._created_count = pool._pool.qsize()
    finally:
        pool.close_all()

    assert not leaked, f"connection leaked for second-cancel gaps {leaked}"
