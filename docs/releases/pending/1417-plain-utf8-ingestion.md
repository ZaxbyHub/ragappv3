# Index plain UTF-8 files without the optional document parser

Markdown, text, and Python uploads remain searchable when the optional
Unstructured parser is unavailable. The fallback reads UTF-8, including a
leading UTF-8 BOM, and preserves paragraph boundaries and Markdown headings.
Fenced Markdown blocks stay together during paragraph segmentation, including
blank lines. Long blocks are still subject to the configured chunk size.

Reindex an existing file after restoring the optional parser to use its
extraction results. Reindexing preserves the file identity and stored
original, and updates the searchable chunks. PDF and DOCX still require the
optional parser. If rich parsing succeeds but title-based chunking is unavailable,
the title-based path reports `PARSER_UNAVAILABLE` so operators can restore it
before indexing structured content.

Refs #1417.
