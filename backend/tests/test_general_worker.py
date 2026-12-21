"""Cross-process research transport and isolation contract."""
import ast
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from general_chat import research_client, worker
from general_chat.research import FetchedPage

ENDPOINT = "http://donsetch:8081/mcp"


def test_isolated_service_never_imports_meridian():
    for path in Path(worker.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "app", path
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "app" for alias in node.names), path


def test_research_job_rejects_extra_fields_and_unapproved_destinations(monkeypatch):
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", ENDPOINT)
    job = {"endpoint": ENDPOINT, "queries": ["laptop price"], "deep": False}
    with TestClient(worker.app) as client:
        for field in ("history", "files", "vault_id", "actions", "user_id"):
            result = client.post("/research", json={**job, field: "private"})
            assert result.status_code == 422
        result = client.post("/research", json={**job, "endpoint": "https://other.example/mcp"})
        assert result.status_code == 403


@pytest.mark.asyncio
async def test_worker_transport_round_trip(monkeypatch):
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", ENDPOINT)
    seen = []

    async def fake_research(**kwargs):
        seen.append(kwargs)
        page = FetchedPage("Report", "https://example.org/", "Reviewed evidence")
        yield {"type": "query", "text": "laptop price"}
        yield {"type": "source", "id": 1, "title": page.title, "url": page.url, "_page": page}

    monkeypatch.setattr(worker, "run_public_research", fake_research)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.ASGITransport(app=worker.app))
    job = {"donsetch_url": ENDPOINT, "queries": ["laptop price"], "deep": False}
    events = [event async for event in research_client.run_public_research(**job)]
    assert seen == [job]
    assert events[1]["_page"].text == "Reviewed evidence"
