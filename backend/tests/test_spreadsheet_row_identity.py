"""Acceptance checks for spreadsheet header and wide-row identity handling."""

from openpyxl import Workbook

from app.services.document_processor import SpreadsheetParser


def _save_workbook(path, rows):
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


def _texts(path):
    chunks = SpreadsheetParser().parse(str(path))
    assert chunks
    return [chunk["text"] for chunk in chunks]


def test_wide_row_repeats_nonleading_key_in_every_bounded_group(tmp_path):
    headers = ["field_0", "field_1", "field_2", "field_3", "record_id"] + [
        f"field_{index}" for index in range(5, 20)
    ]
    values = [None, None, None, None, "ROW-42"]
    values += [f"value_{index}_" + ("x" * 700) for index in range(5, 20)]
    texts = _texts(_save_workbook(tmp_path / "wide.xlsx", [headers, values]))

    assert len(texts) > 1
    assert all(len(text) <= SpreadsheetParser.MAX_CHUNK_CHARS for text in texts)
    assert all("record_id: ROW-42" in text for text in texts)
    combined = "\n".join(texts)
    for index in range(5, 20):
        cell = f"field_{index}: value_{index}_" + "x" * 700
        assert combined.count(cell) == 1


def test_leading_title_does_not_replace_real_header_row(tmp_path):
    texts = _texts(
        _save_workbook(
            tmp_path / "titled.xlsx",
            [
                ["Quarterly inventory report"],
                ["sku", "description", "quantity"],
                ["SKU-7", "blue widget", 12],
            ],
        )
    )
    text = "\n".join(texts)

    assert "sku: SKU-7 | description: blue widget | quantity: 12" in text
    assert "Quarterly inventory report" not in text


def test_empty_first_header_cell_keeps_ordinary_row_text_exact(tmp_path):
    texts = _texts(
        _save_workbook(
            tmp_path / "empty_first_header.xlsx",
            [[None, "status"], ["A-1", "ready"]],
        )
    )

    assert texts == [
        "Sheet: Sheet\nColumns: Unnamed: 0 | status\n\nUnnamed: 0: A-1 | status: ready"
    ]
