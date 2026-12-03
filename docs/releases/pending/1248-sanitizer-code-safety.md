# The assistant sanitizer keeps code and identifiers; the chat-history scrub runs once per database (#1248)

## Summary

`sanitize_assistant_content` (the canonical non-streaming sanitizer behind
`sanitize_chat_messages_content`, `cleanup_existing_chat_messages_rows` and
`LLMClient._strip_thinking_content`) now removes model reasoning without destroying answer text, and the
boot-time chat-history scrub no longer rewrites stored history on every start.

## Behavior changes

- **`_lhs`/`_rhs` identifiers survive.** A legacy `_lhs ... _rhs` reasoning block opens only at an `_lhs`
  that is not preceded by a word character. `expr_lhs`, `node_lhs` and similar identifiers in prose or
  code are kept; a leading or whitespace-preceded marker block (`_lhsdrop_rhsalso visible`,
  `before _lhsthinking_rhs after`) is still removed.
- **Code-quoted reasoning tags survive.** Every reasoning pass (`<think>` block, `_lhs` block,
  `Thinking Process: ... </think>` block, unterminated `<think>` tail) skips a match whose opening marker
  lies inside a fenced code block or a CommonMark inline code span (a backtick run closed by the next run of
  the same length within the same paragraph). An answer that quotes `<think>` is no longer truncated.
  A reasoning block whose opener is outside code is removed whole even when it contains a fence, and a
  real unterminated block after a code-quoted `<think>` is still cut.
- **Several reasoning blocks are removed independently of the backticks inside them.** The complete-block
  passes repeat until none applies before the unterminated-tail pass runs, so a stray backtick or fence inside
  one removed block cannot protect a later block that the tail pass would then cut together with the answer
  after it.
- **The sanitizer is idempotent.** The pass pipeline runs to a fixpoint (at most `_MAX_PIPELINE_ROUNDS` = 4
  rounds); `sanitize_assistant_content(sanitize_assistant_content(x)) == sanitize_assistant_content(x)`.
  Back-to-back legacy blocks (`_lhsa_rhs_lhsb_rhsAnswer`) are removed in one call, and a leading
  `Thinking Process:` line preceded by whitespace is removed like one at offset 0 (previously only a second
  call removed it).
- **The boot scrub runs once per database.** `run_migrations` now calls
  `migrate_sanitize_existing_chat_messages_once`, which journals a `migration_journal` row
  (`migration_name = 'migrate_sanitize_existing_chat_messages'`, `outcome = 'ok'`,
  `detail = 'assistant rows rewritten: <n>'`) and skips on every later boot. A failed attempt journals
  `outcome = 'error'` and retries on the next boot. `migrate_sanitize_existing_chat_messages` keeps its
  ungated behaviour for direct callers.

## Not changed

- The streaming content filter in `LLMClient.chat_completion_stream` (#1247); it has no code-span context.
- Sanitizer regex cost (#1215); the added span scan is linear, and the block passes repeat only when the text
  contains a backtick or tilde, so inputs that were already slow are not slower.
- Rows already damaged by the previous sanitizer are not restored (the removed text is not stored).
- Remaining limitation: a stray, unbalanced backtick run (including a backslash-escaped one) before a real
  reasoning block can pair with a later run in the same paragraph and protect that block.

## Migration

No manual step. On the first boot after upgrade the scrub runs once more with the fixed sanitizer and is
then journaled; existing databases are not re-scrubbed afterwards.
