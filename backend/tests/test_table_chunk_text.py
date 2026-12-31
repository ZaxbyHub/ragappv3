"""Issue #1515: table rows keep their columns in chunk text.

Fake elements carry ``metadata.text_as_html`` the way the pinned
unstructured parser does; the chunker is driven through a stubbed
``chunk_by_title`` so no real parser install is needed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.chunking import (
    ProcessedChunk,
    SemanticChunker,
    compute_parent_windows,
    render_element_table_text,
    render_table_rows,
)
from app.services.document_processor import _element_searchable_text

HEADER_HTML = (
    "<table><tr><th>Item</th><th>Qty</th><th>Price</th></tr>"
    "<tr><td>Widget</td><td></td><td>9.50</td></tr>"
    "<tr><td>Gadget</td><td>2</td><td>17.25</td></tr></table>"
)
HEADER_FLAT = "Item Qty Price Widget 9.50 Gadget 2 17.25"


class Table:
    def __init__(self, text, text_as_html=None):
        self.text = text
        self.metadata = SimpleNamespace(text_as_html=text_as_html)

    def __str__(self):
        return self.text


class TableChunk:
    def __init__(self, text, text_as_html=None):
        self.text = text
        self.metadata = SimpleNamespace(text_as_html=text_as_html)

    def __str__(self):
        return self.text


class NarrativeText:
    def __init__(self, text):
        self.text = text
        self.metadata = SimpleNamespace()

    def __str__(self):
        return self.text


def _chunker(monkeypatch, returned):
    def fake_chunk_by_title(elements, **kwargs):
        return list(returned)

    monkeypatch.setattr(
        "unstructured.chunking.title.chunk_by_title", fake_chunk_by_title
    )
    return SemanticChunker(chunk_size_chars=2000)


def test_empty_cell_keeps_columns(monkeypatch):
    chunker = _chunker(monkeypatch, [Table(HEADER_FLAT, HEADER_HTML)])
    chunks = chunker.chunk_elements([Table(HEADER_FLAT, HEADER_HTML)])
    assert len(chunks) == 1
    lines = chunks[0].text.split("\n")
    assert lines[0] == "Item | Qty | Price"
    # Empty Qty cell stays an empty field: 9.50 remains the Price.
    assert lines[1] == "Widget |  | 9.50"
    assert lines[2] == "Gadget | 2 | 17.25"


def test_split_table_repeats_header(monkeypatch):
    part1_html = (
        "<table><tr><th>Item</th><th>Qty</th><th>Price</th></tr>"
        "<tr><td>Widget</td><td>4</td><td>9.50</td></tr></table>"
    )
    part2_html = (
        "<table><tr><td>Gadget</td><td>2</td><td>17.25</td></tr>"
        "<tr><td>Gizmo</td><td>7</td><td>3.10</td></tr></table>"
    )
    chunker = _chunker(
        monkeypatch,
        [
            TableChunk("Item Qty Price Widget 4 9.50", part1_html),
            TableChunk("Gadget 2 17.25 Gizmo 7 3.10", part2_html),
        ],
    )
    chunks = chunker.chunk_elements(
        [
            TableChunk("Item Qty Price Widget 4 9.50", part1_html),
            TableChunk("Gadget 2 17.25 Gizmo 7 3.10", part2_html),
        ]
    )
    assert chunks[0].text.split("\n")[0] == "Item | Qty | Price"
    assert chunks[1].text.split("\n")[0] == "Item | Qty | Price"
    assert "Gadget | 2 | 17.25" in chunks[1].text
    for chunk in chunks:
        assert len(chunk.text) <= chunker.max_characters


def test_without_html_unchanged(monkeypatch):
    chunker = _chunker(monkeypatch, [Table("Item Qty Price Widget 4 9.50")])
    chunks = chunker.chunk_elements([Table("Item Qty Price Widget 4 9.50")])
    assert chunks[0].text == "Item Qty Price Widget 4 9.50"
    assert chunker._get_element_text(NarrativeText("Some prose.")) == "Some prose."


def test_parent_window_keeps_rows():
    table = Table(HEADER_FLAT, HEADER_HTML)
    rendered = render_element_table_text(table)[0]
    document_text = "\n".join([rendered, "Following paragraph about widgets."])
    chunk = ProcessedChunk(
        text=rendered, metadata={"element_type": "Table"}, chunk_index=0
    )
    compute_parent_windows([chunk], document_text, window_chars=6000)
    assert chunk.parent_window_start is not None
    assert chunk.parent_window_end is not None
    window = document_text[chunk.parent_window_start : chunk.parent_window_end]
    assert "Widget |  | 9.50" in window
    assert "Item | Qty | Price" in window


def test_parent_window_keeps_rows_via_processor_join():
    # AC5 wiring: document_text is built by the processor's own join
    # over _element_searchable_text, not hand-assembled here, so the
    # parent window locates the rendered rows the chunker emits.
    table = Table(HEADER_FLAT, HEADER_HTML)
    prose = NarrativeText("Following paragraph about widgets.")
    document_text = "\n".join(
        _element_searchable_text(element) for element in [table, prose]
    )
    assert "Widget |  | 9.50" in document_text
    assert "Item Qty Price Widget 9.50" not in document_text
    assert _element_searchable_text(prose) == "Following paragraph about widgets."
    chunk = ProcessedChunk(
        text=document_text.split("\n")[0] + "\n" + "Widget |  | 9.50",
        metadata={"element_type": "Table"},
        chunk_index=0,
    )
    compute_parent_windows([chunk], document_text, window_chars=6000)
    assert chunk.parent_window_start is not None
    window = document_text[chunk.parent_window_start : chunk.parent_window_end]
    assert "Widget |  | 9.50" in window
    assert "Item | Qty | Price" in window


def test_parent_window_finds_split_part():
    # The second part repeats the header, so its full text is not
    # contiguous in document_text (header appears once); the window
    # must still anchor on a data row.
    part1 = (
        "<table><tr><th>Item</th><th>Qty</th><th>Price</th></tr>"
        "<tr><td>Widget</td><td>4</td><td>9.50</td></tr></table>"
    )
    part2 = (
        "<table><tr><td>Gadget</td><td>2</td><td>17.25</td></tr></table>"
    )
    document_text = render_element_table_text(
        Table("Item Qty Price Widget 4 9.50", part1)
    )[0] + "\n" + render_element_table_text(
        TableChunk("Gadget 2 17.25", part2)
    )[0]
    chunk = ProcessedChunk(
        text="Item | Qty | Price\nGadget | 2 | 17.25",
        metadata={"element_type": "TableChunk"},
        chunk_index=1,
    )
    compute_parent_windows([chunk], document_text, window_chars=6000)
    assert chunk.parent_window_start is not None
    window = document_text[chunk.parent_window_start : chunk.parent_window_end]
    assert "Gadget | 2 | 17.25" in window


def test_distinct_consecutive_tables_keep_own_headers(monkeypatch):
    first = (
        "<table><tr><th>Item</th><th>Qty</th></tr>"
        "<tr><td>Widget</td><td>4</td></tr></table>"
    )
    second = (
        "<table><tr><th>Name</th><th>Age</th></tr>"
        "<tr><td>Alice</td><td>30</td></tr></table>"
    )
    chunker = _chunker(
        monkeypatch,
        [Table("Item Qty Widget 4", first), Table("Name Age Alice 30", second)],
    )
    chunks = chunker.chunk_elements(
        [Table("Item Qty Widget 4", first), Table("Name Age Alice 30", second)]
    )
    assert chunks[0].text.split("\n")[0] == "Item | Qty"
    assert chunks[1].text.split("\n")[0] == "Name | Age"
    assert "Alice | 30" in chunks[1].text


def test_colspan_keeps_columns():
    html = (
        "<table><tr><th>A</th><th>B</th><th>C</th></tr>"
        '<tr><td colspan="2">X</td><td>Z</td></tr></table>'
    )
    rendered = render_table_rows(html, "A B C X Z")
    assert rendered.split("\n")[1] == "X |  | Z"


def test_empty_first_cell_does_not_merge_next_chunk(monkeypatch):
    html = (
        "<table><tr><th>Item</th><th>Price</th></tr>"
        "<tr><td></td><td>9.50</td></tr></table>"
    )
    chunker = _chunker(
        monkeypatch,
        [Table("Item Price 9.50", html), NarrativeText("Following prose.")],
    )
    chunks = chunker.chunk_elements(
        [Table("Item Price 9.50", html), NarrativeText("Following prose.")]
    )
    assert len(chunks) == 2
    assert chunks[1].text == "Following prose."


def test_split_part_keeps_present_text_when_header_would_overflow(monkeypatch):
    part1 = (
        "<table><tr><th>Item</th><th>Qty</th><th>Price</th></tr>"
        "<tr><td>Widget</td><td>4</td><td>9.50</td></tr></table>"
    )
    part2 = "<table><tr><td>Gadget</td><td>2</td><td>17.25</td></tr></table>"
    monkeypatch.setattr(
        "unstructured.chunking.title.chunk_by_title",
        lambda elements, **kwargs: [
            TableChunk("Item Qty Price Widget 4 9.50", part1),
            TableChunk("Gadget 2 17.25", part2),
        ],
    )
    chunker = SemanticChunker(chunk_size_chars=30)
    chunks = chunker.chunk_elements(
        [
            TableChunk("Item Qty Price Widget 4 9.50", part1),
            TableChunk("Gadget 2 17.25", part2),
        ]
    )
    # Header + first data row exceed the 30-char limit: present text
    # for both the header-first part and the data-row part.
    assert chunks[0].text == "Item Qty Price Widget 4 9.50"
    assert chunks[1].text == "Gadget 2 17.25"


def test_no_words_lost():
    # HTML drops the second line of a multi-line cell; the plain text
    # still has it, so rendering must not lose the word.
    html = (
        "<table><tr><th>Item</th><th>Note</th></tr>"
        "<tr><td>Widget</td><td>first line</td></tr></table>"
    )
    plain = "Item Note Widget first line second line"
    assert render_table_rows(html, plain) == plain
    # When the HTML carries every word, rows are kept.
    html_full = (
        "<table><tr><th>Item</th><th>Note</th></tr>"
        "<tr><td>Widget</td><td>first line second line</td></tr></table>"
    )
    rendered = render_table_rows(html_full, plain)
    assert rendered.split("\n")[1] == "Widget | first line second line"


def test_no_html_table_keeps_flat_text():
    assert render_table_rows("", "Item Qty Price") == "Item Qty Price"
    assert render_table_rows("<p>not a table</p>", "Item Qty Price") == "Item Qty Price"


@pytest.mark.parametrize("bad", ["<table><tr><td>unclosed", None])
def test_malformed_html_keeps_flat_text(bad):
    assert render_table_rows(bad or "", "Item Qty Price") == "Item Qty Price"
