# 1220 — `get_db` checks out on the pool's checkout executor

## What changed

- The request-scoped `get_db` dependency (`backend/app/api/deps.py`) is now an
  `async` generator that awaits `SQLiteConnectionPool.get_connection_async()`
  (#592) instead of a sync generator that called the blocking
  `pool.get_connection()`. FastAPI used to run the sync generator on the anyio
  worker pool (40 tokens by default), so every request waiting on an
  exhausted pool held one worker token for up to the full checkout budget
  (3 × `CHECKOUT_WAIT_SECONDS`). With enough waiters, every other sync
  dependency queued behind them. `csrf_protect` guards every mutating route,
  so those routes stalled for seconds even when they needed no connection.
  The wait now occupies a worker of the pool's dedicated checkout executor,
  and sync dependencies keep their worker tokens.
- The connection is still released synchronously in the generator's
  `finally`, as the other `get_connection_async()` callers do. The release
  does not wait on the pool (`put_nowait`) and never raises.
- New regression spec `backend/tests/test_pool_exhaustion_worker_token.py`.
  It exhausts a real pool through the real `get_db`, fires more checkout
  waiters than the anyio pool has tokens, then checks two routes. A route
  whose only dependency is the real `csrf_protect` must stay under 1 s, and a
  pure-async control route must stay under the same bound.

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

- Revert the branch: one backend dependency plus the spec, with no
  migrations or config. Rollback brings back the worker-token starvation
  under pool exhaustion.

## Known limitations

- The dedicated checkout executor has 16 workers. Under heavy exhaustion,
  further waiters queue there. Each waiter's deadline is set when its request
  arrives, so queueing does not extend its wait budget.
- A dirty connection (an open transaction) is still rolled back on the event
  loop during release. This is local SQLite I/O with no pool wait, the same
  as for every other `get_connection_async()` caller.
- Background callers of `connection_async()` share that 16-worker executor.
  These include the task queue, email ingest, the file watcher and document
  progress. When the pool is exhausted, they now queue behind request
  checkouts. Each is still bounded by its own deadline, and nothing changes
  while the pool has idle connections.
