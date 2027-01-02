"""Control tests for relative and explicit research time windows."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from general_chat import research, temporal
from general_chat.worker import Job


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("show me events from the last several months", "2024-02-29T00:00:00-08:00"),
        ("several months of events", "2024-02-29T00:00:00-08:00"),
        ("a couple months of events", "2024-06-30T00:00:00-07:00"),
        ("past two months", "2024-06-30T00:00:00-07:00"),
        ("last couple of weeks", "2024-08-17T00:00:00-07:00"),
        ("last day, actually the last twelve days", "2024-08-19T00:00:00-07:00"),
        ("a few weeks of reporting", "2024-08-10T00:00:00-07:00"),
        ("last 6 months, actually last 2 months", "2024-06-30T00:00:00-07:00"),
        ("show me events from a few months", "2024-05-31T00:00:00-07:00"),
    ],
)
def test_research_clock_resolves_month_windows_in_user_zone(message, expected):
    clock = temporal.research_clock(
        "America/Los_Angeles",
        message,
        observed=datetime(2024, 8, 31, 15, 0, tzinfo=ZoneInfo("UTC")),
    )

    assert clock.requested_since == datetime.fromisoformat(expected)
    assert clock.requested_until is None


@pytest.mark.parametrize("question", [
    "How do I get the last day of the month in Python?",
    "How can I calculate the last 3 days of the month?",
    "Calculate the previous day's date.",
    "Find the previous day’s timestamp in the logs.",
])
def test_calendar_arithmetic_is_not_a_research_window(question):
    clock = temporal.research_clock("UTC", question)
    assert clock.requested_since is None


def test_research_clock_keeps_explicit_until_with_since_window():
    clock = temporal.research_clock(
        "America/Los_Angeles",
        "Show me events from the last several months through 2024-08-15",
        "2024-08-31T15:00:00+00:00",
        observed=datetime(2024, 8, 31, 15, 0, tzinfo=ZoneInfo("UTC")),
    )

    zone = ZoneInfo("America/Los_Angeles")
    assert clock.requested_since == datetime(2024, 2, 15, tzinfo=zone)
    assert clock.requested_until == datetime(2024, 8, 15, 23, 59, 59, 999999, tzinfo=zone)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("last 2 weeks", "2024-08-17T00:00:00-07:00"),
        ("últimos meses", "2024-02-29T00:00:00-08:00"),
        ("past 1 year", "2023-08-31T00:00:00-07:00"),
    ],
)
def test_research_clock_handles_numeric_and_spanish_relative_windows(message, expected):
    clock = temporal.research_clock(
        "America/Los_Angeles",
        message,
        observed=datetime(2024, 8, 31, 15, 0, tzinfo=ZoneInfo("UTC")),
    )

    assert clock.requested_since == datetime.fromisoformat(expected)


@pytest.mark.parametrize("when", [
    "for the next few days", "in a few days", "in several weeks", "within a few days",
    "a few days from now", "for the few days ahead", "several weeks later", "a few days out",
])
def test_future_window_does_not_set_a_historical_cutoff(when):
    clock = temporal.research_clock(
        "UTC",
        f"What is the weather forecast {when}?",
        observed=datetime(2024, 8, 31, 15, 0, tzinfo=ZoneInfo("UTC")),
    )

    assert clock.requested_since is None
    assert clock.requested_until is None
    assert "forecast window" in clock.prompt_context().lower()


@pytest.mark.parametrize(
    "message",
    [
        "events as of 2025-04-05-06",
        "events as of 2025/04/05/06",
        "events as of 2025.04.05.06",
        "events as of 05-04-2025-06",
        "events from 2025-04-05-06 through 2025-04-07",
        "events from April 2025 through 2025-05-05-06",
        "events between 2025-04-05-06 and May 2025",
    ],
)
def test_malformed_explicit_dates_are_not_partially_applied(message):
    clock = temporal.research_clock("UTC", message)

    assert clock.requested_since is None
    assert clock.requested_until is None
    assert clock.unapplied_window


def test_explicit_date_keeps_valid_sentence_punctuation():
    clock = temporal.research_clock("UTC", "events as of 2025-04-05-06, actually as of 2025-04-05.")

    assert clock.requested_until is not None
    assert clock.requested_until.date().isoformat() == "2025-04-05"
    assert not clock.unapplied_window


def test_explicit_past_window_takes_priority_over_a_leading_preposition():
    observed = datetime(2024, 8, 31, 15, tzinfo=ZoneInfo("UTC"))
    for phrase, expected in (
        ("in recent months", datetime(2024, 5, 31, tzinfo=ZoneInfo("UTC"))),
        ("in the last two months", datetime(2024, 6, 30, tzinfo=ZoneInfo("UTC"))),
        ("within the past three weeks", datetime(2024, 8, 10, tzinfo=ZoneInfo("UTC"))),
    ):
        clock = temporal.research_clock("UTC", f"Show events {phrase}", observed=observed)
        assert clock.requested_since == expected, phrase
        assert clock.requested_until is None
        assert not clock.unapplied_window


def test_research_clock_anchors_since_to_historical_until_and_keeps_server_ceiling():
    clock = temporal.research_clock(
        "America/Los_Angeles",
        "last several months through 2024-02-15",
        "2024-02-15",
        observed=datetime(2024, 8, 31, 15, 0, tzinfo=ZoneInfo("UTC")),
    )

    assert clock.requested_since == datetime(2023, 8, 15, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert clock.requested_until.date().isoformat() == "2024-02-15"
    assert clock.evidence_until.date().isoformat() == "2024-02-15"


def test_numeric_window_respects_calendar_bounds_and_ignores_unbounded_counts():
    clock = temporal.research_clock("UTC", "last " + "9" * 5000 + " months")
    assert clock.requested_since is None
    earliest = temporal.research_clock("UTC", "last 4 weeks through 0001-01-02")
    assert earliest.requested_since.date().isoformat() == "0001-01-01"
    earliest = temporal.research_clock("UTC", "last 2 years through 0001-01-02")
    assert earliest.requested_since.date().isoformat() == "0001-01-01"


def test_worker_job_accepts_optional_since_iso_datetime():
    job = Job(
        endpoint="https://donsetch.example/mcp",
        queries=["recent climate event"],
        deep=False,
        since="2024-02-29T00:00:00-08:00",
    )

    assert job.since == "2024-02-29T00:00:00-08:00"
    assert Job(
        endpoint="https://donsetch.example/mcp",
        queries=["recent climate event"],
        deep=False,
    ).since is None


def test_worker_job_rejects_non_iso_since():
    with pytest.raises(ValueError, match="ISO datetime"):
        Job(
            endpoint="https://donsetch.example/mcp",
            queries=["recent climate event"],
            deep=False,
            since="not-a-date",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("since", [None, "2024-02-29T00:00:00-08:00"])
async def test_research_transport_forwards_since_only_when_present(monkeypatch, since):
    from general_chat import research_client

    captured = {}

    class _Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            yield b'{"type":"warning","text":"done"}\n'

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, _method, _url, *, json):
            captured.update(json)
            return _Response()

    monkeypatch.setattr(research_client.httpx, "AsyncClient", _Client)
    events = [
        event
        async for event in research_client.run_public_research(
            donsetch_url="https://donsetch.example/mcp",
            queries=["recent climate event"],
            deep=False,
            since=since,
        )
    ]

    assert events == [{"type": "warning", "text": "done"}]
    assert captured.get("since") == since
    assert ("since" in captured) is (since is not None)


@pytest.mark.asyncio
async def test_public_research_rejects_future_since_before_search():
    with pytest.raises(research.DonsetchError, match="after its observation cutoff"):
        _ = [
            event
            async for event in research.run_public_research(
                donsetch_url="https://donsetch.example/mcp",
                queries=["future climate event"],
                deep=False,
                since="2099-01-01T00:00:00+00:00",
                as_of="2024-08-31T15:00:00+00:00",
            )
        ]


class _FakeDonsetch:
    """Small in-process stand-in for the public Donsetch search/fetch pair."""

    searches = []
    fetches = []
    pages_by_url = {}

    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def search(self, query):
        self.searches.append(query)
        pages = [candidate for candidate, _page in self.pages_by_url.values()]
        start = (len(self.searches) - 1) * 4
        return pages[start:start + 4] if len(pages) > 4 else pages

    async def fetch(self, url, *, focus=""):
        self.fetches.append(url)
        return self.pages_by_url[url][1]


async def _run_with_pages(monkeypatch, pages, *, since, as_of="2024-08-31T15:00:00+00:00"):
    _FakeDonsetch.searches = []
    _FakeDonsetch.fetches = []
    _FakeDonsetch.pages_by_url = {candidate.url: (candidate, page) for candidate, page in pages}
    monkeypatch.setattr(research, "DonsetchMCPClient", _FakeDonsetch)
    return [
        event
        async for event in research.run_public_research(
            donsetch_url="https://donsetch.example/mcp",
            queries=["climate event report"],
            deep=False,
            freshness_required=True,
            since=since,
            as_of=as_of,
        )
    ]


def test_current_overview_does_not_treat_republished_old_news_as_recent():
    candidate = research.SearchCandidate("Report", "https://example.org/report")
    page = research.FetchedPage(
        candidate.title, candidate.url, "Historical event.",
        published_at="2024-08-29", updated_at="2024-08-30", event_date="2020-07-12",
    )
    assert not research._has_recent_publication([(candidate, page)], "2024-08-31T01:00:00Z")


def test_window_keeps_both_local_dates_when_offsets_change():
    start = "2024-02-29T00:00:00-08:00"
    end = "2024-08-31T00:15:00-07:00"
    candidate = research.SearchCandidate("Report", "https://example.org/report")
    page = research.FetchedPage(candidate.title, candidate.url, "Report.", event_date="2024-08-31")

    assert research._has_window_evidence([(candidate, page)], start, end)
    assert research._window_query("topic", start, end).endswith("2024-02-29 through 2024-08-31")
    later = research.FetchedPage(
        candidate.title, candidate.url, "Report.", event_date="2024-08-31T07:16:00Z",
    )
    assert not research._has_window_evidence([(candidate, later)], start, end)


@pytest.mark.asyncio
async def test_edited_page_about_old_event_does_not_satisfy_since_window(monkeypatch):
    candidate = research.SearchCandidate("Climate event report", "https://news.example/old-event")
    page = research.FetchedPage(
        "Climate event report",
        candidate.url,
        "A substantial report about the event and its effects. " * 8,
        published_at="2024-08-25T10:00:00+00:00",
        updated_at="2024-08-30T10:00:00+00:00",
        event_date="2023-12-15",
    )

    events = await _run_with_pages(
        monkeypatch,
        [(candidate, page)],
        since="2024-02-29T00:00:00-08:00",
    )

    assert any(event["type"] == "source" for event in events)  # useful background remains available
    assert len(_FakeDonsetch.searches) > 1  # the recent edit did not satisfy the event window


@pytest.mark.asyncio
async def test_recent_event_in_since_window_stops_stale_followup_searches(monkeypatch):
    candidate = research.SearchCandidate("Climate event report", "https://news.example/recent-event")
    page = research.FetchedPage(
        "Climate event report",
        candidate.url,
        "A substantial report about the event and its effects. " * 8,
        published_at="2024-03-01T10:00:00+00:00",
        updated_at="2024-03-02T10:00:00+00:00",
        event_date="2024-08-20",
    )

    events = await _run_with_pages(
        monkeypatch,
        [(candidate, page)],
        since="2024-02-29T00:00:00-08:00",
    )

    assert any(event["type"] == "source" for event in events)
    assert len(_FakeDonsetch.searches) == 1


@pytest.mark.asyncio
async def test_since_research_reserves_search_and_read_capacity_for_interval_followups(monkeypatch):
    candidates_and_pages = []
    for index in range(24):
        candidate = research.SearchCandidate(
            f"Climate event report {index}", f"https://news{index}.example/report"
        )
        page = research.FetchedPage(
            candidate.title,
            candidate.url,
            f"Report number {index} about a climate event and its effects. " * 8,
            published_at="2024-03-01T10:00:00+00:00",
            event_date="2024-10-20",
        )
        candidates_and_pages.append((candidate, page))

    _FakeDonsetch.searches = []
    _FakeDonsetch.fetches = []
    _FakeDonsetch.pages_by_url = {
        candidate.url: (candidate, page) for candidate, page in candidates_and_pages
    }
    monkeypatch.setattr(research, "DonsetchMCPClient", _FakeDonsetch)
    events = [
        event
        async for event in research.run_public_research(
            donsetch_url="https://donsetch.example/mcp",
            queries=[f"climate event report facet {index}" for index in range(6)],
            deep=False,
            freshness_required=True,
            since="2024-02-29T00:00:00-08:00",
            as_of="2024-08-31T15:00:00+00:00",
        )
    ]

    planned = [f"climate event report facet {index}" for index in range(6)]
    assert _FakeDonsetch.searches[:3] == planned[:3]
    assert len(_FakeDonsetch.searches) == 6
    assert _FakeDonsetch.searches[3:] == [
        f"{term} events from 2024-02-29 through 2024-08-31" for term in planned[3:]
    ]
    assert len(set(_FakeDonsetch.fetches)) == len(_FakeDonsetch.fetches) == 12
    assert sum(event["type"] == "source" for event in events) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("deep", [False, True])
async def test_time_window_checks_both_subjects_and_researches_the_missing_one(monkeypatch, deep):
    class TwoTopics(_FakeDonsetch):
        searches = []
        fetches = []

        async def search(self, query):
            self.searches.append(query)
            subject = "solar" if "solar" in query else "lunar"
            return [self.pages_by_url[f"https://example.org/{subject}"][0]]

    TwoTopics.pages_by_url = {}
    for subject, event_date in (("solar", "2024-08-20"), ("lunar", "2020-01-02")):
        candidate = research.SearchCandidate(f"{subject} eclipse report", f"https://example.org/{subject}")
        TwoTopics.pages_by_url[candidate.url] = (
            candidate,
            research.FetchedPage(
                candidate.title, candidate.url, f"{subject} eclipse observations. " * 15,
                event_date=event_date, published_at="2024-08-26",
            ),
        )
    monkeypatch.setattr(research, "DonsetchMCPClient", TwoTopics)
    events = [
        event async for event in research.run_public_research(
            donsetch_url="https://donsetch.example/mcp",
            queries=["solar eclipse", "lunar eclipse"], deep=deep,
            since="2024-08-01T00:00:00Z", as_of="2024-08-31T15:00:00Z",
        )
    ]
    assert TwoTopics.searches[:2] == ["solar eclipse", "lunar eclipse"]
    assert any("lunar eclipse" in q and "2024-08-01" in q for q in TwoTopics.searches[2:])
    assert not any("solar eclipse" in q and "2024-08-01" in q for q in TwoTopics.searches[2:])
    assert {e["url"] for e in events if e["type"] == "source"} == set(TwoTopics.pages_by_url)
    assert any(e["type"] == "warning" and "some requested topics" in e["text"] for e in events)


def test_publication_and_update_are_not_dates_of_reported_events():
    source = research.SearchCandidate("Announcement", "https://example.org/announcement")
    for fields in ({"updated_at": "2024-08-29"}, {"published_at": "2024-08-29"}):
        page = research.FetchedPage(source.title, source.url, "A news report.", **fields)
        assert research._has_recent_publication([(source, page)], "2024-08-31T00:00:00Z")
        assert not research._has_window_evidence(
            [(source, page)], "2024-08-01T00:00:00Z", "2024-08-31T00:00:00Z",
        )


@pytest.mark.parametrize("value", ["", "not a date", "2024-02-31"])
def test_worker_rejects_invalid_observation_before_research(value):
    with pytest.raises(ValueError, match="ISO date"):
        Job(endpoint="https://donsetch.example/mcp", queries=["eclipse"], deep=False, as_of=value)


def test_extreme_date_and_deeply_nested_metadata_are_treated_as_unavailable():
    assert research._metadata_date({"date": "0001-01-01T00:00:00+12:00"}, "date") == ""
    nested = "[meta] " + "[" * 3000 + "]" * 3000 + "\nBody."
    assert research._split_meta(nested) == ({}, nested)


@pytest.mark.asyncio
async def test_worker_outage_does_not_report_an_empty_successful_search(monkeypatch):
    class Unavailable(_FakeDonsetch):
        async def search(self, query):
            raise research.DonsetchError("internal failure")

    monkeypatch.setattr(research, "DonsetchMCPClient", Unavailable)
    events = [
        event async for event in research.run_public_research(
            donsetch_url="https://donsetch.example/mcp", queries=["solar eclipse"], deep=False,
        )
    ]
    [failure] = [e for e in events if e["type"] == "warning"]
    assert failure["code"] == "unavailable" and "internal" not in failure["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled,published,expected", [
    (True, "2024-08-15", True),
    (True, "2024-09-01", False),
    (False, "2024-08-15", False),
])
async def test_scheduled_events_can_be_discussed_without_misreporting_prior_outcomes(
    monkeypatch, scheduled, published, expected,
):
    candidate = research.SearchCandidate("Rocket launch schedule", "https://news.example/launch")
    page = research.FetchedPage(
        candidate.title, candidate.url, "Launch planned for later this year. " * 10,
        published_at=published, event_date="2024-12-14",
    )
    monkeypatch.setattr(_FakeDonsetch, "pages_by_url", {candidate.url: (candidate, page)})
    monkeypatch.setattr(research, "DonsetchMCPClient", _FakeDonsetch)
    events = [
        e async for e in research.run_public_research(
            donsetch_url="https://donsetch.example/mcp", queries=["rocket launch schedule"],
            deep=False, as_of="2024-08-31T15:00:00Z", allow_scheduled=scheduled,
        )
    ]
    assert any(e["type"] == "source" for e in events) is expected


@pytest.mark.asyncio
async def test_deep_since_search_reserves_capacity_for_targeted_interval_queries(monkeypatch):
    candidate = research.SearchCandidate("Climate event report", "https://news.example/future-event")
    page = research.FetchedPage(
        candidate.title,
        candidate.url,
        "A substantial report about a future climate event. " * 8,
        published_at="2024-08-20T10:00:00+00:00",
        event_date="2024-10-20",
    )
    _FakeDonsetch.searches = []
    _FakeDonsetch.fetches = []
    _FakeDonsetch.pages_by_url = {candidate.url: (candidate, page)}
    monkeypatch.setattr(research, "DonsetchMCPClient", _FakeDonsetch)
    queries = [f"climate event report facet {index}" for index in range(6)]

    events = [
        event
        async for event in research.run_public_research(
            donsetch_url="https://donsetch.example/mcp",
            queries=queries,
            deep=True,
            since="2024-02-29T00:00:00-08:00",
            as_of="2024-08-31T15:00:00+00:00",
        )
    ]

    assert _FakeDonsetch.searches[:6] == queries
    assert _FakeDonsetch.searches[6:12] == [
        f"{term} events from 2024-02-29 through 2024-08-31" for term in queries
    ]
    assert len(_FakeDonsetch.searches) <= 16
    assert len(_FakeDonsetch.fetches) <= 32
    assert not any(event["type"] == "source" for event in events)


@pytest.mark.asyncio
async def test_future_events_respect_allow_scheduled_without_as_of(monkeypatch):
    candidate = research.SearchCandidate("Rocket launch schedule", "https://news.example/launch")
    page = research.FetchedPage(
        candidate.title,
        candidate.url,
        "The launch is planned for a future date. " * 10,
        published_at="2024-08-15",
        event_date="9999-12-31",
    )
    monkeypatch.setattr(_FakeDonsetch, "pages_by_url", {candidate.url: (candidate, page)})
    monkeypatch.setattr(research, "DonsetchMCPClient", _FakeDonsetch)

    for scheduled in (False, True):
        monkeypatch.setattr(_FakeDonsetch, "searches", [])
        monkeypatch.setattr(_FakeDonsetch, "fetches", [])
        events = [
            event
            async for event in research.run_public_research(
                donsetch_url="https://donsetch.example/mcp",
                queries=["rocket launch schedule"],
                deep=False,
                allow_scheduled=scheduled,
            )
        ]
        assert _FakeDonsetch.searches == ["rocket launch schedule"]
        assert _FakeDonsetch.fetches == [candidate.url]
        sources = [event["url"] for event in events if event["type"] == "source"]
        assert sources == ([candidate.url] if scheduled else [])


@pytest.mark.asyncio
async def test_since_auto_search_uses_unused_slots_for_remaining_planned_terms(monkeypatch):
    queries = [f"climate event report facet {index}" for index in range(6)]
    evidence_text = " ".join(queries[:3])
    candidate = research.SearchCandidate(evidence_text, "https://news.example/recent-event")
    page = research.FetchedPage(
        candidate.title,
        candidate.url,
        (evidence_text + ". Substantial reporting. ") * 8,
        published_at="2024-08-20T10:00:00+00:00",
        event_date="2024-08-20",
    )
    _FakeDonsetch.searches = []
    _FakeDonsetch.fetches = []
    _FakeDonsetch.pages_by_url = {candidate.url: (candidate, page)}
    monkeypatch.setattr(research, "DonsetchMCPClient", _FakeDonsetch)

    events = [
        event
        async for event in research.run_public_research(
            donsetch_url="https://donsetch.example/mcp",
            queries=queries,
            deep=False,
            since="2024-02-29T00:00:00-08:00",
            as_of="2024-08-31T15:00:00+00:00",
        )
    ]

    assert _FakeDonsetch.searches == queries
    assert any(event["type"] == "source" for event in events)


@pytest.mark.parametrize("message", ["through 2024-02-30", "as of someday"])
def test_malformed_explicit_cutoffs_are_reported_as_unapplied(message):
    observed = datetime(2024, 8, 31, 22, tzinfo=ZoneInfo("UTC"))

    assert temporal.mentions_time_window(message)
    clock = temporal.research_clock("America/Los_Angeles", message, observed=observed)

    assert clock.unapplied_window


@pytest.mark.parametrize(
    "message",
    [
        "from 2024-08-29 through 2024-08-01",
        "from 2024-02-30 through 2024-03-01",
        "news from 01/01/2024 through 2025",
        "from 2024 through 2024/05/06",
    ],
)
def test_invalid_date_ranges_do_not_apply_the_through_endpoint(message):
    observed = datetime(2024, 8, 31, 22, tzinfo=ZoneInfo("UTC"))

    clock = temporal.research_clock("America/Los_Angeles", message, observed=observed)

    assert clock.unapplied_window
    assert clock.requested_since is None
    assert clock.requested_until is None
