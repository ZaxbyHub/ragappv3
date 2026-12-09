# 1160 / 1168: Vault delete confirmation and vault access panels

Issues: #1168 AC6 (= #800 AC8), #1160 AC4 and AC5.

## What changed

- **Vault admins can manage member and group access from the Vaults page.**
  `VaultMembersPanel` and `VaultGroupAccessPanel` were implemented and the
  backend routers (`/api/vaults/{id}/members`, `/api/vaults/{id}/group-access`)
  were registered, but neither panel was mounted anywhere in the app. Each
  vault card now has an **Access** button ("Manage access for <vault>") that
  opens a dialog with both panels for that vault. The button appears only
  when the vault's `current_user_permission` is `admin`. This matches the
  backend, where the group-access listing and every member and group-access
  change need vault admin. Read and write members do not see the control.
- **Deleting a vault now asks for the vault's name.** The **Delete** button
  stays disabled until the user types the exact vault name (case and
  whitespace must match). Submitting with any other text does nothing.
  The typed text is cleared when the dialog closes or reopens.
- **The delete dialog says what happens to memories, before you confirm.**
  It follows the approved policy (maintainer decision 2026-11-18):
  - `vault_memory_count` vault memories, including migrated vault memories,
    are permanently deleted with the vault;
  - `personal_memory_count` personal memories are kept for their authors and
    detached from the vault;
  - global memories and memories in other vaults are not affected.

  The previous copy, "Memories will be kept and moved to global memories."
  (from #723), is removed. The dialog no longer says that the vault's own
  memories are kept or reassigned.
- **Delete results report only what the server confirmed.** The success
  message appears only after `DELETE /api/vaults/{id}` succeeds. While the
  delete is in progress the vault stays listed and the dialog shows
  "Deleting...". If the server rejects the delete, the vault stays, the
  dialog stays open with the same prediction, and the server's error is
  shown.

## Data contract

The dialog reads `Vault.vault_memory_count` and `Vault.personal_memory_count`.
It shows the vault list's counts at once and refetches the vault
(`GET /api/vaults/{id}`) when it opens, then shows the current counts, so
memories added or removed since the page loaded are counted. If that
refetch fails, the list's counts stay. These fields come from the backend part of the
#1160/#1168 change. `memory_count` is unchanged.

## Tests

`frontend/src/tests/memory_scope_and_vault_deletion_lifecycle.test.tsx`
renders the real `VaultsPage`, vault store, dialogs and access panels. Only
the HTTP client is stubbed. The tests check that:

- a member add and a group grant go to the vault that was opened;
- read and write members get no access controls;
- the typed-name gate works;
- the memory-fate wording, with exact and zero counts, matches the policy;
- delayed and rejected deletes behave as described above.

`frontend/src/pages/VaultsPage.delete-refresh.test.tsx` checks that opening
the dialog refetches the vault and shows its current counts, and keeps the
list's counts when the refetch fails.
