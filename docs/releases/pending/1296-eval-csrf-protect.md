# Eval POST routes enforce csrf_protect

Issues: #1296
PR: (filled at publication)

## What changed

The three eval POST routes — `POST /api/eval/heuristic`, the deprecated
alias `POST /api/eval/ragas` (both served by `heuristic_evaluation` in
`backend/app/api/routes/eval.py`) and `POST /api/eval/live`
(`live_eval`) — now declare the standard
`_csrf_token: str = Depends(csrf_protect)` dependency, matching every
other cookie-authenticated mutating route in the app (admin, vaults,
prompts, kms, settings, service_accounts, draft_room, users, …). The
dependency is added per-route on the two handler functions, not at
router-assembly time in `backend/app/main.py`, which stays unchanged.

A new regression suite, `backend/tests/test_issue1296_eval_csrf.py`,
pins the fix from both sides. The discriminating tests (the census and the
without-token and mismatched-token rejections) are RED at the pre-fix base;
the census discovery guard and the valid-pair acceptance test pass at both
(they guard against a vacuous census and against over-blocking):

- a route-inventory census (the `test_d06_guardrails.py` pattern
  extended to the eval router): every mutating route on
  `app.api.routes.eval.router` must invoke `csrf_protect`, plus a
  discovery guard so the census cannot silently lose the three POST
  paths;
- the behavioral handshake with REAL cookie auth and the REAL CSRF
  validator (module declares `CSRF_TEST_POLICY = "manages"`; no
  `csrf_protect` override anywhere): a superadmin is registered and
  logged in through the public auth routes, and the login-issued JWT is
  transmitted as the `access_token` request cookie — the channel
  `get_current_active_user` reads. Without the CSRF pair every POST
  returns 403 "CSRF token missing or mismatch" with the `x-csrf-error`
  header; with the double-submit pair each route completes its normal
  200 path (embedding service and RAG engine mocked). A mismatched
  header token is also rejected 403 on each of the three routes.

## Why

`main.py` mounts the eval router without router-level dependencies, and
the three eval POST routes authenticated via `require_admin_role`
(which accepts the `access_token` cookie) without the CSRF handshake —
a defense-in-depth gap against the documented convention
(`docs/engineering/conventions.md`: "CSRF via `csrf_protect` dependency
on mutations"). `POST /eval/live` also persists run records under
`data/eval-runs/`. Exposure was already limited by the existing
controls (samesite=lax auth cookies, admin-only role gate, JSON-only
bodies, 501 unless `EVAL_ENABLED=true`), so this closes a residual
same-site-origin hole rather than an open cross-site one. Found while
verifying a cubic finding on PR #1293 (the #1220 release note
overstated which routes depend on `csrf_protect`).

## Migration steps

None for clients that already send `X-CSRF-Token` on mutations (the SPA
axios interceptor attaches it to every POST/PUT/PATCH/DELETE with a
403-triggered refetch, so the frontend needs no change). Scripted
clients that call `/api/eval/live`, `/api/eval/heuristic` or
`/api/eval/ragas` with cookie or bearer auth must now perform the
double-submit handshake: `GET /api/csrf-token` while saving the cookie it
sets, then send that cookie back together with the returned token as the
`X-CSRF-Token` header. A bearer token alone does not exempt the request.
The pattern matches the reindex example in `README.md`:

```bash
curl -s -c kv.cookies http://localhost:9090/api/csrf-token
curl -X POST http://localhost:9090/api/eval/live \
  -H "Authorization: Bearer <admin token>" \
  -H "X-CSRF-Token: <csrf token>" -b kv.cookies \
  -H "Content-Type: application/json" -d @live-eval.json
```

## Known caveats

- The `/eval/ragas` deprecated alias is gated identically to the
  canonical route; no behavior beyond the CSRF gate changed on any of
  the three routes.
- The census guards the eval router only (issue #1296's scope); the
  repo-wide GET-side guardrail remains
  `backend/tests/test_c04_csrf_scope_guardrail.py`, which is untouched
  and still green (the eval router defines no GET routes).
