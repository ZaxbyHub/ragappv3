"""Behavior tests for native, editable Office artifact generation."""

from __future__ import annotations

import csv
import io
import shutil
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from general_chat import office_authoring
from general_chat.office_authoring import author_office, normalize_authoring_input
from general_chat.office_extract import extract_office_document
from general_chat.office_models import OfficeAuthoringError, OfficeAuthoringSpec


def test_markdown_normalizer_builds_headings_tables_and_links_without_lookup() -> None:
    spec = normalize_authoring_input(
        "# Brief\n\n## Key figures\n\n| Item | Cost |\n| --- | ---: |\n| Travel | 12 |\n\nSee [source](https://example.com/data).",
        format="docx",
    )

    assert spec.title == "Brief"
    assert spec.format == "docx"
    assert [block.type for block in spec.blocks] == ["heading", "table", "paragraph", "link"]
    table = spec.blocks[1]
    assert table.type == "table"
    assert table.rows == [["Travel", 12]]
    link = spec.blocks[-1]
    assert link.type == "link"
    assert link.url == "https://example.com/data"


def test_strict_json_model_rejects_extra_fields_mismatched_rows_and_unsafe_links() -> None:
    with pytest.raises(ValidationError):
        OfficeAuthoringSpec.model_validate(
            {"format": "docx", "title": "Brief", "unexpected": True}
        )
    with pytest.raises(ValidationError):
        OfficeAuthoringSpec.model_validate(
            {
                "format": "xlsx",
                "title": "Budget",
                "sheets": [{"name": "Budget", "columns": ["Item", "Cost"], "rows": [["Travel"]]}],
            }
        )
    with pytest.raises(ValidationError):
        OfficeAuthoringSpec.model_validate(
            {"format": "docx", "title": "Brief", "blocks": [{"type": "link", "label": "bad", "url": "javascript:alert(1)"}]}
        )


def test_csv_authoring_reopens_and_protects_formula_like_text() -> None:
    spec = OfficeAuthoringSpec.model_validate(
        {
            "format": "csv",
            "title": "Export",
            "blocks": [
                {
                    "type": "table",
                    "columns": ["=Header", "Value"],
                    "rows": [["=1+1", 0], ["Travel", 12]],
                    "sum_columns": ["Value"],
                }
            ],
        }
    )

    artifact = author_office(spec)
    rows = list(csv.reader(io.StringIO(artifact.data.decode("utf-8"), newline="")))
    assert artifact.filename == "Export.csv"
    assert rows[:3] == [["'=Header", "Value"], ["'=1+1", "0"], ["Travel", "12"]]
    assert rows[3] == ["Total (computed; CSV has no formulas)", "12"]
    assert any("apostrophe" in warning for warning in artifact.warnings)
    assert any("no formulas" in warning for warning in artifact.warnings)

    headers_only = OfficeAuthoringSpec.model_validate({
        "format": "csv", "title": "Headings",
        "blocks": [{"type": "table", "columns": ["  +Notes", "@Name", "Plain"], "rows": [["A", "B", -1]]}],
    })
    protected = author_office(headers_only)
    rows = list(csv.reader(io.StringIO(protected.data.decode("utf-8"), newline="")))
    assert rows == [["'  +Notes", "'@Name", "Plain"], ["A", "B", "-1"]]
    assert any("apostrophe" in warning for warning in protected.warnings)


def test_xlsx_authoring_keeps_editable_sum_formula_and_chart_data() -> None:
    openpyxl = pytest.importorskip("openpyxl")
    spec = OfficeAuthoringSpec.model_validate(
        {
            "format": "xlsx",
            "title": "Budget",
            "sheets": [
                {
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
                }
            ],
        }
    )

    artifact = author_office(spec)
    reopened = openpyxl.load_workbook(io.BytesIO(artifact.data), data_only=False, keep_links=False)
    sheet = reopened["Budget"]
    assert sheet["B4"].value == "=SUM(B2:B3)"
    assert sheet["A2"].value == "Travel"
    assert sheet["B2"].value == 120
    assert len(sheet._charts) == 1
    assert any("spreadsheet application" in warning for warning in artifact.warnings)
    reopened.close()

    imported = extract_office_document(artifact.data, "budget.xlsx")
    cells = {cell.coordinate: cell for cell in imported.sheets[0].cells}
    assert cells["A2"].value == "Travel"
    assert cells["B2"].value == 120


def test_docx_authoring_reopens_with_heading_table_and_hyperlink() -> None:
    docx = pytest.importorskip("docx")
    spec = OfficeAuthoringSpec.model_validate(
        {
            "format": "docx",
            "title": "Brief",
            "blocks": [
                {"type": "heading", "text": "Summary", "level": 1},
                {"type": "paragraph", "text": "Unicode: caf\u00e9 ☃."},
                {"type": "link", "label": "Source", "url": "https://example.com/source"},
                {"type": "table", "columns": ["Item", "Cost"], "rows": [["Travel", 12]]},
            ],
        }
    )

    artifact = author_office(spec)
    reopened = docx.Document(io.BytesIO(artifact.data))
    assert reopened.core_properties.title == "Brief"
    assert any("Summary" in paragraph.text for paragraph in reopened.paragraphs)
    assert any("caf\u00e9 ☃" in paragraph.text for paragraph in reopened.paragraphs)
    assert len(reopened.tables) == 1
    assert reopened.tables[0].cell(1, 0).text == "Travel"

    imported = extract_office_document(artifact.data, "brief.docx")
    assert any("caf\u00e9 ☃" in (block.text or "") for block in imported.blocks)
    assert any(block.url == "https://example.com/source" for block in imported.blocks)


def test_pptx_authoring_keeps_native_chart_and_slide_editable() -> None:
    pptx = pytest.importorskip("pptx")
    spec = OfficeAuthoringSpec.model_validate(
        {
            "format": "pptx",
            "title": "Briefing",
            "slides": [
                {
                    "title": "Costs",
                    "blocks": [
                        {"type": "paragraph", "text": "Travel and meals"},
                        {
                            "type": "chart",
                            "title": "Costs by item",
                            "chart_type": "bar",
                            "categories": ["Travel", "Meals"],
                            "series": [{"name": "Cost", "values": [120, 40]}],
                        },
                    ],
                }
            ],
        }
    )

    artifact = author_office(spec)
    reopened = pptx.Presentation(io.BytesIO(artifact.data))
    assert len(reopened.slides) == 1
    assert any(shape.has_chart for shape in reopened.slides[0].shapes)
    assert any("Travel and meals" in shape.text for shape in reopened.slides[0].shapes if shape.has_text_frame)


def test_csv_normalizer_preserves_blank_and_zero_as_distinct_values() -> None:
    spec = normalize_authoring_input("Item,Value\nTravel,0\nMeals,\n", format="csv")
    table = spec.blocks[0]
    assert table.type == "table"
    assert table.rows == [["Travel", 0], ["Meals", None]]


def test_xlsx_normalizer_accepts_pasted_csv_as_an_editable_sheet() -> None:
    spec = normalize_authoring_input("Item,Cost\nTravel,120\nMeals,40\n", format="xlsx")

    assert spec.format == "xlsx"
    assert spec.sheets[0].columns == ["Item", "Cost"]
    assert spec.sheets[0].rows == [["Travel", 120], ["Meals", 40]]


@pytest.mark.parametrize("renderer", ["reportlab", "plain"])
def test_pdf_reopens_wrapped_title_without_system_fonts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renderer: str,
) -> None:
    from pypdf import PdfReader

    if renderer == "plain":
        monkeypatch.setitem(sys.modules, "reportlab.lib.pagesizes", None)
    title = "General Chat project decisions and follow-up notes " * 3 + "for review"
    spec = OfficeAuthoringSpec.model_validate({
        "format": "pdf", "title": title,
        "blocks": [{"type": "paragraph", "text": "Body (with parentheses) retained."}],
    })

    artifact = author_office(spec, pdf_font_dir=str(tmp_path))

    warning = "ReportLab is unavailable" if renderer == "plain" else "basic built-in font"
    assert any(warning in reason for reason in artifact.warnings)
    document = PdfReader(io.BytesIO(artifact.data))
    assert document.pages
    text = " ".join(" ".join(page.extract_text() for page in document.pages).split())
    assert text.startswith(title)
    assert "Body (with parentheses) retained." in text


def test_pdf_rejects_a_lost_title_even_if_repeated_in_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "reportlab.lib.pagesizes", None)
    damaged = office_authoring._minimal_pdf("Wrong heading\nBody mentions Expected heading.")
    monkeypatch.setattr(office_authoring, "_minimal_pdf", lambda _text: damaged)
    spec = OfficeAuthoringSpec.model_validate({
        "format": "pdf", "title": "Expected heading",
        "blocks": [{"type": "paragraph", "text": "Body mentions Expected heading."}],
    })

    with pytest.raises(OfficeAuthoringError, match="title"):
        author_office(spec)


def test_unicode_pdf_with_unicode_font_reopens_with_text(tmp_path: Path) -> None:
    reportlab = pytest.importorskip("reportlab")
    pytest.importorskip("pypdf")
    bundled = Path(reportlab.__file__).parent / "fonts"
    font_dir = Path("/usr/share/fonts/truetype/dejavu")
    symbols = "\u2603"
    if not (font_dir / "DejaVuSans.ttf").is_file():
        # Use the pinned ReportLab wheel's fonts on hosts without system fonts.
        # The author reads fixed filenames. Vera covers pi and infinity but has
        # no snowman glyph. The parser image also tests DejaVu and the snowman.
        font_dir = tmp_path
        shutil.copyfile(bundled / "Vera.ttf", font_dir / "DejaVuSans.ttf")
        shutil.copyfile(bundled / "VeraBd.ttf", font_dir / "DejaVuSans-Bold.ttf")
        symbols = "\u03c0 \u221e"
    spec = OfficeAuthoringSpec.model_validate(
        {
            "format": "pdf",
            "title": "Brief caf\u00e9",
            "blocks": [
                {"type": "paragraph", "text": f"Unicode text: caf\u00e9 and {symbols}. Wrapped across lines."},
                {
                    "type": "table",
                    "columns": ["Item", "Amount"],
                    "rows": [["Travel", 12]],
                    "sum_columns": ["Amount"],
                },
                {"type": "link", "label": "Source", "url": "https://example.com/source"},
            ],
        }
    )

    artifact = author_office(spec, pdf_font_dir=str(font_dir))
    from pypdf import PdfReader

    reopened = PdfReader(io.BytesIO(artifact.data))
    text = "\n".join(page.extract_text() or "" for page in reopened.pages)
    assert len(reopened.pages) >= 1
    assert "caf\u00e9" in text
    assert symbols in text

    # A later render in the same process must use the configured face, even
    # when an earlier face could also have represented the requested text.
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    shutil.copyfile(bundled / "VeraIt.ttf", alternate / "DejaVuSans.ttf")
    second = OfficeAuthoringSpec.model_validate({
        "format": "pdf", "title": "Second rendering",
        "blocks": [{"type": "paragraph", "text": "Another caf\u00e9."}],
    })
    data = author_office(second, pdf_font_dir=str(alternate)).data
    page = PdfReader(io.BytesIO(data)).pages[0]
    assert "Another caf\u00e9." in page.extract_text()
    fonts = page["/Resources"]["/Font"]
    assert any(
        str(font.get_object()["/BaseFont"]).endswith("BitstreamVeraSans-Oblique")
        for font in fonts.values()
    )
