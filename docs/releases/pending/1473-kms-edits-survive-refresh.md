# KMS keeps edits when document entries refresh (#1473)

Recompiling a vault or reindexing a document preserves an entry’s title, body,
and summary after someone edits the text. Saving unchanged text with a new
status or tags still allows later refreshes. Once marked as user-edited, an
entry keeps its authored text on subsequent refreshes.

On upgrade, KMS preserves legacy document entries saved after their last
compile or missing a compile timestamp. The old records cannot distinguish
text edits from status or tag changes, so this also preserves the text of
some entries whose last save only changed metadata. Previously overwritten
text cannot be recovered.
