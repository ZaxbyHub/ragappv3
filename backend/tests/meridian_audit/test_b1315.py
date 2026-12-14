"""Frozen acceptance checks for portable document parsing and reindexing (#1417)."""

from __future__ import annotations

import builtins
import sqlite3
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from app.config import settings
from app.models.database import get_pool, init_db, run_migrations
from app.services.chunking import SemanticChunker, partition_plain_text
from app.services.document_artifacts import parse_elements_to_atoms
from app.services.document_extraction import build_extraction_diagnostics
from app.services.document_processor import (
    DocumentParseError,
    DocumentParser,
    DocumentProcessor,
    classify_ingest_error,
)
from app.services.vector_store import VectorStore

FALLBACK_FINGERPRINT = "stdlib-utf8:1"
VECTOR_DIM = 8
_ORIGINAL_IMPORT = builtins.__import__


class _FixtureElement:
    category = "NarrativeText"

    def __init__(self, text: str):
        self.text = text
        self.metadata = SimpleNamespace()

    def __str__(self) -> str:
        return self.text


class _DeterministicEmbeddings:
    """Stable local vectors; the tests never contact an embedding provider."""

    MAX_TEXT_LENGTH = 8192
    embedding_doc_prefix = ""

    async def embed_batch(self, texts, fail_fast=False):  # noqa: ANN001, ANN202
        return [[0.25 + i * 0.1 for i in range(VECTOR_DIM)] for _ in texts], []


def _block_optional_parser(
    monkeypatch: pytest.MonkeyPatch, *, root_available: bool = False
) -> None:
    def import_without_unstructured(name, *args, **kwargs):  # noqa: ANN001, ANN202
        if name.startswith("unstructured.") or (
            name == "unstructured" and not root_available
        ):
            raise ModuleNotFoundError(
                "optional parser unavailable", name="unstructured"
            )
        return _ORIGINAL_IMPORT(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_unstructured)


def _install_parser_stub(monkeypatch: pytest.MonkeyPatch, replacement: str) -> None:
    """Install the optional parser's narrow partition interfaces, not app code."""
    root = ModuleType("unstructured")
    root.__version__ = "test-restored-1"
    partition_pkg = ModuleType("unstructured.partition")
    auto = ModuleType("unstructured.partition.auto")
    title_pkg = ModuleType("unstructured.chunking")
    title = ModuleType("unstructured.chunking.title")
    text_pkg = ModuleType("unstructured.partition.text")

    def partition(*, filename, strategy):  # noqa: ANN001, ANN202
        del filename
        del strategy
        return [_FixtureElement(replacement)]

    def partition_text(*, text):  # noqa: ANN001, ANN202
        return [_FixtureElement(text)]

    def chunk_by_title(elements, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        return elements

    auto.partition = partition
    text_pkg.partition_text = partition_text
    title.chunk_by_title = chunk_by_title
    for name, module in (
        ("unstructured", root),
        ("unstructured.partition", partition_pkg),
        ("unstructured.partition.auto", auto),
        ("unstructured.partition.text", text_pkg),
        ("unstructured.chunking", title_pkg),
        ("unstructured.chunking.title", title),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(builtins, "__import__", _ORIGINAL_IMPORT)


def _make_processor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "wiki_enabled", False)
    monkeypatch.setattr(settings, "wiki_compile_on_ingest", False)
    monkeypatch.setattr(settings, "kms_compile_on_ingest", False)
    monkeypatch.setattr(settings, "contextual_chunking_enabled", False)
    monkeypatch.setattr(settings, "reupload_safe_order", True)
    db_path = str(tmp_path / "app.db")
    init_db(db_path)
    run_migrations(db_path)
    with sqlite3.connect(db_path) as conn:
        vault_id = int(conn.execute("SELECT id FROM vaults WHERE id = 1").fetchone()[0])

    pool = get_pool(db_path, max_size=3)
    store = VectorStore(db_path=tmp_path / "lancedb")
    processor = DocumentProcessor(
        pool=pool,
        embedding_service=_DeterministicEmbeddings(),
        vector_store=store,
    )
    return db_path, vault_id, store, processor


def _stored_provenance(db_path: str, file_id: int) -> tuple[str | None, list[str]]:
    with sqlite3.connect(db_path) as conn:
        current_generation = conn.execute(
            "SELECT active_generation_hash FROM files WHERE id = ?", (file_id,)
        ).fetchone()[0]
        fingerprints = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT parser_fingerprint FROM document_atoms "
                "WHERE file_id = ? AND generation_hash = ? ORDER BY parser_fingerprint",
                (file_id, current_generation),
            )
        ]
    return current_generation, fingerprints


async def _ingest(processor, file_path: Path, vault_id: int):  # noqa: ANN001, ANN202
    return await processor.process_file(str(file_path), vault_id=vault_id)


@pytest.mark.asyncio
async def test_b1315_ac01(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """UTF-8 text formats yield usable elements and atom diagnostics offline."""
    parser = DocumentParser()
    expected = {
        ".md": (
            "# Meridian heading\n\nFirst Markdown paragraph.\n\nSecond Markdown paragraph.",
            "Meridian heading",
            "Second Markdown paragraph.",
        ),
        ".txt": ("Plain text body — café", "Plain text body", "café"),
        ".py": ("# Python note\nprint('Meridian')", "Python note", "print('Meridian')"),
    }
    _block_optional_parser(monkeypatch)

    for suffix, (content, first, last) in expected.items():
        path = tmp_path / f"sample{suffix}"
        path.write_text(content, encoding="utf-8-sig")
        elements = parser.parse(str(path))

        assert elements
        extracted = "\n".join(
            str(getattr(element, "text", element)) for element in elements
        )
        assert first in extracted
        assert last in extracted
        diagnostics = build_extraction_diagnostics(elements)
        atoms = parse_elements_to_atoms(
            elements,
            file_id=1,
            generation_hash="b1315-ac1",
            parser_fingerprint=FALLBACK_FINGERPRINT,
        )
        assert diagnostics
        assert atoms
        assert all("\ufeff" not in atom.raw_text for atom in atoms)
        if suffix == ".md":
            assert any(
                getattr(element, "category", "") == "Title" for element in elements
            )
            assert [
                str(element)
                for element in elements
                if getattr(element, "category", "") == "NarrativeText"
            ] == ["First Markdown paragraph.", "Second Markdown paragraph."]

    identity_dir = tmp_path / "identity"
    identity_dir.mkdir()
    db_path, vault_id, store, processor = _make_processor(identity_dir, monkeypatch)
    await store.connect()
    await store.init_table(VECTOR_DIM)
    markdown = tmp_path / "identity.md"
    markdown.write_text("# Parser identity\nProvenance probe.", encoding="utf-8")
    fallback = await _ingest(processor, markdown, vault_id)
    _, fallback_fingerprints = _stored_provenance(db_path, fallback.file_id)
    assert fallback_fingerprints == [FALLBACK_FINGERPRINT]

    with sqlite3.connect(db_path) as conn:
        file_hash = conn.execute(
            "SELECT file_hash FROM files WHERE id = ?", (fallback.file_id,)
        ).fetchone()[0]
    _install_parser_stub(monkeypatch, "Optional parser identity probe.")
    await processor.process_existing_file(
        fallback.file_id,
        str(markdown),
        vault_id,
        file_hash=file_hash,
        retry_context="upload",
    )
    _, parser_fingerprints = _stored_provenance(db_path, fallback.file_id)
    assert len(parser_fingerprints) == 1
    assert parser_fingerprints[0] != FALLBACK_FINGERPRINT
    parser_fingerprint = parser_fingerprints[0]
    await processor.process_existing_file(
        fallback.file_id,
        str(markdown),
        vault_id,
        file_hash=file_hash,
        retry_context="upload",
    )
    _, repeated_fingerprints = _stored_provenance(db_path, fallback.file_id)
    assert repeated_fingerprints == [parser_fingerprint]


@pytest.mark.parametrize("chunk_size_chars", [768, 1536])
def test_b1315_ac02(chunk_size_chars: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Element and text fallbacks preserve content and respect configured bounds."""
    _block_optional_parser(monkeypatch)
    chunker = SemanticChunker(
        chunk_size_chars=chunk_size_chars,
        chunk_overlap_chars=0,
    )
    text = "\n\n".join(
        f"section-{index:02d} " + (chr(97 + index % 26) * 63) for index in range(80)
    )
    elements = partition_plain_text(text)

    for chunks in (chunker.chunk_elements(elements), chunker.chunk_text(text)):
        assert chunks
        assert "section-00" in chunks[0].text
        assert "section-79" in chunks[-1].text
        assert all(len(chunk.text) <= chunk_size_chars for chunk in chunks)
        combined = "\n".join(chunk.text for chunk in chunks)
        assert all(f"section-{index:02d}" in combined for index in range(80))
        positions = [combined.index(f"section-{index:02d}") for index in range(80)]
        assert positions == sorted(positions)


def test_b1315_plain_chunker_packs_consecutive_headings_by_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_optional_parser(monkeypatch)
    text = (
        "# Inventory\n## Produce\nProduce details fit in this section.\n\n"
        "# Shipping\nShipping details fit in the next section."
    )
    elements = partition_plain_text(text, markdown=True, filename="fixture.md")
    chunker = SemanticChunker(chunk_size_chars=64, chunk_overlap_chars=0)

    chunks = chunker.chunk_elements(elements)

    assert len(chunks) == 2
    assert chunks[0].text.index("# Inventory") < chunks[0].text.index("## Produce")
    assert "Produce details" in chunks[0].text
    assert chunks[0].metadata["section_title"] == "Produce"
    assert chunks[1].text.startswith("# Shipping")
    assert "Shipping details" in chunks[1].text
    assert chunks[1].metadata["section_title"] == "Shipping"
    assert all(len(chunk.text) <= 64 for chunk in chunks)


@pytest.mark.parametrize(
    "text",
    ["a" * 16 + "\n" + "b" * 80, "a" * 96],
    ids=["early-line-break", "hard-boundary"],
)
def test_b1315_plain_chunker_clamps_high_overlap(text: str) -> None:
    chunker = SemanticChunker(chunk_size_chars=20, chunk_overlap_chars=19)

    chunks = chunker.chunk_elements(partition_plain_text(text, filename="fixture.txt"))

    assert chunks
    assert len(chunks) <= 16
    assert all(len(chunk.text) <= 20 for chunk in chunks)


def test_b1315_invalid_utf8_is_a_typed_parse_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _block_optional_parser(monkeypatch)
    path = tmp_path / "invalid.txt"
    path.write_bytes(b"valid prefix\xffinvalid byte")

    with pytest.raises(DocumentParseError) as exc_info:
        DocumentParser().parse(str(path))

    assert classify_ingest_error(exc_info.value) == "PARSE_FAILED"
    assert isinstance(exc_info.value.__cause__, UnicodeDecodeError)


@pytest.mark.parametrize("suffix", [".pdf", ".docx"])
def test_b1315_ac03(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """Rich document formats retain a parser-unavailable classification."""
    _block_optional_parser(monkeypatch)
    path = tmp_path / f"rich{suffix}"
    path.write_bytes(b"non-empty rich document probe")

    try:
        DocumentParser().parse(str(path))
    except DocumentParseError as exc:
        code = classify_ingest_error(exc)
    else:
        pytest.fail(f"{suffix} unexpectedly parsed without the optional parser")

    assert code == "PARSER_UNAVAILABLE"


@pytest.mark.parametrize(
    ("suffix", "content"),
    [
        (".md", "# Searchable heading\nDistinctive meridian fallback phrase."),
        (".txt", "Distinctive meridian fallback phrase in plain text."),
        (".py", "# Searchable Python note\nMERIDIAN_FALLBACK_SENTINEL = True"),
    ],
)
@pytest.mark.asyncio
async def test_b1315_ac04(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
    content: str,
) -> None:
    """Real ingestion and vector search index text offline; rich parsing fails cleanly."""
    _block_optional_parser(monkeypatch)
    db_path, vault_id, store, processor = _make_processor(tmp_path, monkeypatch)
    await store.connect()
    await store.init_table(VECTOR_DIM)

    text_path = tmp_path / f"source{suffix}"
    text_path.write_text(content, encoding="utf-8")
    processed = await _ingest(processor, text_path, vault_id)
    assert processed.file_id
    active_generation, fingerprints = _stored_provenance(db_path, processed.file_id)
    assert active_generation
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT status FROM files WHERE id = ?", (processed.file_id,)
        ).fetchone() == ("indexed",)
    assert fingerprints == [FALLBACK_FINGERPRINT]

    results = await store.search(
        embedding=[0.25 + i * 0.1 for i in range(VECTOR_DIM)],
        limit=20,
        vault_id=str(vault_id),
        query_text="meridian fallback",
        hybrid=False,
    )
    assert any(
        str(row["file_id"]) == str(processed.file_id)
        and "meridian" in row["text"].lower()
        for row in results
    )

    rich_path = tmp_path / "unsupported.pdf"
    rich_path.write_bytes(b"PDF bytes need layout extraction")
    with pytest.raises(DocumentParseError) as error:
        await processor.process_file(str(rich_path), vault_id=vault_id)
    assert classify_ingest_error(error.value) == "PARSER_UNAVAILABLE"
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, error_message FROM files WHERE file_name = ? AND vault_id = ?",
            (rich_path.name, vault_id),
        ).fetchone()
    assert row is not None and row[0] == "error"
    assert row[1] and "PARSER_UNAVAILABLE" in row[1]


@pytest.mark.asyncio
async def test_b1315_ac05(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reprocessing the same Markdown bytes swaps parser generation and searchable text."""
    db_path, vault_id, store, processor = _make_processor(tmp_path, monkeypatch)
    await store.connect()
    await store.init_table(VECTOR_DIM)
    source = tmp_path / "same.md"
    original = "# Original title\nOriginal generation sentinel."
    source.write_bytes(original.encode("utf-8"))

    _install_parser_stub(monkeypatch, "Restored parser generation sentinel.")
    # The distribution version stays constant when its partition import fails.
    _block_optional_parser(monkeypatch, root_available=True)
    first = await _ingest(processor, source, vault_id)
    first_generation, first_fingerprints = _stored_provenance(db_path, first.file_id)
    assert first_fingerprints == [FALLBACK_FINGERPRINT]

    with sqlite3.connect(db_path) as conn:
        file_hash = conn.execute(
            "SELECT file_hash FROM files WHERE id = ?", (first.file_id,)
        ).fetchone()[0]
    await processor.process_existing_file(
        first.file_id,
        str(source),
        vault_id,
        file_hash=file_hash,
        retry_context="upload",
    )
    assert _stored_provenance(db_path, first.file_id) == (
        first_generation,
        [FALLBACK_FINGERPRINT],
    )
    fallback_rows = await store.search(
        embedding=[0.25 + i * 0.1 for i in range(VECTOR_DIM)],
        limit=20,
        vault_id=str(vault_id),
        query_text="original generation sentinel",
        hybrid=False,
    )
    assert any(
        str(row["file_id"]) == str(first.file_id)
        and "original generation sentinel" in row["text"].lower()
        for row in fallback_rows
    )
    _install_parser_stub(monkeypatch, "Restored parser generation sentinel.")
    await processor.process_existing_file(
        first.file_id,
        str(source),
        vault_id,
        file_hash=file_hash,
        retry_context="upload",
    )
    second_generation, second_fingerprints = _stored_provenance(db_path, first.file_id)
    assert second_generation != first_generation
    assert second_fingerprints and FALLBACK_FINGERPRINT not in second_fingerprints
    assert source.read_bytes() == original.encode("utf-8")

    results = await store.search(
        embedding=[0.25 + i * 0.1 for i in range(VECTOR_DIM)],
        limit=20,
        vault_id=str(vault_id),
        query_text="generation sentinel",
        hybrid=False,
    )
    current_file_results = [
        row for row in results if str(row["file_id"]) == str(first.file_id)
    ]
    assert current_file_results
    assert any(
        "restored parser generation sentinel" in row["text"].lower()
        for row in current_file_results
    )
    assert all(
        "original generation sentinel" not in row["text"].lower()
        for row in current_file_results
    )
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT active_generation_hash, file_hash FROM files WHERE id = ?",
            (first.file_id,),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == second_generation
    assert rows[0][1] == file_hash


@pytest.mark.asyncio
async def test_embedding_fallback_keeps_parsed_markdown_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Document ingestion carries parsed headings into the embedding fallback."""
    monkeypatch.setattr(settings, "multi_scale_indexing_enabled", False)
    monkeypatch.setattr(settings, "semantic_chunking_strategy", "embedding")
    _block_optional_parser(monkeypatch)
    _, _, _, processor = _make_processor(tmp_path, monkeypatch)
    source = tmp_path / "guide.md"
    source.write_text("# Setup\nInstall the adapter.", encoding="utf-8")

    chunks, _, parsed = await processor._process_document_file(str(source))

    assert parsed.parser_fingerprint == FALLBACK_FINGERPRINT
    assert len(chunks) == 1
    assert chunks[0].text == "# Setup\nInstall the adapter."
    assert chunks[0].metadata["semantic_chunk_fallback"] is True
    assert chunks[0].metadata["section_title"] == "Setup"
    assert chunks[0].metadata["source_file"] == "guide.md"


@pytest.mark.parametrize("title_available", [True, False], ids=["rich-title", "no-title"])
@pytest.mark.asyncio
async def test_embedding_fallback_keeps_rich_elements_or_reports_missing_chunker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title_available: bool
) -> None:
    """A rich parse never reaches the generic plain-text repartitioner."""
    monkeypatch.setattr(settings, "multi_scale_indexing_enabled", False)
    monkeypatch.setattr(settings, "semantic_chunking_strategy", "embedding")
    _install_parser_stub(monkeypatch, "unused")
    table = _FixtureElement("| Item | Count |\n| Apple | 3 |")
    table.category = "Table"
    table.metadata = SimpleNamespace(section="Inventory", page_number=2)
    auto = sys.modules["unstructured.partition.auto"]
    monkeypatch.setattr(auto, "partition", lambda **kwargs: [table])

    def import_without_optional_modules(name, *args, **kwargs):
        if name == "unstructured.partition.text" or (
            not title_available and name == "unstructured.chunking.title"
        ):
            raise ImportError(f"{name} unavailable")
        return _ORIGINAL_IMPORT(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_optional_modules)
    _, _, _, processor = _make_processor(tmp_path, monkeypatch)
    source = tmp_path / "inventory.pdf"
    source.write_bytes(b"rich element fixture")

    if not title_available:
        with pytest.raises(ImportError) as error:
            await processor._process_document_file(str(source))
        assert classify_ingest_error(error.value) == "PARSER_UNAVAILABLE"
        return

    chunks, _, _ = await processor._process_document_file(str(source))
    assert [chunk.text for chunk in chunks] == [table.text]
    assert chunks[0].metadata["category"] == "Table"
    assert chunks[0].metadata["page_number"] == 2
    assert chunks[0].metadata["semantic_chunk_fallback"] is True



def test_b1315_plain_chunker_packs_neighboring_short_sections() -> None:
    text = "# Timing\nAsk dispatch.\n# Owner\nCall the lead.\n# Cost\nUse card."
    elements = partition_plain_text(text, markdown=True, filename="handoff.md")
    chunker = SemanticChunker(chunk_size_chars=64, chunk_overlap_chars=0)

    chunks = chunker.chunk_elements(elements)

    assert [chunk.text for chunk in chunks] == [text]
    assert chunks[0].metadata["source_file"] == "handoff.md"
    assert "section_title" not in chunks[0].metadata



@pytest.mark.parametrize("toc_first", [True, False], ids=["before", "after"])
@pytest.mark.parametrize("shared_title", [False, True], ids=["different-title", "same-title"])
def test_b1315_plain_chunker_keeps_prose_next_to_table_of_contents(
    toc_first: bool, shared_title: bool,
) -> None:
    contents = (
        "# Contents\nOverview .... 1\nSetup .... 2\nReview .... 3\n"
        "Support .... 4\nGlossary .... 5"
    )
    instructions = "# Instructions\nRestart the service."
    if shared_title:
        contents = contents.replace("# Contents", "# Instructions", 1)
    text = "\n\n".join((contents, instructions) if toc_first else (instructions, contents))
    chunker = SemanticChunker(chunk_size_chars=240, chunk_overlap_chars=0)

    chunks = chunker.chunk_elements(partition_plain_text(text, markdown=True))

    assert len(chunks) == 1
    assert instructions in chunks[0].text
    assert "...." not in chunks[0].text
    assert chunks[0].metadata["total_chunks"] == 1
    assert not chunker.chunk_elements(partition_plain_text(contents, markdown=True))



@pytest.mark.parametrize("toc_first", [True, False], ids=["before", "after"])
@pytest.mark.parametrize("same_element", [False, True], ids=["separate", "same-element"])
def test_b1315_plain_chunker_preserves_prose_within_toc_heavy_section(
    toc_first: bool, same_element: bool
) -> None:
    entries = "Overview .... 1\nSetup .... 2\nReview .... 3\nSupport .... 4\nGlossary .... 5"
    prose = "Restart the service."
    separator = "\n" if same_element else "\n\n"
    body = separator.join((entries, prose) if toc_first else (prose, entries))
    elements = partition_plain_text("# Guide\n" + body, markdown=True)
    chunker = SemanticChunker(chunk_size_chars=240, chunk_overlap_chars=0)

    chunks = chunker.chunk_elements(elements)

    assert len(chunks) == 1
    assert prose in chunks[0].text
    assert ("Overview .... 1" in chunks[0].text) is same_element



def test_b1315_plain_chunker_preserves_fenced_code_across_splits() -> None:
    fenced = "```\n" + "a" * 15 + "\nA .... 1\nB .... 2\n```"
    elements = partition_plain_text(fenced, markdown=True)
    chunker = SemanticChunker(chunk_size_chars=20, chunk_overlap_chars=0)

    chunks = chunker.chunk_elements(elements)

    assert "".join(chunk.text for chunk in chunks) == fenced
    assert all(len(chunk.text) <= 20 for chunk in chunks)


def test_b1315_plain_chunker_suppresses_fragments_of_a_pure_toc() -> None:
    contents = "Overview .... 1\nSetup .... 2\nReview .... 3"
    chunker = SemanticChunker(chunk_size_chars=11, chunk_overlap_chars=0)

    assert not chunker.chunk_elements(partition_plain_text(contents))
