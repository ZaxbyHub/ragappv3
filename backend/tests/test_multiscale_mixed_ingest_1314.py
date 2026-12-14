"""Mixed-format public-search regression for issue #1314.

The fixture uses the Markdown multiscale processing path with fake unstructured
elements and title chunks, and the real CSV and SQL parsers. It writes the
resulting chunk text into temporary LanceDB with deterministic embeddings.
"""

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import lancedb
import pyarrow as pa
import pytest

from app.config import settings
from app.services.document_processor import DocumentProcessor, SpreadsheetParser
from app.services.schema_parser import SchemaParser
from app.services.vector_store import VectorStore, _chunks_table_schema


class _MarkdownElement(str):
    category = "NarrativeText"

    @property
    def text(self) -> str:
        return str(self)


@pytest.mark.asyncio
async def test_mixed_format_multiscale_search_recalls_numeric_and_default_rows(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "multi_scale_indexing_enabled", True)
    monkeypatch.setattr(settings, "multi_scale_chunk_sizes", "768,1536")
    monkeypatch.setattr(settings, "multi_scale_rrf_k", 60)
    monkeypatch.setattr(settings, "vector_metric", "cosine")
    monkeypatch.setattr(settings, "search_semaphore_timeout_seconds", 5.0)

    db = await lancedb.connect_async(str(tmp_path / "mixed-formats.lance"))
    store = VectorStore(db_path=tmp_path / "mixed-formats.lance")
    store.db = db
    store._embedding_dim = 3

    markdown_path = tmp_path / "evidence.md"
    markdown_path.write_text(
        "# Retrieval evidence\n\n" + " ".join(
            f"markdown retrieval evidence paragraph {index}" for index in range(60)
        ),
        encoding="utf-8",
    )
    title_module = ModuleType("unstructured.chunking.title")
    requested_sizes = []

    def chunk_by_title(elements, *, max_characters, **_kwargs):
        requested_sizes.append(max_characters)
        return [_MarkdownElement(element.text[:max_characters]) for element in elements]

    title_module.chunk_by_title = chunk_by_title
    monkeypatch.setitem(sys.modules, title_module.__name__, title_module)
    processor = DocumentProcessor.__new__(DocumentProcessor)
    processor.parser = SimpleNamespace(
        parse=lambda path: [_MarkdownElement(Path(path).read_text(encoding="utf-8"))],
    )
    processor._persist_extraction_diagnostics = AsyncMock()
    markdown_chunks, _, _ = await processor._process_document_file(
        str(markdown_path), file_id=1, generation_hash="ab120000",
        parser_fingerprint="test-markdown-elements",
    )
    chunk_lengths = {chunk.metadata["chunk_scale"]: len(chunk.text) for chunk in markdown_chunks}
    assert requested_sizes == [768, 1536]
    assert set(chunk_lengths) == {"768", "1536"}
    assert 0 < chunk_lengths["768"] < chunk_lengths["1536"]
    records = []
    for chunk in markdown_chunks:
        scale = chunk.metadata["chunk_scale"]
        records.append(
            {
                "id": f"markdown-file_ab120000_{scale}_0",
                "text": chunk.text,
                "file_id": "markdown-file",
                "vault_id": "vault-1",
                "chunk_index": 0,
                "chunk_scale": scale,
                "metadata": json.dumps(
                    {"raw_text": chunk.raw_text or chunk.text, "source_format": "md"}
                ),
                "embedding": [1.0, 0.0, 0.0],
            }
        )

    csv_path = tmp_path / "revenue.csv"
    csv_path.write_text("week,revenue\n2026-W01,2400\n2026-W02,3100\n", encoding="utf-8")
    processor.spreadsheet_parser = SpreadsheetParser()
    csv_chunks, _, _ = await processor._process_spreadsheet_file(
        str(csv_path), file_id=2, generation_hash="cd340000",
    )
    assert "3100" in csv_chunks[0].text

    sql_path = tmp_path / "accounts.sql"
    sql_path.write_text(
        "CREATE TABLE customer_accounts (account_id INTEGER, balance INTEGER);\n",
        encoding="utf-8",
    )
    processor.schema_parser = SchemaParser()
    sql_chunks, _, _ = await processor._process_schema_file(
        str(sql_path), file_id=3, generation_hash="cd340000",
    )
    assert "customer_accounts" in sql_chunks[0].text

    formats = (
        ("csv-file", "csv", csv_chunks, [0.0, 1.0, 0.0]),
        ("sql-file", "sql", sql_chunks, [0.0, 0.0, 1.0]),
    )
    for file_id, source_format, chunks, embedding in formats:
        assert {chunk.metadata["chunk_scale"] for chunk in chunks} == {"default"}
        for chunk in chunks:
            scale = chunk.metadata["chunk_scale"]
            records.append(
                {
                    "id": f"{file_id}_cd340000_{scale}_{chunk.chunk_index}",
                    "text": chunk.text,
                    "file_id": file_id,
                    "vault_id": "vault-1",
                    "chunk_index": chunk.chunk_index,
                    "chunk_scale": scale,
                    "metadata": json.dumps(
                        {"raw_text": chunk.raw_text or chunk.text, "source_format": source_format}
                    ),
                    "embedding": embedding,
                }
            )

    store.table = await db.create_table(
        "chunks",
        data=pa.Table.from_pylist(records, schema=_chunks_table_schema(3)),
    )

    expected = {
        "markdown": ("explain markdown retrieval evidence", [1.0, 0.0, 0.0]),
        "csv": ("find weekly revenue", [0.0, 1.0, 0.0]),
        "sql": ("describe customer accounts", [0.0, 0.0, 1.0]),
    }
    retrieved = set()
    for file_id, (query, embedding) in expected.items():
        results = await store.search(
            embedding=embedding,
            limit=5,
            query_text=query,
            hybrid=False,
            vault_id="vault-1",
        )
        retrieved.update(result["file_id"] for result in results)
        assert file_id + "-file" in {result["file_id"] for result in results}

    assert retrieved == {"markdown-file", "csv-file", "sql-file"}
