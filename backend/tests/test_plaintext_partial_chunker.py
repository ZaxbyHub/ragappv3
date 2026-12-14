"""Regression tests for the plain-text chunking fallback."""

from __future__ import annotations

import builtins
from types import SimpleNamespace
from unittest.mock import patch

from app.services.chunking import SemanticChunker, partition_plain_text


class _NarrativeText(str):
    category = "NarrativeText"

    def __new__(cls, text: str, metadata: SimpleNamespace) -> _NarrativeText:
        element = super().__new__(cls, text)
        element.metadata = metadata
        return element


def test_import_fallback_keeps_provenance_for_adjacent_pages() -> None:
    elements = [
        _NarrativeText(
            "First page text.",
            SimpleNamespace(
                section="Shared section",
                filename="fixture.pdf",
                page_number=1,
                coordinates=SimpleNamespace(
                    points=((1, 2), (11, 2), (11, 12), (1, 12))
                ),
            ),
        ),
        _NarrativeText(
            "Second page text.",
            SimpleNamespace(
                section="Shared section",
                filename="fixture.pdf",
                page_number=2,
                coordinates=SimpleNamespace(
                    points=((21, 22), (31, 22), (31, 32), (21, 32))
                ),
            ),
        ),
    ]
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
        chunks = chunker.chunk_elements(elements)

    assert [chunk.text for chunk in chunks] == ["First page text.", "Second page text."]
    assert [chunk.metadata["page_number"] for chunk in chunks] == [1, 2]
    assert [chunk.metadata["source_file"] for chunk in chunks] == [
        "fixture.pdf",
        "fixture.pdf",
    ]
    assert [chunk.metadata["chunk_bbox"] for chunk in chunks] == [
        {"left": 1.0, "top": 2.0, "right": 11.0, "bottom": 12.0},
        {"left": 21.0, "top": 22.0, "right": 31.0, "bottom": 32.0},
    ]


def test_markdown_fence_keeps_code_comment_out_of_heading_detection() -> None:
    markdown = (
        "# First section\n\n"
        "Introductory prose.\n\n"
        "````python\n"
        "# code comment\n"
        "```\n"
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
    assert "```\nprint('still fenced')" in narrative_text
    assert all(
        element.metadata.section == "First section"
        for element in first_section_elements
    )
    assert headings[1].metadata.section == "Second section"
