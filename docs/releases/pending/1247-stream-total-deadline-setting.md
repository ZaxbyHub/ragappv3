# The streaming total deadline is configurable (`STREAM_TOTAL_DEADLINE_SECONDS`) (#1247)

## Summary

The total wall-clock budget for one streamed chat generation, introduced by #1247 as the module constant
`_STREAM_TOTAL_DEADLINE_SECONDS = 3600`, is now the Settings field `stream_total_deadline_seconds`
(environment variable `STREAM_TOTAL_DEADLINE_SECONDS`). This resolves the #1266 review follow-up L3-01: a
provider slower than about 10 tok/s on a 32768-token thinking-mode generation can now be given a longer budget
without a code change.

## Behavior changes

- Default `3600.0` seconds: unchanged behavior when unset.
- Valid range `0 < value <= 86400`, the same bounds as the per-read `*_REQUEST_TIMEOUT_SECONDS` settings; an
  out-of-range value fails at startup.
- Read from the environment at startup; a change requires a restart.
- Expiry still raises `LLMError` with `status = "deadline_exceeded"` and never charges the circuit breaker.
- Not exposed through `PUT /api/settings`; set it in the environment (`.env`, `docker-compose.yml` forwards it).

## Migration

None. Deployments that want a longer budget set `STREAM_TOTAL_DEADLINE_SECONDS`.
