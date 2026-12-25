# Keep CSV columns and spreadsheet row keys aligned (#1476, #1477)

CSV imports keep values under their column names in comma- and semicolon-delimited
exports. Empty fields at the end of a row can be ignored when they extend past
the header. A row with surplus text or whitespace in a detected table reports
`CSV_COLUMN_MISMATCH`. Correct the columns and re-upload the file. If
re-ingestion fails before replacing an earlier index, the document
retains its earlier searchable content. For a partial index, use **Ask about
this document** to search the sections that were indexed.

Quote the whole heading of a one-column file that uses semicolons as
punctuation. In a semicolon table, write delimiters without surrounding spaces
to make the layout clear. A padded two-field heading can be read as literal
text when no data row supports the two-column layout.

Wide spreadsheet rows repeat the row key across their column groups. When a key
nearly fills the 8,192-character limit, its available text is kept in its own
chunk and a prefix appears in the other groups. The recognizer uses clear
worksheet titles to find the table header, which supplies the field names.
Titles used to find the header are excluded from searchable row text.

Previously indexed files can be reindexed to use the updated parser.
