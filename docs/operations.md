# Operations Guide (Workstream E3, issue #518)

Operator-facing reference for runtime topology, admission control,
telemetry, outage behavior, recovery and scheduled backups. Hardware facts
below are from a read-only inventory taken 2026-09-11; they are measured
roles, not capacity claims.

## Worker topology

- The backend runs as one uvicorn process per container
  (`Dockerfile` CMD pins `--workers 1`; the forwarded `WEB_CONCURRENCY` env
  cannot change the container's worker count — uvicorn reads it only when
  `--workers` is absent). All background work —
  ingestion workers, enrichment, reindex, wiki/draft/kms compile processors,
  email ingestion, file watcher — runs as asyncio tasks INSIDE that process.
- SQLite (`app.db`, WAL mode, shared by the main pool and MemoryStore) and
  LanceDB (`data/lancedb`) are file-backed. Multiple replicas can read
  concurrently, but writes rely on SQLite's single-writer serialization and
  on each replica's own in-process queues; scale-out write topology is NOT
  enabled by default.
- When upgrading replicas that share app.db to durable Wiki memory promotion,
  stop the old writers before upgraded replicas accept promotion writes. Older
  binaries can bypass the durable association even though SQLite serializes
  their writes. Reload open browser tabs after deployment to pick up the updated
  duplicate-promotion handling. Authorized Wiki status requests can repair a
  unique legacy promotion link. A repair waits for the SQLite writer on a
  connection worker. If the lock wait expires, the status request returns
  HTTP 503 with a retry hint.
- Redis (already deployed for the slowapi rate limiter and the embedding L2
  cache) is the cross-process coordination point. Set
  `ADMISSION_STORE_URL=redis://...` to share inference admission budgets
  across uvicorn workers/replicas; with the default (empty) URL budgets are
  process-local — the documented single-process boundary.
- Deployed inference hardware (read-only inventory 2026-09-11): host
  `172.16.50.159` has 2x RTX 2000E Ada (16 GB each) + 1x RTX 1000 (8 GB),
  running TEI 1.9.3 serving `microsoft/harrier-oss-v1-0.6b` (fp16) for
  embeddings on :8080 and `BAAI/bge-reranker-v2-m3` (fp16) for reranking on
  :8081. These are the measured roles of each card today; GPU placement and
  model-default changes are tracked separately (#570, L1). No claim is made
  here about how many concurrent users any single card can or cannot host —
  that requires measured footprints (F2 owns benchmark conclusions).

## Lease and admission backend

- `app/services/admission.py` admits inference work against per-device
  budgets (chat, instant, embedding, reranking, vision, background; see
  `ADMISSION_*` in `.env.example`). Defaults are deliberately generous —
  at or above the per-process semaphores they complement — so enabling
  admission does not change current throughput; tighten only after baseline
  observation via `GET /metrics`.
- Budget semantics, honestly stated (swarm review F-010/F-011, #827 review
  F-003): embedding and vision budgets are set EQUAL to the per-process
  semaphores that still bind underneath — raising only those
  `ADMISSION_*_BUDGET` values does NOT raise those ceilings;
  raise both together. BACKGROUND no longer has its own budget key (see the device
  mapping below), and `ingestion_worker_count` bounds only the ingestion
  worker loop — no worker-count setting bounds the enrichment, draft, KMS
  and wiki-compile background work (each runs as a single serial consumer,
  so the shared llm budget is the only cross-category cap on it). Chat and
  instant had NO prior bound: their admission budgets are NEW caps, on by default
  (`ADMISSION_ENABLED=true`); a deployment that previously ran more than 8
  concurrent chat streams (or 4 instant) will start queueing at those
  numbers with zero `.env` changes.
- Device mapping (#687): CHAT and BACKGROUND share ONE LLM-device budget
  key sized `max(ADMISSION_CHAT_BUDGET, ADMISSION_BACKGROUND_BUDGET)`
  (defaults: `max(8, 2) = 8`), because both contend for the same thinking
  LLM. `ADMISSION_BACKGROUND_BUDGET` is therefore NOT an independent cap:
  any value up to the chat budget has no effect on the shared budget, and a
  value above it raises the chat cap with it. Instant, embedding,
  reranking and vision keep their own measured-endpoint keys. Two counting
  caveats: evicted-but-running background holders are uncounted by design,
  so REAL thinking-LLM concurrency can briefly reach chat budget + evicted
  background (at defaults 8 + up to 8 = 16, vs 10 before #687); and chat's
  queue bound is reduced by background holders on the shared key (see the
  overload paragraph).
- Foreground preference (now effective in default deployments, #687): when
  interactive chat work is blocked and only background holders occupy the
  llm budget, one local (same-process) background holder is logically
  evicted (its task keeps running; its later release is a no-op). Work is
  never cancelled and background is never starved — queued background
  items all complete once interactive pressure subsides. Under sustained
  full chat load, background admits QUEUE (with
  `ADMISSION_DEADLINE_SECONDS=None` that queueing is unbounded in time).
- Overload is bounded: the enforced bound is `ADMISSION_QUEUE_MAX_SIZE`
  counted as in-flight holders for the budget key PLUS queued waiters for
  the class; at or over the bound the request is rejected immediately (SSE
  `ADMISSION_REJECTED` error + done on the stream path, HTTP 503 on the
  non-stream path). Because chat and background share one key (#687), full
  chat occupancy tightens the background queue bound from 64 to
  `ADMISSION_QUEUE_MAX_SIZE − chat holders` (with 8 chat holders, the 57th
  concurrent background request is `queue_full`-rejected where the
  pre-#687 dedicated key accepted through #64). A queued request whose
  deadline (`ADMISSION_DEADLINE_SECONDS`) expires is rejected, never
  executed.
- Leases: a live holder renews (heartbeats every ttl/3), so a long
  thinking-mode generation NEVER loses its slot to the lease TTL (a FIXED
  30 s — not operator-configurable); the TTL exists solely to reap holders
  whose process died without releasing, and runs on the next acquire. With
  a shared store, expiry authority is the REDIS server clock (TIME-based
  Lua; Redis >= 6 required in practice — effects replication is the
  default since Redis 5, but the pinned redis-py speaks RESP3/`HELLO`,
  which Redis 5 rejects, so a Redis 5 store ends up `degraded`) — host
  clock skew cannot reap a live holder. ROLLING UPGRADES (#827 review
  F-002): pre-#687 replicas enforce `admission:chat`/`admission:background`
  while post-#687 replicas enforce `admission:llm` — mixed versions admit
  on DISJOINT keys, so the budget is unshared (defaults worst case ~18
  concurrent holders across old and new replicas, versus the 10 the
  pre-split configuration intended: 8 chat + 2 background) until the last
  old replica restarts; the
  TTL window does NOT bound that window, because live holders renew for as
  long as their requests run. Upgrade all replicas, then optionally
  `DEL admission:chat admission:background` (the orphaned old hashes are
  inert). Clock skew is a separate, narrower residual: the unchanged
  instant/embedding/reranking/vision keys are written by BOTH versions, and
  a mixed pair stamping epochs from different clocks can mis-sweep those
  keys under skew — the same upgrade-within-one-TTL-window guidance applies
  to them.
  On graceful shutdown the controller releases
  all in-flight slots, cancels renewal heartbeats, closes a Redis store's
  connection pool and rejects new admits (wired in `app/lifespan.py`
  AFTER background workers drain).
- Optional Redis cache isolation (#687): the embedding/query-transform
  caches' sync Redis calls run on a small dedicated bounded thread pool
  (`app/services/redis_io.py`, 8 workers) with socket timeouts derived
  from `REDIS_IO_TIMEOUT_SECONDS`, so a hung Redis can never consume the
  shared default executor that unrelated request work uses. Migrating
  those caches to redis-py asyncio (no threads at all) is future
  hardening, not part of #687.
- Degradation: if the shared store (Redis) is unreachable, admission fails
  OPEN — requests proceed — and the controller exposes `.degraded`; the
  operator-visible signal is the absence of admission metrics progression
  plus a logged warning. Lease-shaped job ownership (draft job heartbeats,
  ingestion stage states) remains SQLite-based as before; admission leases
  are TTL entries in the admission store only.

## Outage behavior

- Provider outage: circuit breakers (E1, issue #494) trip per provider;
  the chat engine fails over to the next configured client. Streams that
  fail before content emit an SSE error event and a terminal done whose
  `llm_metrics` identifies the failing attempt (request-local metrics,
  OBS-002) — per-response diagnostics never report the previous query.
- Embedding/reranker outage: reranking can fall back to distance scores and
  provider errors can surface as `EMBEDDING_ERROR`. Embedding admission
  rejection depends on the caller. Direct document search returns HTTP 503
  with "Search temporarily unavailable", and MCP retrieval returns
  `success: false` with "retrieval unavailable". Eval endpoints report
  `status: "unavailable"`, and `retrieve_sources` records the document kind
  as failed. A non-stream completion that is blank on every configured
  client fails with HTTP 503.
- Redis outage: rate limiting and the embedding L2 cache degrade as before
  (E1/E2 behavior); admission fails open with `.degraded` set.
- Telemetry outage: telemetry is best-effort and never on the request
  critical path; `TELEMETRY_ENABLED=false` makes it fully inert.

## Maintenance windows

- `MaintenanceMiddleware` blocks only mutating methods (POST/PUT/PATCH/DELETE).
  GET/HEAD/OPTIONS requests never consult the maintenance flag at all, so
  DB-free routes (`/health`, `/api/health`, `/api/healthz`) stay fast and
  pool-free even while the pool is exhausted (issue #549 C02).
- Exempt POST routes: the admin toggle (`/api/admin/maintenance`) and the
  auth routes (`/api/auth/login`, `/api/auth/refresh`, `/api/auth/logout`,
  `/api/auth/refresh/logout`, `/api/auth/change-password`). Browsers use
  the refresh-scoped logout route to revoke their session during maintenance.
  A window longer than the access-token
  lifetime no longer locks every user out (issue #549 C01), and a user
  flagged for a forced password change can complete that change during a
  window (issue #731). Registration stays blocked: a window is a data freeze
  for account creation too. Note the freeze exception: change-password
  writes to `users`, `user_sessions`, and the audit log during a window,
  and the exemption is route-level (any authenticated user may rotate their
  own password during a window, not only flagged users — each change still
  requires the caller's session, CSRF token, current password, and the
  10/minute rate limit).
- The flag read on the request path is served from a short in-process TTL
  cache (5 s) filled off the event loop. A `set_flag` toggle is visible to
  the very next request from the same process; a toggle made in another
  worker becomes visible within the 5 s TTL. The admin toggle route's
  response always reads the flag fresh from SQLite.
- If the flag read itself fails (pool exhausted, corrupted `system_flags`
  row), the middleware logs a WARNING and fails open — the request proceeds
  instead of returning 500. A mutating request whose cache is cold while the
  pool is exhausted stalls up to the pool wait budget (~15 s at defaults) in
  a worker thread, then proceeds.

## Operator recovery actions

- Overloaded chat (queue_full rejections): raise the relevant
  `ADMISSION_*_BUDGET` — for embedding/vision/background also raise the
  matching per-process semaphore (the budget alone cannot exceed it; see
  the budget-semantics note above). `ADMISSION_ENABLED` is read once at
  controller construction: setting it in `.env` requires a RESTART to
  apply (there is no runtime toggle).
- Stuck budgets after a crash: holders expire via TTL automatically
  (`ADMISSION_*` defaults use a 30 s lease TTL; live holders renew, so a
  TTL expiry only happens for a process that died). Restarting the backend
  also releases all local slots on shutdown.
- Restore from backup: stop the stack, run `python scripts/restore.py
  <backup-set-dir> --dest <data-dir>` (verifies every digest IN A PRIVATE
  STAGING DIRECTORY before anything is written, then swaps the destination
  with two renames (the window between them is journaled and recoverable —
  see Restore crash recovery) and persists the tagged LanceDB generations
  so a FRESH connection serves them), then restart. Restore is all-or-nothing:
  a failure at any step leaves the destination byte-identical to its
  pre-restore state or fully restored. It refuses to run while another
  connection holds the destination `app.db` in an ACTIVE WRITE
  transaction — an idle open connection is not detected, so stop the
  stack first (the stop-the-stack step is enforced for writers, not
  assumed, but an idle open connection must still be avoided by
  stopping the stack). The staged copy needs the set size plus your
  unmanaged content free on the destination's drive (the estimate is
  logged; insufficient space refuses up front), preserves content the set
  does not cover (`documents/`, `uploads/`, uncovered vaults, ...) by
  copying it through the swap, and never replays a stale `app.db-wal` —
  sidecars are dropped with the pre-restore directory when the set
  replaces the database (a set that does not cover `app.db` preserves
  the database together with its live sidecars). See Scheduled
  backups (crash recovery below) for the rare interrupted-restore journal.
- Corrupt/missing metrics: telemetry shards are rebuildable caches — delete
  the registry dir contents and restart; no user data is involved.

## Container log retention

- Every `docker-compose.yml` service runs `restart: unless-stopped`, so
  unbounded container logs would grow until the Docker host's disk fills
  (issue #750). All four services inherit the `x-logging` anchor:
  `json-file` driver with `max-size: 10m` and `max-file: 5` — a hard
  ceiling of 50 MiB per service (~200 MiB for the full stack).
- Rotation discards only the OLDEST files: current errors always land in
  the live log file. Raise the limits per service (override the
  `logging:` block) rather than removing them; to silence a chatty
  service, lower its `LOG_LEVEL` instead of shrinking retention.
- `docker compose logs` shows only what the retained files hold; for longer
  history, ship container logs to an off-host log collector before
  rotation drops them (out of scope for the bundled stack).

## Scheduled backups

- One-shot consistent set (the SQLite snapshot is WAL-safe while the app
  runs, and LanceDB tables are version-tagged `backup-*` BEFORE the copy;
  cross-store checks address ingest and delete interleavings, but do not cover
  an embedding reindex or embedding-migration swap in progress — see the limit
  below. The manifest binds app.db + lancedb + vaults + draft-room):
  `python scripts/backup_set.py --output backups/set-$(date +%Y%m%d-%H%M%S)`
- Before publishing, the producer scans each tagged table's `file_id` values.
  A raced ingest causes a fresh SQLite snapshot; a post-tag vector deletion or
  detected generation change restarts the attempt, and the producer refuses
  when retries cannot converge. A source store with orphan vectors, rows with
  no usable file reference, or a snapshot without a `files` table produces
  evidence and a warning. Restore refuses orphan or unverifiable vector
  references by default, including orphans in legacy sets;
  `--allow-unverified-vectors` can override those refusals. A recorded/recomputed
  reference-evidence mismatch remains fatal when the set includes SQLite; only
  a SQLite-less set may explicitly override it, and that result is reported as
  unverified (`verified: false`). The option never bypasses refusal of an
  untagged staged LanceDB table. The full `file_id` column is read at backup and
  restore, so scan cost grows with vector count.
- The additional live SQLite checks use a read-only URI connection with a
  30-second busy timeout. They do not modify the logical main database or WAL
  contents and do not checkpoint the database. SQLite may create or update the
  `-shm` index file and may create an empty `-wal` beside a WAL-mode database
  that no other process has open. The snapshot itself still opens the database
  through its existing sqlite backup API. If the live database cannot be read
  (for example, it is locked, unreadable, or not a database), backup fails
  instead of treating the store as a fresh install.
- Artifacts larger than 64 MiB use the chunked encrypted container. Readers
  predating this format cannot open such artifacts; a downgrade requires this
  version's reader or a fresh backup.
- The consistency guarantee does NOT cover an embedding reindex or
  embedding-migration swap in progress: the application replaces the vector
  table before it records the change. Do not run a backup while a reindex or
  embedding migration is running. If a set may have overlapped one, discard it
  and take a fresh backup after the operation completes.
- **Encryption scope, stated plainly (swarm review F-009): only `app.db` is
  encrypted** (AES-GCM, key from the `AES_KEY`/`AES_KEY_V1` environment
  variable via SecretManager — set it before backup AND restore, or the
  sqlite artifact cannot decrypt). The lancedb, vault and draft-room trees
  in a backup set are PLAINTEXT copies of your documents: store sets on
  restricted, operator-controlled storage (the separate host below), not a
  broadly writable share. Set files are written owner-only (0600/0700)
  where the OS supports it.
- Restore + verify drill: `python scripts/restore.py backups/set-...
  --dest ./data-restored` then compare. The CLI verifies every manifest
  digest, rejects paths that escape the set or destination, and checks out
  the tagged LanceDB generations (restores vaults under `<dest>/vaults/`,
  matching live layout). The CI restore drill is
  `backend/tests/test_518_restore.py` (runs in the backend job).
- The set is BUILT under a sibling `.partial-*` staging directory and
  renamed into place only when complete; a re-run into a NON-EMPTY output
  directory is refused before anything is snapshotted or tagged (never
  merges stale files), and an existing EMPTY output directory (e.g. a
  wrapper script's pre-created folder) is replaced. Tag names carry a
  per-run token (`backup-<timestamp>-<token>-<table>`), so same-second
  runs cannot collide.
- Schedule under the existing deployment support (no new scheduler
  service): Linux cron `0 2 * * * cd /path/to/ragappv3 && python
  scripts/backup_set.py --output /backup-host/ragappv3/set-$(date
  +\%Y\%m\%d-\%H\%M\%S)` (the `%` signs MUST be backslash-escaped in a
  crontab — an unescaped `%` truncates the command); Windows Task
  Scheduler runs the same command unescaped. Both schedulers need the
  backend environment (the repo `.env` or the `AES_KEY` /
  `ADMIN_SECRET_TOKEN` / `JWT_SECRET_KEY` variables) exactly like the
  app — see the release notes for this change. Prune
  with `python scripts/cleanup_backups.py --directory <backups-dir>
  --retention <days>` — it removes both the legacy single-file
  `db_*_k*.enc` backups AND backup-set directories past retention, and
  RELEASES each pruned set's live `backup-*` LanceDB tags first, so the
  store's periodic `optimize()` keeps working past the retention window.
  A set whose tags cannot be released (or whose manifest is unreadable)
  is KEPT for retry, with the reason logged.
  `--release-unreferenced-tags` (opt-in) additionally deletes live
  `backup-*` tags no remaining set manifest in that directory references
  — opt-in because sets may live in several directories and one
  directory's view cannot infer orphanhood. The legacy single-file
  `scripts/backup_sqlite.py` remains for the memories migration path and
  is WAL-safe; its filenames now carry a uniqueness token too.

### Restore crash recovery

A restore writes a `<dest>.restore-journal-*.json` beside the destination
before its first rename and removes it once the outcome is confirmed. If
the process dies mid-restore the journal survives, and the NEXT restore
into that destination REFUSES until you complete the recovery manually.
The DISK is authoritative, not the journal's `phase` field (an async
exception can land between a rename and the phase write). Check TWO
things before following the phase table: does the `aside` path recorded
in the journal exist (the original destination sits there), and does the
`staging` path still exist (the swap has not completed — `staging` is
consumed by the swap). With that rule applied, the `phase` (and
`dest_existed`) map to the steps below:

- `journal-written` (no rename happened yet): roll FORWARD by renaming
  the original destination to the journal's `aside` path, then `staging`
  to the destination; roll BACK by leaving the untouched original
  destination alone and deleting the staging directory, the journal and
  the lock.
- `aside-created` (the original is at the `aside` path): roll FORWARD by
  renaming `staging` to the destination; roll BACK by renaming `aside`
  back to the destination and deleting staging/journal/lock.
- `commit` (the swap is done): finish persistence by running, for every
  manifest table, `lancedb.connect(<dest>/lancedb).open_table(name).
  checkout(tag)` followed by `restore()`, and verify a fresh connection
  reports the tagged generation; roll BACK by moving any
  `<dest>.failed-*`/current destination aside and renaming the
  `.pre-restore-*` directory back (or, when `dest_existed` is false,
  simply deleting the restored directory).
- Finally delete the `<dest>.pre-restore-*` directory (when one remains),
  any leftover `<dest>.staging-*` directory, the journal, and the stale
  `<dest>.restore.lock` if present.

After an ordinary (non-crash) failure no journal remains: single-fault
failures roll back automatically to the byte-identical pre-restore state
and the staged copy is cleared; the only residues are a discarded
restored copy kept as `<dest>.failed-*` (safe to delete once you have
verified the destination) and, on Windows, a refused restore that could
not move the destination aside (the error says so; the staged copy is
cleared automatically).

## Telemetry surface

- `GET /metrics` (same port as the app, internal-network default): counts
  and durations only — no user content, no secrets. **It is unauthenticated
  and served on the SAME port as the rest of the API** — "no extra port
  published" is a deployment fact, not an access control; restrict scraping
  at your ingress. Metric families: `ragapp_http_requests_total`,
  `ragapp_http_request_duration_seconds`, `ragapp_chat_turns_total`,
  `ragapp_queue_depth`, `ragapp_queue_wait_seconds`,
  `ragapp_provider_calls_total`, `ragapp_embedding_cache_hits_total`,
  `ragapp_retrieval_evaluator_fail_open_total` (labelled by `reason=`;
  a non-zero value means the CRAG retrieval evaluator failed open —
  see `docs/releases/pending/712-memory-stall-evaluator-starvation.md`),
  `ragapp_telemetry_shard_flush_failures_total` (issue #936: a CUMULATIVE
  per-worker count of write-through flushes that failed — a non-zero
  value is HISTORICAL failure evidence and does NOT mean persistence is
  failing now; a count RISING between scrapes means flushes are currently
  failing. Check the directory's writability and the rate-limited WARNING
  logs).
   Multiprocess aggregation: set `TELEMETRY_REGISTRY_DIR` to one shared
   writable directory for all workers and scrapers. Stop scrapes and all
   workers, upgrade every writer and reader together, then resume them. A
   mixed-version cutover can look like a counter reset because older readers
   cannot see retired files or compact
   queue summaries. Upgraded readers can still read legacy queue arrays.
   Retired worker state is tracked by incarnation identity, not PID age.
   Each retired incarnation has one retirement file. Scrapes inspect these
   files, so scrape work grows with the number of retained incarnations.
   Monitor registry file count and scrape latency. Both retired incarnations
   and legacy shards are retained.
   For planned cleanup or a clean counter epoch, stop every worker and
   scraper first, archive or remove the registry contents only after
   confirming no live worker can still contribute there, then start all
   workers and scrapers against the empty registry together. This resets
   retained totals; never remove a shard while its worker may be live or
   delete individual state without accounting for its contribution.
   The chat route records queue-depth snapshots only where the
   engine's admission API exposes them; queue-wait remains the primary
   saturation signal.
   A failed shard write leaves that worker's local counter target stable;
   peer scrapers continue to see its last fully published state. An
   increment not published before a worker crashes can be lost. During a
   network partition, peers cannot observe unpublished updates, so do not
   assume a fleet-wide monotonic view.
   **Stage durations and first-useful-content latencies are retained locally
   with bounded history and are not exported by `/metrics`**; inspect each
   replica's own telemetry snapshot when those measurements are needed.
- Automatic peer retirement requires Linux boot and PID namespace evidence.
  Other hosts retain shards when they cannot establish an equivalent process
  identity.
- Request metrics count the final ASGI status observed by the application.
  An unhandled application failure before response start counts as 500.
  An observed client disconnect has no status sample if the app never
  successfully sends a status. A stream that fails after response start
  keeps the status it already sent. When a registry is
  configured, HTTP recording runs off the event loop. One writer per
  worker publishes an atomic snapshot without keeping the recorder lock
  during I/O. Observations collected during that write are published by
  the active writer in a later snapshot. Request cleanup waits up to one
  second for registry recording; an in-progress write may finish later.
- Correlation: every chat turn carries a `turn_id` (the inbound
  `X-Request-ID` when present, or the client-generated `turn_id` from the
  `POST /chat/stream` body when the client opts into server-side durable
  turns — issue #553) on the SSE done event, including error terminal
  paths; outbound provider
  calls carry W3C `traceparent` + the same `X-Request-ID`. Log lines carry
  the request id via the RequestIdFilter registered in the logging setup
  (app/lifespan.py).
- Optional OTel export: each worker has a distinct opaque
  `service.instance.id` and exports its own observations. The OpenTelemetry packages are NOT base
  dependencies — air-gapped installs are unaffected. To enable OTLP export
  of the ragapp_* counters, install the PINNED optional extra
  (`pip install -r requirements.txt -r requirements-otel.txt` inside
  backend/ — api/sdk/otlp-http exporter all ==1.29.0) and set
  `OTEL_EXPORTER_OTLP_ENDPOINT`; `init_telemetry()` then bridges the
  counters to an OTLP MetricExporter (import-guarded: without the packages
  or the endpoint, nothing OTel-related loads and the app is unchanged).
  The GenAI semantic conventions are Development status as of 2026-09
  (open-telemetry/semantic-conventions-genai has no stable release) — the
  pins above are the version boundary; bump them consciously and do not
  describe the conventions as stable. An optional observability stack
  overlay (Alloy collector) is provided in
  `docker-compose.observability.yml`.

## Tracing (OpenTelemetry spans)

- Spans ride the SAME optional extra as the OTLP metric bridge
  (`backend/requirements-otel.txt`). With the extra installed and
  telemetry enabled, spans are REAL: one FastAPI server span per request
  (SERVER kind, `http.*` attributes, no user content) and one `gen_ai`
  client span per LLM / embeddings / rerank provider call
  (`gen_ai.operation.name`, `gen_ai.request.model`); outbound W3C
  `traceparent` values derive from the ACTIVE span context instead of
  the deterministic per-turn synthesis (the synthesis remains the
  fallback when tracing is off). Export: set
  `OTEL_EXPORTER_OTLP_ENDPOINT` and spans ship to it via a batch
  processor; without an endpoint the spans are recorded and measured but
  dropped at the end of each request/call (add an exporter or collector
  to retain them).
- The OTLP bridge additionally exports a
  `gen_ai.client.operation.duration` counter by
  `gen_ai.operation.name`, fed by the per-turn stage recorder
  (planning / searching / reading / generation). The GenAI semantic
  conventions are Development status — pinned in the extra, never
  described as stable.
- Without the extra (the default, air-gapped install) the tracer is a
  no-op shim: nothing imports `opentelemetry`, the span middleware is
  never registered, and the request path is unchanged.
