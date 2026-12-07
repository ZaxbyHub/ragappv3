# 1220 — `get_db` checks out on the pool's checkout executor

## What changed

- The request-scoped `get_db` dependency (`backend/app/api/deps.py`) is now an
  `async` generator that awaits `SQLiteConnectionPool.get_connection_async()`
  (#592) instead of a sync generator that called the blocking
  `pool.get_connection()`. FastAPI used to run the sync generator on the anyio
  worker pool (40 tokens by default), so every request waiting on an
  exhausted pool held one worker token for up to the full checkout budget
  (3 × `CHECKOUT_WAIT_SECONDS`). With enough waiters, every other sync
  dependency queued behind them, so the routes that depend on
  `csrf_protect` stalled for seconds even when they needed no connection.
  The wait now occupies a worker of the pool's dedicated checkout executor,
  and sync dependencies keep their worker tokens.
- The connection is released on a worker thread, as the old sync
  generator's teardown was. `release_connection` rolls back a connection
  left in a transaction. If a cancelled request's `asyncio.to_thread` write
  is still running on the connection, that rollback waits on the SQLite mutex
  for up to `busy_timeout` (30 s in production), so running it on the event
  loop would stall every request. The release thread uses a fresh
  `CapacityLimiter(1)`, so teardown never queues behind a saturated default
  worker pool. The release is scheduled as its own task and awaited through
  `asyncio.shield`, so a cancellation that reaches the teardown cannot skip
  it and leak the connection.
- `get_connection_async()` now runs the checkout in a copy of the caller's
  contextvars, so the `pool_exhausted` warning it logs on the executor
  carries the request's `request_id`. Before, it was logged with an empty
  `request_id`.
- New regression spec `backend/tests/test_pool_exhaustion_worker_token.py`.
  It exhausts a real pool through the real `get_db`, fires more checkout
  waiters than the anyio pool has tokens, then checks two routes. A route
  whose only dependency is the real `csrf_protect` must stay under 1 s, and a
  pure-async control route must stay under the same bound.
- New regression specs `backend/tests/test_get_db_release_off_loop.py`
  (a blocked dirty release does not stall the event loop, and a cancel during
  teardown does not leak the connection) and
  `backend/tests/test_pool_checkout_async_context.py` (`pool_exhausted`
  keeps the `request_id`). The cancelled-checkout release stays covered by
  `test_issue592_checkout_executor_convoy.py`.

## Migration

- No schema, config-key, or HTTP API-contract changes. The pool sizing and
  timeout budget (`max_size`, `CHECKOUT_WAIT_SECONDS`, `max_wait_attempts`)
  are unchanged.
- Pool exhaustion still raises the pool's `RuntimeError` ("Could not obtain a
  connection from the pool after 3 attempts"), which the request path turns
  into a 500. If a request is cancelled while it waits, a connection checked
  out after the cancel is returned to the pool by `get_connection_async()`.
- Dependency caching is unchanged. Nested dependencies such as
  `get_evaluate_policy` and `require_vault_permission` share the one
  request-scoped connection. Sync `def` endpoints still run on the worker pool
  and use that connection there, which works because pooled connections are
  opened with `check_same_thread=False`.
- A test double that replaces `deps.get_pool` while serving routes through the
  real `get_db` must now provide `get_connection_async()`. Tests that override
  `get_db` itself through `app.dependency_overrides` with a sync generator are
  unaffected. In this change, `test_p02c_users_pool_single_connection.py`'s
  counting pool gained a counting `get_connection_async()`. In
  `test_upload_single_connection.py`, the `checkout_async` count now expects
  exactly one, which is `get_db`'s own checkout, instead of zero. The total
  `checkout == 1` and `release == 1` assertions are unchanged.

## Breaking changes

- None.

## Rollback

- Revert the files of commit 31a3f368 together with this fix commit's files:
  `backend/app/api/deps.py`, the `deps.py` entries in
  `backend/security/bandit-baseline.json`, the two checkout-count test updates
  (`test_p02c_users_pool_single_connection.py`,
  `test_upload_single_connection.py`), the spec
  `test_pool_exhaustion_worker_token.py`, the line-citation updates
  (`scripts/check_double_hold_routes.py`,
  `.opencode/skills/generated/scalability-sqlite-pool/SKILL.md`) and the new
  tests `test_get_db_release_off_loop.py` and
  `test_pool_checkout_async_context.py`. The `get_connection_async()`
  contextvars change in `backend/app/models/database.py` can stay or go with
  them. There are no migrations or config changes. The #801 files merged on
  this branch are independent and are not part of the rollback. Rollback
  brings back the worker-token starvation under pool exhaustion.

## Known limitations

- The dedicated checkout executor has 16 workers. Under heavy exhaustion,
  further waiters queue there. Each waiter's deadline is set when its request
  arrives, so queueing does not extend its wait budget.
- `connection_async()` / `get_connection_async()` callers (task queue, email
  ingest, file watcher, document progress) share that 16-worker executor.
  When the pool is exhausted, they now queue behind request checkouts. Each
  is still bounded by its own deadline, and nothing changes while the pool has
  idle connections.
- Each request teardown takes one worker thread for the release, on a fresh
  limiter, as the old sync generator's teardown did.
