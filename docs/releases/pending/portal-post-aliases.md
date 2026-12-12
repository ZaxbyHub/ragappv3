# POST aliases for every PATCH route (portal 403s on role change, activate, edit, and similar actions)

## What changed

Behind the production portal/WAF, every action the frontend sent as a PATCH
failed with an HTML 403 before reaching the app: change role, activate or
deactivate a user, edit a user, reset a password, change an org member's role,
change a vault member or vault group permission, edit the profile, edit draft
text or inputs, and chat message feedback.

Cause: the portal rejects native PATCH, and it also rejects a POST carrying
`X-HTTP-Method-Override: PATCH`, so the earlier override workaround
(`MethodOverrideMiddleware`) no longer got through. Plain POSTs to the same
paths do reach the backend.

Fix: each of the 12 PATCH routes now also has a plain POST route on the same
path bound to the same handler (`include_in_schema=False`, so the OpenAPI
schema is unchanged). The frontend sends a plain POST with no override header.
Auth, CSRF, rate limiting, and every other dependency run exactly as they do
for the PATCH route, because both methods register the same function. The
PATCH routes and `MethodOverrideMiddleware` are unchanged. The middleware stays
for deployments whose proxy allows the override header and for older clients;
behind the portal the override request is blocked, so a browser tab opened
before the upgrade needs a reload to pick up the new frontend.

Requests the web UI sends for these actions are now logged and traced as
`POST` instead of `PATCH` (the path is unchanged), so update any external
dashboards, alerts, or log filters that match on the `PATCH` method for these
paths. API clients that still send PATCH keep logging PATCH.

The `/organizations/{id}` alias has no frontend caller yet; it exists so every
PATCH route has a POST alias for API clients behind the portal.

Routes aliased: `/users/{id}`, `/users/{id}/password`, `/users/{id}/role`,
`/users/{id}/active`, `/organizations/{id}`,
`/organizations/{id}/members/{user_id}`, the vault member and vault group-access
`/{id}` routes, `/auth/me`, `/drafts/{id}`, `/drafts/{id}/inputs/{input_id}`,
and `/chat/sessions/{id}/messages/{message_id}/feedback`.

## Migration steps

None. No configuration, schema, or data changes. Deploy the backend before (or
together with) the frontend so the POST aliases exist when the new frontend
starts sending them.

Roll back in the reverse order: revert the frontend first, then the backend. If
the SPA is served from the standalone `frontend/Dockerfile` image rather than
the combined image, keep that order for the two images (backend first on
deploy, frontend first on rollback), because
a new frontend against a backend without the POST aliases gets 405 on every
aliased action the UI uses.

## Tests

`backend/tests/test_portal_post_aliases.py` walks the real app and asserts every
PATCH route has a POST route on the identical path with the same endpoint
function and matching route kwargs, hidden from the schema (with mutation
self-checks), and proves a plain POST to the role alias runs the real handler
with its real gates. `frontend/src/**/noPatchOnWire.test.ts` fails if any
frontend source sends PATCH or the override header.
