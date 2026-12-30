# General Chat local Office documents

`backend.general_chat.office_extract` and `backend.general_chat.office_authoring`
are pure in-process helpers. They do not call a hosted service, open Office,
follow source links, evaluate workbook formulas, or read conversation history.
The HTTP layer owns uploads, authentication, storage, and download responses.

## Read DOCX, XLSX, and PPTX

```python
from backend.general_chat.office_extract import extract_office_document

extracted = extract_office_document(upload_bytes, "budget.xlsx")
payload = extracted.model_dump(mode="json")
```

The result has these top-level fields:

```json
{
  "format": "xlsx",
  "filename": "budget.xlsx",
  "blocks": [],
  "sheets": [],
  "warnings": [],
  "truncated": false
}
```

Text blocks identify headings, paragraphs, tables, hyperlinks, slide boundaries,
notes, and chart summaries. Every block has a `source` object with the package
part and the applicable paragraph, table, slide, shape, sheet, or cell address.
XLSX sheets retain sparse cell coordinates and distinguish an empty cell from
zero. Formula cells return `formula` and `cached_value` separately; this reader
never calculates formulas. A workbook can omit a cached result, so `null` is a
valid `cached_value`.

The reader checks the extension and package structure, rejects password-protected
or malformed packages, macros, embedded objects, external workbook data, unsafe
relationships, XML DTDs/entities, duplicate or escaping ZIP paths, and members
outside the configured byte/ratio limits. It allows external hyperlinks only
with `http`, `https`, or `mailto` targets and returns them as inert strings. The
caller can render or link to a source through its own authorized viewer; the
extractor never opens it.

Default `OfficeLimits` are 32 MiB input, 2,048 ZIP entries, 8 MiB per member,
64 MiB expanded package size, 100:1 maximum compression ratio, 10,000
relationships, 1,000,000 extracted text characters, 50,000 blocks, 100 sheets,
20,000 rows per table/sheet, 256 columns, 100,000 cells, and 200 slides. Pass
`OfficeLimits(...)` to set stricter or justified higher limits. Reaching a limit
raises an `OfficeDocumentLimitError`; unsafe content raises
`OfficeDocumentUnsafeError`; malformed or unsupported input raises
`OfficeDocumentError`.

Scanned PDF OCR and media extraction are handled outside these helpers.

## Author DOCX, XLSX, CSV, PPTX, and PDF

The author accepts a strict JSON-compatible Pydantic model. Unknown fields are
rejected. The request should be bounded at the HTTP layer as well as by the
model quotas.

```python
from backend.general_chat.office_authoring import author_office
from backend.general_chat.office_models import OfficeAuthoringSpec

spec = OfficeAuthoringSpec.model_validate({
    "format": "xlsx",
    "title": "Budget",
    "sheets": [{
        "name": "Budget",
        "columns": ["Item", "Cost"],
        "rows": [["Travel", 120], ["Meals", 40]],
        "sum_columns": ["Cost"],
        "chart": {
            "type": "chart",
            "title": "Costs",
            "chart_type": "bar",
            "categories": ["Travel", "Meals"],
            "series": [{"name": "Cost", "values": [120, 40]}],
        },
    }],
})
artifact = author_office(spec)
```

Return `artifact.data` as the response body, `artifact.media_type` as the
content type, and `artifact.filename` as the attachment filename. The bytes are
created in memory. `artifact.metadata()` gives the filename, media type, format,
length, and SHA-256 for a JSON response header/body if the API needs one. Do not
JSON-encode or base64 the file bytes in the normal download route.

The spec uses `format`, `title`, `blocks`, `sheets`, and `slides`. A block has
one of these forms:

```json
{"type":"heading","text":"Summary","level":1}
{"type":"paragraph","text":"Body text."}
{"type":"table","title":"Budget","columns":["Item","Cost"],"rows":[["Travel",120]],"sum_columns":["Cost"]}
{"type":"link","label":"Market bulletin","url":"https://example.com/bulletin"}
{"type":"chart","title":"Costs","chart_type":"bar","categories":["Travel"],"series":[{"name":"Cost","values":[120]}]}
```

`normalize_authoring_input(text, format="docx")` converts Markdown headings,
paragraphs, pipe tables, and safe inline links into an `OfficeAuthoringSpec`.
For `format="csv"` it parses CSV rows, with empty fields represented as `None`
and numeric-looking values represented as numbers. For `format="xlsx"`, a
pasted CSV or Markdown table becomes a `Data` sheet. For `format="pptx"`, H1/H2
Markdown headings become slide titles.

DOCX output keeps headings, paragraphs, links, and editable tables. XLSX output
keeps sheets and tables editable, writes totals as simple editable `SUM`
formulas, and adds editable charts with their source data on the worksheet.
Formulas are not calculated by this code; the spreadsheet application updates
them when opened or edited. CSV output keeps rows and fields, protects formula-
like text with a leading apostrophe, and writes requested totals as values with
an explicit warning because CSV has no formulas. PPTX output uses editable text,
tables, hyperlinks, and native charts. PDF output uses wrapped text, tables,
clickable links, and vector charts when ReportLab and a Unicode TTF are
available.

The PDF renderer accepts `pdf_font_dir`; the isolated parser image can pass
`/usr/share/fonts/truetype/dejavu` containing `DejaVuSans.ttf` and
`DejaVuSans-Bold.ttf`. Without ReportLab, ASCII-only content has a wrapped
plain-text PDF fallback and the artifact includes a warning that chart, table
styling, and clickable-link rendering were omitted. Without a Unicode TTF,
non-ASCII text fails explicitly instead of losing glyphs silently.

Generated DOCX/XLSX/PPTX/PDF/CSV artifacts are reopened in memory and checked for
their expected structure before return. Authoring requests are capped at 4 MiB
of serialized JSON and generated artifacts at 32 MiB. Tables accept at most 64
columns and 20,000 rows; charts accept 100 categories and 12 series.

## Dependencies

The parser uses `python-docx` for documents, `python-pptx` for presentations,
and `openpyxl` for workbooks. It reads Office XML with `defusedxml`, writes
PDFs with `reportlab` and the deployed DejaVu fonts, and reopens them with
`pypdf`. The backend requirements lock pins these packages.
