"""Request-scoped connection leases (issue #1292).

A request-scoped SQLite connection must not go back to the pool while a worker
thread that was handed that connection is still running. The release rolls back
a dirty handle and requeues it; the next borrower can then share the handle with
the stranded thread, whose ``BEGIN IMMEDIATE`` / ``commit`` / ``rollback`` lands
inside the next borrower's transaction. ``get_db`` already schedules the release
off the event loop and shields it from cancellation, but nothing ordered it
*after* the worker.

A :class:`ConnectionLease` is created per checkout and registered for the
request scope. Every request-connection ``to_thread`` call goes through
:func:`to_thread_on_connection`, which looks the lease up by the connection the
worker will actually use, registers a worker token before the thread starts and
settles it when the thread finishes — including when the awaiting coroutine was
cancelled, which is the case that used to strand the handle. Teardown then
releases *when idle*: immediately on the normal path, deferred to the last
worker's completion otherwise.

The scope holds a **map of connection to lease**, not a single slot: one request
can hold more than one request-scoped connection (``get_db`` plus an explicit
checkout in a route), and a single slot would silently lease the wrong one. A
connection with no registered lease is an error, never a silent fallback — a
fallback would let an unpublished production lease pass every static check while
running unleased.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Upper bound on concurrent request-connection worker threads. Mirrors the
# event loop's default executor sizing rather than adding a new bottleneck: the
# work here is SQLite I/O that may block up to ``busy_timeout``.
_EXECUTOR_MAX_WORKERS = 32

_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()
# True only while a shutdown drain is in progress. It must not outlive the drain:
# a process (or a test session) that shuts one lifespan down and then serves
# another must be able to submit again. Requests arriving during the drain itself
# are rejected, which is the window that matters — no new work can slip past the
# pool close.
_draining = False


class ConnectionLease:
    """Tracks worker-thread use of one checked-out connection.

    ``release_when_idle`` is the only release entry point for a leased
    connection. It releases immediately when no worker is running, and otherwise
    defers to the last worker's ``end_worker``. Release happens at most once per
    checkout, regardless of the order in which teardown and a manual ``finally``
    call it.
    """

    __slots__ = (
        "conn",
        "pool",
        "_lock",
        "_inflight",
        "_next_token",
        "_released",
        "_deferred",
    )

    def __init__(self, pool: Any, conn: Any) -> None:
        self.conn = conn
        self.pool = pool
        self._lock = threading.Lock()
        self._inflight: set[int] = set()
        self._next_token = 0
        self._released = False
        self._deferred = False

    # -- worker registration -------------------------------------------------
    def begin_worker(self) -> int:
        """Register a worker about to use the connection; returns its token.

        Raises once the release has begun: a task that outlives its request (a
        detached child inheriting the scope) must check out its own connection
        rather than submit onto a handle that is already queued for reuse.
        """
        with self._lock:
            if self._released or self._deferred:
                raise RuntimeError(
                    "connection lease is closed: a task outliving its request "
                    "must check out its own connection"
                )
            self._next_token += 1
            token = self._next_token
            self._inflight.add(token)
            return token

    def end_worker(self, token: int) -> None:
        """Settle a worker token; the final settlement may perform the release.

        Idempotent per token: the cancellation path and the worker's own
        ``finally`` can both reach it.
        """
        release = False
        with self._lock:
            self._inflight.discard(token)
            if not self._inflight and self._deferred and not self._released:
                self._released = True
                self._deferred = False
                release = True
        if release:
            self._release_now()

    # -- release -------------------------------------------------------------
    def release_when_idle(self) -> None:
        """Release the connection, waiting for any in-flight worker first.

        Runs on a worker thread (``get_db`` schedules it off the event loop).
        A second call for the same checkout is a no-op.
        """
        with self._lock:
            if self._released:
                logger.debug("connection_lease_release_ignored already_released=1")
                return
            if self._inflight:
                self._deferred = True
                return
            self._released = True
        self._release_now()

    def _release_now(self) -> None:
        # Never called while holding ``_lock``: the pool's release path takes its
        # own locks and may close the handle.
        try:
            self.pool.release_connection(self.conn)
        except Exception:  # noqa: BLE001 — teardown must not mask the caller
            logger.warning("connection_lease_release_failed", exc_info=True)

    @property
    def in_flight(self) -> int:
        """Number of worker tokens not yet settled (test/diagnostic helper)."""
        with self._lock:
            return len(self._inflight)

    @property
    def released(self) -> bool:
        with self._lock:
            return self._released


#: Leases registered for the request currently being served, keyed by ``id(conn)``.
#: A connection is alive for the whole scope, so ``id`` cannot be recycled inside it.
_CURRENT_LEASES: contextvars.ContextVar[Optional[dict[int, ConnectionLease]]] = (
    contextvars.ContextVar("request_connection_leases", default=None)
)


def register_lease(lease: ConnectionLease) -> None:
    """Register ``lease`` for the current request scope (copy-on-write).

    The scope map is replaced, never mutated in place: a child task that
    inherited the scope keeps the snapshot it was created with, so a request that
    finishes does not silently empty the child's view. The child then still finds
    the (now closed) lease and fails closed with the intended error.
    """
    current = _CURRENT_LEASES.get()
    leases = dict(current) if current else {}
    leases[id(lease.conn)] = lease
    _CURRENT_LEASES.set(leases)


def unregister_lease(conn: Any) -> Optional[ConnectionLease]:
    """Remove and return the lease registered for ``conn`` in this scope.

    Copy-on-write for the same reason as :func:`register_lease`. When the scope
    empties the context variable is reset to ``None``, so a later call in the
    same context is "outside a request scope" again rather than inheriting an
    empty map that would fail closed.
    """
    current = _CURRENT_LEASES.get()
    if not current:
        return None
    lease = current.get(id(conn))
    if lease is None:
        return None
    leases = dict(current)
    leases.pop(id(conn), None)
    _CURRENT_LEASES.set(leases if leases else None)
    return lease


def lease_for(conn: Any) -> Optional[ConnectionLease]:
    """Return the lease registered for ``conn`` in this scope, if any."""
    leases = _CURRENT_LEASES.get()
    if not leases:
        return None
    return leases.get(id(conn))


def current_leases() -> dict[int, ConnectionLease]:
    """Snapshot of the scope's registered leases (diagnostics/tests)."""
    return dict(_CURRENT_LEASES.get() or {})


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _draining:
            raise RuntimeError("request-connection executor is draining for shutdown")
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=_EXECUTOR_MAX_WORKERS,
                thread_name_prefix="db-lease",
            )
        return _executor


def shutdown_lease_executor(wait: bool = True) -> None:
    """Stop accepting request-connection work, drain, then release the executor.

    Called from the application lifespan *before* the pool closes, so no worker
    can outlive the pool it borrowed from. Submissions are refused only while the
    drain is running; once it completes the executor is gone and a later
    submission (a new lifespan, or a subsequent test) creates a fresh one.
    """
    global _executor, _draining
    with _executor_lock:
        _draining = True
        executor = _executor
        _executor = None
    try:
        if executor is not None:
            # ``wait`` joins the workers. They are bounded by the connection's
            # ``busy_timeout``, so this cannot hang indefinitely on a live SQLite
            # handle; the lifespan supplies its own budget around this call.
            executor.shutdown(wait=wait, cancel_futures=not wait)
    finally:
        with _executor_lock:
            _draining = False


def rearm_lease_executor() -> None:
    """Clear a drain window left set by an interrupted shutdown.

    Called at lifespan startup so an early startup failure cannot leave the
    process unable to submit request-connection work.
    """
    global _draining
    with _executor_lock:
        _draining = False


def reset_lease_executor_for_tests() -> None:
    """Re-arm the executor after ``shutdown_lease_executor`` (tests only)."""
    global _executor, _draining
    with _executor_lock:
        _executor = None
        _draining = False


def lease_checkout(pool: Any, conn: Any) -> Optional[ConnectionLease]:
    """Create and register a lease for a fresh checkout, in one guarded step.

    Returns ``None`` when the pool cannot lease (a test double or another pool
    implementation without ``new_lease``): the caller then releases the
    connection directly, exactly as before this change. Every post-checkout
    failure releases the raw connection before propagating, so a failure while
    creating or publishing the lease cannot leak the checkout (issue #1292
    review, PC-2).
    """
    if not hasattr(pool, "new_lease"):
        return None
    try:
        lease = pool.new_lease(conn)
        if not isinstance(lease, ConnectionLease):
            # A test double (e.g. a MagicMock pool, which auto-creates any
            # attribute) is not a real lease: fall back to the raw release path
            # so the caller's checkout/release accounting is unchanged.
            return None
        register_lease(lease)
        return lease
    except BaseException:
        try:
            pool.release_connection(conn)
        except Exception:  # noqa: BLE001 — never mask the original failure
            logger.warning("connection_lease_checkout_release_failed", exc_info=True)
        raise


def release_checkout(lease: Optional[ConnectionLease], pool: Any, conn: Any) -> None:
    """Release a checkout through its lease, or directly when it has none."""
    if lease is not None:
        unregister_lease(conn)
        lease.release_when_idle()
        return
    try:
        pool.release_connection(conn)
    except Exception:  # noqa: BLE001 — teardown must not mask the caller
        logger.warning("connection_release_failed", exc_info=True)


def scope_active() -> bool:
    """True when the current context has a request scope with registered leases."""
    return _CURRENT_LEASES.get() is not None


async def to_thread_on_connection(
    conn: Any, func: Callable[..., Any], /, *args: Any, **kwargs: Any
) -> Any:
    """Run ``func`` on the connection's worker thread under its request lease.

    Fails closed when a request scope exists but the connection has no lease:
    every request-scoped connection must be leased by whoever checked it out, and
    a silent fallback would let an unleased connection look protected. Outside a
    request scope (background services, and tests that invoke a handler directly
    with their own connection) there is nothing to lease and the call is a plain
    ``asyncio.to_thread``.
    """
    leases = _CURRENT_LEASES.get()
    if leases is None:
        return await asyncio.to_thread(func, *args, **kwargs)
    lease = leases.get(id(conn))
    if lease is None:
        raise RuntimeError(
            "to_thread_on_connection: no request lease is registered for this "
            "connection (the checkout must register one before handing it to a "
            "worker thread)"
        )

    token = lease.begin_worker()

    def _call() -> Any:
        try:
            return func(*args, **kwargs)
        finally:
            lease.end_worker(token)

    # A dedicated executor (rather than asyncio.to_thread) so the underlying
    # concurrent future is observable: only it can tell us whether a cancelled
    # submission will ever run.
    context = contextvars.copy_context()
    try:
        work = _get_executor().submit(context.run, _call)
    except BaseException:
        lease.end_worker(token)
        raise
    try:
        return await asyncio.wrap_future(work)
    except asyncio.CancelledError:
        # True when the work item had not started (or was already cancelled), in
        # which case the executor skips it and nothing else will settle the
        # token. False while it is running: the worker's ``finally`` settles it.
        if work.cancel():
            lease.end_worker(token)
        raise
