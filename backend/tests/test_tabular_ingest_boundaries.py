"""Regression coverage for tabular parser boundaries."""

import sqlite3

import pytest
from openpyxl import Workbook

from app.config import settings
from app.models.database import SQLiteConnectionPool, init_db, run_migrations
from app.services.document_processor import (
    CSVColumnMismatchError,
    DocumentProcessor,
    SpreadsheetParser,
    redact_ingest_error,
)
from app.services.vector_store import VectorStore
from tests.test_b04_idempotent_ingest import _FakeEmbeddingService


def _parse_csv(tmp_path, data, encoding="utf-8"):
    source = tmp_path / "export.csv"
    source.write_bytes(data.encode(encoding))
    return SpreadsheetParser().parse(str(source))


def test_mixed_width_csv_retains_short_rows_and_trailing_empty_fields(tmp_path):
    chunks = _parse_csv(tmp_path, 'a,b,c\n1,2,3,\n4,5\n\n6,"x\ny",8\n')

    assert chunks[0]["text"].endswith(
        "a: 1 | b: 2 | c: 3\na: 4 | b: 5\na: 6 | b: x\ny | c: 8"
    )


def test_comma_wins_header_tie_and_empty_header_stays_named(tmp_path):
    chunks = _parse_csv(tmp_path, "id,desc;notes,\n7,blue;green,\n")

    assert chunks[0]["text"].endswith("id: 7 | desc;notes: blue;green")
    assert "Columns: id | desc;notes | Unnamed: 2" in chunks[0]["text"]


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_semicolon_detection_keeps_quoted_header_and_legacy_text(tmp_path, encoding):
    chunks = _parse_csv(tmp_path, '"sku;name";cost\nCafé;1,50\n', encoding)

    assert chunks[0]["text"].endswith("sku;name: Café | cost: 1,50")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-32"])
def test_later_overwide_record_is_not_silently_truncated(tmp_path, encoding):
    with pytest.raises(CSVColumnMismatchError) as failure:
        _parse_csv(tmp_path, "a,b\n1,2\n3,4,unexpected\n", encoding)

    assert redact_ingest_error(failure.value).startswith("CSV_COLUMN_MISMATCH:")


def test_long_csv_cell_uses_the_existing_chunk_truncation_limit(tmp_path):
    chunks = _parse_csv(tmp_path, "a,b\nkey," + "z" * 150_000 + "\n")
    texts = [chunk["text"] for chunk in chunks]

    assert texts and all(len(text) <= SpreadsheetParser.MAX_CHUNK_CHARS for text in texts)
    assert all("a: key" in text for text in texts)
    assert "b: zzz" in "\n".join(texts)


def test_large_value_that_fits_alone_survives_key_continuations(tmp_path):
    value = "a" * 2800 + "b" * 2800 + "c" * 2400
    chunks = _parse_csv(tmp_path, "id,description\n" + "K" * 700 + "," + value + "\n")
    texts = [chunk["text"] for chunk in chunks]

    assert len(texts) > 1
    assert all(len(text) <= SpreadsheetParser.MAX_CHUNK_CHARS for text in texts)
    assert all("id: " + "K" * 700 in text for text in texts)
    assert "".join(text.split("description: ", 1)[1] for text in texts) == value


def test_near_limit_key_keeps_all_payload_in_bounded_groups(tmp_path):
    chunks = _parse_csv(tmp_path, "id,description\n" + "K" * 8100 + "," + "s" * 500 + "\n")
    texts = [chunk["text"] for chunk in chunks]

    assert all(len(text) <= SpreadsheetParser.MAX_CHUNK_CHARS for text in texts)
    assert any("id: " + "K" * 8100 in text for text in texts)
    assert all("id: K" in text for text in texts)
    assert any("description: " + "s" * 500 in text for text in texts)


def test_title_and_sparse_header_are_selected_per_sheet(tmp_path):
    source = tmp_path / "tables.xlsx"
    workbook = Workbook()
    titled = workbook.active
    titled.title = "Titled"
    titled.append([None, "Annual prices"])
    titled.append([None])
    titled.append(["region", 2023, 2024])
    titled.append(["North", 31, 34])
    ordinary = workbook.create_sheet("Ordinary")
    ordinary.append(["id", None, None])
    ordinary.append(["first", "alpha", "beta"])
    ordinary.append(["second", "gamma", "delta"])
    workbook.save(source)

    by_sheet = {
        chunk["metadata"]["sheet_name"]: chunk["text"]
        for chunk in SpreadsheetParser().parse(str(source))
    }
    assert "region: North | 2023: 31 | 2024: 34" in by_sheet["Titled"]
    assert "id: first | Unnamed: 1: alpha | Unnamed: 2: beta" in by_sheet["Ordinary"]


def test_sparse_header_keeps_numeric_data_in_the_first_record(tmp_path):
    source = tmp_path / "sparse.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["id", None, None])
    sheet.append(["first", 31, 34])
    sheet.append(["second", 41, 44])
    workbook.save(source)

    chunks = SpreadsheetParser().parse(str(source))

    assert "id: first | Unnamed: 1: 31 | Unnamed: 2: 34" in chunks[0]["text"]


def test_sparse_text_header_and_separated_text_title_are_distinct(tmp_path):
    source = tmp_path / "text.xlsx"
    workbook = Workbook()
    ordinary = workbook.active
    ordinary.append(["Customer Name", None])
    ordinary.append(["Alice", "Engineer"])
    ordinary.append(["Bob", "Manager"])
    mixed = workbook.create_sheet("Sparse mixed")
    mixed.append(["Customer Name", None])
    mixed.append([None])
    mixed.append(["Alice", "Engineer"])
    mixed.append(["Bob", 45])
    titled = workbook.create_sheet("Titled")
    titled.append(["Staff Directory"])
    titled.append([None])
    titled.append(["Customer Name", "Role"])
    titled.append(["Alice", "Engineer"])
    workbook.save(source)

    by_sheet = {
        chunk["metadata"]["sheet_name"]: chunk["text"]
        for chunk in SpreadsheetParser().parse(str(source))
    }
    assert "Customer Name: Alice | Unnamed: 1: Engineer" in by_sheet["Sheet"]
    assert "Customer Name: Bob | Unnamed: 1: Manager" in by_sheet["Sheet"]
    assert "Customer Name: Alice | Unnamed: 1: Engineer" in by_sheet["Sparse mixed"]
    assert "Customer Name: Bob | Unnamed: 1: 45" in by_sheet["Sparse mixed"]
    assert "Customer Name: Alice | Role: Engineer" in by_sheet["Titled"]


def test_numeric_headers_work_in_split_rows(tmp_path):
    source = tmp_path / "numeric.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append([2022, 2023, 2024])
    sheet.append(["region-7", "a" * 4500, "b" * 4500])
    workbook.save(source)

    chunks = SpreadsheetParser().parse(str(source))
    texts = [chunk["text"] for chunk in chunks]

    assert len(texts) == 2
    assert all("2022: region-7" in text for text in texts)
    assert "2023: " + "a" * 4500 in texts[0]
    assert "2024: " + "b" * 4500 in texts[1]


async def test_reingest_persists_mismatch_and_keeps_the_previous_index(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    db = tmp_path / "test.db"
    init_db(str(db))
    run_migrations(str(db))
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO vaults (id, name, description) VALUES (7, 'V', '')")
    upload = tmp_path / "vaults" / "7" / "uploads"
    upload.mkdir(parents=True)
    source = upload / "table.csv"
    source.write_text("sku,price\nA,12\n", encoding="utf-8")
    pool = SQLiteConnectionPool(str(db), max_size=2)
    store = VectorStore(db_path=tmp_path / "lance")
    embeddings = _FakeEmbeddingService(8)
    try:
        await store.init_table(8)
        processor = DocumentProcessor(
            chunk_size_chars=2000,
            chunk_overlap_chars=200,
            pool=pool,
            embedding_service=embeddings,
            vector_store=store,
        )
        await processor.process_file(str(source), vault_id=7)
        with sqlite3.connect(db) as conn:
            file_id, prior = conn.execute(
                "SELECT id, parsed_text FROM files WHERE vault_id = 7"
            ).fetchone()
        query_vectors, _ = await embeddings.embed_batch(["sku: A | price: 12"])
        prior_hits = await store.search(query_vectors[0], vault_id="7", hybrid=False)
        assert len(prior_hits) == 1
        assert prior_hits[0]["file_id"] == str(file_id)
        assert "sku: A | price: 12" in prior_hits[0]["text"]

        source.write_text("sku,price\nB,24,surplus\n", encoding="utf-8")
        with pytest.raises(CSVColumnMismatchError):
            await processor.process_existing_file(
                file_id, str(source), vault_id=7, retry_context="reindex"
            )

        with sqlite3.connect(db) as conn:
            status, message, chunks, text = conn.execute(
                "SELECT status, error_message, chunk_count, parsed_text "
                "FROM files WHERE id = ?",
                (file_id,),
            ).fetchone()
        assert status == "indexed"
        assert message.startswith("CSV_COLUMN_MISMATCH:")
        assert chunks == 1
        assert text == prior and "sku: A | price: 12" in text

        hits = await store.search(query_vectors[0], vault_id="7", hybrid=False)
        assert len(hits) == chunks
        assert [(hit["id"], hit["text"]) for hit in hits] == [
            (hit["id"], hit["text"]) for hit in prior_hits
        ]
    finally:
        pool.close_all()
