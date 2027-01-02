from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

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


def test_turn_clock_normalizes_zone_name_case():
    clock = resolve_turn_clock("america/los_angeles", "2026-01-01T01:15:00Z")

    assert clock.timezone_name == "America/Los_Angeles"
    assert clock.local_time.isoformat() == "2025-12-31T17:15:00-08:00"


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


def test_turn_clock_falls_back_for_timezone_os_errors(monkeypatch):
    def broken_zone(key):
        raise OSError(f"zone data unavailable for {key}")

    monkeypatch.setattr(temporal, "ZoneInfo", broken_zone)
    clock = resolve_turn_clock("America", "2026-07-03T00:15:00Z")

    assert clock.timezone_name == "UTC"
    assert clock.local_time == datetime(2026, 7, 3, 0, 15, tzinfo=timezone.utc)


def test_research_clock_accepts_365_day_windows_and_marks_oversized_attempts():
    observed = datetime(2024, 8, 31, 15, 0, tzinfo=timezone.utc)
    clock = temporal.research_clock("UTC", "show events from the last 365 days", observed=observed)
    oversized = temporal.research_clock("UTC", "show events from the last 5000 days", observed=observed)

    assert clock.requested_since == datetime(2023, 9, 1, tzinfo=timezone.utc)
    assert clock.requested_until is None
    assert oversized.requested_since is None
    assert oversized.unapplied_window is True
    assert "Do not claim coverage" in oversized.prompt_context()
    assert not temporal.research_clock(
        "UTC", "the last 5000 days, actually the last 7 days", observed=observed,
    ).unapplied_window
    assert not temporal.research_clock(
        "UTC", "How do I store rice for several months?", observed=observed,
    ).unapplied_window
    assert temporal.mentions_time_window("show events from the last 5000 days")


def test_last_year_is_calendar_bounded_but_past_year_is_rolling():
    observed = datetime(2024, 8, 31, 15, tzinfo=timezone.utc)
    last = temporal.research_clock("UTC", "show events last year", observed=observed)
    assert last.requested_since == datetime(2023, 1, 1, tzinfo=timezone.utc)
    assert last.requested_until == datetime(2023, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc)
    assert last.evidence_until == last.requested_until
    for wording in ("past year", "last 1 year", "last year, actually the past year"):
        rolling = temporal.research_clock("UTC", wording, observed=observed)
        assert rolling.requested_since == datetime(2023, 8, 31, tzinfo=timezone.utc)
        assert rolling.requested_until is None
    comparison = temporal.research_clock("UTC", "compare last year vs this year", observed=observed)
    assert comparison.requested_since == last.requested_since
    assert comparison.evidence_until == observed


def test_last_year_uses_the_local_year_at_new_year():
    observed = datetime(2025, 1, 1, 1, tzinfo=timezone.utc)
    clock = temporal.research_clock("America/Los_Angeles", "last year", observed=observed)
    assert clock.requested_since.isoformat() == "2023-01-01T00:00:00-08:00"
    assert clock.requested_until.isoformat() == "2023-12-31T23:59:59.999999-08:00"


def test_research_clock_resolves_calendar_years_and_months_within_a_year():
    observed = datetime(2024, 8, 31, 15, 0, tzinfo=timezone.utc)
    calendar_year = temporal.research_clock("UTC", "show events during 2024", observed=observed)
    final_month = temporal.research_clock("UTC", "show events from the last month of 2025", observed=observed)

    assert calendar_year.requested_since == datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert calendar_year.requested_until == datetime(
        2024, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc,
    )
    assert final_month.requested_since == datetime(2025, 12, 1, tzinfo=timezone.utc)
    assert final_month.requested_until == datetime(
        2025, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc,
    )


def test_research_clock_parses_month_cutoffs_and_both_ends_of_a_range():
    observed = datetime(2024, 9, 10, 12, 0, tzinfo=timezone.utc)
    month_cutoff = temporal.research_clock("UTC", "show changes as of March 2024", observed=observed)
    date_range = temporal.research_clock(
        "UTC",
        "show changes from March 1, 2024 through Sept 5, 2024",
        observed=observed,
    )

    assert month_cutoff.requested_until == datetime(
        2024, 3, 31, 23, 59, 59, 999999, tzinfo=timezone.utc,
    )
    assert date_range.requested_since == datetime(2024, 3, 1, tzinfo=timezone.utc)
    assert date_range.requested_until == datetime(
        2024, 9, 5, 23, 59, 59, 999999, tzinfo=timezone.utc,
    )


def test_research_clock_parses_spanish_window_counts():
    clock = temporal.research_clock(
        "UTC",
        "eventos de los últimos tres meses",
        observed=datetime(2024, 8, 31, 15, 0, tzinfo=timezone.utc),
    )

    assert clock.requested_since == datetime(2024, 5, 31, tzinfo=timezone.utc)


def test_research_clock_comparison_covers_both_calendar_periods():
    observed = datetime(2024, 8, 31, 15, 0, tzinfo=timezone.utc)
    months = temporal.research_clock("UTC", "compare last month vs this month", observed=observed)
    years = temporal.research_clock("UTC", "compare 2023 vs 2024", observed=observed)
    calendar_months = temporal.research_clock(
        "UTC",
        "compare last month of 2025 vs last month of 2024",
        observed=observed,
    )

    assert months.requested_since == datetime(2024, 7, 1, tzinfo=timezone.utc)
    assert months.requested_until is None
    assert years.requested_since == datetime(2023, 1, 1, tzinfo=timezone.utc)
    assert years.requested_until == datetime(
        2024, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc,
    )
    assert calendar_months.requested_since == datetime(2024, 12, 1, tzinfo=timezone.utc)
    assert calendar_months.requested_until == datetime(
        2025, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc,
    )


def test_research_clock_cutoff_keeps_the_repeated_midnight_day():
    zone = ZoneInfo("America/Havana")
    clock = temporal.research_clock(
        "America/Havana",
        "show changes as of 2020-11-01",
        observed=datetime(2020, 11, 3, 12, 0, tzinfo=timezone.utc),
    )
    start = datetime(2020, 11, 1, 0, 0, tzinfo=zone)
    next_midnight = datetime(2020, 11, 2, 0, 0, tzinfo=zone)

    assert next_midnight.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=25)
    assert (
        clock.requested_until.astimezone(timezone.utc) + timedelta(microseconds=1)
        == next_midnight.astimezone(timezone.utc)
    )
    assert clock.requested_until.fold == 1


def test_turn_clock_extreme_cutoff_does_not_overflow_evidence_context():
    clock = temporal.research_clock(
        "Pacific/Kiritimati",
        "show changes as of 9999-12-31",
        observed=datetime(9999, 12, 30, 12, 0, tzinfo=timezone.utc),
    )

    assert clock.requested_until is not None
    assert "Latest usable observation:" in clock.prompt_context()


def test_temporal_intent_distinguishes_periods_from_durations_and_unrelated_today():
    assert temporal.mentions_time_window("as of 2024-02-30")
    assert temporal.mentions_time_window("next 3 months")
    assert temporal.mentions_time_window("in a few days")
    assert not temporal.mentions_time_window("help me get through today")
    assert not temporal.mentions_time_window("How do I store rice for several months?")
    assert not temporal.mentions_time_window("Do Tesla batteries last 8 years?")
    assert not temporal.mentions_time_window("last days of Pompeii")

    assert temporal.research_clock("UTC", "help me get through today").requested_until is None
    assert temporal.research_clock("UTC", "in a few days").requested_since is None
    assert temporal.research_clock("UTC", "How do I store rice for several months?").requested_since is None
    assert temporal.research_clock("UTC", "Do Tesla batteries last 8 years?").requested_since is None
    assert temporal.research_clock("UTC", "last days of Pompeii").requested_since is None
