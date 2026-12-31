"""Trusted, user-local time context for General Chat turns."""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class TurnClock:
    timezone_name: str
    observed_at: datetime
    requested_until: datetime | None = None
    requested_since: datetime | None = None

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
        if self.requested_until is not None or self.requested_since is not None:
            start = (
                self.requested_since.isoformat(timespec="seconds")
                if self.requested_since is not None else "unspecified"
            )
            end = (
                self.requested_until.isoformat(timespec="seconds")
                if self.requested_until is not None else "the latest usable observation"
            )
            constraint = (
                f"- Requested start: {start}\n"
                f"- Requested cutoff: {end}\n"
                f"- Latest usable observation: {self.evidence_until.isoformat(timespec='seconds')}\n"
                "Treat only events inside the interval as current. A recent page revision does not make an older event current. "
                "Exclude later publications and future events. Clearly label earlier or undated material as background.\n"
            )
        return (
            "Trusted time context for this turn:\n"
            f"- Observation instant (UTC): {utc_time.isoformat(timespec='seconds')}\n"
            f"- User time zone: {self.timezone_name}\n"
            f"- User local date and time: {local_time.isoformat(timespec='seconds')}\n"
            f"{constraint}Resolve relative dates using the user's local time. Do not present a "
            "future date as an observed fact; label any forecast clearly or say "
            "that the fact is not yet available. A requested future period is a "
            "forecast window. Keep it separate from historical search cutoffs."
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
_WINDOW_UNIT = r"days?|weeks?|months?|years?|d[ií]as?|semanas?|mes(?:es)?|a[nñ]os?"
_WINDOW_COUNTS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12,
    "several": 6, "few": 3, "a few": 3, "couple": 2, "a couple": 2,
}
_WINDOW = re.compile(
    r"\b(?P<relative>last|past|previous|recent|últimos|ultimos|últimas|ultimas)\s+"
    r"(?:(?P<count>\d{1,3}|several|(?:a\s+)?few|(?:a\s+)?couple|a|an|one|two|three|"
    r"four|five|six|seven|eight|nine|ten|eleven|twelve)\s+(?:of\s+)?)?"
    rf"(?P<unit>{_WINDOW_UNIT})\b",
    re.IGNORECASE,
)
_WINDOW_FEW = re.compile(
    rf"\b(?P<count>(?:a\s+)?(?:few|couple)|several)\s+(?:of\s+)?(?P<unit>{_WINDOW_UNIT})\b",
    re.IGNORECASE,
)
_FUTURE_WINDOW_PREFIX = re.compile(
    r"\b(?:in|within|next|coming|upcoming|following|pr[oó]xim[oa]s?)\s*$",
    re.IGNORECASE,
)
_FUTURE_WINDOW_SUFFIX = re.compile(
    r"\s+(?:from\s+now|ahead|later|out|to\s+come)\b", re.IGNORECASE,
)
_CALENDAR_UNIT = re.compile(
    r"(?:\s+of\s+(?:(?:the|a|this|that|each|every|any|next)\s+)?(?:week|month|quarter|year)"
    r"|['’]s\s+(?:date|timestamp|weekday|day\s+number))\b",
    re.IGNORECASE,
)


def _subtract_months(value: date, months: int) -> date:
    year, month_zero = divmod(value.year * 12 + value.month - 1 - months, 12)
    if year < 1:
        return date.min
    month = month_zero + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def _window_start(message: str, anchor: date, zone: tzinfo) -> datetime | None:
    # The last explicit correction wins. A standalone "several months"
    # still has the same meaning as "the last several months".
    text = message[:20_000]
    match = max(
        (item for pattern in (_WINDOW, _WINDOW_FEW) for item in pattern.finditer(text)
         if not _CALENDAR_UNIT.match(text, item.end())
         and (pattern is _WINDOW or (
             not _FUTURE_WINDOW_PREFIX.search(text[max(0, item.start() - 48):item.start()])
             and not _FUTURE_WINDOW_SUFFIX.match(text, item.end())
         ))),
        key=lambda item: item.start(), default=None,
    )
    if match is None:
        return None
    unit = match["unit"].casefold()
    relative = match.groupdict().get("relative", "").casefold()
    default = "several" if relative in {"últimos", "ultimos", "últimas", "ultimas"} else "1"
    count_text = " ".join((match["count"] or default).casefold().split())
    if count_text.isdecimal():
        count = int(count_text)
    else:
        count = _WINDOW_COUNTS.get(count_text, 1)
    if not 0 < count <= 120:
        return None
    if unit.startswith(("month", "mes")):
        day = _subtract_months(anchor, count)
    elif unit.startswith(("year", "año", "ano")):
        day = _subtract_months(anchor, count * 12)
    else:
        days = count * (7 if unit.startswith(("week", "semana")) else 1)
        day = anchor - timedelta(days=min((anchor - date.min).days, days))
    return datetime.combine(day, time.min, tzinfo=zone)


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
    anchor = min(end.date(), local.date()) if end is not None else local.date()
    since = _window_start(message.casefold(), anchor, local.tzinfo)
    if since is not None and since > clock.observed_at.astimezone(local.tzinfo):
        since = None
    return replace(clock, requested_until=end, requested_since=since)
