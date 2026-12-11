"""Issue #1292 — a request connection is not released under a stranded worker.

AC1: cancelling a handler that is awaiting ``to_thread`` work on the
request-scoped connection must not return that connection to the pool until the
worker thread has finished. The next checkout must stay blocked until then.
AC2: when the worker finishes after the cancel, the connection is released
exactly once and with no open transaction.

The AC1 spec drives the real ``get_db`` through a real FastAPI app as a raw ASGI
call that the test cancels, reusing the harness shape of
``test_get_db_release_off_loop.py``.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import pytest
from fastapi import Depends, FastAPI

from app.api import deps
from app.models import db_lease
from app.models.database import SQLiteConnectionPool
from app.models.db_lease import (
    ConnectionLease,
    lease_for,
    register_lease,
    to_thread_on_connection,
    unregister_lease,
)


class _CountingPool(SQLiteConnectionPool):
    """Real pool that counts releases, to prove "exactly once"."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.releases = 0
        self._count_lock = threading.Lock()

    def release_connection(self, conn):
        with self._count_lock:
            self.releases += 1
        super().release_connection(conn)


class _FakePool:
    def __init__(self):
        self.released: list[object] = []

    def release_connection(self, conn):
        self.released.append(conn)


def _make_pool(tmp_path, monkeypatch, cls=_CountingPool):
    path = str(tmp_path / "lease.db")
    pool = cls(path, max_size=1)
    conn = pool.get_connection()
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    pool.release_connection(conn)
    pool.releases = 0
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


async def _wait_until(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_ac1_release_waits_for_stranded_worker(tmp_path, monkeypatch):
    pool, _path = _make_pool(tmp_path, monkeypatch)
    worker_started = threading.Event()
    let_worker_finish = threading.Event()
    captured: list[sqlite3.Connection] = []

    def _worker(db):
        worker_started.set()
        # Holds the connection while the request is cancelled.
        let_worker_finish.wait(10)
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()

    app = FastAPI()

    @app.get("/work")
    async def work(db=Depends(deps.get_db)):
        captured.append(db)
        await to_thread_on_connection(db, _worker, db)
        return {"ok": True}

    request = asyncio.ensure_future(app(_scope("/work"), _receive, _send))
    try:
        assert await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, worker_started.wait, 5),
            timeout=10,
        ), "worker never started"

        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

        # AC1: a checkout initiated WHILE the worker runs must stay pending, and
        # then obtain the same clean connection once the worker finishes.
        pending = asyncio.ensure_future(pool.get_connection_async(max_wait_attempts=200))
        await asyncio.sleep(0.3)
        assert not pending.done(), (
            "a checkout completed while the worker still held the connection"
        )
        assert pool._pool.qsize() == 0, "connection was returned while a worker held it"
        assert pool.releases == 0, "release ran under the stranded worker"

        # Let the worker finish: now, and only now, that checkout completes.
        let_worker_finish.set()
        again = await asyncio.wait_for(pending, timeout=20)
        assert pool.releases == 1, f"expected exactly one release, got {pool.releases}"

        conn = captured[0]
        assert again is conn
        assert conn.in_transaction is False
        pool.release_connection(again)
    finally:
        let_worker_finish.set()
        pool.close_all()


async def test_ac2_release_is_once_in_both_orders():
    fake = _FakePool()
    conn = object()

    # order 1: release twice, no worker
    lease = ConnectionLease(fake, conn)
    lease.release_when_idle()
    lease.release_when_idle()
    assert fake.released == [conn]
    assert lease.released is True

    # order 2: release while a worker is running, then settle, then release again
    fake2 = _FakePool()
    lease2 = ConnectionLease(fake2, conn)
    token = lease2.begin_worker()
    lease2.release_when_idle()          # defers
    assert fake2.released == []
    lease2.end_worker(token)            # last worker settles -> release
    assert fake2.released == [conn]
    lease2.release_when_idle()          # second call is a no-op
    assert fake2.released == [conn]


async def test_unleased_connection_in_a_scope_fails_closed():
    """Inside a request scope an unleased connection is an error, not a fallback."""
    fake = _FakePool()
    leased = ConnectionLease(fake, object())
    other = object()
    register_lease(leased)
    try:
        with pytest.raises(RuntimeError, match="no request lease is registered"):
            await to_thread_on_connection(other, lambda: None)
    finally:
        unregister_lease(leased.conn)


async def test_outside_a_request_scope_uses_plain_thread():
    """No scope at all (background/tests invoking a handler directly) is not an error."""
    assert db_lease.current_leases() == {}
    assert await to_thread_on_connection(object(), lambda a: a + 1, 41) == 42


async def test_registered_lease_is_looked_up_by_connection():
    fake = _FakePool()
    conn = object()
    lease = ConnectionLease(fake, conn)
    register_lease(lease)
    try:
        assert lease_for(conn) is lease
        seen = await to_thread_on_connection(conn, db_lease.lease_for, conn)
        assert seen is lease
    finally:
        unregister_lease(conn)
    assert lease_for(conn) is None


async def test_queued_cancellation_settles_the_token(monkeypatch):
    """A worker cancelled before it starts must not strand the lease."""
    from concurrent.futures import ThreadPoolExecutor

    # Saturate the executor the helper actually uses, so the leased submission
    # stays queued and never runs.
    executor = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(db_lease, "_executor", executor)

    fake = _FakePool()
    lease = ConnectionLease(fake, object())
    blocker = threading.Event()
    started = threading.Event()

    executor.submit(lambda: (started.set(), blocker.wait(10)))
    assert started.wait(5)

    register_lease(lease)
    try:
        task = asyncio.ensure_future(
            to_thread_on_connection(lease.conn, lambda: None)
        )
        await asyncio.sleep(0.05)   # queued, not started
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        unregister_lease(lease.conn)
        blocker.set()
        executor.shutdown(wait=False)

    assert lease.in_flight == 0, "queued cancellation stranded a worker token"
    lease.release_when_idle()
    assert fake.released == [lease.conn]


async def test_worker_exception_propagates_unchanged():
    fake = _FakePool()
    lease = ConnectionLease(fake, object())
    register_lease(lease)
    try:
        with pytest.raises(ValueError, match="boom"):
            await to_thread_on_connection(
                lease.conn, lambda: (_ for _ in ()).throw(ValueError("boom"))
            )
    finally:
        unregister_lease(lease.conn)
    assert lease.in_flight == 0


def test_begin_worker_rejects_submission_after_release_starts():
    """PC-8: a detached child inheriting the scope cannot submit after release."""
    fake = _FakePool()
    lease = ConnectionLease(fake, object())
    token = lease.begin_worker()
    lease.release_when_idle()               # deferred, but closed to new workers
    with pytest.raises(RuntimeError, match="lease is closed"):
        lease.begin_worker()
    lease.end_worker(token)
    assert fake.released == [lease.conn]
    # Once released, still closed.
    with pytest.raises(RuntimeError, match="lease is closed"):
        lease.begin_worker()


async def test_shutdown_executor_refuses_new_submissions(monkeypatch):
    """PC-7: after lifespan shutdown the executor does not silently re-arm."""
    fake = _FakePool()
    lease = ConnectionLease(fake, object())
    register_lease(lease)
    try:
        db_lease.shutdown_lease_executor(wait=True)
        with pytest.raises(RuntimeError, match="shut down"):
            await to_thread_on_connection(lease.conn, lambda: None)
        # The failed submission must not leave a worker token behind.
        assert lease.in_flight == 0
    finally:
        unregister_lease(lease.conn)
        db_lease.reset_lease_executor_for_tests()


async def test_detached_child_cannot_submit_after_release():
    """A child task that inherited the scope fails closed once the request ends."""
    fake = _FakePool()
    lease = ConnectionLease(fake, object())
    register_lease(lease)
    started = asyncio.Event()
    proceed = asyncio.Event()
    errors: list[str] = []

    async def child():
        started.set()
        await proceed.wait()
        try:
            await to_thread_on_connection(lease.conn, lambda: None)
        except RuntimeError as exc:
            errors.append(str(exc))

    task = asyncio.ensure_future(child())      # inherits the scope's context
    try:
        await started.wait()
        unregister_lease(lease.conn)           # parent's request finishes
        lease.release_when_idle()
        proceed.set()
        await task
    finally:
        if not task.done():
            task.cancel()
    assert errors and "lease is closed" in errors[0]
    assert fake.released == [lease.conn]


async def test_connection_async_publication_failure_releases_exactly_once(
    tmp_path, monkeypatch
):
    """PC-2: the pool CM must not release a checkout that lease_checkout already freed."""
    path = str(tmp_path / "cm.db")
    pool = SQLiteConnectionPool(path, max_size=1)
    seed = pool.get_connection()
    seed.execute("CREATE TABLE t (x INTEGER)")
    seed.commit()
    pool.release_connection(seed)

    releases: list[object] = []
    original = pool.release_connection

    def _counting(conn):
        releases.append(conn)
        original(conn)

    monkeypatch.setattr(pool, "release_connection", _counting)

    def _boom(_lease):
        raise RuntimeError("publish failed")

    monkeypatch.setattr(db_lease, "register_lease", _boom)

    with pytest.raises(RuntimeError, match="publish failed"):
        async with pool.connection_async() as _conn:
            pass

    assert len(releases) == 1, f"expected exactly one release, got {len(releases)}"
    assert pool._pool.qsize() == 1, "the checkout did not return to the pool"
    pool.close_all()


async def test_lifespan_rearm_allows_submissions_after_shutdown():
    """PC-12: a new lifespan must re-enable request-connection submissions."""
    fake = _FakePool()
    lease = ConnectionLease(fake, object())
    register_lease(lease)
    try:
        db_lease.shutdown_lease_executor(wait=True)
        with pytest.raises(RuntimeError, match="shut down"):
            await to_thread_on_connection(lease.conn, lambda: None)
        db_lease.rearm_lease_executor()
        assert await to_thread_on_connection(lease.conn, lambda: 7) == 7
    finally:
        unregister_lease(lease.conn)
        db_lease.reset_lease_executor_for_tests()


def test_publication_failure_releases_the_checkout(tmp_path, monkeypatch):
    """PC-2: if publishing the lease fails, the checkout is released, not leaked."""
    path = str(tmp_path / "publish.db")
    pool = SQLiteConnectionPool(path, max_size=1)
    conn = pool.get_connection()
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    pool.release_connection(conn)
    assert pool._pool.qsize() == 1

    def _boom(_lease):
        raise RuntimeError("publish failed")

    monkeypatch.setattr(db_lease, "register_lease", _boom)
    checked_out = pool.get_connection()
    try:
        with pytest.raises(RuntimeError, match="publish failed"):
            db_lease.lease_checkout(pool, checked_out)
    finally:
        monkeypatch.undo()
    assert pool._pool.qsize() == 1, "the checkout leaked when publication failed"
    pool.close_all()


def test_uninspectable_handle_is_discarded_not_requeued(tmp_path):
    path = str(tmp_path / "discard.db")
    pool = SQLiteConnectionPool(path, max_size=2)
    conn = pool.get_connection()
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    created_before = pool._created_count

    conn.close()                      # now uninspectable
    pool.release_connection(conn)     # must not raise, must not requeue

    assert pool._pool.qsize() == 0, "an unusable handle was requeued"
    assert pool._created_count == created_before - 1
    replacement = pool.get_connection()
    assert replacement is not None
    pool.release_connection(replacement)
    pool.close_all()
