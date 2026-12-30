"""Bounded, local-only extraction for non-macro OOXML Office documents.

The reader inspects package XML and never opens Office, follows a URL, evaluates
a formula, extracts an archive member to disk, or executes embedded content.
"""

from __future__ import annotations

import io
import math
import posixpath
import re
import stat
import zipfile
from pathlib import PurePath
from urllib.parse import urlsplit

from .office_models import (
    OfficeCell,
    OfficeDocumentError,
    OfficeDocumentLimitError,
    OfficeDocumentUnsafeError,
    OfficeExtractedBlock,
    OfficeExtraction,
    OfficeLimits,
    OfficeLocation,
    OfficeSheet,
    Scalar,
)

_NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_ROOT_METADATA_TYPES = frozenset({
    f"{_NS_REL}/metadata/core-properties",
    f"{_NS_REL}/metadata/thumbnail",
})
_NS_DOCX_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_FORBIDDEN_PART_MARKERS = (
    "/activex/",
    "/customui/",
    "/embeddings/",
    "/externallinks/",
    "/macrosheets/",
    "/dialogsheets/",
    "/querytables/",
    "/connections/",
)
_FORBIDDEN_REL_MARKERS = (
    "oleobject",
    "vbaproject",
    "activex",
    "package",
    "externallink",
    "querytable",
    "connection",
    "customui",
    "control",
)
_CELL_REF = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element, name: str) -> list:
    return [child for child in element if _local_name(child.tag) == name]


def _first(element, name: str):
    for child in element:
        if _local_name(child.tag) == name:
            return child
    return None


def _text(element) -> str:
    """Join Office text runs while preserving explicit tabs and line breaks."""

    parts: list[str] = []
    for node in element.iter():
        name = _local_name(node.tag)
        if name == "t" and node.text:
            parts.append(node.text)
        elif name == "tab":
            parts.append("\t")
        elif name in {"br", "cr"}:
            parts.append("\n")
    return "".join(parts)


def _safe_xml(data: bytes, part: str, limits: OfficeLimits):
    if len(data) > limits.max_member_bytes:
        raise OfficeDocumentLimitError(f"Office XML part is too large: {part}")
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise OfficeDocumentUnsafeError(f"DTD or entity declaration rejected in {part}")
    try:
        from defusedxml import ElementTree as SafeET
    except ImportError as exc:  # pragma: no cover - parser image wires this dependency
        raise OfficeDocumentError("safe Office extraction requires defusedxml") from exc
    try:
        return SafeET.fromstring(data)
    except Exception as exc:
        raise OfficeDocumentError(f"invalid Office XML in {part}") from exc


class _Budget:
    def __init__(self, limits: OfficeLimits) -> None:
        self.limits = limits
        self.text_chars = 0
        self.blocks = 0
        self.cells = 0

    def text(self, value: str) -> str:
        self.text_chars += len(value)
        if self.text_chars > self.limits.max_text_chars:
            raise OfficeDocumentLimitError("Office text exceeds the extraction limit")
        return value

    def block(self) -> None:
        self.blocks += 1
        if self.blocks > self.limits.max_blocks:
            raise OfficeDocumentLimitError("Office block count exceeds the extraction limit")

    def cell(self) -> None:
        self.cells += 1
        if self.cells > self.limits.max_cells:
            raise OfficeDocumentLimitError("Office cell count exceeds the extraction limit")


class _Package:
    def __init__(self, data: bytes, limits: OfficeLimits) -> None:
        self.limits = limits
        if not isinstance(data, bytes):
            raise OfficeDocumentError("Office content must be bytes")
        if len(data) > limits.max_input_bytes:
            raise OfficeDocumentLimitError("Office file exceeds the input byte limit")
        try:
            self.archive = zipfile.ZipFile(io.BytesIO(data), mode="r", allowZip64=False)
            entries = self.archive.infolist()
        except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError) as exc:
            raise OfficeDocumentError("file is not a valid Office ZIP package") from exc
        if len(entries) > limits.max_archive_entries:
            self.close()
            raise OfficeDocumentLimitError("Office package contains too many members")

        self.infos: dict[str, zipfile.ZipInfo] = {}
        expanded = 0
        for info in entries:
            name = info.filename
            lowered = name.lower()
            if (not name or "\x00" in name or "\\" in name or name.startswith("/")):
                self.close()
                raise OfficeDocumentUnsafeError("unsafe Office package member path")
            if any(part == ".." for part in name.split("/")):
                self.close()
                raise OfficeDocumentUnsafeError("Office package member path escapes its root")
            if name in self.infos:
                self.close()
                raise OfficeDocumentUnsafeError("duplicate Office package member")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                self.close()
                raise OfficeDocumentUnsafeError("symbolic links are not allowed in Office packages")
            if info.flag_bits & 0x1:
                self.close()
                raise OfficeDocumentUnsafeError("password-protected Office packages are not supported")
            if info.file_size > limits.max_member_bytes:
                self.close()
                raise OfficeDocumentLimitError(f"Office package member is too large: {name}")
            expanded += info.file_size
            if expanded > limits.max_expanded_bytes:
                self.close()
                raise OfficeDocumentLimitError("Office package expanded size exceeds the limit")
            if info.file_size and (info.compress_size == 0 or info.file_size > info.compress_size * limits.max_compression_ratio):
                self.close()
                raise OfficeDocumentLimitError(f"Office package member compression ratio is too high: {name}")
            if any(marker in f"/{lowered}" for marker in _FORBIDDEN_PART_MARKERS):
                self.close()
                raise OfficeDocumentUnsafeError("Office package contains macros, embedded objects, or external data")
            if lowered.endswith("vbaproject.bin") or lowered.endswith("activex.bin"):
                self.close()
                raise OfficeDocumentUnsafeError("Office package contains active content")
            self.infos[name] = info
        if "[Content_Types].xml" not in self.infos:
            self.close()
            raise OfficeDocumentError("Office package is missing its content types")

        content_types = self.read("[Content_Types].xml")
        if any(marker in content_types.lower() for marker in (b"macroenabled", b"vbaproject", b"activex", b"oleobject")):
            self.close()
            raise OfficeDocumentUnsafeError("macro-enabled or active Office content is not supported")
        self._scan_xml_parts()
        self.relationships: dict[str, dict[str, tuple[str, str, bool]]] = {}
        self._scan_relationships()

    def close(self) -> None:
        archive = getattr(self, "archive", None)
        if archive is not None:
            archive.close()

    def read(self, part: str) -> bytes:
        info = self.infos.get(part)
        if info is None:
            raise OfficeDocumentError(f"required Office part is missing: {part}")
        try:
            with self.archive.open(info, "r") as stream:
                raw = stream.read(self.limits.max_member_bytes + 1)
        except Exception as exc:
            raise OfficeDocumentError(f"could not read Office package member: {part}") from exc
        if len(raw) > self.limits.max_member_bytes:
            raise OfficeDocumentLimitError(f"Office package member is too large: {part}")
        return raw

    def xml(self, part: str):
        return _safe_xml(self.read(part), part, self.limits)

    def rels_part(self, source_part: str) -> str:
        return posixpath.join(posixpath.dirname(source_part), "_rels", posixpath.basename(source_part) + ".rels")

    def rels_for(self, source_part: str) -> dict[str, tuple[str, str, bool]]:
        return self.relationships.get(source_part, {})

    def _scan_relationships(self) -> None:
        rel_parts = [name for name in self.infos if name.endswith(".rels")]
        relationship_count = 0
        for rel_part in rel_parts:
            source_dir = posixpath.dirname(posixpath.dirname(rel_part))
            source_name = posixpath.basename(rel_part)[:-5]
            source_part = posixpath.join(source_dir, source_name) if source_dir else source_name
            root = self.xml(rel_part)
            mapped: dict[str, tuple[str, str, bool]] = {}
            for rel in root:
                if _local_name(rel.tag) != "Relationship":
                    continue
                relationship_count += 1
                if relationship_count > self.limits.max_relationships:
                    raise OfficeDocumentLimitError("Office package has too many relationships")
                rel_id = rel.attrib.get("Id", "")
                rel_type = rel.attrib.get("Type", "").lower()
                target = rel.attrib.get("Target", "")
                external = rel.attrib.get("TargetMode", "").lower() == "external"
                if not rel_id or not rel_type or not target or rel_id in mapped:
                    raise OfficeDocumentUnsafeError("Office package has a malformed relationship")
                # Ordinary Office files use "package" in the namespace of
                # their root metadata. These are internal references, distinct
                # from the relationship that embeds another Office package.
                root_metadata = rel_part == "_rels/.rels" and not external and rel_type in _ROOT_METADATA_TYPES
                if not root_metadata and any(marker in rel_type for marker in _FORBIDDEN_REL_MARKERS):
                    raise OfficeDocumentUnsafeError("Office package contains an unsafe relationship")
                if external:
                    parsed = urlsplit(target)
                    if not rel_type.endswith("/hyperlink") or parsed.scheme.lower() not in {"http", "https", "mailto"}:
                        raise OfficeDocumentUnsafeError("external package relationships are not allowed")
                    if parsed.scheme.lower() in {"http", "https"} and not parsed.netloc:
                        raise OfficeDocumentUnsafeError("external hyperlink has no host")
                else:
                    target_part = self.resolve_target(source_part, target)
                    if target_part not in self.infos:
                        raise OfficeDocumentError("Office relationship points to a missing package part")
                mapped[rel_id] = (target, rel_type, external)
            self.relationships[source_part] = mapped

    def _scan_xml_parts(self) -> None:
        forbidden_elements = (
            b"<w:altchunk", b"<altchunk", b"<o:oleobject", b"<oleobject",
            b"<p:oleobj", b"<oleobj", b"<p:control", b"<control",
            b"<c:externaldata", b"<externaldata", b"<ddelink", b"<querytable",
            b"<connection",
        )
        for part in self.infos:
            if not part.lower().endswith((".xml", ".rels")):
                continue
            raw = self.read(part)
            upper = raw.upper()
            if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
                raise OfficeDocumentUnsafeError(f"DTD or entity declaration rejected in {part}")
            lower = raw.lower()
            if any(marker in lower for marker in forbidden_elements):
                raise OfficeDocumentUnsafeError("Office package contains embedded or active XML content")

    @staticmethod
    def resolve_target(source_part: str, target: str) -> str:
        if "\\" in target or "\x00" in target:
            raise OfficeDocumentUnsafeError("unsafe relationship target")
        if target.startswith("/"):
            resolved = posixpath.normpath(target.lstrip("/"))
        else:
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source_part), target))
        if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
            raise OfficeDocumentUnsafeError("relationship target escapes the Office package")
        return resolved


def _external_link(package: _Package, part: str, rel_id: str) -> str | None:
    relation = package.rels_for(part).get(rel_id)
    if relation is None:
        return None
    target, rel_type, external = relation
    if external and rel_type.endswith("/hyperlink"):
        return target
    return None


def _word_paragraph_text(paragraph) -> str:
    return _text(paragraph)


def _word_heading_level(paragraph) -> int | None:
    ppr = _first(paragraph, "pPr")
    style = _first(ppr, "pStyle") if ppr is not None else None
    value = style.attrib.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val", "") if style is not None else ""
    if value.lower() == "title":
        return 1
    match = re.fullmatch(r"heading([1-6])", value, re.IGNORECASE)
    return int(match.group(1)) if match else None


def _append_text_block(
    blocks: list[OfficeExtractedBlock], budget: _Budget, kind: str, value: str, source: OfficeLocation, *, level: int | None = None
) -> None:
    value = budget.text(value)
    if not value.strip():
        return
    budget.block()
    blocks.append(OfficeExtractedBlock(kind=kind, text=value, source=source, level=level))


def _extract_docx(package: _Package, filename: str, limits: OfficeLimits) -> OfficeExtraction:
    part = "word/document.xml"
    root = package.xml(part)
    body = next((item for item in root.iter() if _local_name(item.tag) == "body"), None)
    if body is None:
        raise OfficeDocumentError("Word document has no document body")
    blocks: list[OfficeExtractedBlock] = []
    budget = _Budget(limits)
    paragraph_index = 0
    table_index = 0
    for child in body:
        kind = _local_name(child.tag)
        if kind == "p":
            text = _word_paragraph_text(child)
            heading = _word_heading_level(child)
            _append_text_block(
                blocks,
                budget,
                "heading" if heading else "paragraph",
                text,
                OfficeLocation(part=part, paragraph=paragraph_index),
                level=heading,
            )
            for hyperlink in (node for node in child.iter() if _local_name(node.tag) == "hyperlink"):
                rel_id = hyperlink.attrib.get(f"{{{_NS_DOCX_R}}}id", "")
                url = _external_link(package, part, rel_id)
                visible = _text(hyperlink)
                if url and visible:
                    budget.block()
                    blocks.append(
                        OfficeExtractedBlock(
                            kind="hyperlink",
                            text=budget.text(visible),
                            url=url,
                            source=OfficeLocation(part=part, paragraph=paragraph_index),
                        )
                    )
            paragraph_index += 1
        elif kind == "tbl":
            rows: list[list[Scalar]] = []
            for row_index, row in enumerate(_children(child, "tr")):
                if row_index >= limits.max_rows:
                    raise OfficeDocumentLimitError("Word table row limit exceeded")
                cells: list[Scalar] = []
                for column_index, cell in enumerate(_children(row, "tc")):
                    budget.cell()
                    if column_index >= limits.max_columns:
                        raise OfficeDocumentLimitError("Word table column limit exceeded")
                    cells.append("\n".join(_text(p) for p in _children(cell, "p")))
                    budget.text(str(cells[-1] or ""))
                rows.append(cells)
            if rows:
                budget.block()
                blocks.append(
                    OfficeExtractedBlock(
                        kind="table",
                        rows=rows,
                        source=OfficeLocation(part=part, table=table_index),
                    )
                )
            table_index += 1

    for note_part in ("word/footnotes.xml", "word/endnotes.xml"):
        if note_part not in package.infos:
            continue
        notes_root = package.xml(note_part)
        note_index = 0
        for note in notes_root.iter():
            if _local_name(note.tag) not in {"footnote", "endnote"}:
                continue
            text = "\n".join(_text(p) for p in note.iter() if _local_name(p.tag) == "p")
            if text.strip():
                _append_text_block(blocks, budget, "note", text, OfficeLocation(part=note_part, paragraph=note_index))
            note_index += 1

    warnings: list[str] = []
    if "word/comments.xml" in package.infos:
        warnings.append("Word comments were omitted from extracted text.")
    return OfficeExtraction(format="docx", filename=filename, blocks=blocks, warnings=warnings)


def _col_number(letters: str) -> int:
    value = 0
    for letter in letters:
        value = value * 26 + ord(letter) - ord("A") + 1
    return value


def _parse_xlsx_scalar(raw: str | None, value_type: str, shared_strings: list[str]) -> Scalar:
    if raw is None:
        return None
    if value_type == "s":
        try:
            return shared_strings[int(raw)]
        except (ValueError, IndexError) as exc:
            raise OfficeDocumentError("invalid shared string reference in workbook") from exc
    if value_type == "b":
        if raw not in {"0", "1"}:
            raise OfficeDocumentError("invalid Boolean cell in workbook")
        return raw == "1"
    if value_type in {"str", "e", "d"}:
        return raw
    try:
        number = float(raw)
    except ValueError:
        return raw
    if not math.isfinite(number):
        raise OfficeDocumentUnsafeError("non-finite workbook cell value")
    return int(number) if number.is_integer() else number


def _extract_xlsx(package: _Package, filename: str, limits: OfficeLimits) -> OfficeExtraction:
    workbook_part = "xl/workbook.xml"
    workbook = package.xml(workbook_part)
    rels = package.rels_for(workbook_part)
    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in package.infos:
        shared_root = package.xml("xl/sharedStrings.xml")
        for item in shared_root:
            if _local_name(item.tag) == "si":
                shared_strings.append(_text(item))
                if len(shared_strings) > limits.max_cells:
                    raise OfficeDocumentLimitError("workbook has too many shared strings")

    sheets: list[OfficeSheet] = []
    blocks: list[OfficeExtractedBlock] = []
    budget = _Budget(limits)
    warnings: list[str] = []
    sheets_node = next((item for item in workbook.iter() if _local_name(item.tag) == "sheets"), None)
    if sheets_node is None:
        raise OfficeDocumentError("workbook has no sheets")
    for sheet_node in _children(sheets_node, "sheet"):
        if len(sheets) >= limits.max_sheets:
            raise OfficeDocumentLimitError("workbook sheet limit exceeded")
        name = sheet_node.attrib.get("name", "")
        state = sheet_node.attrib.get("state", "visible")
        rel_id = sheet_node.attrib.get(f"{{{_NS_DOCX_R}}}id", "")
        relation = rels.get(rel_id)
        if relation is None or relation[2]:
            raise OfficeDocumentUnsafeError("workbook sheet relationship is invalid")
        sheet_part = package.resolve_target(workbook_part, relation[0])
        root = package.xml(sheet_part)
        cells: list[OfficeCell] = []
        max_row = 0
        max_column = 0
        for row in (node for node in root.iter() if _local_name(node.tag) == "row"):
            for cell in _children(row, "c"):
                address = cell.attrib.get("r", "")
                match = _CELL_REF.fullmatch(address)
                if match is None:
                    raise OfficeDocumentUnsafeError("workbook contains an invalid cell reference")
                column = _col_number(match.group(1))
                row_number = int(match.group(2))
                if row_number > limits.max_rows or column > limits.max_columns:
                    raise OfficeDocumentLimitError("workbook row or column limit exceeded")
                budget.cell()
                max_row = max(max_row, row_number)
                max_column = max(max_column, column)
                formula_node = _first(cell, "f")
                value_node = _first(cell, "v")
                value_type = cell.attrib.get("t", "n")
                inline_node = _first(cell, "is")
                raw_value = value_node.text if value_node is not None else None
                formula_text = formula_node.text if formula_node is not None else None
                if formula_node is not None and not formula_text:
                    shared_index = formula_node.attrib.get("si")
                    formula_text = f"SHARED_FORMULA[{shared_index}]" if shared_index is not None else "ARRAY_FORMULA"
                    warnings.append("Some shared or array formula expressions were represented by their OOXML type; none were evaluated.")
                formula = ("=" + formula_text) if formula_node is not None else None
                if inline_node is not None:
                    parsed_value: Scalar = _text(inline_node)
                else:
                    parsed_value = _parse_xlsx_scalar(raw_value, value_type, shared_strings)
                cached_value: Scalar = _parse_xlsx_scalar(raw_value, value_type, shared_strings) if formula else None
                if isinstance(parsed_value, str):
                    budget.text(parsed_value)
                if formula:
                    budget.text(formula)
                cells.append(OfficeCell(coordinate=address, value=None if formula else parsed_value, formula=formula, cached_value=cached_value))
        sheet = OfficeSheet(
            name=name,
            state=state,
            source_part=sheet_part,
            max_row=max_row,
            max_column=max_column,
            cells=cells,
        )
        sheets.append(sheet)

        for target, relationship_type, external in package.rels_for(sheet_part).values():
            if not external and relationship_type.endswith("/chart"):
                chart_part = package.resolve_target(sheet_part, target)
                blocks.append(_chart_summary(package, chart_part, budget, sheet_name=name))

        hyperlinks_node = next((node for node in root.iter() if _local_name(node.tag) == "hyperlinks"), None)
        if hyperlinks_node is not None:
            sheet_rels = package.rels_for(sheet_part)
            for hyperlink in _children(hyperlinks_node, "hyperlink"):
                rel_id = hyperlink.attrib.get(f"{{{_NS_DOCX_R}}}id", "")
                relation = sheet_rels.get(rel_id)
                if relation and relation[2] and relation[1].endswith("/hyperlink"):
                    ref = hyperlink.attrib.get("ref", "")
                    budget.block()
                    blocks.append(
                        OfficeExtractedBlock(
                            kind="hyperlink",
                            text=budget.text(ref),
                            url=relation[0],
                            source=OfficeLocation(part=sheet_part, sheet=name, coordinate=ref),
                        )
                    )

    return OfficeExtraction(format="xlsx", filename=filename, blocks=blocks, sheets=sheets, warnings=warnings)


def _chart_summary(
    package: _Package,
    chart_part: str,
    budget: _Budget,
    *,
    slide_index: int | None = None,
    shape_index: int | None = None,
    sheet_name: str | None = None,
) -> OfficeExtractedBlock:
    root = package.xml(chart_part)
    title_node = next((node for node in root.iter() if _local_name(node.tag) == "title"), None)
    title = _text(title_node) if title_node is not None else "Chart"
    lines = [title]
    series_index = 0
    for series in (node for node in root.iter() if _local_name(node.tag) == "ser"):
        series_index += 1
        values: list[str] = []
        for cache in series.iter():
            name = _local_name(cache.tag)
            if name in {"strCache", "numCache"}:
                values.extend(
                    point.text or ""
                    for point in cache.iter()
                    if _local_name(point.tag) == "v" and point.text is not None
                )
        lines.append(f"Series {series_index}: " + ", ".join(values[:100]))
    if series_index == 0:
        lines.append("Chart data is linked to package cells; cached values were unavailable.")
    summary = "\n".join(lines)
    budget.block()
    return OfficeExtractedBlock(
        kind="chart",
        text=budget.text(summary),
        source=OfficeLocation(part=chart_part, slide=slide_index, shape=shape_index, sheet=sheet_name),
    )


def _extract_pptx(package: _Package, filename: str, limits: OfficeLimits) -> OfficeExtraction:
    presentation_part = "ppt/presentation.xml"
    presentation = package.xml(presentation_part)
    presentation_rels = package.rels_for(presentation_part)
    slide_ids = [node for node in presentation.iter() if _local_name(node.tag) == "sldId"]
    if len(slide_ids) > limits.max_slides:
        raise OfficeDocumentLimitError("presentation slide limit exceeded")

    blocks: list[OfficeExtractedBlock] = []
    budget = _Budget(limits)
    for slide_index, slide_id in enumerate(slide_ids, start=1):
        rel_id = slide_id.attrib.get(f"{{{_NS_DOCX_R}}}id", "")
        relation = presentation_rels.get(rel_id)
        if relation is None or relation[2]:
            raise OfficeDocumentUnsafeError("slide relationship is invalid")
        slide_part = package.resolve_target(presentation_part, relation[0])
        slide_root = package.xml(slide_part)
        budget.block()
        blocks.append(
            OfficeExtractedBlock(
                kind="slide",
                text=f"Slide {slide_index}",
                source=OfficeLocation(part=slide_part, slide=slide_index),
            )
        )
        slide_rels = package.rels_for(slide_part)
        shape_index = 0
        for node in slide_root.iter():
            name = _local_name(node.tag)
            if name == "sp":
                shape_index += 1
                text_body = next((item for item in node if _local_name(item.tag) == "txBody"), None)
                if text_body is None:
                    continue
                paragraphs = [item for item in text_body if _local_name(item.tag) == "p"]
                shape_title = False
                for descendant in node.iter():
                    if _local_name(descendant.tag) == "ph" and descendant.attrib.get("type") in {"title", "ctrTitle"}:
                        shape_title = True
                        break
                for paragraph_index, paragraph in enumerate(paragraphs):
                    text = _text(paragraph)
                    if text.strip():
                        _append_text_block(
                            blocks,
                            budget,
                            "heading" if shape_title and paragraph_index == 0 else "paragraph",
                            text,
                            OfficeLocation(part=slide_part, slide=slide_index, shape=shape_index, paragraph=paragraph_index),
                            level=1 if shape_title and paragraph_index == 0 else None,
                        )
                    for run in (item for item in paragraph.iter() if _local_name(item.tag) == "r"):
                        hyperlink = next((item for item in run if _local_name(item.tag) == "hlinkClick"), None)
                        if hyperlink is None:
                            continue
                        rel_id = hyperlink.attrib.get(f"{{{_NS_DOCX_R}}}id", "")
                        target = _external_link(package, slide_part, rel_id)
                        visible = _text(run)
                        if target and visible:
                            budget.block()
                            blocks.append(
                                OfficeExtractedBlock(
                                    kind="hyperlink",
                                    text=budget.text(visible),
                                    url=target,
                                    source=OfficeLocation(part=slide_part, slide=slide_index, shape=shape_index),
                                )
                            )
            elif name == "tbl":
                shape_index += 1
                table_rows: list[list[Scalar]] = []
                for row_index, row in enumerate(_children(node, "tr")):
                    if row_index >= limits.max_rows:
                        raise OfficeDocumentLimitError("slide table row limit exceeded")
                    values: list[Scalar] = []
                    for column_index, cell in enumerate(_children(row, "tc")):
                        if column_index >= limits.max_columns:
                            raise OfficeDocumentLimitError("slide table column limit exceeded")
                        budget.cell()
                        value = _text(cell)
                        budget.text(value)
                        values.append(value)
                    table_rows.append(values)
                if table_rows:
                    budget.block()
                    blocks.append(
                        OfficeExtractedBlock(
                            kind="table",
                            rows=table_rows,
                            source=OfficeLocation(part=slide_part, slide=slide_index, shape=shape_index),
                        )
                    )
            elif name == "chart":
                rel_id = node.attrib.get(f"{{{_NS_DOCX_R}}}id", "")
                chart_relation = slide_rels.get(rel_id)
                if chart_relation and not chart_relation[2] and "/chart" in chart_relation[1]:
                    chart_part = package.resolve_target(slide_part, chart_relation[0])
                    blocks.append(
                        _chart_summary(
                            package,
                            chart_part,
                            budget,
                            slide_index=slide_index,
                            shape_index=shape_index,
                        )
                    )

        notes_part = next(
            (
                package.resolve_target(slide_part, target)
                for target, rel_type, external in slide_rels.values()
                if not external and rel_type.endswith("/notesSlide")
            ),
            None,
        )
        if notes_part and notes_part in package.infos:
            notes_root = package.xml(notes_part)
            note_text = "\n".join(
                _text(paragraph)
                for paragraph in notes_root.iter()
                if _local_name(paragraph.tag) == "p" and _text(paragraph).strip()
            )
            if note_text.strip():
                _append_text_block(
                    blocks,
                    budget,
                    "note",
                    note_text,
                    OfficeLocation(part=notes_part, slide=slide_index),
                )
    return OfficeExtraction(format="pptx", filename=filename, blocks=blocks)


def extract_office_document(
    data: bytes,
    filename: str,
    *,
    limits: OfficeLimits | None = None,
) -> OfficeExtraction:
    """Extract DOCX, XLSX, or PPTX structure without activating package content.

    ``filename`` is used only for extension validation and response metadata. The
    function returns source parts, paragraph/table/cell/slide coordinates,
    formulas and cached formula values separately. Formulas are never evaluated.
    """

    limits = limits or OfficeLimits()
    suffix = PurePath(filename).suffix.lower()
    format_name = suffix[1:] if suffix.startswith(".") else ""
    if format_name not in {"docx", "xlsx", "pptx"}:
        raise OfficeDocumentError("supported Office inputs are DOCX, XLSX, and PPTX")
    package = _Package(data, limits)
    try:
        if format_name == "docx":
            if "word/document.xml" not in package.infos:
                raise OfficeDocumentError("file extension does not match a Word document")
            return _extract_docx(package, filename, limits)
        if format_name == "xlsx":
            if "xl/workbook.xml" not in package.infos:
                raise OfficeDocumentError("file extension does not match a workbook")
            return _extract_xlsx(package, filename, limits)
        if "ppt/presentation.xml" not in package.infos:
            raise OfficeDocumentError("file extension does not match a presentation")
        return _extract_pptx(package, filename, limits)
    except OfficeDocumentError:
        raise
    except (KeyError, ValueError, TypeError, zipfile.BadZipFile) as exc:
        raise OfficeDocumentError("Office package structure is malformed") from exc
    finally:
        package.close()
