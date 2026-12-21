"""Cross-process research transport and isolation contract."""
import ast
import asyncio
import json
import os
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
        yield {
            "type": "source",
            "id": 1,
            "title": page.title,
            "url": page.url,
            "passage": page.text,
        }

    monkeypatch.setattr(worker, "run_public_research", fake_research)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kw: httpx.ASGITransport(app=worker.app))
    job = {"donsetch_url": ENDPOINT, "queries": ["laptop price"], "deep": False}
    events = [event async for event in research_client.run_public_research(**job)]
    assert seen == [job]
    assert events[1]["_page"].text == "Reviewed evidence"


@pytest.mark.asyncio
async def test_worker_transport_enforces_response_size_limit(monkeypatch):
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", ENDPOINT)

    async def oversized_research(**_kwargs):
        for index in range(150):
            yield {
                "type": "source",
                "id": index + 1,
                "title": "Report",
                "url": f"https://example.org/{index}",
                "passage": "x" * 8_000,
            }

    monkeypatch.setattr(worker, "run_public_research", oversized_research)
    monkeypatch.setattr(
        httpx,
        "AsyncHTTPTransport",
        lambda **kwargs: httpx.ASGITransport(app=worker.app),
    )
    with pytest.raises(research_client.DonsetchError, match="size limit"):
        [
            event
            async for event in research_client.run_public_research(
                donsetch_url=ENDPOINT,
                queries=["laptop price"],
                deep=False,
            )
        ]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="Unix-domain socket transport requires Linux/macOS")
@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (403, b"forbidden", "Research worker unavailable"),
        (200, b"x" * (1024 * 1024 + 1), "Research exceeded its size limit"),
    ],
    ids=["forbidden", "oversized"],
)
async def test_research_client_uses_real_uds_and_maps_transport_errors(
    monkeypatch, tmp_path, status, body, error
):
    socket_path = tmp_path / "research.sock"
    requests = []

    async def handle(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        header_lines = headers.decode("ascii").split("\r\n")
        content_length = next(
            int(line.split(":", 1)[1].strip())
            for line in header_lines
            if line.lower().startswith("content-length:")
        )
        request_body = await reader.readexactly(content_length)
        requests.append(json.loads(request_body))
        reason = "OK" if status == 200 else "Forbidden"
        response_headers = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/x-ndjson\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(response_headers + body)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, path=str(socket_path))
    monkeypatch.setenv("GENERAL_CHAT_RESEARCH_SOCKET", str(socket_path))
    try:
        with pytest.raises(research_client.DonsetchError, match=error):
            [
                event
                async for event in research_client.run_public_research(
                    donsetch_url=ENDPOINT,
                    queries=["public warranty information"],
                    deep=False,
                )
            ]
    finally:
        server.close()
        await server.wait_closed()
        socket_path.unlink(missing_ok=True)

    assert requests == [
        {
            "endpoint": ENDPOINT,
            "queries": ["public warranty information"],
            "deep": False,
        }
    ]
