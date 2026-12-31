"""
Semantic chunking service using unstructured.chunking.title.chunk_by_title.
Preserves tables and code blocks while creating semantically meaningful chunks.
"""
from __future__ import annotations

import enum
import logging
import math
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, List, Optional

from app.services.content_classifiers import is_toc_only_text, is_toc_text
from app.services.store_utils import cosine_similarity as _cosine_similarity_shared

if TYPE_CHECKING:
    from unstructured.documents.elements import Element

logger = logging.getLogger(__name__)


@dataclass
class ProcessedChunk:
    """
    Represents a processed chunk of document content.

    Attributes:
        text: The chunk text content (may include contextual prefix if contextual chunking is enabled)
        metadata: Dictionary containing section title, element type, and other metadata
        chunk_index: Sequential index of this chunk in the document
        chunk_uid: Unique identifier for windowing (format: file_id_chunk_index)
        original_indices: List of original chunk indices if merged (for tracking)
        raw_text: Original chunk text before any contextual enrichment (preserved for evidence display)
        parent_window_start: Character offset into the source document where the parent window begins.
            Populated by compute_parent_windows(); None for chunks not yet backfilled.
        parent_window_end: Character offset into the source document where the parent window ends.
        chunk_position: Sequential position of this chunk within its parent document (same as chunk_index
            after merge post-processing).
    """

    text: str
    metadata: dict
    chunk_index: int
    chunk_uid: Optional[str] = None
    original_indices: List[int] = field(default_factory=list)
    raw_text: Optional[str] = None
    # Parent-document retrieval fields (Issue #12)
    parent_window_start: Optional[int] = None
    parent_window_end: Optional[int] = None
    chunk_position: Optional[int] = None


class _TableHTMLParser(HTMLParser):
    """Collect table rows/cells from a parser ``text_as_html`` fragment.

    Each row is ``(is_header, cells)``: a row counts as a header row
    only when every cell is a ``<th>``, which is what distinguishes a
    new table's header from a split part's first data row.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: List[tuple[bool, List[str]]] = []
        self._row: Optional[List[str]] = None
        self._row_is_header = True
        self._cell_parts: Optional[List[str]] = None
        self._cell_is_header = False
        self._cell_colspan = 1

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "tr":
            self._row = []
            self._row_is_header = True
        elif tag in ("td", "th") and self._row is not None:
            self._cell_parts = []
            self._cell_is_header = tag == "th"
            if not self._cell_is_header:
                self._row_is_header = False
            self._cell_colspan = 1
            for name, value in attrs:
                if name == "colspan":
                    try:
                        self._cell_colspan = max(1, int(value))
                    except (TypeError, ValueError):
                        self._cell_colspan = 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell_parts is not None and self._row is not None:
            # A colspan cell spans several columns: keep the text in the
            # first and empty fields for the rest, so later values stay
            # under their own columns.
            self._row.append(" ".join(self._cell_parts).strip())
            self._row.extend([""] * (self._cell_colspan - 1))
            self._cell_parts = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append((self._row_is_header, self._row))
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell_parts is not None:
            self._cell_parts.append(data)


def _table_words(text: str) -> dict[str, int]:
    """Word multiset of a text, ignoring ``|`` row separators."""
    counts: dict[str, int] = {}
    for token in re.split(r"[\s|]+", text.replace("|", " | ")):
        if token:
            counts[token] = counts.get(token, 0) + 1
    return counts


def render_table_rows_from_html(
    text_as_html: str, plain_text: str
) -> Optional[tuple[str, bool]]:
    """Render HTML table rows, or None when the present text must be kept.

    Returns ``(rendered_text, first_row_is_header)``. Returns None when
    the HTML carries no rows or drops a word the plain text has (the
    pinned parser removes text after a line break inside a cell) —
    never lose a word.
    """
    parser = _TableHTMLParser()
    try:
        parser.feed(text_as_html or "")
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML keeps present text
        return None
    if not parser.rows:
        return None
    rendered = "\n".join(" | ".join(cells) for _is_header, cells in parser.rows)
    rendered_words = _table_words(rendered)
    for word, count in _table_words(plain_text).items():
        if rendered_words.get(word, 0) < count:
            return None
    return rendered, parser.rows[0][0]


def render_table_rows(text_as_html: str, plain_text: str) -> str:
    """Render a table's HTML as one `` | ``-joined line per row.

    Empty cells are kept as empty fields, so each value stays under its
    own column instead of shifting left when the flat parser text drops
    them. Falls back to ``plain_text`` when the HTML cannot be rendered
    without losing a word.
    """
    rendered = render_table_rows_from_html(text_as_html, plain_text)
    return rendered[0] if rendered is not None else plain_text


def render_element_table_text(element: Any) -> Optional[tuple[str, bool]]:
    """Row-per-line text for a Table/TableChunk element carrying HTML.

    Returns ``(text, first_row_is_header)`` only when HTML rendering was
    actually used; None for every other element (or a table element
    without usable HTML), so callers keep the element's present text.
    """
    if type(element).__name__ not in ("Table", "TableChunk"):
        return None
    metadata = getattr(element, "metadata", None)
    text_as_html = getattr(metadata, "text_as_html", None)
    if not text_as_html:
        return None
    return render_table_rows_from_html(text_as_html, str(element))


def filter_toc_chunks(
    chunks: List[ProcessedChunk], *, toc_indices: Optional[set[int]] = None
) -> List[ProcessedChunk]:
    """Drop table-of-contents chunks at FINAL-output granularity (issue #1162 AC5).

    A chunk whose text classifies wholly as a TOC block is not retrievable
    knowledge; mixed chunks (TOC lines plus substantive prose) survive.
    Applied once at every chunker's final return — after all merging and on
    every fallback path — so the emitted set, ``chunk_index``,
    ``total_chunks``, and the downstream ``files.chunk_count`` all reflect
    the filtered list. Existing files re-filter on their next
    recompile/reindex (no auto-rechunk).
    """
    if toc_indices is None:
        kept = [c for c in chunks if not is_toc_text(c.text)]
    else:
        kept = [c for c in chunks if c.chunk_index not in toc_indices]
    if len(kept) == len(chunks):
        return chunks
    renumbered = []
    for new_idx, chunk in enumerate(kept):
        chunk.chunk_index = new_idx
        chunk.metadata["chunk_index"] = new_idx
        chunk.metadata["total_chunks"] = len(kept)
        renumbered.append(chunk)
    return renumbered


@dataclass(frozen=True, slots=True)
class PlainTextMetadata:
    section: Optional[str]
    filename: Optional[str]


@dataclass(frozen=True, slots=True)
class PlainTextElement:
    """Parser-neutral element for plain text when Unstructured is unavailable."""

    text: str
    category: str
    metadata: PlainTextMetadata

    def __str__(self) -> str:
        return self.text


def partition_plain_text(
    text: str,
    *,
    markdown: bool = False,
    filename: Optional[str] = None,
    section_title: Optional[str] = None,
) -> List[PlainTextElement]:
    """Split UTF-8 text into ordered paragraphs and Markdown ATX headings."""
    elements: List[PlainTextElement] = []
    paragraph: List[str] = []
    fence = ""

    def add_paragraph() -> None:
        if paragraph:
            elements.append(
                PlainTextElement(
                    "\n".join(paragraph),
                    "NarrativeText",
                    PlainTextMetadata(section_title, filename),
                )
            )
            paragraph.clear()

    for line in text.split("\n"):
        heading = ""
        if markdown:
            content = line.lstrip(" ")
            if len(line) - len(content) < 4:
                first = content[:1]
                if first in ("`", "~"):
                    tail = content.lstrip(first)
                    marker = content[: len(content) - len(tail)]
                    if len(marker) >= 3:
                        if not fence:
                            add_paragraph()
                            fence = marker
                        elif marker.startswith(fence) and not tail.strip():
                            fence = ""
                        paragraph.append(line)
                        if not fence:
                            add_paragraph()
                        continue
                if not fence:
                    marker, separator, title = content.replace("\t", " ", 1).partition(" ")
                    if separator and 1 <= len(marker) <= 6 and marker == "#" * len(marker):
                        heading = title.strip()
        if heading:
            add_paragraph()
            section_title = heading
            elements.append(
                PlainTextElement(
                    line, "Title", PlainTextMetadata(section_title, filename)
                )
            )
        elif fence or line.strip():
            paragraph.append(line)
        else:
            add_paragraph()
    add_paragraph()
    return elements


class SemanticChunker:
    """
    Semantic chunker using unstructured's title-based chunking.

    Uses character-based parameters directly for chunking.
    Preserves tables and code blocks by keeping element text intact.
    """

    def __init__(
        self,
        chunk_size_chars: int = 2000,
        chunk_overlap_chars: int = 200,
        max_merge_chars: int = 8192,
    ):
        """
        Initialize the semantic chunker.

        Args:
            chunk_size_chars: Target chunk size in characters
            chunk_overlap_chars: Overlap between chunks in characters
            max_merge_chars: Maximum characters when merging chunks (default 8192)
        """
        self.chunk_size = chunk_size_chars
        self.chunk_overlap = chunk_overlap_chars
        self.max_merge_chars = max_merge_chars

        # Use character counts directly
        self.max_characters = chunk_size_chars
        self.new_after_n_chars = chunk_size_chars
        self.overlap = chunk_overlap_chars

    def _get_element_text(self, element: Element) -> str:
        """
        Extract text from an element, preserving tables and code blocks.

        Args:
            element: Unstructured Element object

        Returns:
            String representation of the element's content
        """
        # Get the element text
        text = str(element)

        # For tables and code blocks, ensure we preserve the full content
        element_type = type(element).__name__
        if element_type in ("Table", "CodeSnippet"):
            # These elements should be kept intact
            return text

        return text

    def _get_element_metadata(self, element: Element) -> dict:
        """
        Extract metadata from an unstructured element.

        Args:
            element: Unstructured Element object

        Returns:
            Dictionary containing element metadata
        """
        metadata = {
            "element_type": type(element).__name__,
            "category": getattr(element, "category", None),
        }

        # Extract section title if available
        if hasattr(element, "metadata") and element.metadata:
            element_meta = element.metadata
            if hasattr(element_meta, "section") and element_meta.section:
                metadata["section_title"] = element_meta.section
            elif hasattr(element_meta, "page_name") and element_meta.page_name:
                metadata["section_title"] = element_meta.page_name
            elif hasattr(element_meta, "filename") and element_meta.filename:
                metadata["section_title"] = element_meta.filename
            if getattr(element_meta, "page_number", None):
                metadata["page_number"] = element_meta.page_number
            if getattr(element_meta, "filename", None):
                metadata["source_file"] = element_meta.filename
            bbox = self._capture_bbox(element_meta)
            if bbox is not None:
                metadata["chunk_bbox"] = bbox

        # Try to get text as title if it's a Title element
        if metadata["element_type"] == "Title" and hasattr(element, "text"):
            metadata["section_title"] = element.text

        return metadata

    @staticmethod
    def _capture_bbox(element_metadata: Any) -> Optional[dict]:
        """Reduce unstructured ``coordinates.points`` to an axis-aligned bbox.

        ``coordinates.points`` is a tuple of ``(x, y)`` corner pairs; this
        returns ``{"left","top","right","bottom"}`` or ``None`` when coordinates
        are absent/malformed (merged CompositeElement chunks frequently drop
        them, and unstructured is stubbed in CI). Issue #396.
        """
        coords = getattr(element_metadata, "coordinates", None)
        if coords is None:
            return None
        points = getattr(coords, "points", None)
        if not points or len(points) < 2:
            return None
        try:
            xs = [float(p[0]) for p in points]
            ys = [float(p[1]) for p in points]
        except (TypeError, ValueError, IndexError):
            return None
        return {
            "left": min(xs),
            "top": min(ys),
            "right": max(xs),
            "bottom": max(ys),
        }

    def _is_preserve_element(self, element: Element) -> bool:
        """
        Check if an element should be preserved intact (not split).

        Args:
            element: Unstructured Element object

        Returns:
            True if element should be preserved as-is
        """
        element_type = type(element).__name__
        return element_type in ("Table", "CodeSnippet", "TableChunk")

    def chunk_elements(self, elements: List[Element]) -> List[ProcessedChunk]:
        """
        Chunk document elements using title-based semantic chunking.

        Args:
            elements: List of unstructured document elements

        Returns:
            List of ProcessedChunk objects with text, metadata, and index
        """
        if not elements:
            return []

        if isinstance(elements[0], PlainTextElement):
            return self._chunk_plain_elements(elements)
        # Rich elements need the title chunker to preserve their structure.
        # Its import failure maps to PARSER_UNAVAILABLE during ingestion.
        from unstructured.chunking.title import chunk_by_title

        # Use unstructured's chunk_by_title for semantic chunking
        # This respects document structure (titles, headers) when creating chunks
        chunks = chunk_by_title(
            elements,
            max_characters=self.max_characters,
            new_after_n_chars=self.new_after_n_chars,
            overlap=self.overlap,
            overlap_all=True,
        )

        processed_chunks = []

        # Split-table header repetition (issue #1515 AC2): chunk_by_title
        # can split one table into consecutive TableChunk parts whose
        # HTML starts at data rows. A part whose first row is a <th>
        # header row starts a new table and sets the header; a part
        # whose first row is data repeats the previous table's header,
        # unless the repeated candidate would exceed the chunk limit,
        # in which case the part keeps its present text. A table that
        # fell back to flat text (no usable HTML) never sets a header.
        table_header: Optional[str] = None
        for idx, chunk in enumerate(chunks):
            # Get chunk text
            chunk_text = str(chunk)
            rendered = render_element_table_text(chunk)
            if rendered is not None:
                table_text, first_row_is_header = rendered
                rows = table_text.split("\n")
                if first_row_is_header:
                    table_header = rows[0] if rows else table_header
                    if len(table_text) <= self.max_characters:
                        chunk_text = table_text
                    # else: keep the present text of this part (the
                    # header is still recorded for following parts)
                elif table_header is not None and rows:
                    candidate = table_header + "\n" + table_text
                    if len(candidate) <= self.max_characters:
                        chunk_text = candidate
                    # else: keep the present (flat) text of this part
                else:
                    chunk_text = table_text
            else:
                table_header = None

            # Extract metadata from the chunk
            metadata = self._get_element_metadata(chunk)
            if rendered is not None:
                # Rendered rows are already complete per chunk; the
                # post-processor must not merge them on a leading-pipe
                # empty first cell (see _post_process_chunks).
                metadata["table_rendered"] = True
            metadata["chunk_index"] = idx
            metadata["total_chunks"] = len(chunks)

            processed_chunk = ProcessedChunk(
                text=chunk_text, metadata=metadata, chunk_index=idx
            )

            processed_chunks.append(processed_chunk)

        # Post-process chunks to merge those that split inside code blocks or tables
        processed_chunks = self._post_process_chunks(processed_chunks)

        # Issue #1162 AC5: one final-output TOC filter (after all merging), so
        # the emitted set and its indices are TOC-free.
        return filter_toc_chunks(processed_chunks)

    def _chunk_plain_elements(self, elements: List[Element]) -> List[ProcessedChunk]:
        limit = max(1, self.max_characters)
        # One long paragraph can otherwise make degenerate overlap settings
        # yield nearly identical chunks while advancing only one character.
        overlap = max(0, min(self.overlap, limit // 2))
        chunks: List[ProcessedChunk] = []
        toc_indices: set[int] = set()
        previous_contains_body = False
        previous_spans_sections = False
        previous_is_fragment = False

        for element in elements:
            text = self._get_element_text(element)
            if not text.strip():
                continue
            metadata = self._get_element_metadata(element)
            previous = chunks[-1] if chunks else None
            is_heading = metadata["category"] == "Title"
            source_is_toc = is_toc_only_text(text)
            if (
                previous is not None
                and len(previous.text) + 1 + len(text) <= limit
                and all(
                    metadata.get(key) == previous.metadata.get(key)
                    for key in ("source_file", "page_number", "chunk_bbox")
                )
            ):
                section = metadata.get("section_title")
                section_changed = is_heading or section != previous.metadata.get("section_title")
                spans_sections = previous_spans_sections or (
                    previous_contains_body and section_changed
                )
                joined = previous.text + "\n" + text
                incoming_toc = source_is_toc or (
                    is_heading and section and is_toc_only_text(section)
                )
                previous_toc = previous.chunk_index in toc_indices
                joins_toc = incoming_toc and (
                    previous_toc
                    or (
                        not previous_contains_body
                        and not previous_is_fragment
                        and not section_changed
                        and is_toc_only_text(joined)
                    )
                )
                if joins_toc or not (incoming_toc or previous_toc):
                    previous.text = joined
                    if joins_toc or (not previous_is_fragment and is_toc_only_text(joined)):
                        toc_indices.add(previous.chunk_index)
                    if spans_sections:
                        previous.metadata.pop("section_title", None)
                    elif section:
                        previous.metadata["section_title"] = section
                    previous_contains_body = previous_contains_body or not is_heading
                    previous_spans_sections = spans_sections
                    continue
            previous_contains_body = not is_heading
            previous_spans_sections = False
            start = 0
            while start < len(text):
                end = min(start + limit, len(text))
                if end < len(text):
                    # Prefer a line break, then a word boundary, provided the
                    # split leaves enough room to advance beyond the overlap.
                    boundary_start = start + limit // 2 + 1
                    boundary = text.rfind("\n", boundary_start, end)
                    if boundary < 0:
                        boundary = text.rfind(" ", boundary_start, end)
                    if boundary >= 0:
                        end = boundary + 1
                index = len(chunks)
                chunks.append(
                    ProcessedChunk(text[start:end], {**metadata, "chunk_index": index}, index)
                )
                # Classify the source element before splitting. A fragment can
                # lose the opening fence or other context needed by the classifier.
                if source_is_toc:
                    toc_indices.add(index)
                previous_is_fragment = start > 0 or end < len(text)
                if end == len(text):
                    break
                start = end - overlap

        for chunk in chunks:
            chunk.metadata["total_chunks"] = len(chunks)
        return filter_toc_chunks(chunks, toc_indices=toc_indices)

    def _post_process_chunks(
        self, chunks: List[ProcessedChunk]
    ) -> List[ProcessedChunk]:
        """
        Merge chunks that split inside code blocks or tables.

        Args:
            chunks: List of ProcessedChunk objects from chunk_by_title

        Returns:
            List of ProcessedChunk objects with code blocks and tables preserved
        """
        merged = []
        pending = None

        for chunk in chunks:
            text = chunk.text

            if pending:
                # Try to merge pending with current
                merged_text = pending.text + "\n" + text
                if len(merged_text) <= self.max_merge_chars:
                    # Track original indices from both chunks
                    original_indices = list(pending.original_indices)
                    if chunk.original_indices:
                        original_indices.extend(chunk.original_indices)
                    else:
                        original_indices.append(chunk.chunk_index)

                    pending = ProcessedChunk(
                        text=merged_text,
                        metadata={**pending.metadata, **chunk.metadata, "merged": True},
                        chunk_index=pending.chunk_index,
                        original_indices=original_indices,
                    )
                    text = pending.text
                else:
                    merged.append(pending)
                    pending = None

            # Check if this chunk ends inside code block or table
            code_fence_count = text.count("```")
            lines = text.split("\n")
            last_line = lines[-1] if lines else ""

            in_code_block = code_fence_count % 2 == 1
            # Rendered table rows (issue #1515) are complete per chunk;
            # an empty first cell makes the last line start with "|",
            # which must not trigger the markdown-table merge.
            in_table = (
                last_line.strip().startswith("|")
                and not chunk.metadata.get("table_rendered")
            )

            if in_code_block or in_table:
                # Store original indices for tracking
                if pending is None:
                    if chunk.original_indices:
                        original_indices = chunk.original_indices
                    else:
                        original_indices = [chunk.chunk_index]
                    pending = ProcessedChunk(
                        text=text,
                        metadata=dict(chunk.metadata),
                        chunk_index=chunk.chunk_index,
                        original_indices=original_indices,
                    )
                else:
                    # Continue building pending
                    pass
            else:
                if pending:
                    merged.append(pending)
                    pending = None
                else:
                    merged.append(chunk)

        if pending:
            merged.append(pending)

        # Re-index the merged chunks
        for idx, chunk in enumerate(merged):
            chunk.chunk_index = idx

        return merged

    def chunk_text(
        self, text: str, section_title: Optional[str] = None
    ) -> List[ProcessedChunk]:
        """
        Chunk plain text content.

        Args:
            text: Text content to chunk
            section_title: Optional section title for metadata

        Returns:
            List of ProcessedChunk objects
        """
        try:
            from unstructured.partition.text import partition_text
        except ImportError:
            elements = partition_plain_text(text, section_title=section_title)
            return self._chunk_plain_elements(elements)

        # Partition the text into elements
        elements = partition_text(text=text)

        # Add section title to metadata if provided
        if section_title:
            for element in elements:
                if hasattr(element, "metadata") and element.metadata:
                    element.metadata.section = section_title

        return self.chunk_elements(elements)


class ThresholdType(enum.Enum):
    PERCENTILE = "percentile"
    STDDEV = "stddev"
    GRADIENT = "gradient"


class EmbeddingSemanticChunker:
    """
    Semantic chunker using embeddings and similarity-based breakpoints.

    Uses sentence embeddings to detect semantic boundaries based on
    similarity thresholds (percentile, standard deviation, or gradient).
    """

    def __init__(
        self,
        embedding_service: Any,
        threshold_type: ThresholdType = ThresholdType.PERCENTILE,
        threshold_value: float = 0.8,
        min_chunk_size: int = 100,
        max_chunk_size: int = 2000,
        window_size: int = 2,
        max_merge_chars: int = 8192,
    ):
        """
        Initialize the embedding-based semantic chunker.

        Args:
            embedding_service: Embedding service to use for generating embeddings
            threshold_type: Method for determining breakpoints (percentile, stddev, gradient)
            threshold_value: Threshold value for breakpoint detection
            min_chunk_size: Minimum number of characters for a chunk
            max_chunk_size: Maximum number of characters for a chunk
            window_size: Window size for comparing sentence embeddings
            max_merge_chars: Maximum characters when merging a below-minimum
                boundary fragment into a neighboring chunk (issue #513 W6);
                a fragment that cannot merge within this bound is emitted as
                its own (short) chunk instead of being discarded.
        """
        self.embedding_service = embedding_service
        self.threshold_type = threshold_type
        self.threshold_value = threshold_value
        self.min_chunk_size = min_chunk_size
        self.max_chunk_size = max_chunk_size
        self.window_size = window_size
        self.max_merge_chars = max_merge_chars

        # Fallback chunker for text that exceeds max_chunk_size
        self._fallback_chunker = SemanticChunker(
            chunk_size_chars=max_chunk_size, chunk_overlap_chars=min_chunk_size // 2
        )

    def _split_into_sentences(self, text: str) -> List[str]:
        """
        Split text into sentences using simple rules.

        Args:
            text: Text to split into sentences

        Returns:
            List of sentences
        """
        import re

        # Simple sentence splitting on period, exclamation, question mark
        # followed by space and uppercase letter
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text.strip())

        # Clean up and filter empty sentences
        sentences = [s.strip() for s in sentences if s.strip()]

        return sentences

    def _cosine_similarity(self, vec1: List[float], vec2: List[float]) -> float:
        """Calculate cosine similarity between two vectors.

        Delegates to the shared helper (F3-5). NOTE: the previous inline copy
        had no length guard and silently truncated to the shorter vector via
        zip(); the shared helper returns 0.0 on length mismatch, fixing that
        divergence.
        """
        return _cosine_similarity_shared(vec1, vec2)

    def _calculate_breakpoints(self, similarities: List[float]) -> List[int]:
        """
        Calculate breakpoint indices based on similarity drops.

        Args:
            similarities: List of cosine similarities between consecutive sentences

        Returns:
            List of breakpoint indices
        """
        if not similarities:
            return []

        breakpoints = []

        if self.threshold_type == ThresholdType.PERCENTILE:
            # Use percentile-based threshold
            sorted_sims = sorted(similarities)
            idx = int((1 - self.threshold_value) * len(sorted_sims))
            idx = max(0, min(idx, len(sorted_sims) - 1))
            threshold = sorted_sims[idx]

            for i, sim in enumerate(similarities):
                if sim < threshold:
                    breakpoints.append(i)

        elif self.threshold_type == ThresholdType.STDDEV:
            # Use mean - (threshold_value * stddev) as threshold
            mean_sim = sum(similarities) / len(similarities)
            variance = sum((s - mean_sim) ** 2 for s in similarities) / len(
                similarities
            )
            stddev = math.sqrt(variance)
            threshold = mean_sim - (self.threshold_value * stddev)

            for i, sim in enumerate(similarities):
                if sim < threshold:
                    breakpoints.append(i)

        elif self.threshold_type == ThresholdType.GRADIENT:
            # Use gradient-based breakpoint detection
            # Find points where similarity drops significantly compared to neighbors
            for i in range(len(similarities)):
                # Calculate local gradient
                prev_sim = similarities[i - 1] if i > 0 else similarities[i]
                curr_sim = similarities[i]

                gradient = prev_sim - curr_sim

                if gradient > self.threshold_value:
                    breakpoints.append(i)

        return breakpoints

    async def chunk_text(
        self,
        text: str,
        section_title: Optional[str] = None,
        *,
        fallback_elements: Optional[List[Element]] = None,
    ) -> List[ProcessedChunk]:
        """
        Chunk plain text content using embeddings-based semantic chunking.

        Args:
            text: Text content to chunk
            section_title: Optional section title for metadata
            fallback_elements: Parsed elements to reuse if embedding-based
                chunking falls back, preserving structure and source metadata.

        Returns:
            List of ProcessedChunk objects
        """
        # Split text into sentences
        sentences = self._split_into_sentences(text)

        if len(sentences) <= 1:
            # Not enough sentences for semantic chunking, use fallback
            return self._fallback_chunk_text(text, section_title, fallback_elements)

        # Create windows of sentences for embedding
        windows = []
        for i in range(len(sentences)):
            start = max(0, i - self.window_size + 1)
            end = min(len(sentences), i + self.window_size)
            window = " ".join(sentences[start:end])
            windows.append(window)

        # Get embeddings for all windows
        try:
            embeddings = await self.embedding_service.embed_batch(windows)
        except Exception as e:
            logger.warning(
                f"Failed to generate embeddings for semantic chunking: {e}. Using fallback chunker."
            )
            return self._fallback_chunk_text(text, section_title, fallback_elements)

        # Calculate similarities between consecutive windows
        similarities = []
        for i in range(len(embeddings) - 1):
            sim = self._cosine_similarity(embeddings[i], embeddings[i + 1])
            similarities.append(sim)

        # Calculate breakpoints
        breakpoints = self._calculate_breakpoints(similarities)

        # Create chunks based on breakpoints
        chunk_texts: List[str] = []
        current_chunk_sentences: List[str] = []
        current_chunk_length = 0

        for i, sentence in enumerate(sentences):
            sentence_length = len(sentence)

            # Check if we need to start a new chunk
            should_break = (
                i - 1 in breakpoints  # Natural semantic breakpoint
                or (
                    current_chunk_length > 0
                    and current_chunk_length + sentence_length > self.max_chunk_size
                )
            )

            if should_break and current_chunk_sentences:
                # Start a new chunk. Below-minimum fragments are never
                # discarded here (issue #513 W6 / RC-13): chunking may
                # regroup source text but must not delete it. Short boundary
                # fragments are merged into a neighboring chunk below when
                # the merge fits the max-merge bound, else kept standalone.
                chunk_texts.append(" ".join(current_chunk_sentences))
                current_chunk_sentences = [sentence]
                current_chunk_length = sentence_length
            else:
                current_chunk_sentences.append(sentence)
                current_chunk_length += sentence_length

        # Add remaining sentences as final chunk (same never-drop rule)
        if current_chunk_sentences:
            chunk_texts.append(" ".join(current_chunk_sentences))

        # Merge below-minimum fragments into an adjacent chunk when the merge
        # fits the max-merge bound; otherwise the fragment is emitted as its
        # own (short) chunk — coverage wins over size aesthetics.
        merged_texts: List[str] = []
        for text in chunk_texts:
            if merged_texts and (
                len(merged_texts[-1]) < self.min_chunk_size
                or len(text) < self.min_chunk_size
            ):
                candidate = f"{merged_texts[-1]} {text}"
                if len(candidate) <= self.max_merge_chars:
                    merged_texts[-1] = candidate
                    continue
            merged_texts.append(text)

        chunks = []
        for chunk_idx, chunk_text in enumerate(merged_texts):
            metadata = {
                "section_title": section_title,
                "chunk_index": chunk_idx,
                "total_chunks": 0,  # Will be updated later
                "element_type": "SemanticChunk",
            }

            chunk = ProcessedChunk(
                text=chunk_text, metadata=metadata, chunk_index=chunk_idx
            )
            chunks.append(chunk)

        # Update total_chunks in metadata
        for chunk in chunks:
            chunk.metadata["total_chunks"] = len(chunks)

        # If no chunks were created, use fallback
        if not chunks:
            return self._fallback_chunk_text(text, section_title, fallback_elements)

        # Issue #1162 AC5: final-output TOC filter on the assembly path; the
        # fallback paths filter inside SemanticChunker.chunk_elements.
        return filter_toc_chunks(chunks)

    def _fallback_chunk_text(
        self,
        text: str,
        section_title: Optional[str] = None,
        elements: Optional[List[Element]] = None,
    ) -> List[ProcessedChunk]:
        """
        Fallback chunking using SemanticChunker.

        Args:
            text: Text content to chunk
            section_title: Optional section title for metadata
            elements: Parsed document elements when available.

        Returns:
            List of ProcessedChunk objects
        """
        if elements is None:
            chunks = self._fallback_chunker.chunk_text(text, section_title)
        else:
            chunks = self._fallback_chunker.chunk_elements(elements)

        # Update metadata to indicate fallback was used
        for chunk in chunks:
            chunk.metadata["semantic_chunk_fallback"] = True

        return chunks

    def chunk_elements(self, elements: List[Element]) -> List[ProcessedChunk]:
        """
        Chunk document elements using embedding-based semantic chunking.

        Note: This method requires async context to run properly.
        For sync contexts, use chunk_text or SemanticChunker.chunk_elements.

        Args:
            elements: List of unstructured document elements

        Returns:
            List of ProcessedChunk objects (requires await to populate)
        """
        # Combine all element text
        "\n\n".join(str(el) for el in elements if str(el).strip())

        # This is a sync method, so we can't await chunk_text
        # Return empty list to indicate this needs async handling
        logger.warning(
            "chunk_elements requires async context. Use chunk_text instead or run in async context."
        )
        return []


def compute_parent_windows(
    chunks: List[ProcessedChunk],
    source_text: str,
    window_chars: int = 6000,
) -> List[ProcessedChunk]:
    """Compute parent window offsets for each chunk within the source document (Issue #12).

    For each chunk, locates the chunk text inside *source_text* and records a
    ``parent_window_start`` / ``parent_window_end`` that spans up to *window_chars*
    characters centred on the chunk.  The matched small chunk is later rendered with
    ``[[MATCH: …]]`` markers inside this window when ``parent_retrieval_enabled=True``.

    Strategy:
    - Search uses ``raw_text`` (pre-enrichment) when available, falling back to
      ``text``.  Enriched text may include a contextual prefix that is not present
      in the source, so raw_text is a safer search target.
    - Searches forward from the previous chunk's found position to avoid O(n²) worst
      case on large documents (chunks are ordered).
    - If a chunk cannot be located (e.g. enriched text differs too much), the offsets
      remain ``None``; parent retrieval degrades gracefully to the small-chunk text.

    Args:
        chunks: Processed chunks from the semantic chunker.
        source_text: Full source document text (plain text, pre-enrichment).
        window_chars: Target width of the parent window in characters.

    Returns:
        The same list of chunks, mutated in-place with parent_window_start/end and
        chunk_position set.  Returns the list for chaining convenience.
    """
    if not chunks or not source_text:
        return chunks

    half = window_chars // 2
    doc_len = len(source_text)
    search_cursor = 0  # Advance forward to keep O(n) overall

    for position, chunk in enumerate(chunks):
        chunk.chunk_position = position

        # Prefer raw_text for locating within source (contextual prefix not in source)
        search_text = (chunk.raw_text or chunk.text or "").strip()
        if not search_text:
            continue

        # Try to find the chunk text from the current cursor forward
        idx = source_text.find(search_text, search_cursor)
        if idx == -1 and search_cursor > 0:
            # Retry from the beginning in case of out-of-order or overlap
            idx = source_text.find(search_text, 0)

        if idx == -1:
            # Split-table parts repeat the header row (issue #1515), so
            # the full chunk text is not contiguous in the source, whose
            # document_text carries the header once. Anchor on a data
            # row of the chunk instead; the window still spans the row
            # and its neighbours.
            for anchor in reversed(
                [line.strip() for line in search_text.split("\n") if line.strip()]
            ):
                idx = source_text.find(anchor, search_cursor)
                if idx == -1 and search_cursor > 0:
                    idx = source_text.find(anchor, 0)
                if idx != -1:
                    search_text = anchor
                    break

        if idx == -1:
            # Could not locate chunk in source — leave offsets as None
            logger.debug(
                "compute_parent_windows: chunk[%d] not found in source (len=%d); "
                "offsets left as None",
                position,
                doc_len,
            )
            continue

        chunk_end = idx + len(search_text)
        chunk_mid = (idx + chunk_end) // 2

        window_start = max(0, chunk_mid - half)
        window_end = min(doc_len, chunk_mid + half)

        # Widen if the chunk itself extends beyond the half-window
        if idx < window_start:
            window_start = max(0, idx - 100)
        if chunk_end > window_end:
            window_end = min(doc_len, chunk_end + 100)

        chunk.parent_window_start = window_start
        chunk.parent_window_end = window_end

        # Advance cursor past this match so the next chunk searches forward from here
        search_cursor = chunk_end

    return chunks
