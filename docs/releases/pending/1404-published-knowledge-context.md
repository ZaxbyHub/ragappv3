# Published knowledge in chat and search

Chat prioritizes published knowledge and displays draft evidence separately as
unreviewed. The answer indicates when a published article reached the final
model context. Unified search groups matching versions backed by the same file
and keeps each source link and excerpt available.

A retrieval arm with a zero fusion weight contributes no candidates. At a
hybrid weight endpoint, results can fall below the requested limit if the
enabled arm returns fewer matches. An empty keyword arm cannot be filled from
a disabled vector arm.

Hybrid alpha 0 uses keyword results only, and alpha 1 uses vector results
only. Neither endpoint falls back to its disabled arm. The existing hybrid
status field describes keyword-search diagnostics. At weight endpoints it
does not identify which sources contributed to the final result set.
