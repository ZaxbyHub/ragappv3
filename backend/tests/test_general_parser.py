from pathlib import Path

from fastapi.testclient import TestClient

from general_chat.parser import app


def test_pdf_worker_extracts_real_table_and_distinguishes_scans():
    fixtures = Path(__file__).parent / "fixtures" / "real_docs"
    with TestClient(app) as client:
        url = "/extract?name=table.pdf"
        table = client.post(url, content=(fixtures / "sample_table.pdf").read_bytes())
        assert table.status_code == 200, table.json().get("detail")
        assert "Widget" in table.json()["text"]
        assert client.post(url, content=b"not a PDF").status_code == 415
        scanned = client.post(url, content=(fixtures / "scanned_page.pdf").read_bytes())
        assert scanned.status_code == 200
        assert "Page 1" in scanned.json()["text"]
        assert "OCR" in scanned.json()["text"]


def test_parser_accepts_text_without_storing_it():
    with TestClient(app) as client:
        response = client.post("/extract?name=quote.md", content=b"**unit cost**")
        assert response.json() == {"text": "**unit cost**"}
        assert client.post("/extract?name=a.txt", content=b"\0binary").status_code == 415
        for name in ("a.html", "a.f90", "a.clj", "a.jl", "a.rs", "Dockerfile"):
            code = b"<script>literal[1]</script>\r\n"
            assert client.post(f"/extract?name={name}", content=code).json()["text"] == code.decode()
        assert client.post("/extract?name=a.exe", content=b"MZ").status_code == 415
        assert client.post("/extract?name=a.txt", content=b"a" * 120_001).status_code == 413
        assert client.get("/docs").status_code == 404


def test_csv_preserves_quoted_fields_and_formulas_as_inert_text():
    payload = 'team,hours,note\r\n"Field, Ops",3,"=1+2"\r\nCafé,4,"a\nb"\r\n'
    with TestClient(app) as client:
        url = "/extract?name=teams.CSV"
        response = client.post(url, content=payload.encode("utf-8-sig"))
        assert response.json() == {"text": payload}
        for binary in (b"a,\xff", b"\x00,3"):
            assert client.post(url, content=binary).status_code == 415
        assert client.post(url, content=b"x" * 120_001).status_code == 413
