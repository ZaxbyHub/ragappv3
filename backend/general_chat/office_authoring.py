"""Local authoring and structural verification for downloadable documents."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import textwrap
from pathlib import Path
from xml.sax.saxutils import escape

from .office_models import (
    AuthoringBlock,
    ChartBlock,
    HeadingBlock,
    LinkBlock,
    OfficeArtifact,
    OfficeAuthoringError,
    OfficeAuthoringSpec,
    ParagraphBlock,
    SheetSpec,
    SlideSpec,
    TableBlock,
)

_MAX_SPEC_BYTES = 4 * 1024 * 1024
_MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
_MEDIA_TYPES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf",
    "csv": "text/csv; charset=utf-8",
}
_FILENAME_SUFFIX = {"docx": ".docx", "xlsx": ".xlsx", "pptx": ".pptx", "pdf": ".pdf", "csv": ".csv"}
_INLINE_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+|mailto:[^\s)]+)\)")
_MARKDOWN_SEPARATOR = re.compile(r"^:?-{3,}:?$")


def _table_dict(
    columns: list[str], rows: list[list[object]], *, title: str | None = None, sum_columns: list[str] | None = None
) -> dict[str, object]:
    return {
        "type": "table",
        "title": title,
        "columns": columns,
        "rows": rows,
        "sum_columns": sum_columns or [],
    }


def _coerce_cell(value: str) -> str | int | float | None:
    if value == "":
        return None
    stripped = value.strip()
    if stripped != value:
        return value
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
        try:
            return int(value)
        except ValueError:
            return value
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value):
        try:
            number = float(value)
        except ValueError:
            return value
        return int(number) if math.isfinite(number) and number.is_integer() else number
    return value


def _markdown_table(lines: list[str]) -> tuple[dict[str, object], int] | None:
    if not lines or not lines[0].lstrip().startswith("|"):
        return None
    table_lines: list[str] = []
    consumed = 0
    for line in lines:
        if not line.strip().startswith("|"):
            break
        table_lines.append(line)
        consumed += 1
    if len(table_lines) < 2:
        return None
    split = [
        [part.strip() for part in line.strip().strip("|").split("|")]
        for line in table_lines
    ]
    if not all(_MARKDOWN_SEPARATOR.fullmatch(item.replace(" ", "")) for item in split[1]):
        return None
    headers = split[0]
    if not headers or len(headers) > 64:
        raise OfficeAuthoringError("Markdown tables must have between 1 and 64 columns")
    rows: list[list[object]] = []
    for row in split[2:]:
        if len(row) != len(headers):
            raise OfficeAuthoringError("Markdown table rows must match the header width")
        rows.append([_coerce_cell(value) for value in row])
    return _table_dict(headers, rows), consumed


def _csv_table(text: str) -> dict[str, object]:
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except csv.Error as exc:
        raise OfficeAuthoringError("input is not valid CSV") from exc
    if not rows:
        raise OfficeAuthoringError("CSV input is empty")
    width = len(rows[0])
    if width < 1 or width > 64:
        raise OfficeAuthoringError("CSV input must have between 1 and 64 columns")
    if any(len(row) != width for row in rows):
        raise OfficeAuthoringError("CSV rows must have the same number of columns")
    headers = [value if value else f"Column {index + 1}" for index, value in enumerate(rows[0])]
    return _table_dict(headers, [[_coerce_cell(value) for value in row] for row in rows[1:]])


def _split_inline_links(text: str) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    offset = 0
    for match in _INLINE_LINK.finditer(text):
        if match.start() > offset:
            preceding = text[offset : match.start()].strip()
            if preceding:
                blocks.append({"type": "paragraph", "text": preceding})
        blocks.append({"type": "link", "label": match.group(1), "url": match.group(2)})
        offset = match.end()
    if offset < len(text):
        trailing = text[offset:].strip()
        if trailing:
            if blocks and blocks[-1].get("type") == "link" and all(character in ".,;:!?)]}" for character in trailing):
                blocks[-1]["label"] += trailing
            else:
                blocks.append({"type": "paragraph", "text": trailing})
    if not blocks:
        blocks.append({"type": "paragraph", "text": text.strip()})
    return blocks


def normalize_authoring_input(
    text: str,
    *,
    format: str,
    title: str | None = None,
) -> OfficeAuthoringSpec:
    """Normalize plain Markdown or CSV into the same strict authoring schema.

    This convenience function is deterministic and performs no external lookup.
    CSV numeric-looking fields become numbers, empty fields become ``None``,
    and text beginning with spreadsheet formula characters stays literal text.
    """

    if not isinstance(text, str):
        raise OfficeAuthoringError("authoring input must be text")
    if len(text) > 500_000:
        raise OfficeAuthoringError("authoring input is too large")
    normalized_format = format.lower().lstrip(".")
    if normalized_format not in {"docx", "xlsx", "pptx", "pdf", "csv"}:
        raise OfficeAuthoringError("format must be docx, xlsx, pptx, pdf, or csv")
    looks_like_markdown = any(line.lstrip().startswith(("#", "|")) for line in text.splitlines())
    if normalized_format == "csv" or (normalized_format == "xlsx" and "," in text and not looks_like_markdown):
        table = _csv_table(text)
        if normalized_format == "csv":
            return OfficeAuthoringSpec.model_validate(
                {"format": "csv", "title": title or "Data", "blocks": [table]}
            )
        return OfficeAuthoringSpec.model_validate(
            {
                "format": "xlsx",
                "title": title or "Data",
                "sheets": [
                    {
                        "name": "Data",
                        "columns": table["columns"],
                        "rows": table["rows"],
                        "sum_columns": table["sum_columns"],
                    }
                ],
            }
        )

    lines = text.splitlines()
    blocks: list[dict[str, object]] = []
    inferred_title = title
    index = 0
    in_code = False
    while index < len(lines):
        raw = lines[index]
        line = raw.strip()
        if not line:
            index += 1
            continue
        if line.startswith("```"):
            in_code = not in_code
            index += 1
            continue
        if not in_code:
            table_result = _markdown_table(lines[index:])
            if table_result:
                table, consumed = table_result
                blocks.append(table)
                index += consumed
                continue
            heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
            if heading:
                level = len(heading.group(1))
                heading_text = heading.group(2).strip()
                if inferred_title is None and level == 1:
                    inferred_title = heading_text
                else:
                    blocks.append({"type": "heading", "text": heading_text, "level": min(level, 6)})
                index += 1
                continue
        paragraph = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", line)
        blocks.extend(_split_inline_links(paragraph))
        index += 1

    output_title = inferred_title or "Untitled document"
    if normalized_format == "xlsx":
        first_table_index = next((i for i, item in enumerate(blocks) if item.get("type") == "table"), None)
        if first_table_index is not None:
            table = blocks.pop(first_table_index)
            sheet = {
                "name": "Data",
                "columns": table["columns"],
                "rows": table["rows"],
                "sum_columns": table.get("sum_columns", []),
            }
            return OfficeAuthoringSpec.model_validate(
                {"format": "xlsx", "title": output_title, "blocks": blocks, "sheets": [sheet]}
            )
    if normalized_format == "pptx":
        slides: list[dict[str, object]] = []
        current: dict[str, object] | None = None
        for block in blocks:
            if block.get("type") == "heading" and int(block.get("level", 2)) <= 2:
                if current is not None:
                    slides.append(current)
                current = {"title": str(block["text"]), "blocks": []}
            else:
                if current is None:
                    current = {"title": output_title, "blocks": []}
                current["blocks"].append(block)
        if current is not None:
            slides.append(current)
        return OfficeAuthoringSpec.model_validate(
            {"format": "pptx", "title": output_title, "slides": slides or [{"title": output_title, "blocks": []}]}
        )
    return OfficeAuthoringSpec.model_validate(
        {"format": normalized_format, "title": output_title, "blocks": blocks}
    )


def _safe_filename(title: str, suffix: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "", title).strip(" .")
    cleaned = re.sub(r"\s+", "_", cleaned)[:80] or "document"
    return cleaned + suffix


def _blocks_from_sheet(sheet: SheetSpec) -> list[AuthoringBlock]:
    result: list[AuthoringBlock] = [
        TableBlock(type="table", title=sheet.name, columns=sheet.columns, rows=sheet.rows, sum_columns=sheet.sum_columns)
    ]
    if sheet.chart:
        result.append(sheet.chart)
    return result


def _all_document_blocks(spec: OfficeAuthoringSpec) -> list[AuthoringBlock]:
    blocks: list[AuthoringBlock] = list(spec.blocks)
    if spec.format == "xlsx" and not spec.sheets:
        table = next((block for block in spec.blocks if isinstance(block, TableBlock)), None)
        if table:
            return list(spec.blocks)
    return blocks


def _safe_cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return str(value)


def _numeric_total(table: TableBlock | SheetSpec, column: str) -> int | float:
    column_index = table.columns.index(column)
    values = [row[column_index] for row in table.rows if row[column_index] is not None]
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values):
        raise OfficeAuthoringError(f"sum column {column!r} contains a non-numeric value")
    total = math.fsum(float(value) for value in values)
    if not math.isfinite(total):
        raise OfficeAuthoringError("sum total is not finite")
    if all(isinstance(value, int) for value in values):
        return int(total)
    return total


def _table_rows_with_total(table: TableBlock | SheetSpec) -> list[list[object]]:
    rows = [list(row) for row in table.rows]
    if not table.sum_columns:
        return rows
    total_row: list[object] = [None] * len(table.columns)
    label_index = next((i for i, name in enumerate(table.columns) if name not in table.sum_columns), None)
    if label_index is not None:
        total_row[label_index] = "Total"
    for column in table.sum_columns:
        total_row[table.columns.index(column)] = _numeric_total(table, column)
    return [*rows, total_row]


def _add_docx_hyperlink(paragraph, label: str, url: str) -> None:
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    relationship_id = paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), relationship_id)
    run = OxmlElement("w:r")
    run_properties = OxmlElement("w:rPr")
    style = OxmlElement("w:rStyle")
    style.set(qn("w:val"), "Hyperlink")
    run_properties.append(style)
    run.append(run_properties)
    text_element = OxmlElement("w:t")
    text_element.text = label
    run.append(text_element)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _render_docx(spec: OfficeAuthoringSpec) -> bytes:
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover - isolated parser image installs it
        raise OfficeAuthoringError("DOCX authoring requires python-docx") from exc
    document = Document()
    document.core_properties.title = spec.title
    document.add_heading(spec.title, level=0)
    for block in spec.blocks:
        if isinstance(block, HeadingBlock):
            document.add_heading(block.text, level=min(block.level, 9))
        elif isinstance(block, ParagraphBlock):
            document.add_paragraph(block.text)
        elif isinstance(block, LinkBlock):
            paragraph = document.add_paragraph()
            _add_docx_hyperlink(paragraph, block.label, block.url)
        elif isinstance(block, TableBlock):
            if block.title:
                document.add_heading(block.title, level=2)
            table = document.add_table(rows=1, cols=len(block.columns))
            table.style = "Table Grid"
            for index, heading in enumerate(block.columns):
                table.rows[0].cells[index].text = heading
            for row in _table_rows_with_total(block):
                cells = table.add_row().cells
                for index, value in enumerate(row):
                    cells[index].text = _safe_cell_text(value)
        elif isinstance(block, ChartBlock):
            document.add_heading(block.title, level=2)
            data_table = document.add_table(rows=1, cols=len(block.series) + 1)
            data_table.style = "Table Grid"
            data_table.cell(0, 0).text = "Category"
            for index, series in enumerate(block.series, start=1):
                data_table.cell(0, index).text = series.name
            for row_index, category in enumerate(block.categories):
                row_cells = data_table.add_row().cells
                row_cells[0].text = category
                for series_index, series in enumerate(block.series, start=1):
                    row_cells[series_index].text = str(series.values[row_index])
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def _add_excel_chart(ws, chart_spec: ChartBlock, anchor: str, start_row: int, start_col: int) -> int:
    from openpyxl.chart import BarChart, LineChart, Reference

    ws.cell(start_row, start_col, f"Chart data: {chart_spec.title}")
    ws.cell(start_row + 1, start_col, "Category")
    for series_index, series in enumerate(chart_spec.series, start=1):
        ws.cell(start_row + 1, start_col + series_index, series.name)
    for category_index, category in enumerate(chart_spec.categories, start=2):
        ws.cell(start_row + category_index, start_col, category)
        for series_index, series in enumerate(chart_spec.series, start=1):
            ws.cell(start_row + category_index, start_col + series_index, series.values[category_index - 2])
    chart = BarChart() if chart_spec.chart_type == "bar" else LineChart()
    chart.type = "col" if chart_spec.chart_type == "bar" else "line"
    chart.title = chart_spec.title
    chart.style = 10
    data = Reference(
        ws,
        min_col=start_col + 1,
        min_row=start_row + 1,
        max_col=start_col + len(chart_spec.series),
        max_row=start_row + len(chart_spec.categories) + 1,
    )
    categories = Reference(ws, min_col=start_col, min_row=start_row + 2, max_row=start_row + len(chart_spec.categories) + 1)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(categories)
    ws.add_chart(chart, anchor)
    return start_row + len(chart_spec.categories) + 4


def _write_sheet(ws, sheet: SheetSpec, charts: list[ChartBlock] | None = None) -> int:
    from openpyxl.styles import Font, PatternFill

    ws.append(sheet.columns)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="315A83")
    for row in sheet.rows:
        ws.append(list(row))
        for cell, value in zip(ws[ws.max_row], row):
            if isinstance(value, str) and value.startswith("="):
                # Keep user-provided text inert instead of turning it into a formula.
                cell.data_type = "s"
    total_row = None
    if sheet.sum_columns:
        total_row = len(sheet.rows) + 2
        label_index = next((index for index, name in enumerate(sheet.columns) if name not in sheet.sum_columns), None)
        if label_index is not None:
            ws.cell(total_row, label_index + 1, "Total")
        for name in sheet.sum_columns:
            column_index = sheet.columns.index(name) + 1
            from openpyxl.utils import get_column_letter

            letter = get_column_letter(column_index)
            last_row = max(2, len(sheet.rows) + 1)
            ws.cell(total_row, column_index, f"=SUM({letter}2:{letter}{last_row})")
        for cell in ws[total_row]:
            cell.font = Font(bold=True)
    for index, heading in enumerate(sheet.columns, start=1):
        max_width = min(40, max(10, len(heading) + 2))
        for row in sheet.rows[:100]:
            if index - 1 < len(row):
                max_width = min(40, max(max_width, len(_safe_cell_text(row[index - 1])) + 2))
        ws.column_dimensions[chr(64 + index) if index <= 26 else f"{chr(64 + (index - 1) // 26)}{chr(65 + (index - 1) % 26)}"].width = max_width
    chart_specs = ([sheet.chart] if sheet.chart else []) + list(charts or [])
    start_row = (total_row or (len(sheet.rows) + 1)) + 3
    for chart_index, chart_spec in enumerate(chart_specs):
        anchor_row = 2 + chart_index * 18
        start_row = _add_excel_chart(ws, chart_spec, f"H{anchor_row}", start_row, 1)
    return len(chart_specs)


def _render_xlsx(spec: OfficeAuthoringSpec) -> tuple[bytes, int, int]:
    try:
        from openpyxl import Workbook, load_workbook
    except ImportError as exc:  # pragma: no cover - isolated parser image installs it
        raise OfficeAuthoringError("XLSX authoring requires openpyxl") from exc
    workbook = Workbook()
    workbook.remove(workbook.active)
    sheet_specs = list(spec.sheets)
    used_names = {sheet.name.casefold() for sheet in sheet_specs}
    tables = (block for block in spec.blocks if isinstance(block, TableBlock))
    for table_index, table in enumerate(tables, start=1):
        base_name = re.sub(r"[\[\]:*?/\\]", "", table.title or f"Table {table_index}").strip(" '") or f"Table {table_index}"
        candidate = base_name[:31]
        suffix = 2
        while candidate.casefold() in used_names:
            ending = f" {suffix}"
            candidate = base_name[: 31 - len(ending)] + ending
            suffix += 1
        used_names.add(candidate.casefold())
        sheet_specs.append(
            SheetSpec(name=candidate, columns=table.columns, rows=table.rows, sum_columns=table.sum_columns)
        )
    if not sheet_specs:
        raise OfficeAuthoringError("XLSX output requires a table or sheet")
    global_charts = [block for block in spec.blocks if isinstance(block, ChartBlock)]
    expected_formulas = 0
    expected_charts = 0
    for sheet_index, sheet_spec in enumerate(sheet_specs):
        worksheet = workbook.create_sheet(sheet_spec.name)
        charts = global_charts if sheet_index == 0 else []
        expected_charts += _write_sheet(worksheet, sheet_spec, charts)
        expected_formulas += len(sheet_spec.sum_columns)
    links = [block for block in spec.blocks if isinstance(block, LinkBlock)]
    if links:
        references_name = "Sources"
        suffix = 2
        while references_name.casefold() in used_names:
            references_name = f"Sources {suffix}"
            suffix += 1
        used_names.add(references_name.casefold())
        worksheet = workbook.create_sheet(references_name)
        worksheet.append(["Source", "URL"])
        for link in links:
            worksheet.append([link.label, link.url])
            worksheet.cell(worksheet.max_row, 2).hyperlink = link.url
    else:
        references_name = None
    notes_blocks = [block for block in spec.blocks if isinstance(block, (HeadingBlock, ParagraphBlock))]
    if notes_blocks:
        notes_name = "Notes"
        suffix = 2
        while notes_name.casefold() in used_names:
            notes_name = f"Notes {suffix}"
            suffix += 1
        used_names.add(notes_name.casefold())
        worksheet = workbook.create_sheet(notes_name)
        worksheet.append([spec.title])
        for block in notes_blocks:
            worksheet.append([block.text])
    else:
        notes_name = None
    workbook.properties.title = spec.title
    stream = io.BytesIO()
    workbook.save(stream)
    data = stream.getvalue()
    check = load_workbook(io.BytesIO(data), read_only=False, data_only=False, keep_links=False)
    found_formulas = sum(
        1
        for worksheet in check.worksheets
        for row in worksheet.iter_rows()
        for cell in row
        if cell.data_type == "f"
    )
    found_charts = sum(len(getattr(worksheet, "_charts", ())) for worksheet in check.worksheets)
    expected_sheet_names = [sheet.name for sheet in sheet_specs]
    if references_name:
        expected_sheet_names.append(references_name)
    if notes_name:
        expected_sheet_names.append(notes_name)
    if check.sheetnames != expected_sheet_names or found_formulas != expected_formulas or found_charts != expected_charts:
        raise OfficeAuthoringError("XLSX failed its structural reopen check")
    check.close()
    return data, expected_formulas, expected_charts


def _csv_safe(value: object) -> tuple[str, bool]:
    text = _safe_cell_text(value)
    stripped = text.lstrip()
    if isinstance(value, str) and stripped[:1] in {"=", "+", "-", "@"}:
        return "'" + text, True
    return text, False


def _render_csv(spec: OfficeAuthoringSpec) -> tuple[bytes, tuple[str, ...]]:
    table = next((block for block in spec.blocks if isinstance(block, TableBlock)), None)
    if table is None:
        raise OfficeAuthoringError("CSV output requires one table")
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(table.columns)
    expected_rows: list[list[str]] = [list(table.columns)]
    injection_protected = False
    for row in table.rows:
        safe_row: list[str] = []
        for value in row:
            safe_value, changed = _csv_safe(value)
            safe_row.append(safe_value)
            injection_protected = injection_protected or changed
        writer.writerow(safe_row)
        expected_rows.append(safe_row)
    warnings: list[str] = []
    if table.sum_columns:
        total_row: list[object] = [None] * len(table.columns)
        label_index = next((index for index, name in enumerate(table.columns) if name not in table.sum_columns), None)
        if label_index is not None:
            total_row[label_index] = "Total (computed; CSV has no formulas)"
        for column in table.sum_columns:
            total_row[table.columns.index(column)] = _numeric_total(table, column)
        encoded_total = [_csv_safe(value)[0] for value in total_row]
        writer.writerow(encoded_total)
        expected_rows.append(encoded_total)
        warnings.append("CSV has no formulas. It stores totals as computed values.")
    if injection_protected:
        warnings.append("Text that could be interpreted as a spreadsheet formula was prefixed with an apostrophe.")
    data = output.getvalue().encode("utf-8")
    reopened = list(csv.reader(io.StringIO(data.decode("utf-8"), newline=""), strict=True))
    if reopened != expected_rows:
        raise OfficeAuthoringError("CSV failed its structural reopen check")
    return data, tuple(warnings)


def _pptx_add_text(slide, text: str, left, top, width, height, *, bold: bool = False, size: int = 18, hyperlink: str | None = None) -> None:
    from pptx.util import Pt

    shape = slide.shapes.add_textbox(left, top, width, height)
    paragraph = shape.text_frame.paragraphs[0]
    run = paragraph.add_run()
    run.text = text
    run.font.bold = bold
    run.font.size = Pt(size)
    if hyperlink:
        run.hyperlink.address = hyperlink


def _render_pptx(spec: OfficeAuthoringSpec) -> tuple[bytes, int]:
    try:
        from pptx import Presentation
        from pptx.chart.data import CategoryChartData
        from pptx.enum.chart import XL_CHART_TYPE
        from pptx.util import Inches
    except ImportError as exc:  # pragma: no cover - isolated parser image installs it
        raise OfficeAuthoringError("PPTX authoring requires python-pptx") from exc
    presentation = Presentation()
    presentation.slide_width = Inches(13.333)
    presentation.slide_height = Inches(7.5)
    slides = list(spec.slides)
    if not slides:
        slides = [SlideSpec(title=spec.title, blocks=spec.blocks)]
    expected_charts = 0
    for slide_spec in slides:
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        _pptx_add_text(slide, slide_spec.title, Inches(0.6), Inches(0.35), Inches(12.1), Inches(0.7), bold=True, size=28)
        y = Inches(1.25)
        for block in slide_spec.blocks:
            if isinstance(block, HeadingBlock):
                _pptx_add_text(slide, block.text, Inches(0.7), y, Inches(6.1), Inches(0.55), bold=True, size=20)
                y += Inches(0.62)
            elif isinstance(block, ParagraphBlock):
                height = Inches(min(1.15, max(0.45, 0.35 + len(block.text) / 240)))
                _pptx_add_text(slide, block.text, Inches(0.75), y, Inches(5.7), height, size=15)
                y += height + Inches(0.1)
            elif isinstance(block, LinkBlock):
                _pptx_add_text(slide, block.label, Inches(0.75), y, Inches(5.7), Inches(0.4), size=15, hyperlink=block.url)
                y += Inches(0.45)
            elif isinstance(block, TableBlock):
                row_values = _table_rows_with_total(block)
                row_count = len(row_values) + 1
                height = Inches(min(3.2, max(0.55, 0.34 * row_count)))
                graphic = slide.shapes.add_table(row_count, len(block.columns), Inches(0.7), y, Inches(12.0), height)
                table = graphic.table
                for column_index, heading in enumerate(block.columns):
                    table.cell(0, column_index).text = heading
                for row_index, row in enumerate(row_values, start=1):
                    for column_index, value in enumerate(row):
                        table.cell(row_index, column_index).text = _safe_cell_text(value)
                y += height + Inches(0.12)
            elif isinstance(block, ChartBlock):
                chart_data = CategoryChartData()
                chart_data.categories = block.categories
                for series in block.series:
                    chart_data.add_series(series.name, series.values)
                chart_kind = XL_CHART_TYPE.COLUMN_CLUSTERED if block.chart_type == "bar" else XL_CHART_TYPE.LINE_MARKERS
                slide.shapes.add_chart(chart_kind, Inches(6.5), Inches(1.25), Inches(6.1), Inches(5.4), chart_data)
                chart_shape = slide.shapes[-1]
                chart_shape.chart.has_title = True
                chart_shape.chart.chart_title.text_frame.text = block.title
                chart_shape.chart.has_legend = len(block.series) > 1
                expected_charts += 1
    stream = io.BytesIO()
    presentation.save(stream)
    data = stream.getvalue()
    reopened = Presentation(io.BytesIO(data))
    actual_charts = sum(1 for slide in reopened.slides for shape in slide.shapes if getattr(shape, "has_chart", False))
    if len(reopened.slides) != len(slides) or actual_charts != expected_charts:
        raise OfficeAuthoringError("PPTX failed its structural reopen check")
    return data, expected_charts


def _pdf_flowables(spec: OfficeAuthoringSpec, font_name: str):
    from reportlab.graphics import renderPDF
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    from reportlab.graphics.charts.linecharts import HorizontalLineChart
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Flowable, Paragraph, Table, TableStyle

    body = ParagraphStyle("GCBody", fontName=font_name, fontSize=10, leading=14, spaceAfter=8)
    heading = ParagraphStyle("GCHeading", fontName=font_name, fontSize=17, leading=21, spaceBefore=8, spaceAfter=8)
    title = ParagraphStyle("GCTitle", fontName=font_name, fontSize=22, leading=26, spaceAfter=14)

    class DrawingFlowable(Flowable):
        def __init__(self, drawing: Drawing) -> None:
            super().__init__()
            self.drawing = drawing
            self.width = drawing.width
            self.height = drawing.height

        def draw(self) -> None:
            renderPDF.draw(self.drawing, self.canv, 0, 0)

    def chart_flowable(chart: ChartBlock):
        drawing = Drawing(500, 210)
        data = [tuple(series.values) for series in chart.series]
        if chart.chart_type == "bar":
            graph = VerticalBarChart()
            graph.x = 55
            graph.y = 45
            graph.width = 410
            graph.height = 145
            graph.data = data
            graph.categoryAxis.categoryNames = chart.categories
            graph.categoryAxis.labels.fontName = font_name
            graph.categoryAxis.labels.fontSize = 8
            graph.valueAxis.valueMin = min(0, min(value for series in data for value in series))
            graph.valueAxis.valueMax = max(1, max(value for series in data for value in series))
            graph.valueAxis.valueStep = max(1, (graph.valueAxis.valueMax - graph.valueAxis.valueMin) / 4)
            graph.groupSpacing = 6
            drawing.add(graph)
        else:
            graph = HorizontalLineChart()
            graph.x = 55
            graph.y = 45
            graph.width = 410
            graph.height = 145
            graph.data = data
            graph.joinedLines = 1
            graph.categoryAxis.categoryNames = chart.categories
            graph.categoryAxis.labels.fontName = font_name
            graph.categoryAxis.labels.fontSize = 8
            graph.valueAxis.valueMin = min(0, min(value for series in data for value in series))
            graph.valueAxis.valueMax = max(1, max(value for series in data for value in series))
            graph.valueAxis.valueStep = max(1, (graph.valueAxis.valueMax - graph.valueAxis.valueMin) / 4)
            for line in graph.lines:
                line.strokeColor = colors.HexColor("#315A83")
                line.strokeWidth = 1.7
            drawing.add(graph)
        return DrawingFlowable(drawing)

    story: list[object] = [Paragraph(escape(spec.title), title)]
    blocks = list(spec.blocks)
    for block in blocks:
        if isinstance(block, HeadingBlock):
            story.append(Paragraph(escape(block.text), heading))
        elif isinstance(block, ParagraphBlock):
            story.append(Paragraph(escape(block.text).replace("\n", "<br/>"), body))
        elif isinstance(block, LinkBlock):
            label = escape(block.label)
            url = escape(block.url, {"\"": "&quot;"})
            story.append(Paragraph(f'<link href="{url}" color="#1B5E9B">{label}</link>', body))
        elif isinstance(block, TableBlock):
            if block.title:
                story.append(Paragraph(escape(block.title), heading))
            cells = [[Paragraph(escape(item), body) for item in block.columns]]
            cells.extend([[Paragraph(escape(_safe_cell_text(value)), body) for value in row] for row in _table_rows_with_total(block)])
            table = Table(cells, repeatRows=1, hAlign="LEFT")
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#315A83")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                        ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#A8B4C0")),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 5),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ]
                )
            )
            story.append(table)
            story.append(Paragraph(" ", body))
        elif isinstance(block, ChartBlock):
            story.append(Paragraph(escape(block.title), heading))
            story.append(chart_flowable(block))
            story.append(Paragraph("Series: " + escape(", ".join(series.name for series in block.series)), body))
    return story, Paragraph


def _reopen_pdf(data: bytes, title: str) -> str:
    """Read the finished bytes from either renderer, including wrapped titles."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if not reader.pages:
            raise OfficeAuthoringError("PDF has no pages after reopening")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except OfficeAuthoringError:
        raise
    except Exception as exc:
        raise OfficeAuthoringError("PDF failed its structural reopen check") from exc
    # Line wrapping can break even a single long word. Compare the printed
    # title characters in sequence without changing any of the returned text.
    title_chars = "".join(title.split())
    printed = (char for char in text if not char.isspace())
    if not title_chars or any(next(printed, None) != char for char in title_chars):
        raise OfficeAuthoringError("PDF title did not survive reopening")
    return text


def _render_pdf(spec: OfficeAuthoringSpec, pdf_font_dir: str | None) -> tuple[bytes, tuple[str, ...]]:
    try:
        from reportlab.lib.pagesizes import letter
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import SimpleDocTemplate
    except ImportError:
        plain_text = _fallback_pdf_text(spec)
        if any(ord(character) > 126 for character in plain_text):
            raise OfficeAuthoringError("Unicode PDF output requires ReportLab and a Unicode TTF font")
        data = _minimal_pdf(plain_text)
        _reopen_pdf(data, spec.title)
        warnings = (
            "ReportLab is unavailable: PDF contains wrapped plain text only; table styling, clickable links, and vector charts are omitted.",
        )
        return data, warnings

    font_dir = Path(pdf_font_dir) if pdf_font_dir else Path("/usr/share/fonts/truetype/dejavu")
    regular = font_dir / "DejaVuSans.ttf"
    bold = font_dir / "DejaVuSans-Bold.ttf"
    warnings: list[str] = []
    font_name = "Helvetica"
    if regular.is_file():
        try:
            # ReportLab keeps the first TrueType face registered under a name
            # for the life of the process. Reuse a family only for the same
            # configured fonts, independent of the document or directory name.
            has_bold = bold.is_file()
            family = hashlib.sha256()
            for path in ((regular, bold) if has_bold else (regular,)):
                with path.open("rb") as font:
                    family.update(hashlib.file_digest(font, "sha256").digest())
            font_name = "GeneralChatDejaVu" + family.hexdigest()[:24]
            pdfmetrics.registerFont(TTFont(font_name, str(regular)))
            bold_name = font_name
            if has_bold:
                bold_name = font_name + "Bold"
                pdfmetrics.registerFont(TTFont(bold_name, str(bold)))
            pdfmetrics.registerFontFamily(font_name, normal=font_name, bold=bold_name, italic=font_name, boldItalic=bold_name)
        except Exception as exc:
            raise OfficeAuthoringError("could not register the configured Unicode PDF font") from exc
    else:
        plain_text = _fallback_pdf_text(spec)
        if any(ord(character) > 126 for character in plain_text):
            raise OfficeAuthoringError("Unicode PDF output requires DejaVuSans.ttf in the configured font directory")
        font_name = "Helvetica"
        warnings.append("No Unicode TTF was configured; PDF text uses a basic built-in font.")

    stream = io.BytesIO()
    document = SimpleDocTemplate(
        stream,
        pagesize=letter,
        rightMargin=48,
        leftMargin=48,
        topMargin=48,
        bottomMargin=48,
        title=spec.title,
        author="General Chat",
    )
    story, _paragraph_type = _pdf_flowables(spec, font_name)
    try:
        document.build(story)
    except Exception as exc:
        raise OfficeAuthoringError("PDF rendering failed; verify text, chart, and font limits") from exc
    data = stream.getvalue()
    reopened_text = _reopen_pdf(data, spec.title)
    required = {
        char for char in _fallback_pdf_text(spec, include_urls=False)
        if ord(char) > 127 and not char.isspace()
    }
    if not required.issubset(reopened_text):
        raise OfficeAuthoringError("PDF font could not represent one or more Unicode characters")
    return data, tuple(warnings)


def _fallback_pdf_text(spec: OfficeAuthoringSpec, *, include_urls: bool = True) -> str:
    lines = [spec.title]
    for block in spec.blocks:
        if isinstance(block, HeadingBlock):
            lines.extend(["", block.text])
        elif isinstance(block, ParagraphBlock):
            lines.extend(block.text.splitlines())
        elif isinstance(block, LinkBlock):
            lines.append(f"{block.label}: {block.url}" if include_urls else block.label)
        elif isinstance(block, TableBlock):
            if block.title:
                lines.append(block.title)
            lines.append(" | ".join(block.columns))
            lines.extend(" | ".join(_safe_cell_text(value) for value in row) for row in _table_rows_with_total(block))
        elif isinstance(block, ChartBlock):
            lines.append(block.title)
            for category_index, category in enumerate(block.categories):
                values = ", ".join(f"{series.name}: {series.values[category_index]}" for series in block.series)
                lines.append(f"{category}: {values}")
    return "\n".join(lines)


def _minimal_pdf(text: str) -> bytes:
    wrapped: list[str] = []
    for raw_line in text.splitlines():
        wrapped.extend(textwrap.wrap(raw_line, width=92, replace_whitespace=True, drop_whitespace=True) or [""])
    if not wrapped:
        wrapped = [""]
    pages = [wrapped[index : index + 48] for index in range(0, len(wrapped), 48)]
    objects: list[bytes] = []
    page_ids = [4 + index * 2 for index in range(len(pages))]
    content_ids = [page_id + 1 for page_id in page_ids]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode("ascii"))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for page_id, content_id, page_lines in zip(page_ids, content_ids, pages):
        commands = ["BT", "/F1 10 Tf", "42 750 Td", "14 TL"]
        for line in page_lines:
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            commands.append(f"({escaped}) Tj")
            commands.append("T*")
        commands.append("ET")
        content = "\n".join(commands).encode("ascii")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        objects.append(f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream")
    output = bytearray(b"%PDF-1.4\n%\xE2\xE3\xCF\xD3\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode("ascii"))
        output.extend(obj)
        output.extend(b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(output)


def _validate_spec_budget(spec: OfficeAuthoringSpec) -> None:
    encoded = json.dumps(spec.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > _MAX_SPEC_BYTES:
        raise OfficeAuthoringError("authoring specification exceeds the 4 MiB limit")


def author_office(spec: OfficeAuthoringSpec, *, pdf_font_dir: str | None = None) -> OfficeArtifact:
    """Create a local DOCX, XLSX, CSV, PPTX, or PDF and reopen it for checks.

    Formula totals are generated only as simple XLSX ``SUM`` formulas. They
    are not evaluated by this function. CSV/DOCX/PPTX/PDF total rows, when
    requested, are deterministic values and are labelled accordingly.
    """

    if not isinstance(spec, OfficeAuthoringSpec):
        raise TypeError("spec must be an OfficeAuthoringSpec; call model_validate first")
    _validate_spec_budget(spec)
    warnings: tuple[str, ...] = ()
    formula_count = 0
    if spec.format == "docx":
        data = _render_docx(spec)
        docx_warnings: list[str] = []
        if any(isinstance(block, ChartBlock) for block in spec.blocks):
            docx_warnings.append("DOCX charts are represented as editable data tables.")
        if any(isinstance(block, TableBlock) and block.sum_columns for block in spec.blocks):
            docx_warnings.append("DOCX totals are computed values; editable formula totals are available in XLSX.")
        try:
            from docx import Document

            reopened = Document(io.BytesIO(data))
            if reopened.core_properties.title != spec.title:
                raise OfficeAuthoringError("DOCX failed its structural reopen check")
            expected_tables = sum(isinstance(block, (TableBlock, ChartBlock)) for block in spec.blocks)
            if len(reopened.tables) != expected_tables:
                raise OfficeAuthoringError("DOCX table structure did not survive reopening")
        except OfficeAuthoringError:
            raise
        except Exception as exc:
            raise OfficeAuthoringError("DOCX failed its structural reopen check") from exc
        warnings = tuple(docx_warnings)
    elif spec.format == "xlsx":
        data, formula_count, chart_count = _render_xlsx(spec)
        if formula_count:
            warnings = ("Workbook totals are editable SUM formulas; formula results are calculated by the spreadsheet application.",)
    elif spec.format == "csv":
        data, warnings = _render_csv(spec)
    elif spec.format == "pptx":
        data, _chart_count = _render_pptx(spec)
    else:
        data, warnings = _render_pdf(spec, pdf_font_dir)
    if len(data) > _MAX_ARTIFACT_BYTES:
        raise OfficeAuthoringError("generated document exceeds the 32 MiB output limit")
    artifact = OfficeArtifact(
        filename=_safe_filename(spec.title, _FILENAME_SUFFIX[spec.format]),
        media_type=_MEDIA_TYPES[spec.format],
        data=data,
        format=spec.format,
        warnings=warnings,
    )
    return artifact
