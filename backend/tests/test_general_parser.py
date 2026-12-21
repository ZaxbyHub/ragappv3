from fastapi.testclient import TestClient

from general_chat.parser import app


def test_parser_accepts_text_without_storing_it():
    with TestClient(app) as client:
        response = client.post("/extract?name=quote.md", content=b"**unit cost**")
        assert response.json() == {"text": "**unit cost**"}
        assert client.post("/extract?name=a.txt", content=b"\0binary").status_code == 415
        assert client.post("/extract?name=a.html", content=b"html").status_code == 415
        assert client.post("/extract?name=a.txt", content=b"a" * 120_001).status_code == 413
        assert client.get("/docs").status_code == 404
