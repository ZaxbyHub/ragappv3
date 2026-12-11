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
PATCH routes and `MethodOverrideMiddleware` are unchanged; the middleware stays
for stale browser tabs and older clients.

Routes aliased: `/users/{id}`, `/users/{id}/password`, `/users/{id}/role`,
`/users/{id}/active`, `/organizations/{id}`,
`/organizations/{id}/members/{user_id}`, the vault member and vault group-access
`/{id}` routes, `/auth/me`, `/drafts/{id}`, `/drafts/{id}/inputs/{input_id}`,
and `/chat/sessions/{id}/messages/{message_id}/feedback`.

## Migration steps

None. No configuration, schema, or data changes. Deploy the backend before (or
together with) the frontend so the POST aliases exist when the new frontend
starts sending them.

## Tests

`backend/tests/test_portal_post_aliases.py` walks the real app and asserts every
PATCH route has a POST route on the identical path with the same endpoint
function, hidden from the schema (with a mutation self-check), and proves a plain
POST to the role alias runs the real handler with its real gates.
