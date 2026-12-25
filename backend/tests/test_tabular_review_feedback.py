"""Regression checks for the tabular ingestion review findings."""

import pandas as pd
import pytest
from openpyxl import Workbook

from app.services.document_processor import (
    CSVColumnMismatchError,
    DocumentParseError,
    SpreadsheetParser,
)


def _parse_csv(tmp_path, data):
    source = tmp_path / "review.csv"
    source.write_bytes(data)
    return "\n".join(chunk["text"] for chunk in SpreadsheetParser().parse(str(source)))


def test_semicolon_csv_can_contain_commas_in_unquoted_header_and_prices(tmp_path):
    text = _parse_csv(tmp_path, b"Name;Price, EUR;Qty\nWidget;1,50;30\n")
    assert "Columns: Name | Price, EUR | Qty" in text
    assert "Name: Widget | Price, EUR: 1,50 | Qty: 30" in text


def test_single_column_prose_keeps_unquoted_semicolons(tmp_path):
    text = _parse_csv(
        tmp_path, b'Notes; comments\n"as-is; one; two"\nwas; plain; prose\n'
    )
    assert "Columns: Notes; comments" in text
    assert "Notes; comments: as-is; one; two" in text
    assert "Notes; comments: was; plain; prose" in text


@pytest.mark.parametrize(
    "data",
    [b"a;b;c\n1;2;3;4\n", b"Name;Price, EUR;Qty\nWidget;1,50;30;extra\n"],
)
def test_semicolon_surplus_in_first_row_is_reported(tmp_path, data):
    with pytest.raises(CSVColumnMismatchError):
        _parse_csv(tmp_path, data)


def test_single_column_prose_without_quoted_cells_keeps_semicolons(tmp_path):
    text = _parse_csv(tmp_path, b"Notes; comments\nwas; plain; prose\n")
    assert "Notes; comments: was; plain; prose" in text


def test_quoted_single_column_heading_keeps_compact_semicolon_prose(tmp_path):
    text = _parse_csv(tmp_path, b'"topic;subtitle;note"\nhello;world;again\n')
    assert "topic;subtitle;note: hello;world;again" in text.splitlines()


@pytest.mark.parametrize("notes", ["red;a;b", "red;a;b;c"])
def test_comma_csv_keeps_supported_columns_with_semicolon_prose(tmp_path, notes):
    text = _parse_csv(tmp_path, f"id,notes;a;b\n7,{notes}\n".encode())
    assert "Columns: id | notes;a;b" in text
    assert f"id: 7 | notes;a;b: {notes}" in text


def test_semicolon_width_mismatch_after_a_valid_record_is_visible(tmp_path):
    with pytest.raises(CSVColumnMismatchError):
        _parse_csv(tmp_path, b"Name;Price, EUR;Qty\nWidget;1,50;30\nOther;2,60;3;extra\n")


@pytest.mark.parametrize(
    ("header", "first_row", "expected_first", "expected_last"),
    [
        ("a;b;c", "x;y", "a: x | b: y", "a: p | b: q | c: r"),
        ("a;b;c", "x", "a: x", "a: p | b: q | c: r"),
        ("a; b; c", "x;y", "a: x |  b: y", "a: p |  b: q |  c: r"),
        ("a; b; c", "x", "a: x", "a: p |  b: q |  c: r"),
    ],
)
def test_semicolon_csv_keeps_short_first_row(tmp_path, header, first_row, expected_first, expected_last):
    text = _parse_csv(tmp_path, f"{header}\n{first_row}\np;q;r\n".encode())
    assert expected_first in text.splitlines()
    assert expected_last in text.splitlines()


@pytest.mark.parametrize("data", [b"a;b;c\n1;2\n3;4;5;6\n", b"a; b; c\n1\n3; 4; 5; 6\n"])
def test_semicolon_csv_validates_later_surplus_after_short_first_row(tmp_path, data):
    with pytest.raises(CSVColumnMismatchError):
        _parse_csv(tmp_path, data)


def test_padded_two_field_header_checks_earlier_overflow_after_layout_is_clear(tmp_path):
    with pytest.raises(CSVColumnMismatchError):
        _parse_csv(tmp_path, b"a; b\nx\np; q; r\nu; v\n")


def test_padded_two_field_heading_without_matching_data_keeps_prose(tmp_path):
    text = _parse_csv(tmp_path, b"Notes; comments\nintro\nwas; plain; prose\n")
    assert "Notes; comments: intro" in text.splitlines()
    assert "Notes; comments: was; plain; prose" in text.splitlines()


def test_csv_drops_all_entirely_empty_surplus_fields(tmp_path):
    text = _parse_csv(tmp_path, b'a,b\n1,2,,"",\n3,4\n')
    assert "a: 1 | b: 2" in text
    assert "a: 3 | b: 4" in text


def test_unterminated_header_quote_reports_malformed_csv(tmp_path):
    with pytest.raises(DocumentParseError) as exc:
        _parse_csv(tmp_path, b'"open,sku\nWidget,30\n')
    assert isinstance(exc.value.__cause__, pd.errors.ParserError)


def test_csv_utf8_bom_and_crlf_preserve_quoted_display_text(tmp_path):
    text = _parse_csv(
        tmp_path,
        'name;comment\r\nCafé;"line 1\r\nline 2; still quoted"\r\n'.encode("utf-8-sig"),
    )
    assert "name: Café | comment: line 1" in text
    assert "line 2; still quoted" in text


def test_header_only_csv_creates_no_chunks(tmp_path):
    assert not _parse_csv(tmp_path, b"a,b\r\n")


def test_late_legacy_character_selects_encoding_fallback(tmp_path):
    prefix = b"id,text\nfirst," + (b"x" * 70_000) + b"\n"
    text = _parse_csv(tmp_path, prefix + "late,Café\n".encode("cp1252"))
    assert "id: late | text: Café" in text


def test_adjacent_text_only_workbook_title_yields_to_table_header(tmp_path):
    source = tmp_path / "staff.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Staff Directory"])
    sheet.append(["Name", "Department"])
    sheet.append(["Ann", "HR"])
    workbook.save(source)

    text = "\n".join(chunk["text"] for chunk in SpreadsheetParser().parse(str(source)))
    assert "Columns: Name | Department" in text
    assert "Name: Ann | Department: HR" in text


@pytest.mark.parametrize("surplus", [b" ", b'" "'])
def test_csv_surplus_whitespace_is_reported(tmp_path, surplus):
    with pytest.raises(CSVColumnMismatchError):
        _parse_csv(tmp_path, b"a,b\n1,2," + surplus + b"\n")


@pytest.mark.parametrize(
    ("heading", "candidate"),
    [("Summary", ["Name", "Department"]), ("Staff Directory", ["Name", "Name"])],
)
def test_ambiguous_adjacent_text_headers_keep_the_first_row(tmp_path, heading, candidate):
    source = tmp_path / "sparse.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([heading])
    sheet.append(candidate)
    sheet.append(["Ann", "HR"])
    workbook.save(source)

    text = "\n".join(chunk["text"] for chunk in SpreadsheetParser().parse(str(source)))
    assert f"Columns: {heading} | Unnamed: 1" in text
    assert f"{heading}: Ann | Unnamed: 1: HR" in text
