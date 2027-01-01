# fix(llm): keep thought-stream filtering linear

## What changed
`_ThinkStreamFilter` now scans each feed with a cursor, searches closing markers without rescanning or copying the retained buffer, stores retained reasoning in chunks, and exposes `.buffer` compatibility plus an O(1) `.buffer_length` for the stream guard. Output and buffer limits are unchanged.

## Regression tests
`backend/tests/meridian_audit/test_b1323.py` covers closed-block and unclosed-delta scaling, byte-identical output, and split closing markers.

## Migration
No migration required.
