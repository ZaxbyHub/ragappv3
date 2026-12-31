from datetime import date, datetime, timezone

from general_chat import temporal
from general_chat.temporal import resolve_turn_clock


def test_turn_clock_needs_no_system_database_to_fall_back_to_utc(monkeypatch):
    def missing(key):
        raise temporal.ZoneInfoNotFoundError(key)

    monkeypatch.setattr(temporal, "ZoneInfo", missing)
    clock = resolve_turn_clock("America/Chicago", "2026-07-03T00:15:00Z")
    assert clock.timezone_name == "UTC"
    assert clock.local_time == datetime(2026, 7, 3, 0, 15, tzinfo=timezone.utc)
    assert "User time zone: UTC" in clock.prompt_context()


def test_turn_clock_resolves_relative_date_boundary_in_user_zone():
    clock = resolve_turn_clock("America/Los_Angeles", "2026-01-01T01:15:00Z")

    assert clock.local_time.date() == date(2025, 12, 31)
    assert clock.local_time.hour == 17
    assert "User local date and time: 2025-12-31T17:15:00-08:00" in clock.prompt_context()


def test_turn_clock_accepts_naive_and_date_only_as_of_values():
    naive = resolve_turn_clock("America/New_York", "2026-05-02T09:30:00")
    date_only = resolve_turn_clock("America/New_York", date(2026, 5, 2))

    assert naive.observed_at.tzinfo is not None
    assert naive.local_time.isoformat() == "2026-05-02T09:30:00-04:00"
    assert date_only.local_time.isoformat() == "2026-05-02T23:59:59.999999-04:00"


def test_turn_clock_falls_back_to_utc_for_unknown_zone_and_mentions_future_limit():
    clock = resolve_turn_clock("Unknown/Zone", datetime(2026, 1, 2, tzinfo=timezone.utc))

    assert clock.timezone_name == "UTC"
    assert "future date as an observed fact" in clock.prompt_context()
