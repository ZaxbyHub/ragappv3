# KMS keeps edits when document entries refresh (#1473)

Recompiling a vault or reindexing a document preserves an entry’s title, body,
and summary after someone edits the text. Saving unchanged text with a new
status or tags still allows later refreshes. Once marked as user-edited, an
entry keeps its authored text on subsequent refreshes.

On upgrade, the one-time backfill marks an ambiguous legacy entry as
unchanged only when its same-vault file has readable parsed text, its processing
and modification timestamps are no newer than the last compile, and the stored
title, body, and shared KMS summary exactly match that source. A metadata-only
approval or tag save that meets those checks remains refreshable. Entries with
missing or unreadable source evidence, changed source, or any text mismatch stay
protected because their history cannot be recovered. Previously overwritten
text cannot be recovered. The migration does not reset an existing edit marker.

The KMS update API remains compatible and accepts title, body, and summary
updates. Its full-text fields have no version precondition, so a client holding a
stale entry can still submit old text and overwrite newer text. A changed
full-text submission marks the entry as edited, so later refreshes can keep
that stale text.
