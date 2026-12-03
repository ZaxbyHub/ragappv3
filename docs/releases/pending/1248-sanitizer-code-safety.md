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
- **Code protection is decided on the kept text.** One left-to-right scan removes complete `<think>`,
  `_lhs ... _rhs` and `Thinking Process: ... </think>` blocks (nested blocks keep the former pass
  precedence think > `_lhs` > `Thinking Process`), and a second scan removes an unterminated `<think>`
  tail. Backticks or fences inside a removed block therefore cannot protect a later block or pair with
  answer text, and back-to-back legacy blocks (`_lhsa_rhs_lhsb_rhsAnswer`) are removed in one call.
- **Block matching is linear.** Marker positions are collected once per scan and each block end is a
  bisect over them, memoized per loop state. Inputs with many openers sharing one distant closer, which
  took tens of seconds per megabyte, now take well under a second; this also covers shapes that were
  already quadratic before (many unclosed `<think>` openers, many `Thinking Process:` markers without a
  closer). Container-prefix parsing (quote and list markers, wrapper tags before a fence) is linear in
  the line length too, so a long line of list markers no longer costs seconds.
- **Idempotency.** Calling the sanitizer twice on ordinary assistant text returns the same result as
  calling it once. As before, contrived mixes of overlapping markers and code can still change on a second
  call, and so can a `Thinking Process:` first line preceded by leading whitespace (the first call removes
  the whitespace, the second the line).
- **The boot scrub runs once per database.** `run_migrations` now calls
  `migrate_sanitize_existing_chat_messages_once`, which journals a `migration_journal` row
  (`migration_name = 'migrate_sanitize_existing_chat_messages'`, `outcome = 'ok'`,
  `detail = 'assistant rows rewritten: <n>'`) and skips on every later boot. A failed attempt journals
  `outcome = 'error'` and retries on the next boot. `migrate_sanitize_existing_chat_messages` keeps its
  ungated behaviour for direct callers.

## Not changed

- The streaming content filter in `LLMClient.chat_completion_stream` (#1247); it has no code-span context.
- Sanitizer regex cost (#1215) outside block matching (the answer-wrapper pass and the regexes themselves).
- Rows already damaged by the previous sanitizer are not restored (the removed text is not stored).
- Remaining limitation: a stray, unbalanced backtick run (including a backslash-escaped one) before a real
  reasoning block can pair with a later run in the same paragraph and protect that block.

## Migration

No manual step. On the first boot after upgrade the scrub runs once more with the fixed sanitizer and is
then journaled; existing databases are not re-scrubbed afterwards.
