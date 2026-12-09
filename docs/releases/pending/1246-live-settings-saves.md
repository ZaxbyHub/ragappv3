# Live settings saves take effect consistently across LLM, KMS and auxiliary clients (#1246)

## Summary

A settings save the API accepts now takes effect on the running process the way a
restart would. Four places where a live save behaved differently from a restart are fixed.

## Behavior changes

- **The RAG engine's auxiliary calls and answer fallbacks skip cleared chat lanes.**
  Clearing a lane's endpoint (empty `INSTANT_CHAT_URL` or `OLLAMA_CHAT_URL` in
  Settings -> Models) used to park the client but keep using it for the auxiliary
  retrieval calls (query rewrite and planning, the retrieval evaluator) and in the answer
  fallback chain. The engine now reads the lane's configuration live. A parked client is
  never used for aux calls or tried in the answer chain, not even as the request's own
  lane: a request whose lane was cleared after it was admitted is answered by the lane
  that is still configured. With the Instant lane cleared, the aux calls use the Thinking
  client. With no configured lane left, the aux calls raise
  `LLMError("no configured chat lane")` and each auxiliary step is skipped with a warning,
  and the answer fails with the same message: an `LLM_ERROR` event when streaming, a
  `RAGEngineError` otherwise.
- **Unchanged rebinds keep the connection pool and circuit breaker.** A save that touches
  any lane field re-applies that lane's settings to the running client. A client built
  with no API key or no template control registered that re-apply as a change, because
  the factory and the rebind spelled "none" differently (`None`/`""`, `{}`/`None`). It
  then dropped its pool and reset its circuit breaker, which cleared an OPEN breaker on a
  still-failing endpoint. Both spellings now compare as equal. A real key change still
  rebuilds the pool and resets the breaker.
- **A retired connection pool is closed once its requests finish.** A key change saved
  through the sync settings handler, which runs in a threadpool, used to leave the old
  pool to the garbage collector. The close decision is now handed to the event loop that
  owns the pool. Requests already running on the old pool, including long streams, finish
  on it, and the pool is closed when the last one ends; an idle pool is closed at once.
  If the loop that owns the pool is no longer running, the pool is closed on the client's
  next use or at shutdown. If that loop stops at the moment of the handoff, the pool is
  left to the garbage collector, as before this change.
- **Turning KMS on live starts the compile worker.** Saving `kms_enabled: true` on a
  process that booted with KMS off now starts the `KMSCompileProcessor` on the app's event
  loop. Before this, jobs were queued with no worker until a restart. Concurrent saves
  start at most one worker. If the worker fails to start (including a worker whose start
  failed at boot), a warning is logged, the save still succeeds, and the next save that
  enables KMS starts the same worker again.
- **The orphan-rescan interval applies mid-wait.** The rescan loop re-reads
  `orphan_rescan_interval_seconds` at least once a second. Lowering the interval now takes
  effect within about a second instead of after the current wait, which could be up to
  24 h.

## Not changed

- Saving `kms_enabled: false` does not stop a running KMS worker. It drains its queue and
  is stopped at shutdown, as before.
- Session auto-naming still calls the Thinking (default) client directly, with no lane
  check. Clearing the Thinking lane does not reroute title generation.

## Migration

No migration required.
