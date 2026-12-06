# One pooled SQLite connection per document upload (#1217)

Issue: #1217 (filed from the PR #1216 review; same hold-and-wait class as
#205 / #798 / #1199).

## What changed

The upload routes `POST /api/documents/upload` and `POST /api/documents/`
(`upload_document` / `upload_document_root` in
`backend/app/api/routes/documents.py`) hold the request-scoped
`Depends(get_db)` connection through their `require_vault_permission("write")`
auth chain. While it was held, a successful upload checked out FOUR more
pooled connections in sequence (five in total, measured): the Phase-1
duplicate check + row insert in `_do_upload`, the queued-phase write
(`set_phase` -> `document_progress.write_session`), the durable ingestion
job-row insert (`BackgroundProcessor.enqueue` -> `_insert_job`, lease mode is
the default), and the upload audit row (`_record_upload_audit`). A
post-registration failure checked out one more in the compensation helper
`_compensate_failed_registration`. And when the maintenance-flag cache
(5 s TTL) was cold, `enqueue`'s maintenance check
(`check_enqueue_maintenance` -> `MaintenanceService.get_flag_cached` ->
`get_flag`) took another (six in total, measured).

The handlers now declare `db: sqlite3.Connection = Depends(get_db)` — FastAPI's
per-request dependency cache makes it the same connection the auth chain
already holds — and thread it through the whole upload path:

- `_do_upload(..., db=...)` runs the duplicate check and row insert on it,
  passes it to `set_phase(..., conn=db)` and
  `background_processor.enqueue(..., conn=db)`, and hands it to the
  compensation helper.
- `_record_upload_audit(file_id, user, secret_manager, conn)` and
  `_compensate_failed_registration(conn, ...)` take the connection instead of
  the pool. The audit helper's docstring no longer claims uploads hold no
  request connection.
- `document_progress.write_session` and `set_phase`, and
  `BackgroundProcessor.enqueue`, gained an optional `conn` parameter. When it
  is omitted they behave exactly as before (every other caller is
  unchanged); when it is given they skip the pool checkout/release. The write
  permit is still taken in `write_session`.
- `MaintenanceService.get_flag` and `get_flag_cached`, and
  `BackgroundProcessor.check_enqueue_maintenance`, gained an optional `conn`
  keyword; `enqueue` forwards its `conn` to the maintenance check. On a cache
  miss the flag SELECT runs on that connection with no checkout or release.
  Cache, generation and lock handling are unchanged. The read commits
  nothing, and under the pool's default legacy isolation a SELECT opens no
  transaction. The keyword is only passed when a connection is given, so
  providers and test fakes without it are called exactly as before.

Commit discipline is unchanged: the row insert, queued phase, job row, audit
row and compensation delete each still commit (or roll back) on their own, as
before. Because the shared connection outlives each step, every step that
used to rely on the pool's release-time rollback now rolls back its own open
transaction on failure (the Phase-1 block, `write_session` with a caller
connection, the audit write), and Phase 1 starts by clearing any dangling
transaction, as the fresh pooled checkout it replaces would have had none.

Guardrail: `scripts/check_double_hold_routes.py` now follows a handler's
inline calls to same-module helpers one level (`await helper(...)` or a bare
`helper(...)` that is not an argument of another call) and attributes their
acquisitions/releases to the handler. At the base commit it reports the four
upload violations (both handlers x `_do_upload` / `_record_upload_audit`);
at head it reports 0. Helpers spawned as tasks
(`asyncio.create_task(helper(...))`, e.g. chat.py `_auto_name_session`, whose
connection lifetime is independent of the request) are deliberately not
followed. The docstring's known-limitations list no longer points at #1217.

## Why

Each request held one connection while waiting for another from the same
pool. Under concurrent uploads this hold-and-wait can exhaust the pool and
stall every route that needs a connection.

## Migration steps

None. The HTTP surface, response bodies, status codes and DB effects of the
upload routes are unchanged.

## Known caveats

- The Phase-1 duplicate check and row insert still run synchronously on the
  event loop, exactly as before; only the pool checkout in front of them is
  gone.

## Tests

- `backend/tests/test_upload_single_connection.py` (new). Counting-pool spec
  driving the real routes through `TestClient`: success on both route
  spellings (files row queued, job row and audit row committed), duplicate
  content (409, copy removed), and the compensation path (enqueue refused
  under maintenance -> 503, row deleted, bytes removed, re-upload succeeds),
  plus a success leg with a real `MaintenanceService` and a cold flag cache.
  Each asserts exactly one checkout, one release, zero off-loop checkouts and
  no connection released mid-transaction. At base: 5 / 2 / 4 / 6 checkouts
  for success / duplicate / compensation / cold-cache success. A unit test
  pins that `get_flag_cached(conn=...)` takes no checkout and leaves no
  transaction open. The `acquisition` tests are AST checks
  over the upload call chain (every same-module function reachable from the
  handlers is acquisition-free, the handlers take `Depends(get_db)` and pass
  it on, and the shared helpers only check out when no caller connection is
  given).
- `backend/tests/test_double_hold_guardrail.py`: five helper-lane contract
  tests (awaited helper and bare sync helper are attributed, task-spawned
  helper is not followed, non-holding gate passes, helper taking the request
  connection passes).

## SAST baseline

The added lines shift sixteen pre-existing B608 findings (fourteen in
`documents.py`, one each in `background_tasks.py` and
`document_progress.py`). `run_bandit.py` keys findings by line, so only those
sixteen entries in `backend/security/bandit-baseline.json` were updated
(`line_number`, `line_range`, `code`, column offsets). No finding was added or
removed (121 before and after), and the metrics block was left as it was.
