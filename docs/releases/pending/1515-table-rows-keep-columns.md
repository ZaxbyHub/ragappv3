# Tables in Word, PowerPoint and Markdown files keep each value under its column (#1515)

## What changed

Table and TableChunk elements that carry parser `text_as_html` now render
as one ` | `-joined line per row in chunk text (`render_table_rows` in
`backend/app/services/chunking.py`), so an empty cell stays an empty
field and each value stays under its own header instead of shifting
left in the flat cell join. Split-table parts repeat the header row,
bounded by the chunk limit. The parent-window source text renders the
same rows, so parent windows show rows and columns too. Tables without
HTML keep their present text unchanged, and rendering never drops a
word the flat text has.

## Upgrade note

Existing documents keep their old flat table text until they are
processed again (recompile/reindex). No automatic re-chunking happens.