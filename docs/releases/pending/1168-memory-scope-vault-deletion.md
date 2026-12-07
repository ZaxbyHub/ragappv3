# 1168: Personal vs vault memory scope, and the fate of a deleted vault's memories

Issue: #1168 ([Workstream K] PR 1 of 1 — a memory is scoped as personal or
vault, and a deleted vault's memories have a stated fate).

## What changed

- **Memories now have a scope.** Every memory is one of:
  - **Personal** — used only in answers to its author. A personal memory may
    carry the vault it was created in; it is then used in its author's
    answers in that vault. A personal memory without a vault is used in its
    author's answers in every vault. Nobody else — other readers of the
    vault, vault admins, app admins — retrieves, lists, searches, edits,
    deletes or promotes it; their edit/delete attempts get the same `404` as
    a missing row.
  - **Vault** — used in answers to every reader of its vault, and stops being
    used for a reader whose access is revoked (the existing vault read gate on
    chat/search/list).
  - **Global** — no vault, admin-only (unchanged #404 rule).
- **Authorship is recorded.** New memories store their author in
  `memories.created_by` (the Memory page, the memories API and the chat
  "remember ..." directive). Personal ownership is that column.
- **Adding a memory on the Memory page requires an explicit choice** between
  "Only me (personal)" and "This vault". Nothing is pre-selected, the Add
  button stays disabled and Ctrl+Enter explains instead of submitting until a
  choice is made, and the choice is cleared after each add. Memory cards show
  a Personal / Vault / Global badge; Promote to Wiki is disabled for personal
  memories (the backend refuses them too, so a vault writer cannot publish
  another user's personal memory into the shared wiki). A vault memory needs
  write access to the vault, so a member with read-only access sees "This
  vault" disabled, with a note that they can add personal memories only.
  The selected option is now visibly marked: the shared radio button
  (`components/ui/radio-group.tsx`) draws a filled dot for the checked
  option. Before this change the checked and unchecked options looked the
  same, here and in the draft-room promote dialog.
- **Memories API.** `POST /api/memories` accepts `scope`
  (`personal` | `vault` | `global`) and `PUT /api/memories/{id}` accepts
  `scope` plus an optional `vault_id` for a re-scope:
  - `personal` needs an authenticated author (`422` otherwise) and, when it
    carries a `vault_id`, read access to that vault (`403`);
  - `vault` needs a `vault_id` (`422`) the caller can write to (`403`);
  - `global` must carry no `vault_id` (`422`) and needs admin (`403`);
  - taking a vault memory away from its vault's readers (re-scoping it to
    personal/global or moving it) needs vault admin unless the caller
    authored it — the same bar as deleting it;
  - only the memory's **author** can re-scope it to personal (`403` for
    everyone else, vault admins and app admins included — a re-scope never
    transfers ownership; admins can still delete it under the vault policy).
    A pre-#1168 memory has no recorded author and cannot be made personal
    (`403`);
  - a memory that is still published in any vault wiki — a wiki claim citing
    it (any status), a page promotion created from it, or a page whose body is
    exactly its text — cannot be re-scoped to personal (`409`); remove its
    claims and pages from the wiki first. Promoting a personal memory stays
    refused (`404`), including a promotion already in progress when the
    author re-scopes: promotion re-checks the memory under the write lock of
    each wiki write (a new claim now commits together with its memory
    source, and a new page with its provenance record) and writes nothing
    once the memory is personal. Claims the LLM curator writes while
    promoting a memory also cite that memory as a source, so they block the
    re-scope the same way;
  - `vault_id` without `scope` on update is rejected (`422`).
  Omitting `scope` on create keeps the previous behaviour (vault memory when
  `vault_id` is set, global otherwise). Memory responses gain `scope` and
  `vault_id`.
  Edits and deletes re-check the row's vault, scope and author under the
  write lock and authorize again when a concurrent request changed them, so a
  concurrent re-scope to personal cannot let a vault writer or admin
  overwrite or delete the author's now-personal memory (they get the `404` a
  fresh request would).
- **Deleting a user account deletes that user's personal memories**
  (maintainer decision) in the same transaction as the user row, keeping
  `memories_fts` in step through its triggers; a refused or failed deletion
  keeps them. Their vault and global memories stay, with `created_by` left
  as recorded (user ids are `AUTOINCREMENT`, never reused).
- **Vault deletion (maintainer decision, November 18, 2026; supersedes the
  PR #1013 / #723 reassign-to-global policy).** A confirmed
  `DELETE /api/vaults/{id}` now, in its single transaction:
  - **deletes** the vault's vault-scoped memories, including migrated vault
    memories;
  - **preserves** personal memories carrying the vault and detaches them
    (`vault_id` set to `NULL`; they stay personal to their author and follow
    them into every vault);
  - leaves global and other-vault memories untouched.
  Previously every memory of the vault was kept and re-labelled global, which
  also exposed it to every admin. A failure anywhere in the deletion
  transaction rolls the memory changes back with everything else.
- **Deletion preview counts.** `VaultResponse` (single vault and list
  endpoints) gains `vault_memory_count` (memories the delete will remove) and
  `personal_memory_count` (personal memories it will preserve and detach).
  `memory_count` is unchanged (all memories carrying the vault). The counts use
  the same predicates as the delete, pinned by a preview-vs-persisted parity
  test.

## Migration

`migrate_add_memory_scope` (registered after the memory retention migration)
adds `memories.scope` (nullable, `CHECK` against the three values) and
`memories.created_by`, then backfills pre-existing rows: a row with a vault
becomes a **vault** memory ("migrated vault memory"), a row without one stays
**global**. No pre-existing row becomes personal — no author was ever
recorded. The backfill is journalled in `migration_journal`
(`migrate_add_memory_scope`, with the row count) and is a no-op on a converged
database. Queries read a still-`NULL` scope by `vault_id`, so a row written by
an older code path keeps its pre-#1168 meaning.

On an upgraded database the column is added without the `CHECK` (fresh
databases get it from the schema): SQLite re-verifies every existing row when a
column with a `CHECK` is added, and that verification fails ("NOT NULL
constraint failed") on rows that predate the earlier `importance NOT NULL
DEFAULT` column, which would abort boot. Every write path validates the scope
in application code. The backfill only writes `scope`, so it suspends the
`memories_fts_update` trigger for its transaction and restores the trigger's
exact SQL; a failure rolls the transaction back (trigger included), is
journalled as `failed` and aborts boot. The trigger would otherwise issue an FTS5 delete for legacy rows
the FTS index never held, which errors.

## Known boundaries (disclosed)

- `memories.created_by` has no foreign key to `users`; the user-deletion
  route removes the user's personal memories explicitly (above).
- Personal memories are excluded from the admin "all vaults" memory list and
  search, except the admin's own.

## Verification

- `backend/tests/test_audit1115_k1_memory_scope.py` — AC1/AC2 through the
  real chat route gate and real engine retrieval (two authors, two vaults,
  migrated legacy rows, revoked membership), plus create/update validation.
- `backend/tests/test_qualification_approved_policies.py`
  (`TestVaultDeletionMemoryPolicy`) — exact post-delete row set, retrieval,
  retry and rollback controls, and preview-vs-persisted count parity.
- `frontend/src/pages/MemoryPage.scope.test.tsx` — the required scope choice,
  and "This vault" disabled for a read-only member.
- `frontend/src/components/ui/radio-group.test.tsx` — the checked option is
  marked.
- Regression floor: `backend/tests/test_memory_global_authz.py`.
