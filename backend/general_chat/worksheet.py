"""Small, deterministic calculations on owner-selected workbook or CSV ranges."""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .office_models import OfficeLimits

_REFERENCE = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,4})")
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,3})?")


class Calculation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sheet: str = Field(default="", max_length=128)
    cells: str = Field(pattern=r"^[A-Za-z]{1,3}[1-9][0-9]{0,4}:[A-Za-z]{1,3}[1-9][0-9]{0,4}$")
    operation: Literal["sum", "mean", "min", "max", "count"]


def _xy(reference: str) -> tuple[int, int]:
    match = _REFERENCE.fullmatch(reference.upper())
    if not match:
        raise ValueError("Invalid cell address")
    col = 0
    for c in match[1]:
        col = col * 26 + ord(c) - 64
    return col, int(match[2])


def calculate(name: str, data: bytes, request: Calculation) -> dict[str, str | int]:
    left, right = request.cells.upper().split(":")
    x1, y1 = _xy(left)
    x2, y2 = _xy(right)
    area = (x2 - x1 + 1) * (y2 - y1 + 1)
    if x1 > x2 or y1 > y2 or x2 > 256 or y2 > 20_000 or not 0 < area <= 10_000:
        raise ValueError("Unsupported range")
    values: list[Decimal] = []
    excluded = 0

    def collect(value: object) -> None:
        nonlocal excluded
        if value is None or isinstance(value, bool):
            excluded += 1
            return
        text = str(value).strip()
        if len(text) > 80 or not _NUMBER.fullmatch(text):
            excluded += 1
            return
        try:
            number = Decimal(text)
            if abs(number.adjusted()) > 100 or len(number.as_tuple().digits) > 30:
                raise ValueError("Number exceeds precision limit")
            values.append(number)
        except InvalidOperation as exc:
            raise ValueError("Invalid decimal") from exc

    suffix = PurePosixPath(name).suffix.lower()
    if suffix == ".xlsx":
        from .office_extract import extract_office_document

        document = extract_office_document(data, name, limits=OfficeLimits(max_cells=12_000))
        sheets = [s for s in document.sheets if s.name == request.sheet and s.state == "visible"]
        if len(sheets) != 1 or document.truncated:
            raise ValueError("Select a visible, complete worksheet")
        for cell in sheets[0].cells:
            x, y = _xy(cell.coordinate)
            if x1 <= x <= x2 and y1 <= y <= y2:
                # Cached formula results can be stale. Never silently use one.
                if cell.formula:
                    raise ValueError("Select source values rather than formulas")
                collect(cell.value)
    elif suffix == ".csv" and not request.sheet:
        reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        for y, row in enumerate(reader, start=1):
            if y > y2:
                break
            if y >= y1:
                for value in row[x1 - 1:x2]:
                    collect(value)
    else:
        raise ValueError("A CSV or workbook is required")
    if len(values) + excluded > area or (not values and request.operation != "count"):
        raise ValueError("Select a range containing numbers")
    with localcontext() as context:
        context.prec = 250
        total = sum(values, Decimal())
        if request.operation == "mean":
            context.prec = 30
            result = total / len(values)
        elif request.operation == "count":
            result = Decimal(len(values))
        elif request.operation == "min":
            result = min(values)
        elif request.operation == "max":
            result = max(values)
        else:
            result = total
        return {
            "sheet": request.sheet, "cells": request.cells.upper(), "operation": request.operation,
            "value": format(result, "f"), "numbers": len(values), "omitted": area - len(values),
            "method": "Blanks, booleans and nonnumeric cells excluded. Formulas are never evaluated.",
        }
