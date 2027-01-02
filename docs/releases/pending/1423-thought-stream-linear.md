# fix(streaming): remove repeated buffer work from streaming filters

## What changed
`_ThinkStreamFilter` in `backend/app/services/llm_client.py` now uses cursor-based scanning and chunked retained reasoning state to avoid repeated scans and copies during long or fragmented thought streams. Its output, limits, and caller guard behavior are unchanged.

The General Chat `_ThinkFilter`, `GroundingFilter`, and `ClaimStream` feeders now process closed thinking blocks, sentence floods, incremental JSON claim items, and punctuation-free fragmented text without per-block re-slicing or whole-stream rescans. Retained `GroundingFilter` scan state stays bounded by its existing 4,096-character limit. Output, validation, discard, overflow, and final-flush behavior remain unchanged.

This removes repeated buffer work for closed thinking blocks, complete-sentence floods, partial JSON updates, and punctuation-free grounding fragments. It does not guarantee linear time for every input; the existing `_INITIAL_NAME` scan can still be superlinear on a large repeated-initial delta.

## Regression tests
`backend/tests/meridian_audit/test_b1323.py` covers the thought-stream scaling, byte-identical output, and split closing markers. `backend/tests/test_general_chat_streaming_linearity.py` covers the General Chat feeder scaling and per-feed legacy-equivalence transcripts, including caller paths.

## Migration
No migration required.
