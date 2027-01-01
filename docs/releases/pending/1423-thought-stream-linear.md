# fix(streaming): keep thought-stream and General Chat filters linear

## What changed
`_ThinkStreamFilter` in `backend/app/services/llm_client.py` now uses cursor-based scanning and chunked retained reasoning state to avoid repeated scans and copies during long or fragmented thought streams. Its output, limits, and caller guard behavior are unchanged.

The General Chat `_ThinkFilter`, `GroundingFilter`, and `ClaimStream` feeders now process closed thinking blocks, ordered sentences, and incremental JSON claim items with linear work in the stream size instead of re-slicing or rescanning retained buffers per block. Output, validation, discard, overflow, and final-flush behavior remain unchanged.

## Regression tests
`backend/tests/meridian_audit/test_b1323.py` covers the thought-stream scaling, byte-identical output, and split closing markers. `backend/tests/test_general_chat_streaming_linearity.py` covers the General Chat feeder scaling and per-feed legacy-equivalence transcripts, including caller paths.

## Migration
No migration required.
