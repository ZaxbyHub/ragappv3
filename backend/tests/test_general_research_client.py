import json

import pytest

from general_chat import research_client


@pytest.mark.asyncio
async def test_worker_adapter_preserves_freshness_request_and_audited_source(monkeypatch):
    source_event = {
        "type": "source",
        "id": 1,
        "title": "Primary update",
        "url": "https://example.org/update",
        "passage": "The agency published a new update.",
        "publisher": "Example Agency",
        "location": "North region",
        "published_at": "2026-12-28",
        "updated_at": "2026-12-29T01:00:00Z",
        "event_date": "2026-12-28",
        "retrieved_at": "2026-12-29T02:00:00+00:00",
        "content_digest": "a" * 64,
        "source_group": "a" * 20,
    }
    calls = []

    class FakeResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            yield json.dumps(source_event).encode("utf-8") + b"\n"

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, *, json):
            calls.append((method, url, json))
            return FakeResponse()

    def fake_async_client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return FakeClient()

    monkeypatch.setattr(research_client.httpx, "AsyncClient", fake_async_client)
    events = [
        event
        async for event in research_client.run_public_research(
            donsetch_url="opaque-revision",
            queries=["public topic", "public topic latest update"],
            deep=False,
            freshness_required=True,
            as_of="2026-12-29T02:00:00Z",
        )
    ]

    assert calls == [
        (
            "POST",
            "http://worker/research",
            {
                "endpoint": "opaque-revision",
                "queries": ["public topic", "public topic latest update"],
                "deep": False,
                "freshness_required": True,
                "as_of": "2026-12-29T02:00:00Z",
            },
        )
    ]
    assert len(events) == 1
    event = events[0]
    assert event["passage"] == source_event["passage"]
    page = event["_page"]
    assert page.publisher == source_event["publisher"]
    assert page.location == source_event["location"]
    assert page.published_at == source_event["published_at"]
    assert page.updated_at == source_event["updated_at"]
    assert page.event_date == source_event["event_date"]
    assert page.retrieved_at == source_event["retrieved_at"]
    assert page.content_digest == source_event["content_digest"]
    assert page.source_group == source_event["source_group"]
