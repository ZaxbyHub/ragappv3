# Local curator opt-in works end to end; CGNAT addresses are blocked; SSRF DNS lookups leave the event loop (#1251)

## Summary

`ALLOW_LOCAL_CURATOR=1` now lets the wiki curator reach a local endpoint end to end, the SSRF guard and its
request-time transport block the RFC 6598 shared address space (`100.64.0.0/10`), and the curator URL guard
and on-demand LLM client construction no longer resolve DNS on the event-loop thread.

## Behavior changes

- **The curator transport honours `ALLOW_LOCAL_CURATOR`.** `SSRFSafeTransport` takes a keyword-only
  `opt_in_enabled` predicate (default: the existing `ALLOW_LOCAL_SERVICES` check, so every other caller is
  unchanged). The curator client (`CuratorClient.propose`, also used by `test_connection`) and the
  `POST /api/settings/curator/test` route pass `local_curator_opt_in_enabled`, the same predicate the
  upfront curator guard uses. Before, the guard admitted a local curator URL and the transport then
  rejected it with `URLBlocked`, so every proposal and every "Test connection" failed unless
  `ALLOW_LOCAL_SERVICES=1` was also set.
- **The curator opt-in stays scoped.** `ALLOW_LOCAL_CURATOR=1` does not open the chat, embedding or
  reranker transports; they still need `ALLOW_LOCAL_SERVICES=1`. `ALLOW_LOCAL_SERVICES=1` alone still does
  not admit a local curator URL (the curator guard and transport now agree on `ALLOW_LOCAL_CURATOR`).
- **CGNAT addresses are blocked.** `_is_blocked_address`, shared by `assert_url_safe`,
  `assert_curator_url_safe` and `SSRFSafeTransport`, treats `100.64.0.0/10` and its IPv4-mapped IPv6 form
  (`::ffff:100.64.0.0/106`) as non-public. Python's `ipaddress` does not flag that range as private, so
  before this change such endpoints passed without an opt-in.
- **Curator URL guards run off the event loop.** `CuratorClient.propose`, `CuratorClient.test_connection`
  and the curator test route call `assert_curator_url_safe` through `asyncio.to_thread`. Exception types
  and messages are unchanged.
- **On-demand LLM client construction runs off the event loop.** `draft_pipeline._default_complete` (each
  Draft Room stage call) and `LLMHealthChecker.check_chat` (when no client is injected) build their
  `LLMClient` through `asyncio.to_thread`, because the constructor's SSRF guard resolves DNS. The constructor
  and its synchronous `URLBlocked` contract are unchanged; `start()` still runs on the loop and captures the
  owner loop.

## Operator note

Endpoints reached over a CGNAT-range overlay, for example Tailscale's `100.x` addresses, are now treated
like RFC 1918 addresses: model, embedding and reranker endpoints there need `ALLOW_LOCAL_SERVICES=1`, and a
curator endpoint there needs `ALLOW_LOCAL_CURATOR=1`. The stock `docker-compose.yml` already defaults
`ALLOW_LOCAL_SERVICES` to `1`.

## Not changed

- What `ALLOW_LOCAL_SERVICES` unblocks (link-local and cloud-metadata addresses included); NAT64
  (`64:ff9b::/96`) and 6to4 (`2002::/16`) addresses were already blocked.
- One-time startup construction of the LLM clients in the lifespan, and the per-call `assert_url_safe`
  sites in `draft_pipeline.py` / `draft_room.py`.
- The event-loop census of sync calls in async handlers (#803).

## Migration

No manual step, unless an endpoint sits in `100.64.0.0/10`: set the matching opt-in (see Operator note).
