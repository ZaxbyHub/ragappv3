"""Deterministic worksheet and parser worker behavior for General Chat."""

from __future__ import annotations

import base64
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from general_chat import local_media, media_decode, parser
from general_chat.worksheet import Calculation, calculate


def _xlsx(*, formula: bool = False) -> bytes:
    formula_xml = "<f>1+2</f><v>3</v>" if formula else "<v>3</v>"
    parts = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/></Types>',
        "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>3.25</t></is></c><c r="B1">{formula_xml}</c></row></sheetData></worksheet>',
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return stream.getvalue()


def test_csv_calculation_keeps_decimal_precision_and_reports_omissions() -> None:
    request = Calculation(cells="A1:C2", operation="sum")
    result = calculate("values.csv", b"0.1,0.2,notes\n1.005,,x\n", request)
    assert result == {
        "sheet": "", "cells": "A1:C2", "operation": "sum", "value": "1.305",
        "numbers": 3, "omitted": 3,
        "method": "Blanks, booleans and nonnumeric cells excluded. Formulas are never evaluated.",
    }
    assert calculate("values.csv", b"x,y\n", Calculation(cells="A1:B1", operation="count"))["value"] == "0"


def test_workbook_values_are_used_but_formula_cells_are_rejected() -> None:
    request = Calculation(sheet="Data", cells="A1:A1", operation="sum")
    assert calculate("values.xlsx", _xlsx(), request)["value"] == "3.25"
    with pytest.raises(ValueError, match="rather than formulas"):
        calculate("values.xlsx", _xlsx(formula=True), Calculation(sheet="Data", cells="B1:B1", operation="sum"))


def test_calculation_rejects_ranges_and_non_numeric_precision_abuse() -> None:
    with pytest.raises(ValueError, match="Unsupported range"):
        calculate("a.csv", b"1", Calculation(cells="B1:A1", operation="sum"))
    with pytest.raises(ValueError, match="precision limit"):
        calculate("a.csv", ("9" * 31).encode(), Calculation(cells="A1:A1", operation="sum"))


def test_image_edit_mask_preserves_pixels_outside_selected_region() -> None:
    source_stream = io.BytesIO()
    Image.new("RGB", (8, 8), (20, 30, 40)).save(source_stream, format="PNG")
    generated_stream = io.BytesIO()
    Image.new("RGB", (8, 8), (210, 10, 10)).save(generated_stream, format="PNG")
    original, mask = media_decode.editing_inputs(source_stream.getvalue(), [0.25, 0.25, 0.75, 0.75])
    result = media_decode.checked_image(generated_stream.getvalue(), original, mask)
    with Image.open(io.BytesIO(result)) as image:
        assert image.getpixel((0, 0)) == (20, 30, 40, 255)
        assert image.getpixel((4, 4)) == (210, 10, 10, 255)


def test_parser_routes_bound_input_and_preserve_synthetic_csv() -> None:
    with TestClient(parser.app) as client:
        body = b"name,amount\r\nCafe\xcc\x81,0.10\r\n"
        response = client.post("/extract?name=table.csv", content=body)
        assert response.status_code == 200
        assert response.json() == {"text": body.decode()}
        assert client.post("/extract?name=bad.exe", content=b"MZ").status_code == 415
        assert client.post("/extract?name=huge.csv", content=b"x" * (parser.MAX_UPLOAD + 1)).status_code == 413
        payload = {"data": base64.b64encode(b"1,2").decode(), "range": {"cells": "A1:B1", "operation": "sum"}}
        for invalid in (b"{", b"[]", b"{}", b'{"data":"!"}', b'{"data":"MQ==","range":null}'):
            rejected = client.post("/calculate?name=small.csv", content=invalid)
            assert rejected.status_code == 422
            assert rejected.json() == {"detail": "Invalid calculation request"}
        result = client.post("/calculate?name=small.csv", content=json.dumps(payload))
        assert result.status_code == 200
        assert result.json()["value"] == "3"


@pytest.mark.anyio
async def test_video_summary_discloses_sampling_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = bytes(media_decode.FRAME_BYTES)
    async def decode(*args, **kwargs):
        return raw
    async def render(*args, **kwargs):
        return b"preview"
    async def observe(*args, **kwargs):
        return "synthetic frame"
    async def audio(*args, **kwargs):
        return "synthetic transcript"
    monkeypatch.setattr(media_decode, "_decode", decode)
    monkeypatch.setattr(media_decode.anyio.to_process, "run_sync", render)
    monkeypatch.setattr(media_decode, "observe", observe)
    monkeypatch.setattr(media_decode, "audio_text", audio)
    text = await media_decode.video_text(b"synthetic")
    assert "at most the first 30 seconds" in text
    assert "Events between samples or beyond this interval may be missed." in text
    assert "Audio transcript" in text


@pytest.mark.anyio
async def test_local_transcription_keeps_timed_evidence_and_marks_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def segments(*args, **kwargs):
        return {"segments": [{"start": 1.25, "end": 2.0, "text": " first "}]}

    monkeypatch.setattr(local_media, "_model", lambda role: _immediate("offline-test-model"))
    monkeypatch.setattr(local_media, "_object", segments)
    assert await local_media.transcribe(b"wav") == "[1.25–2.00 s] first"

    async def no_times(*args, **kwargs):
        return {"segments": [{"start": -1, "end": 2, "text": "bad timing"}], "text": "plain transcript"}

    monkeypatch.setattr(local_media, "_object", no_times)
    assert await local_media.transcribe(b"wav") == "[No segment times] plain transcript"


async def _immediate(value):
    return value
