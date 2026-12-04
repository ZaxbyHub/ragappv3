# Chat UI fixes — server default mode, first-run vault, frame-atomic SSE resume, cleaner chips/highlights/streaming, one meaning for Ctrl/Cmd+K

Issue: #1254 (chat-ui; swarm-audit findings A4-01, A4-03, A4-10, A4-11 and vision UI/UX pass findings U-02, U-03, U-13 to U-16, U-22)
PR: (this PR)

## Chat mode (A4-01, A4-10, A4-11)

- The Instant/Thinking toggle and the mode sent with each message follow the
  server's saved `default_chat_mode` (the `/settings` value PageShell already
  loads), not the Settings page form. An unsaved Settings edit no longer
  changes the mode chat sends, and a browser that never opened Settings no
  longer falls back to Thinking when the server default is Instant.
- Clicking the server-default mode releases a pinned mode (the composer
  follows the server default again); clicking the other mode pins it. The
  pinned mode's tooltip ends with "(pinned - click <Default> to follow the
  server default)". Until the server settings load, a click always pins and
  a pinned mode's tooltip ends with just "(pinned)", promising no release.
- Before the first LLM health probe returns, both mode buttons are usable and
  no fallback is applied. A failed probe still disables both buttons (fail
  closed), and their tooltip now reads "Mode availability unknown (health
  check failed)" instead of blaming LM Studio. The health store gains a
  `checkFailed` flag, cleared by the next successful probe. The Composer and
  the send path share one resolution of these rules
  (`resolveChatModeInputs` in `frontend/src/lib/chatMode.ts`).

## Stream resume (A4-03)

- `parseSSEStream` dispatches one SSE event per frame: `data:` and `id:`
  lines are held until the frame's blank line, and the frame's id is
  recorded before its content is handed on. The backend writes `data:`
  before `id:` (FastAPI's `format_sse_event`), so before this change a
  connection that dropped between those two lines resumed from the previous
  id and replayed content already on screen. A frame cut by a dropped
  connection is now never shown. On a clean close, a final frame whose blank
  line never arrived still dispatches only if its last line ends with a
  newline; an unterminated last line (no trailing newline) is lost, the same
  as before this change. The backend always ends frames with a blank line,
  so this edge needs a proxy that closes cleanly mid-frame. The backend is
  unchanged.

## Answer chrome (U-02, U-03, U-13, U-14)

- Follow-up chips take their topic from the answer's first content line with
  heading, list and blockquote markers removed, so a heading is no longer
  fused with the next line and list markers never appear in a chip.
  Blockquote markers are removed after indentation and at every nesting
  level (`>>`, `> >`). Code fences, thematic breaks and table rows are
  skipped; a fence closes only on the character it opened with (a `~~~` line
  inside a ``` block is code), and an unclosed fence yields no topic from
  its code.
- The Preview tab highlights whole query words only, skipping English
  stopwords and words under three characters (unless they contain a digit),
  with edge punctuation trimmed ("operators?" highlights "Operators");
  `C++` and `config.json` still highlight.
- While streaming, the composer shows a single "Generating..." signal (the
  input placeholder) and Stop is an icon-only round button the same size as
  Send (tooltip "Stop (Esc)"), so the toolbar no longer reflows.
- While streaming, a source citation that has not resolved yet renders as a
  small "S1" chip (`data-citation-pending`) instead of raw `[S1]`, and an
  unmatched `**`, `__` or `*` on the line still arriving is hidden. Markers
  inside a completed inline code span and backslash-escaped characters do
  not count, a leading `* ` list marker is kept, and nothing changes inside
  an open code fence. An unmatched single backtick is closed for display (a
  backtick is appended) so the text after it stays code; a lone trailing
  backtick is hidden. This is render-only: the stored message is never
  modified, and completed answers render exactly as before.

## Shortcuts and palette (U-15, U-16)

- Ctrl/Cmd+K opens the command palette on every route, including /chat with
  the session search visible. Focus session search moves to Ctrl/Cmd+/ (the
  search box hint shows the effective binding). A persisted Ctrl+K binding
  for any shortcut, including an old `focusSearch` value, is ignored and that
  shortcut falls back to its default; Ctrl+K cannot be captured as a rebind.
  The Keyboard Shortcuts dialog lists "Ctrl/Cmd + K — Open command palette".
- A saved binding that equals another shortcut's current combo is ignored at
  read time and that shortcut falls back to its default, so no combo has two
  owners. The case this covers is an old `showShortcuts: "Ctrl+/"`, which
  now collides with the new session-search default; "?" opens the shortcuts
  dialog again. If two saved bindings hold the same combo, both are ignored.
- AltGr is not treated as Ctrl. A character typed with AltGr (reported as
  Ctrl+Alt on Windows), such as "/" on some layouts, is typed into the
  composer instead of focusing the session search. As a consequence, any
  Ctrl+Alt chord is no longer read as the matching Ctrl chord.
- The search box hint updates as soon as a binding is changed or reset in
  the shortcuts dialog, or in another tab.
- The command palette's search input no longer sits under the dialog's close
  button. Other dialogs are unchanged.

## First-run vault (U-22)

- A user with no saved vault choice lands in the first vault that has
  indexed documents (or the first vault) instead of "All Vaults", which left
  chat, memory, wiki and KMS on "choose a vault" screens. Choosing "All
  Vaults" is now saved (`kv_active_vault_id = "all"`) and survives a reload.
  If the browser cannot save it (storage full or disabled), the choice still
  applies for the session instead of failing.
  Deleting the active vault clears the saved choice, so the first-run rule
  applies again.
- The header vault badge says what it counts: a "<n> files" tooltip and
  screen-reader text.

## Tests

- New vitest specs: `Composer.serverDefaultMode`, `Composer.modePin`,
  `Composer.healthUnknown`, `Composer.streamingChrome`,
  `MarkdownMessage.streamingChrome`, `RightPane.previewHighlight`,
  `useSendMessage.serverDefaultMode`, `sessions.frameDispatch`,
  `followUpSuggestions.markdownStructure`, `ctrl-k-single-meaning`,
  `useVaultStore.firstRunDefault`, `VaultSelector.fileCountUnit`,
  `shortcutBindings.collisions.issue1254`, `focus-search-binding.issue1254`,
  `chatMode.resolve.issue1254`.
- New Playwright spec `frontend/e2e/command-palette-close.geometry.spec.ts`
  (1440x900 and 390x844), added to the CI e2e smoke list.
- #775 shortcut tests whose expectations this change reverses are amended in
  place with `AMEND (issue #1254)` notes; the e2e vault helpers skip the
  vault menu when the stub's vault is already active, waiting for either
  selector state rather than swallowing a timeout.
  `first-run-baseline.m01.spec.ts` now asserts that the first-run
  auto-select happened before its /memory visit (dead end A cannot occur
  with seeded vaults) instead of silently skipping that check.

## Migration steps

None. A browser that saved `focusSearch: "Ctrl+K"` falls back to Ctrl/Cmd+/
automatically, and one that saved `showShortcuts: "Ctrl+/"` falls back to
"?". A browser that had chosen "All Vaults" before this change has
no saved key, so it is treated as a first run once and lands in a vault;
choosing "All Vaults" again is then remembered.

## Deviations from the issue design

- Design 10(b) says an unmatched trailing backtick is removed while
  streaming. This change closes it for display instead (a lone trailing
  backtick is still removed), because removing it turned the intended code
  text into prose, where a URL autolinks. Design 10(b) also gains carve-outs
  it does not name: open code fences, `* ` list markers, completed inline
  code spans and escaped characters.
- Design 5 does not mention skipping code fences, thematic breaks and table
  rows when picking the follow-up topic; this change skips them.
- Design 7 drops only palette combos at read time. This change also drops a
  saved binding that collides with another shortcut's combo (see above).
- `setActiveVault(null)` commits the All Vaults choice before saving it; a
  concrete vault still saves first, as before.

## Known caveats

- While streaming, markers inside inline math (`$a*b$`) are still counted and
  can be hidden until the line completes.
