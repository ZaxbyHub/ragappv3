"""Trusted, user-local time context for General Chat turns."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class TurnClock:
    timezone_name: str
    observed_at: datetime
    requested_until: datetime | None = None

    @property
    def evidence_until(self) -> datetime:
        if self.requested_until is not None and self.requested_until < self.observed_at:
            return self.requested_until
        return self.local_time

    @property
    def local_time(self) -> datetime:
        zone = timezone.utc if self.timezone_name == "UTC" else ZoneInfo(self.timezone_name)
        return self.observed_at.astimezone(zone)

    def prompt_context(self) -> str:
        local_time = self.local_time
        utc_time = self.observed_at.astimezone(timezone.utc)
        constraint = ""
        if self.requested_until is not None:
            constraint = (
                f"- Requested cutoff: {self.requested_until.isoformat(timespec='seconds')}\n"
                f"- Latest usable observation: {self.evidence_until.isoformat(timespec='seconds')}\n"
                "Exclude later publications and revisions. Clearly label any undated background.\n"
            )
        return (
            "Trusted time context for this turn:\n"
            f"- Observation instant (UTC): {utc_time.isoformat(timespec='seconds')}\n"
            f"- User time zone: {self.timezone_name}\n"
            f"- User local date and time: {local_time.isoformat(timespec='seconds')}\n"
            f"{constraint}Resolve relative dates using the user's local time. Do not present a "
            "future date as an observed fact; label any forecast clearly or say "
            "that the fact is not yet available."
        )


def resolve_turn_clock(
    timezone_name: str | None = None,
    as_of: str | datetime | date | None = None,
) -> TurnClock:
    """Resolve an optional ISO observation instant in the user's IANA zone.

    Invalid or unavailable zones fall back to UTC. A date-only `as_of` value is
    interpreted as the end of that local day so the date remains the boundary.
    """

    requested_zone = timezone_name.strip() if isinstance(timezone_name, str) else ""
    try:
        zone = ZoneInfo(requested_zone or "UTC")
        zone_name = zone.key
    except (ZoneInfoNotFoundError, ValueError):
        # Minimal host images can lack the entire IANA database, even UTC.
        zone = timezone.utc
        zone_name = "UTC"

    parsed: datetime | None = None
    if isinstance(as_of, datetime):
        parsed = as_of
    elif isinstance(as_of, date):
        parsed = datetime.combine(as_of, time.max, tzinfo=zone)
    elif isinstance(as_of, str) and as_of.strip():
        value = as_of.strip()[:80]
        normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        try:
            if len(normalized) == 10:
                parsed = datetime.combine(date.fromisoformat(normalized), time.max, tzinfo=zone)
            else:
                parsed = datetime.fromisoformat(normalized)
        except ValueError:
            try:
                parsed_date = date.fromisoformat(value)
            except ValueError:
                parsed = None
            else:
                parsed = datetime.combine(parsed_date, time.max, tzinfo=zone)

    if parsed is None:
        instant = datetime.now(timezone.utc)
    elif parsed.tzinfo is None:
        instant = parsed.replace(tzinfo=zone)
    else:
        instant = parsed.astimezone(timezone.utc)
    return TurnClock(zone_name, instant)


_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_CUTOFF = re.compile(
    r"\b(?:as\s+of|through|no\s+later\s+than|up\s+to(?:\s+and\s+including)?)\s+"
    r"(?:(?P<relative>today|yesterday)|(?P<iso>\d{4}-\d{2}-\d{2})|"
    r"(?:(?P<day_first>\d{1,2})(?:st|nd|rd|th)?\s+)?"
    r"(?P<month>[a-z]{3,9})\.?\s+(?:(?P<day_last>\d{1,2})(?:st|nd|rd|th)?(?:,\s*|\s+))?"
    r"(?P<year>\d{4}))\b",
    re.IGNORECASE,
)


def research_clock(
    timezone_name: str | None, message: str, as_of: str | None = None, *, observed: datetime | None = None,
) -> TurnClock:
    """Keep server time authoritative even when a user requests a future date."""
    clock = resolve_turn_clock(timezone_name, observed)
    local = clock.local_time
    end: datetime | None = None
    if as_of:
        try:
            value = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            if len(as_of) == 10:
                value = datetime.combine(value.date(), time.max)
            end = value.replace(tzinfo=local.tzinfo) if value.tzinfo is None else value.astimezone(local.tzinfo)
        except (ValueError, OverflowError):
            pass
    # Later corrections replace earlier dates in this turn. Only an explicit
    # cutoff takes effect. A date in code or a cited historical event does not.
    for match in _CUTOFF.finditer(message[:20000].casefold()):
        try:
            if match["relative"]:
                day = local.date() - timedelta(days=int(match["relative"] == "yesterday"))
            elif match["iso"]:
                day = date.fromisoformat(match["iso"])
            else:
                month = match["month"]
                number = next((i for i, name in enumerate(_MONTHS, 1) if month in (name, name[:3])), None)
                digits = match["day_first"] or match["day_last"]
                if not number or not digits or (match["day_first"] and match["day_last"]):
                    continue
                day = date(int(match["year"]), number, int(digits))
            end = datetime.combine(day, time.max, tzinfo=local.tzinfo)
        except (ValueError, OverflowError):
            continue
    return replace(clock, requested_until=end)
