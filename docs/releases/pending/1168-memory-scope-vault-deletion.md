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
    personal/global or moving it) needs vault admin, except that the
    memory's author may withdraw their own memory (for example re-scope it
    to personal) with the write access an edit needs. This is a lower bar
    than deleting: deleting a vault memory needs vault admin, even for its
    author;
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

## Personal memories in chat answers, sessions and the wiki

- **Query wiki compile.** A chat answer that used a personal memory still
  compiles into the vault wiki, minus the personal parts: every sentence
  citing a personal memory's `[M#]` label — grouped citations such as
  `[M1, M2]`, `[S1, M2]`, `[K1, M2]` and `[M1; M2]` included — is dropped together with that
  memory's entry and sources, and neither reaches the compile job's
  `input_json`. When a personal memory was in the answer's context (cited,
  or retrieved but uncited), an uncited sentence may restate it, so only the
  sentences citing at least one non-personal source (`[S#]`, `[W#]`, `[K#]`,
  or a vault/global `[M#]`) compile. Answers with no personal memory in context
  compile exactly as before. The compiler applies the same filter to jobs
  queued before this change.
- **Session reads.** A personal memory stored with a chat turn is shown only
  to its author. Everyone else — app admins, vault readers opening the
  session through a share link, a user forking it, a caller whose batch save
  reconciles onto the stored turn, and a reader resuming or re-attaching to
  the turn's stream (`Last-Event-ID` replay) — receives the entry redacted:
  its id and `[M#]` label stay (so citations still point at the right
  entry) with empty `content` and `redacted: true`. The chat UI shows it as
  "Personal memory (hidden)". A fork stores only what the forking user may
  see. An entry is judged by its memory's **current** scope when the memory
  row still exists (a memory withdrawn to personal after the turn is hidden
  in that turn; one shared later is shown), else by the scope stored with
  the entry; an entry recorded without the memory's scope, whose memory has
  since been deleted, is treated as the turn author's — except on a row
  written before this change (no runner recorded, below), where it is
  treated as non-personal: no personal memory existed then.
- **The turn's author is its runner.** Each chat row records the user whose
  request produced it (`chat_messages.runner_id`: the stream pre-write
  stamps the user row before any frame is logged, the finalize stamps the
  assistant row, a direct or batch save — a batch reconcile onto a stored
  row included — stamps the caller, a fork keeps the source row's runner).
  Rows saved before this change have none: they fall back to the session
  owner, and a fork of one keeps none. A streamed turn with no row at all
  (its pre-write failed) has no known author: every reader of its replay,
  the session owner included, is treated as someone other than the author.
  So an admin's own turn in another user's session is redacted for that
  session's owner like for anyone else.
- **Answer sentences citing a personal memory.** For anyone but the
  memory's author, the assistant answer loses every sentence citing a
  personal memory hidden from them (the wiki compile's sentence rule;
  grouped citations such as `[M1, M2]`, `[K1, M1]` and `[M1; M2]` included):
  on session reads, share
  links, the fork copy (persisted without them), the batch-save echo, and
  stream replay/attach. On the stream such a reader gets no token deltas
  while the turn is live; once it finishes, the deltas are replaced by one
  content frame carrying the redacted answer, the done frame's
  `repaired_content`, `answer_contract.answer` and `unverifiable_claims` are
  redacted, and `reasoning_delta` frames are withheld. Readers with nothing
  hidden from them get the frames byte-identical. The answer is split into
  sentences and into markdown blocks (paragraphs, list items, headings,
  quotes, table rows), and what is kept keeps its original line breaks, so
  hiding one bullet leaves the rest of the list and the following paragraph
  in place; an answer with nothing dropped is returned unchanged. A
  numbered-list marker (`1. `) does not end a sentence, and a fenced code
  block is one unit: a hidden citation anywhere in it drops the whole block,
  fences included (a CRLF closing fence closes it). A citation block at the
  head of a sentence or block counts as *leading* when nothing but
  non-alphanumeric characters stands before it — wrappers and punctuation
  (`([M1])`, `*[M1]*`, `**[M1]**`, `^[M1]`, `— [M1]`), markdown markers
  (`> [M1]`, `- [M1]`, `| | [M1] |`), `<sup>` tags, or a short source word
  (`Source:`, `Sources:`, `See`, `Ref:`, `Ref.`, `cf.`; a source word split
  off at its own dot counts as citation-only). A leading block at the
  start of the answer, a paragraph or a line belongs to the text after it;
  one following a sentence on the same line (`Fact one. ([M1]) Fact two.`)
  belongs to that sentence. A sentence or block with no letter or digit
  besides its citations and tags (`([M1])` alone, a `- [M1]` bullet, a
  `| | [M1] |` table row) is citation-only and belongs to the text before
  it. A hidden label in a leading or citation-only block also drops the
  neighbouring text on the other side — the text after it (across a
  paragraph break too), or, for a block at a line start, the sentence
  before it within the same paragraph — since the model may have meant
  either. A markdown footnote reference (`[^1]`) cites the hidden labels
  its definition (`[^1]: [M1]`) cites, so the sentence carrying the
  reference is dropped with the definition. Footnote labels match
  case-insensitively (as GFM renders them), up to 999 characters; a
  definition's indented continuation lines count, but lazy (unindented)
  continuations, multi-paragraph definitions, definitions inside a
  blockquote and footnotes that chain to another footnote are not followed
  (undetected, like other unrecognised forms).
- **Best-effort, fail closed.** The sentence drop works on citations. A
  sentence that restates a personal memory without citing it is not
  detected outside the strict wiki compile (which keeps only sentences
  citing a non-personal source), and citation forms outside the grammar
  (`[ M1 ]`, `[m1]`, `(M1)`, `【M1】`) are not recognised. Where a
  citation's attachment is ambiguous the drop fails closed and removes
  both candidates: a citation glued to the sentence end (`Fact.[M1] Next.`)
  or following a closing quote or bracket (`"Fact." [M1] Next.`) drops the
  sentence after it too, and a sentence soft-wrapped across lines is
  dropped whole.
- **Failed, interrupted and cut-off turns.** A failed or interrupted turn
  records no memories (its stored row has `memories` NULL and its stream
  ends with `memories_used: []`), so it cannot say which cited memory is
  personal. For anyone but the turn's author, every answer sentence citing
  an `[M#]` that no visible entry of the turn's memories covers is dropped —
  on the same session reads, fork copy, batch echo and stream replay/attach
  (content and done frame) as above. This covers a failed turn, a turn log
  cut off before its done frame (process killed mid-turn: every `[M#]`
  sentence goes), and a completed turn whose memories miss a cited label.
  The author gets the turn unchanged. Rows written before this change (no
  runner recorded), and stream turns whose rows record none, are exempt:
  they predate personal memories, and their memories may miss a label only
  because the old citation parse skipped grouped citations. A stream turn
  with no row at all (its pre-write failed) is not exempt — for its own
  runner too: if such a turn cites an `[M#]` its `memories_used` does not
  cover, the runner's live stream receives the redacted answer as one
  content frame at the end, after the deltas it already got.
- **Grouped citations are recorded.** A memory cited only inside a grouped
  citation (`[M1, M2]`, `[S1, M1]`, `[K1, M1]`, `[M1; M2]`) is recorded in
  the turn's `memories_used` like a single `[M#]` citation, so the
  redaction above applies to its sentence too. Detection and the sentence
  drop share one citation grammar (labels `S`/`M`/`W`/`K`/`D`, separated by
  `,` or `;`), so a label detected as cited is always one the drop
  matches: the text the attachment rules above give its citation to is
  dropped (with the neighbour the fail-closed rule adds).
- **Batch reconcile by a non-author.** `POST
  /api/chat/sessions/{id}/messages/batch` is open to the session owner and
  admins (and any vault writer on a legacy session with no owner). A caller
  other than the stored row's author (its runner; for rows without one, the
  session owner) never overwrites that row (its content, memories or
  status): the stored row is kept and echoed to it redacted, so its
  redacted copy cannot replace the author's interrupted or failed answer.
  With no author known (legacy row on a no-owner session) this applies when
  the stored row holds a personal memory hidden from the caller or the
  payload carries a redacted entry; otherwise the reconcile behaves as
  before. Rows with no stored counterpart are inserted as before, and the
  author's own reconcile — an admin reconciling a turn it ran in another
  user's session included — is unchanged.
- **Share links unchanged.** `GET /api/chat/sessions/{id}` and
  `POST /api/chat/sessions/{id}/fork` stay open to vault readers/writers who
  do not own the session (#573, #1201 decision); only the personal-memory
  content inside is withheld.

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

`migrate_add_chat_turn_columns` also adds `chat_messages.runner_id`
(nullable `INTEGER`, the turn's author; no backfill — existing rows fall back
to the session owner and are read as written before personal memories
existed, see "Failed, interrupted and cut-off turns"). Idempotent: it is
added only when missing.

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
- **Uncited restatements are not detected.** The answer redaction above
  drops only sentences that cite a hidden personal memory's `[M#]`; a
  sentence that restates the memory without citing it stays visible to
  other readers of the session.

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
- `backend/tests/test_pr1300_chat_personal_privacy.py` — wiki compile
  filtering (grouped, uncited, retrieved-but-uncited), redaction of the
  memories and of the answer sentences citing them on session read, share
  link, fork (persisted copy), batch echo, stream replay and live attach;
  `TestFailedTurnAndRunnerRedaction` — failed/interrupted turns (stream
  replay, NULL-memories rows on GET/fork/batch, an engine error mid-stream
  with a live non-runner attach, a done-less in-process log), an admin's
  turn in another user's session redacted for the owner, the runner's own
  reconcile, and a memory re-scoped after the turn.
- `backend/tests/test_pr1300_grouped_citation_reconcile.py` — a personal
  memory cited only in a grouped citation, from the engine's label
  extraction through the stored turn to share-link/admin reads and admin
  stream replay; non-owner reconcile keeps the author's interrupted row
  (owned and legacy no-owner sessions) while the owner's reconcile updates it.
- `backend/tests/test_pr1300_citation_grammar_legacy.py` — one citation
  grammar for detection and dropping (`[K1, M1]`, `[M1; M2]`), markdown-aware
  sentence dropping, the legacy (no recorded runner) rules, runner stamping
  on every write path, and the `runner_id` migration on an existing database.
- `backend/tests/test_pr1300_leading_citation_attachment.py` — a citation
  before its claim at the answer, paragraph and line start and mid-line, on
  every redaction path and the strict wiki compile.
- `backend/tests/test_pr1300_citation_wrappers_footnotes.py` — wrapped
  citations, source words, footnotes, CRLF fences, 200KB timing bounds, and
  turns with no recorded author.
- `frontend/src/components/chat/MemoryCards.redacted.test.tsx` — the hidden
  placeholder and stable `[M#]` mapping.
- Regression floor: `backend/tests/test_memory_global_authz.py`.
