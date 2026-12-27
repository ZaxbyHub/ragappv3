from pathlib import Path

from fastapi.testclient import TestClient

from general_chat.parser import app


def test_pdf_worker_extracts_real_table_and_rejects_invalid_and_scanned_files():
    fixtures = Path(__file__).parent / "fixtures" / "real_docs"
    with TestClient(app) as client:
        url = "/extract?name=table.pdf"
        table = client.post(url, content=(fixtures / "sample_table.pdf").read_bytes())
        assert table.status_code == 200, table.json().get("detail")
        assert "Widget" in table.json()["text"]
        assert client.post(url, content=b"not a PDF").status_code == 415
        scanned = client.post(url, content=(fixtures / "scanned_page.pdf").read_bytes())
        assert scanned.status_code == 415
        assert "no extractable text" in scanned.json()["detail"]


def test_parser_accepts_text_without_storing_it():
    with TestClient(app) as client:
        response = client.post("/extract?name=quote.md", content=b"**unit cost**")
        assert response.json() == {"text": "**unit cost**"}
        assert client.post("/extract?name=a.txt", content=b"\0binary").status_code == 415
        assert client.post("/extract?name=a.html", content=b"html").status_code == 415
        assert client.post("/extract?name=a.txt", content=b"a" * 120_001).status_code == 413
        assert client.get("/docs").status_code == 404
