# Keep create-user dialog fields when creation fails (#1224)

Issue: #1224 (follow-up from PR #1213 / issue #1189; the swallowing
pre-existed on master and #1213 only added the confirm-password field to
the reset).

## What changed

- `frontend/src/pages/AdminUsersPage.tsx` — `runDialogMutation` now
  returns `Promise<boolean>`: `true` when the mutation's API call
  succeeded, `false` when it failed (the `catch` still raises the
  `toast.error(errorDetail(...))` and the dialog stays open, exactly as
  before) and `false` when the stale-dialog guard refuses the submit.
  Success-path side effects (apply users, success toast, `closeDialog`,
  create-refetch) are unchanged and still skip when the session went
  stale. The four page handlers (`handleCreateUser`, `handleSaveEdit`,
  `handleResetPassword`, `handleDeleteUser`) flow the flag through
  unchanged.
- `frontend/src/pages/AdminUsersPage/CreateUserDialog.tsx` —
  `handleSubmit` only resets username / full name / password /
  confirm-password / role when `onCreate` resolves `true` (#1224 AC2).
  On `false` it keeps the typed username, full name and role and clears
  only the two password fields (AC1; the reviewer-endorsed product
  choice: retry convenience for identity fields, no lingering password
  plaintext). The `onCreate` prop type is now `Promise<boolean>`.
- `frontend/src/pages/AdminUsersPage/ResetPasswordDialog.tsx` — same
  pattern for the same latent bug the issue review found: the fields are
  cleared only after a successful reset; a failed reset keeps them so
  the admin can adjust and retry. `onResetPassword` prop type is
  `Promise<boolean>`.
- `frontend/src/pages/AdminUsersPage/EditUserDialog.tsx` /
  `DeleteUserDialog.tsx` — prop types widened to `Promise<boolean>`
  (assignability only; both dialogs ignore the flag and keep their
  existing behavior — they never reset local state after the callback,
  which is why they never showed the symptom).
- Tests: `AdminUsersPage.error-handling.test.tsx` (the two
  `handleCreateUser` failure tests now also fill `create-fullname` and
  assert the username and full name survive the rejected POST with the
  password fields cleared; the `handleResetPassword` failure test
  asserts the typed passwords survive) and
  `create-user-dialog.issue1189.test.tsx` (new #1224 AC2 success-reset
  pin and AC1 failure-retention pin at the dialog boundary; the
  `onCreate` mock now resolves `true` for the success semantics).

## Why

`runDialogMutation`'s `catch` never rethrew, so the promise handed to
the dialogs resolved even on failure. `CreateUserDialog.handleSubmit`
reset every field right after `await onCreate(...)`, so a rejected
POST /users/ (e.g. "Username 'x' already exists") left the dialog open
with all inputs empty and only the error toast — the admin had to
retype everything. Making success/failure observable across the
callback boundary fixes the create dialog, the reset-password dialog
(the same reviewer-identified instance of the pattern), and keeps
edit/delete behavior byte-for-byte (their dialogs ignore the flag).

## Migration steps

None. Pure frontend behavior fix; no API, config, or storage changes.
Admins now keep username / full name / role in the create dialog after
a failed submit and must re-enter only the passwords; the reset-password
dialog keeps both entries after a failed reset.

## Known caveats

- Password fields in the create dialog are cleared on failure by design
  (chosen per the issue's product-decision note); role retention is
  structural — `setRole` only runs in the success branch — and is not
  separately asserted because the test Select mock renders no
  `<option>` elements to observe.
- The reset-password failure path intentionally retains the typed
  password pair (retry convenience for policy rejections); it is
  plaintext in component state exactly as it was while typing.
- `runDialogMutation` still swallows the exception object after
  toasting; the boolean is the only failure signal. Callers that would
  need the error payload itself (none exist today) would need a wider
  contract.
