---
name: authz-bridging-exceptions
description: "Preserve auth errors and correctly await async policy test overrides in request authentication. Use when editing a JWT/service-account bridge or overriding get_evaluate_policy."
disable-model-invocation: true
generated_at: 2026-07-02T22:30:00Z
---

# authz-bridging-exceptions

When one auth dependency can try another credential mechanism, handle only the specific missing-credentials condition the fallback expects. Propagate authorization denials and operational errors to the caller. Keep that error handling separate from resolving test overrides.

## Resolving an async policy override

A policy factory returns a callable. Invoke the factory before checking whether its result is awaitable. After resolving the factory result, call the evaluator with its normal arguments and resolve that result as needed. An async function is a callable; calling it produces a coroutine object.

```python
evaluate = evaluate_override()
if inspect.isawaitable(evaluate):
    evaluate = await evaluate
allowed = evaluate(user, "vault", vault_id, "read")
if inspect.isawaitable(allowed):
    allowed = await allowed
```

An override used in a denial test should return the same callable shape as the real dependency. Assert the denied response and verify the fallback was not invoked after an authorization error.

## Current streaming entry points

- Chat streaming authenticates through `get_stream_auth` in `chat.py`. Override that dependency for route-level chat stream tests.
- The wiki event stream resolves the active user through `_resolve_active_user` in `wiki_events_stream`. It completes auth and permission checks before opening the event stream.

For tests of the injected policy factory itself, use `get_evaluate_policy` and the existing cases in `backend/tests/test_auth_override_async_path.py`.

## Connection to other skills

- `auth-timestamp-invalidation` — covers the timestamp propagation pattern
  for token invalidation.
- `module-test-isolation` — when the override breaks tests in combined
  sessions, the test setup itself is the pollution source.
- `test-isolation-patterns` — the parent skill.
