# Interactive embedding admission and lease recovery

Direct document search, evaluation similarity, agentic and MCP retrieval, image text, memory queries, memory passage writes, and context distillation now acquire the embedding budget before provider work. Interactive reads use foreground admission. Standalone memory passage writes, new chat directive writes, and the healer use the background lane because their vectors enrich a write that remains searchable through FTS; a re-sent directive that re-embeds an existing row acquires a bounded foreground embedding lease. A saturated background lane can leave a write FTS-only; the periodic healer retries rows without embeddings.

Memory startup and superadmin backfills that previously ran without an outer admission now share the embedding budget. When a row cannot acquire a slot, its embedding attempt is counted as failed in the existing processed/skipped/failed/total summary shape and the row remains eligible for a later run. The periodic admitted healer continues to count its own budget denials as deferred.

The new provider call sites bound each admission wait to at most 60 seconds. An unset `admission_deadline_seconds` uses a five-second wait at these sites; an explicit zero remains an immediate deadline, and a configured value above 60 seconds is capped there. This per-call bound also applies when the global setting otherwise permits no deadline.

Direct document search shares the embedding budget with memory search.
It returns HTTP 503 with "Search temporarily unavailable" if the queue is
full or the admission deadline expires. Waiting for admission can add up
to the configured deadline (five seconds when unset, capped at 60 seconds).
MCP retrieval returns `success: false` with "retrieval unavailable" when
embedding admission fails.

Lease cleanup now waits for bounded store release after repeated cancellation, blocked waiters recheck an expired remote holder, and an unexpectedly cancelled Redis renewer signals the live holder while one replacement heartbeat protects its slot through cleanup. If release I/O exceeds its bound or that replacement is also cancelled, degraded state is recorded and the store TTL remains the recovery bound.
