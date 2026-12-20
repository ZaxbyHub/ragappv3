# 1416 — Malformed persisted JSON no longer hides valid knowledge

## What changed

A single malformed persisted JSON cell in `kms_entries.tags_json` or
`wiki_entities.aliases_json` made the tag-filtered KMS list and count and the
Wiki alias lookup raise `malformed JSON`, hiding every valid row (#1416). The
three readers now guard `json_each` with `CASE WHEN json_valid(col) THEN col
END`, the idiom already used elsewhere in the repository. An invalid cell
therefore matches no tag or alias instead of aborting the statement.

The stored bytes are never rewritten. No migration is involved.

## Disclosed limitation

The committed census guardrail is a recurrence guardrail over the source shapes
it admits; it does not enumerate consumers. Six construction classes are
outside it and are accepted by the owner as a residual: a runtime transformation
of a literal such as `.replace`, tuple unpacking, a `match`/`case` rebinding, a
conditional `+=`, an unshadowed comprehension target, and a conditional
expression. The frozen check records each as a KNOWN BLIND control.
