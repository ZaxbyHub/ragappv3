"""Donsetch wire, timeout, and URL boundary contracts."""

import asyncio
import json

import httpx
import pytest

from general_chat import research

ENDPOINT = "http://donsetch:8081/mcp"


@pytest.mark.parametrize(
    ("endpoint", "message"),
    [
        (None, "exact absolute"),
        (" " + ENDPOINT, "exact absolute"),
        (ENDPOINT + "\n", "exact absolute"),
        ("donsetch/mcp", "absolute HTTP"),
        ("ftp://donsetch/mcp", "absolute HTTP"),
        ("https:///mcp", "absolute HTTP"),
        ("https://user@donsetch/mcp", "credentials or query"),
        ("https://:value@donsetch/mcp", "credentials or query"),
        (ENDPOINT + "?q=example", "credentials or query"),
        (ENDPOINT + "#example", "credentials or query"),
    ],
)
def test_client_rejects_invalid_mcp_endpoint_before_connecting(endpoint, message):
    with pytest.raises(research.DonsetchError, match=message):
        research.DonsetchMCPClient(endpoint)


def test_client_preserves_exact_configured_mcp_endpoint():
    assert research.DonsetchMCPClient(ENDPOINT).endpoint == ENDPOINT


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
async def test_mcp_post_accepts_json_and_sse_responses(content_type):
    response_message = {"jsonrpc": "2.0", "id": 7, "result": {"tools": []}}
    encoded = json.dumps(response_message)
    body = (
        encoded.encode()
        if content_type == "application/json"
        else f"data: {encoded}\n\n".encode()
    )

    def handler(_request):
        return httpx.Response(
            200,
            headers={"Content-Type": content_type, "MCP-Session-Id": "fixture-session"},
            content=body,
        )

    client = research.DonsetchMCPClient(ENDPOINT)
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        response = await client._post({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    finally:
        await client._http.aclose()

    assert response == response_message
    assert client._session_id == "fixture-session"


@pytest.mark.asyncio
async def test_mcp_tool_calls_use_published_query_and_url_arguments(monkeypatch):
    client = research.DonsetchMCPClient(ENDPOINT)
    calls = []

    async def fake_rpc(_method, params=None):
        calls.append(params)
        return {"content": [{"type": "text", "text": '[meta] {"ok":true}\n'}]}

    monkeypatch.setattr(client, "_rpc", fake_rpc)
    await client.search("current Widget Q warranty")
    await client.fetch("https://example.org/widget")

    assert calls[0]["name"] == "web_search"
    assert calls[0]["arguments"]["query"] == "current Widget Q warranty"
    assert "q" not in calls[0]["arguments"]
    assert calls[1]["name"] == "web_fetch"
    assert calls[1]["arguments"]["url"] == "https://example.org/widget"
    assert "uri" not in calls[1]["arguments"]


@pytest.mark.asyncio
async def test_mcp_returns_matching_sse_event_before_stream_eof(monkeypatch):
    class EventThenNeverEnding(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"jsonrpc":"2.0","id":7,"result":{"tools":[]}}\n\n'
            await asyncio.Event().wait()

    def handler(_request):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=EventThenNeverEnding(),
        )

    monkeypatch.setattr(research, "_MCP_CALL_TIMEOUT_SECONDS", 0.05)
    client = research.DonsetchMCPClient(ENDPOINT)
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        response = await client._post({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    finally:
        await client._http.aclose()

    assert response == {"jsonrpc": "2.0", "id": 7, "result": {"tools": []}}


@pytest.mark.asyncio
async def test_mcp_timeout_stops_sse_stream_without_matching_event(monkeypatch):
    class NeverEndingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.01)
                yield b": keepalive\n\n"

    def handler(_request):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=NeverEndingStream(),
        )

    monkeypatch.setattr(research, "_MCP_CALL_TIMEOUT_SECONDS", 0.03)
    client = research.DonsetchMCPClient(ENDPOINT)
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(research.DonsetchError, match="timed out"):
            await client._post({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    finally:
        await client._http.aclose()


@pytest.mark.parametrize(
    "url",
    [
        "http://127.1/",
        "http://2130706433/",
        "http://0x7f.0.0.1/",
        "http://0/",
        "http://127%2e0%2e0%2e1/",
        "http://１２７.０.０.１/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::127.0.0.1]/",
        "http://[64:ff9b::7f00:1]/",
        "http://example.org:8080/",
    ],
)
def test_public_http_url_rejects_noncanonical_or_local_hosts(url):
    assert research._public_http_url(url) is None


def test_public_http_url_keeps_canonical_public_urls():
    assert research._public_http_url("https://example.org/article#section") == (
        "https://example.org/article"
    )
    assert research._public_http_url("https://8.8.8.8:443/lookup") == (
        "https://8.8.8.8:443/lookup"
    )
