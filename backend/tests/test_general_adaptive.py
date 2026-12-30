"""Policy and budgets for multi-round public research. No network or model calls."""

import asyncio
from datetime import datetime, timezone

import pytest

from general_chat import research
from general_chat.temporal import research_clock

CUTOFF = "2026-12-28T17:31:00-05:00"


@pytest.mark.parametrize("request_text", [
    "as of December 28th 2026", "As of 28 December 2026", "through Dec. 28, 2026", "as of 2026-12-28",
])
def test_requested_cutoff_uses_end_of_local_day_without_moving_server_clock(request_text):
    now = datetime(2026, 12, 31, 13, tzinfo=timezone.utc)
    clock = research_clock("America/New_York", request_text, observed=now)
    assert clock.observed_at == now
    assert clock.evidence_until.isoformat() == "2026-12-28T23:59:59.999999-05:00"
    assert "Requested cutoff" in clock.prompt_context()
    assert research._after_cutoff("2026-12-29T05:00:00Z", clock.evidence_until)
    assert not research._after_cutoff("2026-12-29T04:59:30Z", clock.evidence_until)


def test_client_cannot_advance_trusted_observation_or_turn_a_future_date_into_history():
    now = datetime(2026, 12, 29, 3, tzinfo=timezone.utc)
    clock = research_clock("America/New_York", "as of 2027-01-02", "2028-01-02", observed=now)
    assert clock.observed_at == clock.evidence_until == now
    assert "2027-01-02" in clock.prompt_context()
    assert research_clock("UTC", "as of yesterday", observed=now).evidence_until.date().isoformat() == "2026-12-28"


class PublicFixture:
    def __init__(self):
        self.queries = []
        self.reads = []
        self.refuse = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def search(self, query):
        self.queries.append(query)
        return [
            research.SearchCandidate(query, f"https://example.org/{len(self.queries)}/{i}")
            for i in range(7 if self.refuse else 1)
        ]

    async def fetch(self, url, *, focus):
        self.reads.append(url)
        if self.refuse:
            raise research.DonsetchError("unavailable")
        when = {
            "1": "2025-03-10",
            "2": "2026-12-29T03:00:00Z",
            "3": "2026-12-27",
        }.get(url.split("/")[-2], "2026-12-26")
        return research.FetchedPage(focus, url, f"Supported public record on {when}.", published_at=when)


@pytest.mark.asyncio
async def test_only_dispatched_queries_are_deduplicated_and_future_sources_are_excluded(monkeypatch):
    client = PublicFixture()
    monkeypatch.setattr(research, "DonsetchMCPClient", lambda *a, **k: client)
    planned = ["topic report", "topic press release", "topic public bulletin"]
    events = [event async for event in research.run_public_research(
        donsetch_url="http://fixture.invalid", queries=planned, deep=False, freshness_required=True, as_of=CUTOFF,
    )]
    assert client.queries == planned
    assert [event["text"] for event in events if event["type"] == "query"] == planned
    sources = [event for event in events if event["type"] == "source"]
    assert [event["id"] for event in sources] == [1, 2]
    assert [event["published_at"] for event in sources] == ["2025-03-10", "2026-12-27"]


@pytest.mark.asyncio
@pytest.mark.parametrize("deep,count,limit", [(False, 6, 12), (True, 16, 32)])
async def test_failed_reads_count_against_the_whole_budget(monkeypatch, deep, count, limit):
    client = PublicFixture()
    client.refuse = True
    monkeypatch.setattr(research, "DonsetchMCPClient", lambda *a, **k: client)
    events = [event async for event in research.run_public_research(
        donsetch_url="http://fixture.invalid", queries=[f"topic release {i}" for i in range(count)],
        deep=deep, freshness_required=True, as_of=CUTOFF,
    )]
    assert 0 < len(client.queries) <= count
    assert len(client.reads) == limit
    assert len(set(client.reads)) == limit
    assert not any(event["type"] == "source" for event in events)
    assert events[-1]["type"] == "warning"


@pytest.mark.asyncio
async def test_search_uses_only_recognized_advertised_intents(monkeypatch):
    client = research.DonsetchMCPClient("http://donsetch:8109/mcp")
    advertised = ["web", "news", "docs", "extra"]
    calls = []

    async def rpc(method, params=None):
        if method == "tools/list":
            return {"tools": [
                {"name": "web_fetch"},
                {"name": "web_search", "inputSchema": {"properties": {"intent": {"enum": advertised}}}},
                {"name": "unrelated"},
            ]}
        assert method == "tools/call" and params["name"] == "web_search"
        calls.append(params["arguments"]["intent"])
        return {"content": [{"type": "text", "text": "No results"}]}

    monkeypatch.setattr(client, "_rpc", rpc)
    assert await client.check_tools()
    for query in ("latest international news", "versioned API reference", "stable topic", "extra"):
        await client.search(query)
    advertised.clear()
    assert await client.check_tools()
    await client.search("latest international news")
    assert calls == ["news", "docs", "web", "web", "web"]


@pytest.mark.asyncio
async def test_worker_limits_concurrent_fetches_across_jobs_and_rejects_unsafe_final_url(monkeypatch):
    active = peak = 0
    clients = [research.DonsetchMCPClient("http://donsetch:8109/mcp") for _ in range(3)]

    async def fetch(name, args):
        nonlocal active, peak
        assert name == "web_fetch"
        active += 1
        peak = max(active, peak)
        try:
            await asyncio.sleep(0)
            destination = "http://localhost/" if args["url"].endswith("0") else "https://example.org/final"
            return {"structuredContent": {"url": args["url"], "final_url": destination, "text": "A passage."}}
        finally:
            active -= 1

    for client in clients:
        monkeypatch.setattr(client, "_call", fetch)
    pages = await asyncio.gather(*(client.fetch(f"https://example.org/{i}") for i, client in enumerate(clients)))
    assert peak == 2 and active == 0
    assert pages[0] is None
    assert [page.url for page in pages[1:]] == ["https://example.org/final"] * 2
