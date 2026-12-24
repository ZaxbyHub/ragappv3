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


def test_client_rejects_malformed_mcp_endpoint_and_unsafe_bearer_tokens():
    with pytest.raises(research.DonsetchError, match="valid absolute"):
        research.DonsetchMCPClient("http://[invalid/mcp")
    for token in ("contains space", "line\nbreak", 'quote"', "back\\slash", "x" * 2049):
        with pytest.raises(research.DonsetchError, match="API key is invalid"):
            research.DonsetchMCPClient(ENDPOINT, api_key=token)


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
async def test_mcp_bearer_auth_covers_initialize_tools_and_session_cleanup():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        message = json.loads(request.content)
        if message["method"] == "notifications/initialized":
            return httpx.Response(202)
        if message["method"] == "initialize":
            result = {"protocolVersion": research._MCP_PROTOCOL_VERSION}
        else:
            result = {"tools": [{"name": "web_search"}, {"name": "web_fetch"}]}
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "MCP-Session-Id": "fixture-session"},
            json={"jsonrpc": "2.0", "id": message["id"], "result": result},
        )

    client = research.DonsetchMCPClient(ENDPOINT, api_key="fixture-token")
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await client._initialize()
        assert await client.check_tools() is True
    finally:
        await client.__aexit__(None, None, None)

    assert [request.method for request in requests] == ["POST", "POST", "POST", "DELETE"]
    assert all(request.headers["Authorization"] == "Bearer fixture-token" for request in requests)
    assert requests[-1].headers["MCP-Session-Id"] == "fixture-session"


@pytest.mark.asyncio
async def test_mcp_tool_check_requires_both_pinned_tools(monkeypatch):
    client = research.DonsetchMCPClient(ENDPOINT)
    result = {"tools": [{"name": "web_search"}, {"name": "web_fetch"}]}

    async def fake_rpc(_method, _params=None):
        return result

    monkeypatch.setattr(client, "_rpc", fake_rpc)
    assert await client.check_tools() is True
    result["tools"] = [{"name": "web_search"}]
    assert await client.check_tools() is False


@pytest.mark.asyncio
async def test_research_stops_when_embedded_config_revision_changes(monkeypatch):
    class RotatedClient:
        def __init__(self, _endpoint, *, api_key=None, config_guard=None):
            self.api_key = api_key
            self.config_guard = config_guard

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return None

        async def search(self, _query):
            raise research.DonsetchConfigurationChanged("Research configuration changed")

    monkeypatch.setattr(research, "DonsetchMCPClient", RotatedClient)
    with pytest.raises(research.DonsetchConfigurationChanged, match="configuration changed"):
        [
            event
            async for event in research.run_public_research(
                donsetch_url=ENDPOINT,
                queries=["public warranty"],
                deep=False,
                api_key="fixture-secret",
            )
        ]


@pytest.mark.asyncio
async def test_mcp_discards_response_when_config_changes_before_first_poll():
    rotated = False

    async def guard():
        if rotated:
            raise research.DonsetchConfigurationChanged("Research configuration changed")

    def respond(_request):
        nonlocal rotated
        rotated = True
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}})

    client = research.DonsetchMCPClient(ENDPOINT, config_guard=guard)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        client._http = transport
        with pytest.raises(research.DonsetchConfigurationChanged):
            await client.check_tools()
    assert rotated


@pytest.mark.asyncio
async def test_mcp_config_guard_rejects_before_request_and_cancels_active_request(monkeypatch):
    requests = []
    cancelled = []

    async def rotated_guard():
        raise research.DonsetchError("Research configuration changed")

    def record_request(request):
        requests.append(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    client = research.DonsetchMCPClient(
        ENDPOINT, api_key="fixture-secret", config_guard=rotated_guard
    )
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(record_request))
    try:
        with pytest.raises(research.DonsetchError, match="configuration changed") as failure:
            await client._post({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    finally:
        await client._http.aclose()
    assert requests == []
    assert "fixture-secret" not in str(failure.value)

    async def changing_guard():
        cancelled.append(None)
        if len(cancelled) > 1:
            raise research.DonsetchError("Research configuration changed")

    class NeverEndingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.01)
                yield b" "

    def hanging_handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=NeverEndingStream(),
        )

    monkeypatch.setattr(research, "_CONFIG_RECHECK_INTERVAL_SECONDS", 0.01)
    client = research.DonsetchMCPClient(
        ENDPOINT, api_key="fixture-secret", config_guard=changing_guard
    )
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(hanging_handler))
    try:
        with pytest.raises(research.DonsetchError, match="configuration changed") as failure:
            await client._post({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    finally:
        await client._http.aclose()
    assert len(requests) == 1
    assert "fixture-secret" not in str(failure.value)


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
        "https://example.org/" + "x" * 2_000,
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


def test_candidate_selection_prioritizes_relevance_and_spreads_fact_coverage():
    queries = ["Project Meadow launch date", "Project Meadow filing history"]
    irrelevant = research.SearchCandidate(
        "Community discussion about a different project",
        "https://example.org/profile/917",
        "Posts and comments about unrelated plans.",
    )
    launch = research.SearchCandidate(
        "Project Meadow launch date",
        "https://archive.example.org/releases/meadow",
        "Project Meadow launched in 2018.",
    )
    filing = research.SearchCandidate(
        "Project Meadow filing history",
        "https://records.example.org/archive/meadow",
        "Project Meadow filing history begins in 2016.",
    )
    mirror = research.SearchCandidate(
        launch.title,
        "https://community.example.org/profile/record-42",
        launch.snippet,
    )

    selected = research._select_candidates(
        [irrelevant, launch, mirror, filing], queries, limit=2
    )

    assert launch in selected
    assert filing in selected
    assert mirror not in selected
    assert irrelevant not in selected


def test_relevant_passage_keeps_evidence_for_multiple_query_parts():
    unrelated = (
        "An unrelated opening overview.\n\n"
        + "Padding material without matching facts. " * 120
    )
    text = (
        unrelated
        + "\n\nProject Meadow records section."
        + "\n\nProject Meadow filing history starts with a 2016 record."
        + "\n\nProject Meadow launch date was in 2018."
        + "\n\nThe next paragraph explains how the date was verified."
    )

    passage = research._select_relevant_passage(
        text,
        ["Project Meadow filing history", "Project Meadow launch date"],
    )

    assert "filing history starts with a 2016 record" in passage
    assert "launch date was in 2018" in passage
    assert "next paragraph explains how the date was verified" in passage
    assert "unrelated opening overview" not in passage


def test_relevant_passage_preserves_short_page_verbatim():
    text = (
        "An introductory note.\n\n"
        "Project Meadow records section.\n\n"
        "Project Meadow filing history starts with a 2016 record.\n\n"
        "A following note explains the archive."
    )

    passage = research._select_relevant_passage(
        text, ["Project Meadow filing history"]
    )

    assert passage == text


@pytest.mark.asyncio
async def test_fetch_candidates_limits_concurrency_and_preserves_rank_order():
    class TrackingClient:
        active = 0
        peak = 0

        async def fetch(self, url, *, focus=""):
            index = int(url.rsplit("/", 1)[-1])
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep((5 - index) * 0.002)
                return research.FetchedPage(
                    f"Result {index}",
                    url,
                    f"Project Meadow filing detail {index}.",
                )
            finally:
                self.active -= 1

    candidates = [
        research.SearchCandidate(f"Result {index}", f"https://example.org/source/{index}")
        for index in range(1, 5)
    ]
    client = TrackingClient()

    fetched, failed = await research._fetch_candidates(
        client, candidates, queries=["Project Meadow filing history"], limit=4
    )

    assert failed is False
    assert client.peak == 2
    assert [candidate.url for candidate, _page in fetched] == [
        candidate.url for candidate in candidates
    ]
