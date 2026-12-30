"""CSV cell alignment and the document warning for ambiguous records."""

import sqlite3

import pytest

from app.config import settings
from app.models.database import SQLiteConnectionPool, init_db, run_migrations
from app.services.document_processor import (
    DocumentParseError,
    DocumentProcessor,
    SpreadsheetParser,
)


def test_trailing_comma_rows(tmp_path):
    source = tmp_path / "export.csv"
    source.write_text(
        "sku,price,stock\nA-01,1.50,30,\nB-02,2.00,40,\n", encoding="utf-8"
    )

    chunks = SpreadsheetParser().parse(str(source))

    assert chunks[0]["text"].splitlines()[-2:] == [
        "sku: A-01 | price: 1.50 | stock: 30",
        "sku: B-02 | price: 2.00 | stock: 40",
    ]


def test_semicolon_with_decimal_commas(tmp_path):
    source = tmp_path / "export.csv"
    source.write_text('sku;price;stock\n"Widget; large";1,50;30\n', encoding="utf-16")

    chunks = SpreadsheetParser().parse(str(source))

    assert chunks[0]["text"].splitlines()[-1] == (
        "sku: Widget; large | price: 1,50 | stock: 30"
    )


async def test_mismatch_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    db = tmp_path / "test.db"
    init_db(str(db))
    run_migrations(str(db))
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO vaults (id, name, description) VALUES (7, 'V', '')")
    upload = tmp_path / "vaults" / "7" / "uploads"
    upload.mkdir(parents=True)
    source = upload / "misaligned.csv"
    source.write_text("sku,price\nA-01,1.50,surplus\n", encoding="utf-8")
    pool = SQLiteConnectionPool(str(db), max_size=2)
    try:
        processor = DocumentProcessor(
            chunk_size_chars=2000, chunk_overlap_chars=200, pool=pool
        )
        try:
            await processor.process_file(str(source), vault_id=7)
        except DocumentParseError:
            pass

        with sqlite3.connect(db) as conn:
            status, message, chunks, text = conn.execute(
                "SELECT status, error_message, chunk_count, parsed_text "
                "FROM files WHERE vault_id = 7"
            ).fetchone()
        assert status == "error"
        assert message == (
            "CSV_COLUMN_MISMATCH: CSV rows do not match the header; "
            "correct the columns and re-upload the file"
        )
        assert chunks == 0
        assert not text
    finally:
        pool.close_all()


@pytest.mark.parametrize(
    ("csv_text", "expected"),
    [
        ('item,region\n"Widget, large",NA\n', "item: Widget, large | region: NA"),
        ('item\n"Widget, large; red"\n', "item: Widget, large; red"),
    ],
)
def test_plain_csv_unchanged(tmp_path, csv_text, expected):
    source = tmp_path / "export.csv"
    source.write_text(csv_text, encoding="utf-8")

    chunks = SpreadsheetParser().parse(str(source))

    assert chunks[0]["text"].splitlines()[-1] == expected
