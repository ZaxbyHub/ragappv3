# Settings commit, cache, and restart agreement

- Settings POST and PUT keep SQLite commits and the live settings snapshot in the same writer order within the app process. Deployments with multiple independent server processes still need a restart or external synchronization to refresh each process's in-memory settings.
- Startup replays related chunk sizing and job lease fields together. If an unrelated bad row prevents batch replay, those groups can still be applied. A group that fails validation retains its previous values.
- The legacy wiki compile-after-indexing setting and compile-on-ingest both gate automatic indexing jobs. Disabling wiki lint stops new sweeps with HTTP 503. Existing lint findings remain readable.
- Maintenance mode saves now apply and survive restart. The legacy model-validation value also round-trips for API compatibility. It does not change model health checks.
- Invalid modern chunk-overlap updates return a structured 422 response. Settings defaults in the API and UI follow the backend schema, and toggle cache TTL follows elapsed time.

## Upgrade

Check the saved settings before deploying. A persisted `maintenance_mode=true` now takes effect on startup and activates the RAG engine's maintenance behavior. A saved `wiki_lint_enabled=false` now returns HTTP 503 for new lint sweeps. A saved `wiki_compile_after_indexing=false` now prevents automatic ingest-time wiki compilation even when compile-on-ingest is enabled.
