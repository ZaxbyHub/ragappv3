# Paragraph-addressable Draft Room corrections

- Copy and Standards now preserve structured clarity and factuality findings
  with server-derived severity, including corrections that could not be applied.
- Paragraph-addressed edits require a matching server pin. Locked text and
  preserved quotations remain intact, and deletion cleanup is local.
- Unlocated Fact claims remain in the ledger as blockers. Explicit ungrounded
  recommendations also block review regardless of the model's claim type.
- Straight quotations are paragraph-local and retain soft line breaks;
  explicitly marked Markdown quotation blocks remain protected across paragraphs.
  Curly quotations continue across paragraphs only with an opening mark on
  each continued paragraph. Complete nested and mixed-style quotations retain
  their protection; stray openers cannot consume later complete quotations or
  hide an unquoted recommendation. A conservative closed grammar requires
  positive nominal-subject and finite-predicate/object patterns before exempting
  action-leading descriptions, including single-word copula subjects and short
  prepositional subjects with an immediate copula and complement. Unknown
  or ambiguous patterns remain directives, accepting extra false-positive
  blockers rather than guessing that a suffix or modifier is a direct object.
  Leading immediately/promptly/now also retain the action check. Explicit modal
  recommendations remain subject to provenance checks.
- Protected desk refusals retain their existing finding code and explain the
  protection instead of incorrectly blaming an overlapping edit.
- Historical string findings remain readable. The prompt bundle version changes
  to prevent reuse of editing artifacts under the previous contract; no database
  migration is required.
- Copy and Standards stage views display coded findings alongside historical
  string findings.
