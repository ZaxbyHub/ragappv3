"""JSON-safe models shared by the local Office reader and author."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Annotated, Literal, TypeAlias
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

OfficeFormat: TypeAlias = Literal["docx", "xlsx", "pptx", "pdf", "csv"]
Scalar: TypeAlias = str | int | float | bool | None


def _validate_text(value: str, *, field_name: str) -> str:
    if any(ord(character) < 32 and character not in "\t\n\r" for character in value):
        raise ValueError(f"{field_name} cannot contain control characters")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field_name} must contain valid Unicode text") from exc
    return value


class OfficeDocumentError(ValueError):
    """Base class for safe, user-correctable Office document errors."""


class OfficeDocumentLimitError(OfficeDocumentError):
    """The input or requested output exceeded a documented quota."""


class OfficeDocumentUnsafeError(OfficeDocumentError):
    """The package contains active, external, or structurally unsafe content."""


class OfficeAuthoringError(OfficeDocumentError):
    """The requested document could not be represented safely."""


class OfficeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class OfficeLimits(OfficeModel):
    """Hard limits applied before and during local OOXML extraction."""

    max_input_bytes: int = Field(default=32 * 1024 * 1024, ge=1, le=128 * 1024 * 1024)
    max_archive_entries: int = Field(default=2048, ge=1, le=8192)
    max_member_bytes: int = Field(default=8 * 1024 * 1024, ge=1, le=32 * 1024 * 1024)
    max_expanded_bytes: int = Field(default=64 * 1024 * 1024, ge=1, le=256 * 1024 * 1024)
    max_compression_ratio: int = Field(default=100, ge=1, le=1000)
    max_relationships: int = Field(default=10_000, ge=1, le=100_000)
    max_text_chars: int = Field(default=1_000_000, ge=1, le=5_000_000)
    max_blocks: int = Field(default=50_000, ge=1, le=200_000)
    max_sheets: int = Field(default=100, ge=1, le=500)
    max_rows: int = Field(default=20_000, ge=1, le=100_000)
    max_columns: int = Field(default=256, ge=1, le=1024)
    max_cells: int = Field(default=100_000, ge=1, le=500_000)
    max_slides: int = Field(default=200, ge=1, le=1000)


class OfficeLocation(OfficeModel):
    """A stable source location inside the original package."""

    part: str
    paragraph: int | None = None
    table: int | None = None
    row: int | None = None
    column: int | None = None
    slide: int | None = None
    shape: int | None = None
    sheet: str | None = None
    coordinate: str | None = None


class OfficeExtractedBlock(OfficeModel):
    kind: Literal["heading", "paragraph", "table", "hyperlink", "slide", "note", "chart"]
    text: str | None = None
    url: str | None = None
    rows: list[list[Scalar]] | None = None
    level: int | None = None
    source: OfficeLocation


class OfficeCell(OfficeModel):
    coordinate: str
    value: Scalar = None
    formula: str | None = None
    cached_value: Scalar = None


class OfficeSheet(OfficeModel):
    name: str
    state: str = "visible"
    source_part: str
    max_row: int = 0
    max_column: int = 0
    cells: list[OfficeCell] = Field(default_factory=list, max_length=500_000)


class OfficeExtraction(OfficeModel):
    """Bounded, JSON-serializable structure extracted from one Office file."""

    format: Literal["docx", "xlsx", "pptx"]
    filename: str
    blocks: list[OfficeExtractedBlock] = Field(default_factory=list, max_length=200_000)
    sheets: list[OfficeSheet] = Field(default_factory=list, max_length=500)
    warnings: list[str] = Field(default_factory=list, max_length=100)
    truncated: bool = False


class HeadingBlock(OfficeModel):
    type: Literal["heading"]
    text: str = Field(min_length=1, max_length=20_000)
    level: int = Field(default=1, ge=1, le=6)

    @field_validator("text")
    @classmethod
    def safe_heading(cls, value: str) -> str:
        return _validate_text(value, field_name="heading")


class ParagraphBlock(OfficeModel):
    type: Literal["paragraph"]
    text: str = Field(min_length=1, max_length=50_000)

    @field_validator("text")
    @classmethod
    def safe_paragraph(cls, value: str) -> str:
        return _validate_text(value, field_name="paragraph")


class TableBlock(OfficeModel):
    type: Literal["table"]
    title: str | None = Field(default=None, max_length=500)
    columns: list[str] = Field(min_length=1, max_length=64)
    rows: list[list[Scalar]] = Field(default_factory=list, max_length=20_000)
    sum_columns: list[str] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def validate_rows_and_totals(self) -> "TableBlock":
        if len(self.rows) * len(self.columns) > 100_000:
            raise ValueError("table cell count exceeds 100,000")
        if any(not column.strip() for column in self.columns):
            raise ValueError("table column names must not be blank")
        for column in self.columns:
            _validate_text(column, field_name="table column")
        if self.title is not None:
            _validate_text(self.title, field_name="table title")
        if len(set(self.columns)) != len(self.columns):
            raise ValueError("table column names must be unique")
        if len(set(self.sum_columns)) != len(self.sum_columns):
            raise ValueError("sum_columns must not contain duplicates")
        if any(len(row) != len(self.columns) for row in self.rows):
            raise ValueError("every table row must match the number of columns")
        if any(column not in self.columns for column in self.sum_columns):
            raise ValueError("sum_columns must name existing table columns")
        for row in self.rows:
            for value in row:
                if isinstance(value, float) and not math.isfinite(value):
                    raise ValueError("table numbers must be finite")
                if isinstance(value, str):
                    if len(value) > 10_000:
                        raise ValueError("table text cells are limited to 10,000 characters")
                    _validate_text(value, field_name="table cell")
        return self


class LinkBlock(OfficeModel):
    type: Literal["link"]
    label: str = Field(min_length=1, max_length=1000)
    url: str = Field(min_length=1, max_length=2048)

    @field_validator("label")
    @classmethod
    def safe_label(cls, value: str) -> str:
        return _validate_text(value, field_name="link label")

    @field_validator("url")
    @classmethod
    def validate_safe_url(cls, value: str) -> str:
        parsed = urlsplit(value.strip())
        if parsed.scheme.lower() not in {"http", "https", "mailto"}:
            raise ValueError("links must use http, https, or mailto")
        if parsed.scheme.lower() in {"http", "https"} and not parsed.netloc:
            raise ValueError("web links must include a host")
        if any(ord(character) < 32 for character in value):
            raise ValueError("links cannot contain control characters")
        return value.strip()


class ChartSeries(OfficeModel):
    name: str = Field(min_length=1, max_length=128)
    values: list[int | float] = Field(min_length=1, max_length=100)

    @field_validator("values")
    @classmethod
    def validate_finite_values(cls, values: list[int | float]) -> list[int | float]:
        if any(isinstance(value, float) and not math.isfinite(value) for value in values):
            raise ValueError("chart values must be finite")
        if any(isinstance(value, bool) for value in values):
            raise ValueError("chart values must be numbers, not booleans")
        return values

    @field_validator("name")
    @classmethod
    def safe_series_name(cls, value: str) -> str:
        return _validate_text(value, field_name="chart series name")


class ChartBlock(OfficeModel):
    type: Literal["chart"]
    title: str = Field(min_length=1, max_length=500)
    chart_type: Literal["bar", "line"] = "bar"
    categories: list[str] = Field(min_length=1, max_length=100)
    series: list[ChartSeries] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def validate_series_lengths(self) -> "ChartBlock":
        _validate_text(self.title, field_name="chart title")
        for category in self.categories:
            if len(category) > 500:
                raise ValueError("chart labels are limited to 500 characters")
            _validate_text(category, field_name="chart label")
        if any(len(item.values) != len(self.categories) for item in self.series):
            raise ValueError("each chart series must have one value per category")
        return self


AuthoringBlock: TypeAlias = Annotated[
    HeadingBlock | ParagraphBlock | TableBlock | LinkBlock | ChartBlock,
    Field(discriminator="type"),
]


class SheetSpec(OfficeModel):
    name: str = Field(min_length=1, max_length=31)
    columns: list[str] = Field(min_length=1, max_length=64)
    rows: list[list[Scalar]] = Field(default_factory=list, max_length=20_000)
    sum_columns: list[str] = Field(default_factory=list, max_length=64)
    chart: ChartBlock | None = None

    @model_validator(mode="after")
    def validate_table(self) -> "SheetSpec":
        if len(self.rows) * len(self.columns) > 100_000:
            raise ValueError("sheet cell count exceeds 100,000")
        if any(character in self.name for character in "[]:*?/\\") or self.name.endswith("'"):
            raise ValueError("sheet name contains an Excel-reserved character")
        _validate_text(self.name, field_name="sheet name")
        if any(not column.strip() for column in self.columns):
            raise ValueError("sheet column names must not be blank")
        for column in self.columns:
            _validate_text(column, field_name="sheet column")
        if len(set(self.columns)) != len(self.columns):
            raise ValueError("sheet column names must be unique")
        if any(len(row) != len(self.columns) for row in self.rows):
            raise ValueError("every sheet row must match the number of columns")
        if any(column not in self.columns for column in self.sum_columns):
            raise ValueError("sum_columns must name existing sheet columns")
        if len(set(self.sum_columns)) != len(self.sum_columns):
            raise ValueError("sum_columns must not contain duplicates")
        if self.chart and len(self.chart.categories) > 100:
            raise ValueError("charts are limited to 100 categories")
        for row in self.rows:
            if any(isinstance(value, float) and not math.isfinite(value) for value in row):
                raise ValueError("sheet numbers must be finite")
            for value in row:
                if isinstance(value, str):
                    if len(value) > 10_000:
                        raise ValueError("sheet text cells are limited to 10,000 characters")
                    _validate_text(value, field_name="sheet cell")
        return self


class SlideSpec(OfficeModel):
    title: str = Field(min_length=1, max_length=500)
    blocks: list[AuthoringBlock] = Field(default_factory=list, max_length=100)

    @field_validator("title")
    @classmethod
    def safe_slide_title(cls, value: str) -> str:
        return _validate_text(value, field_name="slide title")


class OfficeAuthoringSpec(OfficeModel):
    """Strict HTTP-safe input model for the local document author."""

    format: OfficeFormat
    title: str = Field(min_length=1, max_length=500)
    blocks: list[AuthoringBlock] = Field(default_factory=list, max_length=500)
    sheets: list[SheetSpec] = Field(default_factory=list, max_length=100)
    slides: list[SlideSpec] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def validate_format_payload(self) -> "OfficeAuthoringSpec":
        _validate_text(self.title, field_name="document title")
        total_cells = 0
        for block in self.blocks:
            if isinstance(block, TableBlock):
                total_cells += len(block.rows) * len(block.columns)
        for sheet in self.sheets:
            total_cells += len(sheet.rows) * len(sheet.columns)
        if total_cells > 100_000:
            raise ValueError("authoring request is limited to 100,000 table cells")
        chart_count = sum(isinstance(block, ChartBlock) for block in self.blocks)
        chart_count += sum(bool(sheet.chart) for sheet in self.sheets)
        chart_count += sum(isinstance(block, ChartBlock) for slide in self.slides for block in slide.blocks)
        if chart_count > 12:
            raise ValueError("authoring request is limited to 12 charts")
        if len({sheet.name.casefold() for sheet in self.sheets}) != len(self.sheets):
            raise ValueError("sheet names must be unique")
        if self.format == "xlsx" and not (self.sheets or any(isinstance(block, TableBlock) for block in self.blocks)):
            raise ValueError("XLSX output requires at least one table or sheet")
        if self.format == "csv" and not any(isinstance(block, TableBlock) for block in self.blocks):
            raise ValueError("CSV output requires a table block")
        if self.format == "pptx" and not (self.slides or self.blocks):
            raise ValueError("PPTX output requires at least one slide or content block")
        if self.slides and self.format != "pptx":
            raise ValueError("slides are only valid for PPTX output")
        if self.sheets and self.format != "xlsx":
            raise ValueError("sheets are only valid for XLSX output")
        if self.format == "csv" and sum(isinstance(block, TableBlock) for block in self.blocks) != 1:
            raise ValueError("CSV output requires exactly one table block")
        if self.format == "csv" and any(not isinstance(block, TableBlock) for block in self.blocks):
            raise ValueError("CSV supports a single table block")
        return self

    @field_validator("title")
    @classmethod
    def safe_document_title(cls, value: str) -> str:
        return _validate_text(value, field_name="document title")


@dataclass(frozen=True, slots=True)
class OfficeArtifact:
    """A downloadable document plus safe response metadata."""

    filename: str
    media_type: str
    data: bytes
    format: OfficeFormat
    warnings: tuple[str, ...] = ()

    def metadata(self) -> dict[str, str | int]:
        """Return JSON-safe metadata; callers stream ``data`` as the body."""

        import hashlib

        return {
            "filename": self.filename,
            "media_type": self.media_type,
            "format": self.format,
            "content_length": len(self.data),
            "sha256": hashlib.sha256(self.data).hexdigest(),
        }
