"""Behavior tests for safe, bounded Office structure extraction."""

from __future__ import annotations

import io
import zipfile

import pytest

from general_chat.office_extract import extract_office_document
from general_chat.office_models import (
    OfficeDocumentLimitError,
    OfficeDocumentUnsafeError,
    OfficeLimits,
)


def _package(parts: dict[str, str | bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in parts.items():
            archive.writestr(name, value.encode("utf-8") if isinstance(value, str) else value)
    return stream.getvalue()


def _docx(*, active_part: bool = False, hyperlink: str = "https://example.com/source") -> bytes:
    parts: dict[str, str] = {
        "[Content_Types].xml": """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>""",
        "word/document.xml": """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Brief</w:t></w:r></w:p><w:p><w:r><w:t xml:space="preserve">Body text </w:t></w:r><w:hyperlink r:id="rId1"><w:r><w:t>source</w:t></w:r></w:hyperlink></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>Item</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Cost</w:t></w:r></w:p></w:tc></w:tr><w:tr><w:tc><w:p><w:r><w:t>Travel</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>12</w:t></w:r></w:p></w:tc></w:tr></w:tbl><w:sectPr/></w:body></w:document>""",
        "word/_rels/document.xml.rels": f"""<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="{hyperlink}" TargetMode="External"/></Relationships>""",
    }
    if active_part:
        parts["word/embeddings/oleObject1.bin"] = b"inert fixture"
    return _package(parts)


def _xlsx() -> bytes:
    return _package(
        {
            "[Content_Types].xml": """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/></Types>""",
            "xl/workbook.xml": """<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Budget" sheetId="1" r:id="rId1"/><sheet name="History" sheetId="2" state="hidden" r:id="rId2"/></sheets></workbook>""",
            "xl/_rels/workbook.xml.rels": """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/></Relationships>""",
            "xl/worksheets/sheet1.xml": """<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Item</t></is></c><c r="B1" t="inlineStr"><is><t>Cost</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>Travel</t></is></c><c r="B2"><v>0</v></c><c r="C2"/></row><row r="3"><c r="A3" t="inlineStr"><is><t>Travel</t></is></c><c r="B3"><f>SUM(B2:B2)</f><v>0</v></c></row></sheetData></worksheet>""",
            "xl/worksheets/sheet2.xml": """<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Period</t></is></c></row></sheetData></worksheet>""",
        }
    )


def _pptx() -> bytes:
    return _package(
        {
            "[Content_Types].xml": """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/></Types>""",
            "ppt/presentation.xml": """<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>""",
            "ppt/_rels/presentation.xml.rels": """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/></Relationships>""",
            "ppt/slides/slide1.xml": """<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:nvSpPr><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:txBody><a:p><a:r><a:t>Quarterly update</a:t></a:r></a:p></p:txBody></p:sp><p:sp><p:txBody><a:p><a:r><a:t>Sales improved.</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>""",
        }
    )


def test_docx_extracts_ordered_text_table_and_safe_hyperlink_with_locations() -> None:
    result = extract_office_document(_docx(), "brief.docx")

    assert result.format == "docx"
    assert [(block.kind, block.text) for block in result.blocks[:3]] == [
        ("heading", "Brief"),
        ("paragraph", "Body text source"),
        ("hyperlink", "source"),
    ]
    table = result.blocks[3]
    assert table.kind == "table"
    assert table.rows == [["Item", "Cost"], ["Travel", "12"]]
    assert table.source.part == "word/document.xml"
    assert table.source.table == 0
    assert result.blocks[2].url == "https://example.com/source"
    assert result.model_dump(mode="json")["filename"] == "brief.docx"


def _with_root_relationship(doc: bytes, relation: str, target: str, *, external: bool = False) -> bytes:
    stream = io.BytesIO(doc)
    mode = ' TargetMode="External"' if external else ""
    with zipfile.ZipFile(stream, "a") as package:
        package.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{relation}" Target="{target}"{mode}/>'
            '</Relationships>',
        )
        if not external:
            package.writestr(target, b"<metadata>Do not include this in the transcript</metadata>")
    return stream.getvalue()


@pytest.mark.parametrize(("kind", "target"), [
    ("core-properties", "docProps/core.xml"),
    ("thumbnail", "docProps/thumbnail.jpeg"),
])
def test_standard_root_metadata_preserves_only_the_document_body(kind: str, target: str) -> None:
    relation = f"http://schemas.openxmlformats.org/package/2006/relationships/metadata/{kind}"
    doc = _with_root_relationship(_docx(), relation, target)
    assert extract_office_document(doc, "brief.docx") == extract_office_document(_docx(), "brief.docx")


def test_root_metadata_does_not_authorize_external_or_embedded_packages() -> None:
    metadata = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"
    embedded = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/package"
    for document in (
        _with_root_relationship(_docx(), metadata, "https://example.com/properties", external=True),
        _with_root_relationship(_docx(), embedded, "docProps/other.xml"),
    ):
        with pytest.raises(OfficeDocumentUnsafeError):
            extract_office_document(document, "brief.docx")


def test_rejects_active_content_and_non_web_external_relationships() -> None:
    with pytest.raises(OfficeDocumentUnsafeError, match="active|embedded"):
        extract_office_document(_docx(active_part=True), "unsafe.docx")
    with pytest.raises(OfficeDocumentUnsafeError, match="external"):
        extract_office_document(_docx(hyperlink="file:///private/secret"), "bad-link.docx")


def test_xlsx_keeps_blank_zero_formula_cache_and_duplicate_rows_distinct() -> None:
    result = extract_office_document(_xlsx(), "budget.xlsx")

    assert [sheet.name for sheet in result.sheets] == ["Budget", "History"]
    assert result.sheets[1].state == "hidden"
    budget = result.sheets[0]
    by_address = {cell.coordinate: cell for cell in budget.cells}
    assert by_address["B2"].value == 0
    assert by_address["C2"].value is None
    assert by_address["B3"].formula == "=SUM(B2:B2)"
    assert by_address["B3"].cached_value == 0
    assert by_address["A2"].value == by_address["A3"].value == "Travel"


def test_pptx_preserves_slide_boundary_and_source_part() -> None:
    result = extract_office_document(_pptx(), "briefing.pptx")

    assert [(block.kind, block.text) for block in result.blocks] == [
        ("slide", "Slide 1"),
        ("heading", "Quarterly update"),
        ("paragraph", "Sales improved."),
    ]
    assert result.blocks[1].source.slide == 1


def test_input_limit_fails_before_parsing() -> None:
    with pytest.raises(OfficeDocumentLimitError, match="input byte limit"):
        extract_office_document(_docx(), "brief.docx", limits=OfficeLimits(max_input_bytes=100))


def test_macro_extension_is_not_accepted() -> None:
    with pytest.raises(ValueError, match="supported Office inputs"):
        extract_office_document(_docx(), "macro-enabled.docm")
