"""Cross-process research transport and isolation contract."""

import ast
import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from general_chat import research_client, worker
from general_chat.research import FetchedPage, SearchCandidate

ENDPOINT = "http://donsetch:8081/mcp"
REVISION = "0123456789abcdef0123456789abcdef"
OTHER_REVISION = "fedcba9876543210fedcba9876543210"
API_KEY = "embedded-worker-secret"


def test_isolated_service_never_imports_meridian():
    for path in Path(worker.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "app", path
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "app" for alias in node.names), path


async def _serve_private_config(monkeypatch, tmp_path, config):
    socket_path = tmp_path / "donsetch-config.sock"
    reads = []

    async def handle(_reader, writer):
        reads.append(None)
        writer.write(json.dumps(config).encode("utf-8") + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, path=str(socket_path))
    monkeypatch.setattr(worker, "PRIVATE_CONFIG_SOCKET", socket_path)
    return server, socket_path, reads


async def _post_worker(path, body):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=worker.app), base_url="http://worker"
    ) as client:
        return await client.post(path, json=body)


@pytest.mark.asyncio
async def test_research_job_rejects_extra_fields_and_unapproved_destinations(monkeypatch):
    monkeypatch.delenv("GENERAL_CHAT_EMBEDDED", raising=False)
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", ENDPOINT)
    job = {"endpoint": ENDPOINT, "queries": ["laptop price"], "deep": False}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=worker.app), base_url="http://worker"
    ) as client:
        for field in ("history", "files", "vault_id", "actions", "user_id"):
            result = await client.post("/research", json={**job, field: "private"})
            assert result.status_code == 422
        result = await client.post(
            "/research", json={**job, "endpoint": "https://other.example/mcp"}
        )
    assert result.status_code == 403


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="Private config socket requires Unix-domain sockets")
async def test_worker_ready_reads_live_config_without_mcp_calls(monkeypatch, tmp_path):
    config = {"endpoint": ENDPOINT, "api_key": API_KEY, "revision": REVISION}
    server, socket_path, reads = await _serve_private_config(monkeypatch, tmp_path, config)
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")

    async def no_mcp_calls(*_args, **_kwargs):
        raise AssertionError("readiness must not call Donsetch")

    monkeypatch.setattr(worker, "_probe_tools", no_mcp_calls)
    try:
        discovered = await _post_worker("/ready", {"endpoint": ""})
        matching = await _post_worker("/ready", {"endpoint": REVISION})
        stale = await _post_worker("/ready", {"endpoint": OTHER_REVISION})
        config["revision"] = OTHER_REVISION
        rotated = await _post_worker("/ready", {"endpoint": REVISION})
    finally:
        server.close()
        await server.wait_closed()
        socket_path.unlink(missing_ok=True)

    assert [discovered.status_code, matching.status_code, stale.status_code, rotated.status_code] == [
        204,
        204,
        503,
        503,
    ]
    assert len(reads) == 4


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="Private config socket requires Unix-domain sockets")
async def test_worker_test_checks_supported_tools_for_matching_revision(monkeypatch, tmp_path):
    config = {"endpoint": ENDPOINT, "api_key": API_KEY, "revision": REVISION}
    server, socket_path, reads = await _serve_private_config(monkeypatch, tmp_path, config)
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    calls = []

    async def supported_tools(current, *, embedded):
        calls.append((current, embedded))
        return True

    monkeypatch.setattr(worker, "_probe_tools", supported_tools)
    try:
        matching = await _post_worker("/test", {"endpoint": REVISION})
        actual_url = await _post_worker("/test", {"endpoint": ENDPOINT})
        stale = await _post_worker("/test", {"endpoint": OTHER_REVISION})
        empty = await _post_worker("/test", {"endpoint": ""})
        assert matching.status_code == 204
        assert actual_url.status_code == 503
        assert stale.status_code == 503
        assert empty.status_code == 422
        assert calls == [(worker.PrivateConfig(ENDPOINT, API_KEY, REVISION), True)]
        assert len(reads) == 3

        async def unsupported_tools(_current, *, embedded):
            return False

        monkeypatch.setattr(worker, "_probe_tools", unsupported_tools)
        unsupported = await _post_worker("/test", {"endpoint": REVISION})
        assert unsupported.status_code == 503
        assert API_KEY.encode() not in unsupported.content
    finally:
        server.close()
        await server.wait_closed()
        socket_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_public_probe_performs_search_and_fetch(monkeypatch):
    calls = []

    class PublicProbeClient:
        def __init__(self, endpoint, *, api_key, config_guard):
            assert endpoint == ENDPOINT
            assert api_key == API_KEY
            assert config_guard is None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def check_tools(self):
            calls.append("tools")
            return True

        async def search(self, query):
            calls.append(("search", query))
            return [SearchCandidate("Example Domain", "https://example.org/", "public page")]

        async def fetch(self, url):
            calls.append(("fetch", url))
            return FetchedPage("Example Domain", url, "A useful public page. " * 8)

    monkeypatch.setattr(worker, "DonsetchMCPClient", PublicProbeClient)
    config = worker.PrivateConfig(ENDPOINT, API_KEY, REVISION)

    assert await worker._probe_public_research(config, embedded=False) is True
    assert calls == [
        "tools",
        ("search", "example.org Example Domain public page"),
        ("fetch", "https://example.org/"),
    ]


@pytest.mark.asyncio
async def test_probe_endpoint_uses_revision_and_reports_unusable_public_results(monkeypatch):
    config = worker.PrivateConfig(ENDPOINT, API_KEY, REVISION)
    lookups = []

    async def resolve(endpoint):
        lookups.append(endpoint)
        return config if endpoint == REVISION else None

    async def public_probe(current, *, embedded):
        assert current is config
        assert embedded is True
        return False

    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setattr(worker, "_configuration_for", resolve)
    monkeypatch.setattr(worker, "_probe_public_research", public_probe)

    result = await _post_worker("/probe", {"endpoint": REVISION})
    stale = await _post_worker("/probe", {"endpoint": OTHER_REVISION})
    extra = await _post_worker("/probe", {"endpoint": REVISION, "queries": ["private"]})

    assert result.status_code == 503
    assert stale.status_code == 503
    assert extra.status_code == 422
    assert lookups == [REVISION, OTHER_REVISION]
@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="Private config socket requires Unix-domain sockets")
async def test_research_job_requires_revision_and_redacts_private_key(monkeypatch, tmp_path):
    config = {"endpoint": ENDPOINT, "api_key": API_KEY, "revision": REVISION}
    server, socket_path, _reads = await _serve_private_config(monkeypatch, tmp_path, config)
    monkeypatch.setenv("GENERAL_CHAT_EMBEDDED", "1")
    monkeypatch.setenv("GENERAL_CHAT_MCP_ENDPOINTS", "http://other.example/mcp")
    monkeypatch.setenv("GENERAL_CHAT_APPROVED_MCP_ENDPOINT", "http://also-other.example/mcp")
    seen = []

    async def fake_research(**kwargs):
        seen.append(kwargs)
        page = FetchedPage("Report", "https://example.org/", API_KEY)
        yield {"type": "source", "id": 1, "title": page.title, "url": page.url, "passage": page.text}

    monkeypatch.setattr(worker, "run_public_research", fake_research)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=worker.app), base_url="http://worker"
        ) as client:
            job = {"endpoint": REVISION, "queries": ["public warranty"], "deep": False}
            for field in ("history", "files", "vault_id", "actions", "user_id", "api_key"):
                value = API_KEY if field == "api_key" else "private"
                result = await client.post("/research", json={**job, field: value})
                assert result.status_code == 422
                assert API_KEY.encode() not in result.content
            bad_revision = await client.post(
                "/research", json={**job, "endpoint": ENDPOINT}
            )
            assert bad_revision.status_code == 403
            result = await client.post("/research", json=job)
    finally:
        server.close()
        await server.wait_closed()
        socket_path.unlink(missing_ok=True)

    assert result.status_code == 200
    assert API_KEY.encode() not in result.content
    assert b"[redacted]" in result.content
    assert len(seen) == 1
    assert seen[0]["donsetch_url"] == ENDPOINT
    assert seen[0]["api_key"] == API_KEY
    assert seen[0]["queries"] == ["public warranty"]
    assert callable(seen[0]["config_guard"])


@pytest.mark.asyncio
async def test_worker_transport_round_trip(monkeypatch):
    monkeypatch.delenv("GENERAL_CHAT_EMBEDDED", raising=False)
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

    assert seen[0]["donsetch_url"] == ENDPOINT
    assert seen[0]["api_key"] == ""
    assert seen[0]["config_guard"] is None
    assert events[1]["_page"].text == "Reviewed evidence"


@pytest.mark.asyncio
async def test_worker_transport_enforces_response_size_limit(monkeypatch):
    monkeypatch.delenv("GENERAL_CHAT_EMBEDDED", raising=False)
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
            "Content-Type: application/x-ndjson\r\n"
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
            "freshness_required": False,
            "as_of": None,
        }
    ]


@pytest.mark.asyncio
async def test_worker_events_strip_internal_pages_and_redact_every_string(monkeypatch):
    page = FetchedPage(
        title="Private title",
        url="https://example.org/private",
        text=f"Private passage {API_KEY}",
    )

    async def research(**_kwargs):
        yield {
            "type": "source",
            "id": 1,
            "title": f"Private {API_KEY}",
            "url": "https://example.org/private",
            "passage": f"Private passage {API_KEY}",
            "publisher": API_KEY,
            "_page": page,
        }

    monkeypatch.setattr(worker, "run_public_research", research)
    chunks = [
        chunk
        async for chunk in worker._events(
            worker.Job(
                endpoint=ENDPOINT,
                queries=["public topic"],
                deep=False,
            ),
            worker.PrivateConfig(ENDPOINT, API_KEY, REVISION),
            embedded=False,
        )
    ]

    serialized = chunks[0].decode("utf-8")
    event = json.loads(serialized)
    assert "_page" not in event
    assert API_KEY not in serialized
    assert event["title"] == "Private [redacted]"
    assert event["passage"] == "Private passage [redacted]"
    assert event["publisher"] == "[redacted]"


@pytest.mark.asyncio
@pytest.mark.parametrize("queries", [
    ["untrusted"] * 7, ["   "], ["public subject", "project files [REDACTED]"],
    ["mail alice@example.org"], ["search private.internal"], ["read /private/report"],
    ["Sensitive account number 123456"], ["new password: sample-placeholder"],
    ["public subject\nsecond phrase"], ["word " * 19], ["ｐａｓｓｗｏｒｄ： sample-placeholder"],
])
async def test_invalid_auto_queries_rejected_before_stream_or_lookup(monkeypatch, queries):
    async def unexpected(*args, **kwargs):
        pytest.fail("Invalid research requests must fail before resolving any service")

    monkeypatch.setattr(worker, "_configuration_for", unexpected)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=worker.app), base_url="http://worker") as api:
        response = await api.post("/research", json={"endpoint": ENDPOINT, "queries": queries, "deep": False})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid research request"}
