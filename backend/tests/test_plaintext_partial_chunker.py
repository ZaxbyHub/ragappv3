"""Regression tests for the plain-text chunking fallback."""

from __future__ import annotations

import builtins
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.chunking import SemanticChunker, partition_plain_text
from app.services.document_processor import classify_ingest_error


class _Table(str):
    category = "Table"

    def __new__(cls, text: str, metadata: SimpleNamespace) -> _Table:
        element = super().__new__(cls, text)
        element.metadata = metadata
        return element


def test_missing_title_chunker_rejects_rich_table_but_installed_path_preserves_it() -> None:
    table = _Table(
        "| Name | Count |\n| --- | --- |\n| apples | 3 |",
        SimpleNamespace(
            section="Inventory",
            filename="fixture.pdf",
            page_number=2,
            coordinates=SimpleNamespace(
                points=((21, 22), (31, 22), (31, 32), (21, 32))
            ),
        ),
    )
    real_import = builtins.__import__

    def import_without_title_chunker(name: str, *args: object, **kwargs: object):
        if name == "unstructured.chunking.title":
            raise ImportError("simulated missing optional chunker")
        return real_import(name, *args, **kwargs)

    chunker = SemanticChunker(
        chunk_size_chars=768,
        chunk_overlap_chars=0,
    )
    with patch("builtins.__import__", side_effect=import_without_title_chunker):
        with pytest.raises(ImportError, match="simulated missing optional chunker") as error:
            chunker.chunk_elements([table])
    assert classify_ingest_error(error.value) == "PARSER_UNAVAILABLE"

    def import_with_title_chunker(name: str, *args: object, **kwargs: object):
        if name == "unstructured.chunking.title":
            return SimpleNamespace(chunk_by_title=lambda elements, **_: elements)
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=import_with_title_chunker):
        chunks = chunker.chunk_elements([table])

    assert len(chunks) == 1
    assert chunks[0].text == str(table)
    assert chunks[0].metadata["page_number"] == 2
    assert chunks[0].metadata["source_file"] == "fixture.pdf"
    assert chunks[0].metadata["section_title"] == "Inventory"
    assert chunks[0].metadata["chunk_bbox"] == {
        "left": 21.0,
        "top": 22.0,
        "right": 31.0,
        "bottom": 32.0,
    }


def test_plain_markdown_elements_still_use_stdlib_fallback() -> None:
    elements = partition_plain_text(
        "# Inventory\nApples and pears.", markdown=True, filename="fixture.md"
    )
    real_import = builtins.__import__

    def import_without_title_chunker(name: str, *args: object, **kwargs: object):
        if name == "unstructured.chunking.title":
            raise ImportError("simulated missing optional chunker")
        return real_import(name, *args, **kwargs)

    chunker = SemanticChunker(chunk_size_chars=768, chunk_overlap_chars=0)
    with patch("builtins.__import__", side_effect=import_without_title_chunker):
        chunks = chunker.chunk_elements(elements)

    assert chunks
    assert "Apples and pears." in "\n".join(chunk.text for chunk in chunks)
    assert any(chunk.metadata["section_title"] == "Inventory" for chunk in chunks)


def test_markdown_fence_keeps_code_comment_out_of_heading_detection() -> None:
    markdown = (
        "# First section\n\n"
        "Introductory prose.\n\n"
        "````python\n"
        "# code comment\n"
        "```\n"
        "\n"
        "print('still fenced')\n"
        "````\n\n"
        "Following prose.\n\n"
        "## Second section\n\n"
        "Closing prose."
    )

    elements = partition_plain_text(markdown, markdown=True, filename="fixture.md")

    headings = [element for element in elements if element.category == "Title"]
    assert [element.metadata.section for element in headings] == [
        "First section",
        "Second section",
    ]
    first_section_elements = elements[: elements.index(headings[1])]
    narrative_text = "\n".join(
        element.text
        for element in first_section_elements
        if element.category == "NarrativeText"
    )
    assert "# code comment" in narrative_text
    assert "```\n\nprint('still fenced')" in narrative_text
    assert all(
        element.metadata.section == "First section"
        for element in first_section_elements
    )
    assert headings[1].metadata.section == "Second section"
