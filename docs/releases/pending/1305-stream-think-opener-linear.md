# fix(llm): make the streamed think-opener search linear

## What changed
`_ThinkStreamFilter` in `backend/app/services/llm_client.py` now locates a `<think ...>` opener with `_find_think_open`, a literal head search plus at most one forward `find(">")`, at both places it used to run the `_THINK_OPEN_RE` regex (the prefix-region check and the content search). `_THINK_OPEN_RE` is removed. The recognised openers, the modes, the hold limit and the filter's output are unchanged.

Two regressions pin the change: `test_llm_stream_filter_responsiveness.py` (one `feed` of the real filter stays inside a budget and a growth bound on an unclosed-opener flood at 7,000 and 28,000 characters) and `test_llm_stream_filter_responsiveness_scaling.py` (the same flood at 448,000 and 3,580,000 characters, with a tighter per-character budget and a growth bound; a tab-headed flood held to that budget at 448,000 characters, and a flood of `<think` heads that are not openers held to a growth bound between 224,000 and 896,000 characters). `test_llm_stream_filter_opener_differential.py` pins the filter's output and `finish()` result to a reference built on the original pattern, over directed and chunk-split cases.

## Why
The pattern's tail `[^>]*` is an unbounded run up to a required `>`, and the content search was unanchored: every candidate `<think ` consumed the rest of the buffer before failing. One `feed` therefore cost (candidate openers) x (buffer length) on the event loop with the GIL held: 38 ms at 7,000 characters, 2,367 ms at 56,000. A buffer longer than `_PREFIX_HOLD_LIMIT` (4,096) reaches that search in the same call. Closes #1305.

## Migration
No migration required.

## Caveats
- The opener search is now linear in the buffer for every input. A buffer holding many `<thinkx` (not openers) or tab-headed candidates is walked once instead of rescanned per candidate.
- The plain-text path is unchanged in complexity. One literal head search replaces one regex search in the content region; in the prefix region the check now scans the held buffer for a `<think` head instead of matching only at its start, and uses a head only when it is at position 0.
