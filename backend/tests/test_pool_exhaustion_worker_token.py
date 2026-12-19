"""Issue #1220: an exhausted pool must not starve synchronous dependencies.

``get_db`` is the request-scoped connection dependency. When its checkout
blocked inside a plain ``def`` generator, FastAPI ran it on the anyio worker
pool, so every request waiting on an exhausted SQLite pool parked one worker
token for the whole checkout budget. Once the waiters held every token, any
other synchronous dependency -- such as ``csrf_protect`` on the routes that
depend on it -- queued behind them, even on a route that needs no connection.

This spec drives the REAL ``get_db`` and the REAL ``csrf_protect`` (the
double-submit validator, not the test bypass) through ASGI on a minimal app:

1. measure ``/csrf`` (only dependency: ``csrf_protect``) and a pure-async
   ``/async-only`` control route at rest;
2. exhaust a real ``SQLiteConnectionPool`` with ``/hold`` requests that keep
   their ``get_db`` connection checked out;
3. fire more ``/wait`` requests than the anyio worker pool has tokens, each
   blocking in ``get_db``'s checkout, and confirm they reached the checkout;
4. measure both routes again while the waiters are still pending.

The sync-dependency route must stay under ``_FAST_SECONDS`` AND the control
must stay under the same bound, so the check cannot pass by slowing both.
The pool's checkout budget is shrunk through ``CHECKOUT_WAIT_SECONDS`` (a
fixture-scoped monkeypatch; production defaults are untouched) so a starved
request would wait ~``_WAIT_SECONDS * 3`` -- well above the bound -- while a
healthy one takes milliseconds.
"""

from __future__ import annotations

import asyncio
import threading
import time

import anyio.to_thread
import httpx
import pytest
from fastapi import Depends, FastAPI

from app.api import deps
from app.models import database as app_database
from app.models.database import SQLiteConnectionPool
from app.security import CSRF_COOKIE_NAME, CSRFManager, csrf_protect

# Per-attempt checkout wait for the test pool; three attempts => 4.5 s budget,
# so a starved /csrf request is ~4.5 s while a healthy one is milliseconds.
_WAIT_SECONDS = 1.5
# Latency bound for both measured routes while the pool is exhausted. Healthy
# requests finish in milliseconds; the bound leaves ample CI headroom while
# staying far below the starved latency (~_WAIT_SECONDS * 3).
_FAST_SECONDS = 1.0
_POOL_SIZE = 2
# Waiters beyond the anyio token count, so the worker pool would be saturated
# if waiters held tokens.
_EXTRA_WAITERS = 20


class _CountingPool(SQLiteConnectionPool):
    """Real pool that counts entries into the blocking checkout."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered = 0
        self._entered_lock = threading.Lock()

    def get_connection(self, *args, **kwargs):
        with self._entered_lock:
            self.entered += 1
        return super().get_connection(*args, **kwargs)


@pytest.fixture
def exhaustible_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(app_database, "CHECKOUT_WAIT_SECONDS", _WAIT_SECONDS)
    pool = _CountingPool(str(tmp_path / "issue1220.db"), max_size=_POOL_SIZE)
    # get_db resolves the singleton through deps.get_pool at call time.
    monkeypatch.setattr(deps, "get_pool", lambda *a, **k: pool)
    yield pool
    pool.close_all()


def _build_app(release_holders: asyncio.Event, held: list[int]) -> FastAPI:
    app = FastAPI()
    app.state.csrf_manager = CSRFManager(redis_url="", ttl=900)

    @app.post("/csrf")
    def csrf_route(token: str = Depends(csrf_protect)):
        return {"ok": True}

    @app.get("/async-only")
    async def async_only():
        return {"ok": True}

    @app.get("/hold")
    async def hold(db=Depends(deps.get_db)):
        # Counted inside the handler: get_db has fully checked out by now.
        held[0] += 1
        await release_holders.wait()
        return {"held": True}

    @app.get("/wait")
    async def wait(db=Depends(deps.get_db)):
        return {"got": True}

    return app


async def _timed(coro) -> tuple[httpx.Response, float]:
    start = time.perf_counter()
    response = await asyncio.wait_for(coro, timeout=30)
    return response, time.perf_counter() - start


async def _wait_until(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_sync_dependency_not_starved_by_exhausted_pool(exhaustible_pool):
    pool = exhaustible_pool
    release_holders = asyncio.Event()
    held = [0]
    app = _build_app(release_holders, held)
    tokens = int(anyio.to_thread.current_default_thread_limiter().total_tokens)
    csrf_token = app.state.csrf_manager.generate_token()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        cookies={CSRF_COOKIE_NAME: csrf_token},
        headers={"X-CSRF-Token": csrf_token},
    ) as client:
        # L1: baseline at rest.
        base_csrf, base_csrf_s = await _timed(client.post("/csrf"))
        base_ctrl, base_ctrl_s = await _timed(client.get("/async-only"))
        assert base_csrf.status_code == 200, base_csrf.text
        assert base_ctrl.status_code == 200

        # L2: exhaust the pool with holders that keep their get_db connection.
        holders = [asyncio.create_task(client.get("/hold")) for _ in range(_POOL_SIZE)]
        assert await _wait_until(
            lambda: held[0] == _POOL_SIZE, timeout=10
        ), "holders never checked out the pool's connections"
        assert pool._created_count == _POOL_SIZE

        waiters = [
            asyncio.create_task(client.get("/wait"))
            for _ in range(tokens + _EXTRA_WAITERS)
        ]
        tasks = holders + waiters
        try:
            # Either checkout path admits at least this many concurrent
            # get_connection calls (dedicated executor workers vs. tokens).
            concurrent = min(SQLiteConnectionPool.CHECKOUT_EXECUTOR_MAX_WORKERS, tokens)
            want = _POOL_SIZE + concurrent
            assert await _wait_until(lambda: pool.entered >= want, timeout=10), (
                f"waiters never reached the checkout (entered={pool.entered})"
            )

            sat_csrf, sat_csrf_s = await _timed(client.post("/csrf"))
            sat_ctrl, sat_ctrl_s = await _timed(client.get("/async-only"))
            pending_waiters = sum(not t.done() for t in waiters)
            pending_holders = sum(not t.done() for t in holders)
        finally:
            release_holders.set()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)

    summary = (
        f"tokens={tokens} waiters={len(waiters)} entered={pool.entered} "
        f"baseline_csrf={base_csrf_s:.3f}s baseline_control={base_ctrl_s:.3f}s "
        f"saturated_csrf={sat_csrf_s:.3f}s saturated_control={sat_ctrl_s:.3f}s "
        f"pending_waiters={pending_waiters} pending_holders={pending_holders}"
    )

    # The control stays fast: the event loop itself was never the bottleneck.
    assert sat_ctrl.status_code == 200, summary
    assert sat_ctrl_s < _FAST_SECONDS, summary
    # The criterion: the synchronous-dependency route is not starved.
    assert sat_csrf.status_code == 200, f"{sat_csrf.status_code} {sat_csrf.text} {summary}"
    assert sat_csrf_s < _FAST_SECONDS, summary
    # The measurement happened while the pool was still exhausted.
    assert pending_holders == _POOL_SIZE, summary
    # Not exact equality: waiters drain through the bounded checkout executor
    # (CHECKOUT_EXECUTOR_MAX_WORKERS) and each fails after its own wait budget,
    # so a slow run can have finished a round before the measurement. What the
    # test needs is that the executor was still saturated with waiters while the
    # measured routes stayed fast; pool exhaustion itself is proven by the
    # holders above (and by _created_count below).
    assert pending_waiters >= concurrent, summary
    # Every request finished (no hang) and no connection leaked.
    assert all(isinstance(o, httpx.Response) for o in outcomes), outcomes
    assert pool._created_count <= _POOL_SIZE
    assert pool._pool.qsize() == pool._created_count, summary
