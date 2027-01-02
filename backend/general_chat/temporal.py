"""Trusted, user-local time context for General Chat turns."""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


@dataclass(frozen=True)
class TurnClock:
    timezone_name: str
    observed_at: datetime
    requested_until: datetime | None = None
    requested_since: datetime | None = None
    publication_cutoff: datetime | None = None
    unapplied_window: bool = False
    has_api_cutoff: bool = False

    @property
    def evidence_until(self) -> datetime:
        # A user can ask about a future schedule as it was known on a
        # historical date. Keep the event period and observation separate.
        limit = self.observed_at
        for candidate in (self.publication_cutoff, self.requested_until):
            if candidate is not None and candidate < limit:
                limit = candidate
        return self.local_time if limit is self.observed_at else limit

    @property
    def future_period(self) -> bool:
        """A requested schedule can start after the latest observable publication."""
        return self.requested_since is not None and self.requested_since > self.evidence_until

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
                "Treat only events inside the interval as current. "
                "A recent page revision does not make an older event current. Exclude later publications. "
                "Clearly label earlier or undated material as background. Describe future events only as "
                "plans or forecasts supported by evidence already available at the observation time.\n"
            )
        if self.unapplied_window:
            constraint += (
                "An explicit date range could not be applied. Do not claim coverage of the "
                "whole period. Give dates for verified findings and state the limitation.\n"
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


@lru_cache(maxsize=1)
def _zone_names_by_casefold() -> dict[str, str]:
    try:
        return {name.casefold(): name for name in available_timezones()}
    except OSError:
        return {}


def resolve_turn_clock(
    timezone_name: str | None = None,
    as_of: str | datetime | date | None = None,
) -> TurnClock:
    """Resolve an optional ISO observation instant in the user's IANA zone.

    Invalid or unavailable zones fall back to UTC. A date-only `as_of` value is
    interpreted as the end of that local day so the date remains the boundary.
    IANA names are matched without case differences so lookup behavior is stable
    across filesystems with different case rules.
    """

    requested_zone = timezone_name.strip() if isinstance(timezone_name, str) else ""
    try:
        canonical_zone = _zone_names_by_casefold().get(requested_zone.casefold()) if requested_zone else "UTC"
        zone = ZoneInfo(canonical_zone or requested_zone or "UTC")
        zone_name = zone.key
    except (ZoneInfoNotFoundError, ValueError, OSError):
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

    try:
        if parsed is None:
            instant = datetime.now(timezone.utc)
        elif parsed.tzinfo is None:
            instant = parsed.replace(tzinfo=zone)
        else:
            instant = parsed.astimezone(timezone.utc)
        clock = TurnClock(zone_name, instant)
        # Converting an extreme instant to a local zone can overflow at the
        # ends of datetime's supported range. Treat it like an invalid as_of.
        clock.local_time
    except (OverflowError, ValueError):
        clock = TurnClock(zone_name, datetime.now(timezone.utc))
    return clock


_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTH_NUMBER = {
    alias: number
    for number, name in enumerate(_MONTHS, 1)
    for alias in (name, name[:3], "sept" if name == "september" else name[:3])
}
_MONTH_PATTERN = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_DATE_TOKEN = (
    rf"(?:\d{{4}}-\d{{1,2}}(?:-\d{{1,2}})?|"
    rf"(?:(?:\d{{1,2}}(?:st|nd|rd|th)?\s+)?(?:{_MONTH_PATTERN})\.?\s+"
    rf"(?:(?:\d{{1,2}}(?:st|nd|rd|th)?)(?:,\s*|\s+))?\d{{4}})|\d{{4}})"
)
_DATE_TOKEN_RE = re.compile(rf"(?<!\w){_DATE_TOKEN}(?!\w)", re.IGNORECASE)
_NAMED_MONTH = re.compile(
    rf"\b(?:in|during|throughout|for|month\s+of)\s+(?P<value>(?:{_MONTH_PATTERN})\.?\s+\d{{4}})\b",
    re.IGNORECASE,
)
_LEADING_DATE = re.compile(
    r"\s*(?:(?:sorry|actually|no|i meant?|correction|make that|use)\b[\s,:-]*){0,2}"
    r"(?:as (?:of|at)|through|until|up to|ending (?:on|in)|no later than|since|from|in|on|by)\s+"
    rf"(?:today|yesterday|now|{_DATE_TOKEN}|(?:{_MONTH_PATTERN})(?=[,!.?]|$))"
    r"(?!\w)[\s,;:!?.-]*",
    re.IGNORECASE,
)
# Consume the entire numeric token before validating it in _parse_date_span.
# A fourth component makes the whole date invalid, including a range endpoint.
_EXPLICIT_DATE = rf"(?:\d{{1,4}}(?:[./-]\d+)+|{_DATE_TOKEN})(?![./-]\d)"
_CUTOFF = re.compile(
    rf"\b(?:as\s+of|through|no\s+later\s+than|up\s+to(?:\s+and\s+including)?)\s+"
    rf"(?P<value>today|yesterday|now|{_EXPLICIT_DATE})\b",
    re.IGNORECASE,
)
_RANGE = re.compile(
    rf"\b(?:from|between)\s+(?P<start>{_EXPLICIT_DATE})\s+"
    rf"(?:through|to|until|and)\s+(?P<end>{_EXPLICIT_DATE})\b",
    re.IGNORECASE,
)
_WINDOW_UNIT = r"days?|weeks?|months?|years?|d[ií]as?|semanas?|mes(?:es)?|a[nñ]os?"
_WINDOW_COUNTS = {
    "a": 1, "an": 1, "one": 1, "uno": 1, "una": 1, "un": 1,
    "two": 2, "dos": 2, "three": 3, "tres": 3, "four": 4, "cuatro": 4,
    "five": 5, "cinco": 5, "six": 6, "seis": 6, "seven": 7, "siete": 7,
    "eight": 8, "ocho": 8, "nine": 9, "nueve": 9, "ten": 10, "diez": 10,
    "eleven": 11, "once": 11, "twelve": 12, "doce": 12,
    "several": 6, "few": 3, "a few": 3, "couple": 2, "a couple": 2,
}
_COUNT_PATTERN = (
    r"\d+(?:,\d{3})*|several|(?:a\s+)?few|(?:a\s+)?couple|a|an|one|uno|una|un|two|dos|three|tres|"
    r"four|cuatro|five|cinco|six|seis|seven|siete|eight|ocho|nine|nueve|ten|diez|"
    r"eleven|once|twelve|doce"
)
_WINDOW = re.compile(
    r"\b(?P<relative>last|past|previous|recent|next|coming|upcoming|following|in|within|"
    r"últim[oa]s?|ultim[oa]s?|pasad[oa]s?|pr[oó]xim[oa]s?)\s+"
    rf"(?:(?P<count>{_COUNT_PATTERN})\s+(?:of\s+)?)?"
    rf"(?P<unit>{_WINDOW_UNIT})\b",
    re.IGNORECASE,
)
_WINDOW_FEW = re.compile(
    rf"\b(?P<count>(?:a\s+)?(?:few|couple)|several)\s+(?:of\s+)?(?P<unit>{_WINDOW_UNIT})\b",
    re.IGNORECASE,
)
_FUTURE_WINDOW_PREFIX = re.compile(
    r"\b(?:in|within|next|coming|upcoming|following|pr[oó]xim[oa]s?)\s+(?:(?:a|an|the)\s+)?$",
    re.IGNORECASE,
)
_DURATION_FOR_PREFIX = re.compile(r"\bfor(?:\s+(?:the|a|an))?\s*$", re.IGNORECASE)
_FUTURE_WINDOW_SUFFIX = re.compile(
    r"\s+(?:from\s+now|ahead|later|out|to\s+come)\b", re.IGNORECASE,
)
_CALENDAR_UNIT = re.compile(
    rf"(?:\s+of\s+(?:(?:the|a|this|that|each|every|any|next)\s+)?"
    rf"(?:week|month|quarter|year|\d{{4}}|{_MONTH_PATTERN})"
    r"|['’]s\s+(?:date|timestamp|weekday|day\s+number))\b",
    re.IGNORECASE,
)
_CALENDAR_MONTH_OF_YEAR = re.compile(
    r"\blast\s+(?P<count>\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)?\s*"
    r"months?\s+of\s+(?P<year>\d{4})\b",
    re.IGNORECASE,
)
_CALENDAR_MONTH_REFERENCE = re.compile(
    rf"\blast\s+(?:\d+\s+)?months?\s+of\s+(?:\d{{4}}|{_MONTH_PATTERN})\b",
    re.IGNORECASE,
)
_CALENDAR_YEAR = re.compile(r"\b(?:in|during|throughout|for|year\s+of)\s+(?P<year>\d{4})\b", re.IGNORECASE)
_THIS_PERIOD = re.compile(r"\b(?:this|current)\s+(?P<unit>week|month|year)\b", re.IGNORECASE)
_COMPARISON = re.compile(r"\b(?:compare|comparison|versus|vs\.?|compared\s+(?:with|to))\b", re.IGNORECASE)
_FUTURE_RELATIVE = {
    "next", "coming", "upcoming", "following", "in", "within",
    "próximo", "próxima", "proximo", "proxima", "próximos", "próximas", "proximos", "proximas",
}


def _subtract_months(value: date, months: int) -> date:
    year, month_zero = divmod(value.year * 12 + value.month - 1 - months, 12)
    if year < 1:
        return date.min
    month = month_zero + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def _parse_date_span(value: str) -> tuple[date, date] | None:
    """Return the inclusive local date span represented by an ISO/month/year token."""
    token = value.strip().rstrip(".")
    iso = re.fullmatch(r"(?P<year>\d{4})(?:-(?P<month>\d{1,2})(?:-(?P<day>\d{1,2}))?)?", token)
    if iso is not None:
        try:
            year = int(iso["year"])
            if iso["month"] is None:
                return date(year, 1, 1), date(year, 12, 31)
            month = int(iso["month"])
            if iso["day"] is not None:
                day = date(year, month, int(iso["day"]))
                return day, day
            return date(year, month, 1), date(year, month, monthrange(year, month)[1])
        except (ValueError, OverflowError):
            return None

    named = re.fullmatch(
        rf"(?:(?P<day_first>\d{{1,2}})(?:st|nd|rd|th)?\s+)?"
        rf"(?P<month>{_MONTH_PATTERN})\.?\s+"
        rf"(?:(?P<day_last>\d{{1,2}})(?:st|nd|rd|th)?(?:,\s*|\s+))?"
        rf"(?P<year>\d{{4}})",
        token,
        re.IGNORECASE,
    )
    if named is None or (named["day_first"] and named["day_last"]):
        return None
    try:
        year = int(named["year"])
        month = _MONTH_NUMBER[named["month"].casefold().rstrip(".")]
        day_text = named["day_first"] or named["day_last"]
        if day_text is not None:
            day = date(year, month, int(re.sub(r"(?:st|nd|rd|th)$", "", day_text, flags=re.IGNORECASE)))
            return day, day
        return date(year, month, 1), date(year, month, monthrange(year, month)[1])
    except (KeyError, ValueError, OverflowError):
        return None


def _local_start(day: date, zone: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=zone)


def _local_end(day: date, zone: tzinfo) -> datetime:
    # Prefer the later fold if a midnight fallback repeats the day's final hour.
    return datetime.combine(day, time.max.replace(fold=1), tzinfo=zone)


def _first_of_month(anchor: date, months_back: int = 0) -> date:
    year, month_zero = divmod(anchor.year * 12 + anchor.month - 1 - months_back, 12)
    if year < 1:
        return date.min
    return date(year, month_zero + 1, 1)


def _window_matches(message: str, *, include_future: bool = False) -> list[re.Match[str]]:
    text = message[:20_000]
    matches: dict[tuple[int, int], re.Match[str]] = {}
    for pattern in (_WINDOW, _WINDOW_FEW):
        for item in pattern.finditer(text):
            prefix = text[max(0, item.start() - 48):item.start()]
            if _CALENDAR_UNIT.match(text, item.end()):
                continue
            relative = item.groupdict().get("relative", "").casefold()
            if not relative and _DURATION_FOR_PREFIX.search(prefix):
                continue
            if not include_future and (
                relative in _FUTURE_RELATIVE
                # "In a few months" looks ahead. In "in recent months"
                # the explicit direction belongs to the window itself.
                or (not relative and _FUTURE_WINDOW_PREFIX.search(prefix))
                or _FUTURE_WINDOW_SUFFIX.match(text, item.end())
            ):
                continue
            if relative == "last" and re.search(r"\b(?:do|does|did)\s+(?:[\w’'-]+\s+){1,6}$", prefix, re.IGNORECASE):
                continue
            if (
                item["count"] is None
                and item["unit"].casefold().startswith("day")
                and re.match(r"\s+of\b", text[item.end():], re.IGNORECASE)
            ):
                continue
            matches.setdefault((item.start(), item.end()), item)
    ordered = sorted(matches.values(), key=lambda item: (item.start(), -item.end()))
    result: list[re.Match[str]] = []
    covered_until = -1
    for item in ordered:
        if item.start() < covered_until:
            continue
        result.append(item)
        covered_until = item.end()
    return result


def _window_count(match: re.Match[str]) -> int | None:
    unit = match["unit"].casefold()
    relative = match.groupdict().get("relative", "").casefold()
    count_text = " ".join((match["count"] or "").casefold().split()).replace(",", "")
    if count_text.isdecimal():
        # Avoid huge integer conversions and classify oversized requests as
        # explicit-but-unsupported temporal intent.
        if len(count_text) > 5:
            return None
        count = int(count_text)
    elif count_text:
        count = _WINDOW_COUNTS.get(count_text)
        if count is None:
            return None
    elif relative in {"últimos", "ultimos", "últimas", "ultimas", "último", "ultimo", "última", "ultima"}:
        if unit.startswith(("mes", "month")):
            count = 6
        elif unit.startswith(("semana", "week")):
            count = 3
        elif unit.startswith(("día", "dia", "day")):
            count = 7
        else:
            count = 1
    elif unit.startswith(("month", "mes")) and match["unit"].casefold().endswith("s"):
        count = 3
    elif unit.startswith(("week", "semana")) and match["unit"].casefold().endswith("s"):
        count = 4
    elif unit.startswith(("day", "día", "dia")) and match["unit"].casefold().endswith("s"):
        count = 7
    else:
        count = 1

    if unit.startswith(("day", "día", "dia")):
        maximum = 365
    elif unit.startswith(("week", "semana")):
        maximum = 52
    elif unit.startswith(("month", "mes")):
        maximum = 120
    else:
        maximum = 10
    return count if 0 < count <= maximum else None


def _is_last_year(match: re.Match[str]) -> bool:
    return (
        match["count"] is None
        and match["unit"].casefold() == "year"
        and match.groupdict().get("relative", "").casefold() == "last"
    )


def _window_date(match: re.Match[str], anchor: date) -> date | None:
    count = _window_count(match)
    if count is None:
        return None
    unit = match["unit"].casefold()
    if unit.startswith(("month", "mes")):
        return _subtract_months(anchor, count)
    if _is_last_year(match):
        return date(anchor.year - 1, 1, 1) if anchor.year > 1 else None
    if unit.startswith(("year", "año", "ano")):
        return _subtract_months(anchor, count * 12)
    days = count * (7 if unit.startswith(("week", "semana")) else 1)
    return anchor - timedelta(days=min((anchor - date.min).days, days))


def _window_bounds(
    matches: list[re.Match[str]], anchor: date, zone: tzinfo,
) -> tuple[datetime | None, datetime | None]:
    # The last explicit correction wins. A comparison is handled separately
    # so one of its periods cannot erase the other.
    match = matches[-1] if matches else None
    if match is None:
        return None, None
    day = _window_date(match, anchor)
    if day is None:
        return None, None
    # "Last year" is a complete calendar period. "Past year" and
    # explicitly counted years retain their rolling, date-to-date meaning.
    through = _local_end(date(day.year, 12, 31), zone) if _is_last_year(match) else None
    return _local_start(day, zone), through


def _comparison_bounds(
    message: str, anchor: date, zone: tzinfo,
) -> tuple[datetime | None, datetime | None] | None:
    text = message[:20_000]
    if not _COMPARISON.search(text):
        return None
    starts: list[date] = []
    ends: list[date] = []
    relative_matches = _window_matches(text)
    for item in relative_matches:
        start = _window_date(item, anchor)
        if start is None:
            continue
        relative = item.groupdict().get("relative", "").casefold()
        unit = item["unit"].casefold()
        if unit.startswith(("month", "mes")) and item["count"] is None:
            if relative == "last":
                start = _first_of_month(anchor, 1)
            elif relative == "previous":
                start = _first_of_month(anchor, 2)
        elif relative == "previous":
            count = _window_count(item)
            if count is not None:
                if unit.startswith(("month", "mes")):
                    start = _subtract_months(start, count)
                elif unit.startswith(("year", "año", "ano")):
                    start = _subtract_months(start, count * 12)
                else:
                    span = count * (7 if unit.startswith(("week", "semana")) else 1)
                    start = date.min if (start - date.min).days < span else start - timedelta(days=span)
        starts.append(start)

    for item in _THIS_PERIOD.finditer(text):
        unit = item["unit"].casefold()
        if unit == "month":
            starts.append(_first_of_month(anchor))
        elif unit == "year":
            starts.append(date(anchor.year, 1, 1))
        else:
            starts.append(anchor - timedelta(days=anchor.weekday()))

    for item in _CALENDAR_MONTH_OF_YEAR.finditer(text):
        span = _calendar_month_span(item)
        if span is not None:
            starts.append(span[0])
            ends.append(span[1])

    for item in _DATE_TOKEN_RE.finditer(text):
        prefix = text[max(0, item.start() - 48):item.start()]
        if re.search(r"\blast\s+(?:\d+\s+)?months?\s+of\s+$", prefix, re.IGNORECASE):
            continue
        if re.fullmatch(r"\d{4}", item[0]):
            try:
                year = int(item[0])
                starts.append(date(year, 1, 1))
                ends.append(date(year, 12, 31))
            except (ValueError, OverflowError):
                continue
            continue
        span = _parse_date_span(item[0])
        if span is not None:
            starts.append(span[0])
            ends.append(span[1])
    if len(starts) < 2:
        return None
    earliest = min(starts)
    # Explicit calendar comparisons retain their named end; relative periods
    # use evidence_until as their latest usable boundary.
    until = max(ends) if ends else None
    since = _local_start(earliest, zone)
    end = _local_end(until, zone) if until is not None else None
    return since, end


def _calendar_month_span(item: re.Match[str]) -> tuple[date, date] | None:
    count_text = (item["count"] or "1").casefold()
    count = int(count_text) if count_text.isdecimal() else _WINDOW_COUNTS.get(count_text)
    year = int(item["year"])
    if count is None or not 1 <= count <= 12:
        return None
    try:
        return date(year, 13 - count, 1), date(year, 12, 31)
    except (ValueError, OverflowError):
        return None


def without_leading_date(message: str) -> str:
    """Remove a leading date modifier while retaining any following subject."""
    match = _LEADING_DATE.match(message[:256])
    return message[match.end():] if match and match.end() < 256 else message


def _calendar_month_of_year(message: str) -> tuple[date, date] | None:
    named = _NAMED_MONTH.search(message[:20_000])
    if named is not None:
        return _parse_date_span(named["value"])
    for item in _CALENDAR_MONTH_OF_YEAR.finditer(message[:20_000]):
        span = _calendar_month_span(item)
        if span is not None:
            return span
    return None


def _non_temporal_today_through(message: str, match: re.Match[str]) -> bool:
    if match["value"].casefold() != "today":
        return False
    prefix = message[max(0, match.start() - 64):match.start()]
    return bool(re.search(r"\bhelp\s+me\s+(?:get\s+)?$", prefix, re.IGNORECASE))


def mentions_time_window(message: str) -> bool:
    """Return whether a query makes an explicit temporal-window attempt.

    Unsupported counts and malformed dates still count as intent so callers
    can avoid inheriting an earlier interval. Ordinary durations and calendar
    arithmetic do not count.
    """
    text = message[:20_000]
    if (
        _window_matches(text, include_future=True)
        or _RANGE.search(text)
        or _CALENDAR_MONTH_REFERENCE.search(text)
        or _calendar_month_of_year(text)
    ):
        return True
    if _CALENDAR_YEAR.search(text):
        return True
    for match in _CUTOFF.finditer(text):
        if not _non_temporal_today_through(text, match):
            return True
    if re.search(r"\bas\s+of\s+\S+", text, re.IGNORECASE):
        return True
    if _COMPARISON.search(text) and (_DATE_TOKEN_RE.search(text) or _THIS_PERIOD.search(text)):
        return True
    return False


def research_clock(
    timezone_name: str | None, message: str, as_of: str | None = None, *, observed: datetime | None = None,
) -> TurnClock:
    """Keep server time authoritative even when a user requests a future date."""
    clock = resolve_turn_clock(timezone_name, observed)
    local = clock.local_time
    end: datetime | None = None
    since: datetime | None = None
    invalid_cutoff = False
    if as_of:
        try:
            as_of_value = as_of.strip()[:80]
            value = datetime.fromisoformat(as_of_value.replace("Z", "+00:00"))
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of_value):
                value = datetime.combine(value.date(), time.max)
            try:
                end = (
                    value.replace(tzinfo=local.tzinfo)
                    if value.tzinfo is None
                    else value.astimezone(local.tzinfo)
                )
            except (OverflowError, ValueError):
                end = None
                invalid_cutoff = True
        except (ValueError, OverflowError):
            invalid_cutoff = True

    publication_cutoff = end
    text = message[:20_000]
    range_match = _RANGE.search(text)
    valid_range = False
    invalid_range = range_match is not None
    if range_match is not None:
        start_span = _parse_date_span(range_match["start"])
        end_span = _parse_date_span(range_match["end"])
        if start_span is not None and end_span is not None and start_span[0] <= end_span[1]:
            since = _local_start(start_span[0], local.tzinfo)
            end = _local_end(end_span[1], local.tzinfo)
            valid_range = True
            invalid_range = False

    # Later corrections replace earlier dates in this turn. Only an explicit
    # cutoff takes effect. A date in code or a cited historical event does not.
    cutoff_matches = list(_CUTOFF.finditer(text))
    for match in cutoff_matches:
        # The range parser owns both endpoints. In particular, do not retain a
        # valid-looking `through` endpoint when the other endpoint is invalid.
        if range_match is not None and range_match.start() <= match.start() < range_match.end():
            continue
        try:
            if _non_temporal_today_through(text, match):
                continue
            value = match["value"]
            relative = value.casefold()
            if relative in {"today", "yesterday", "now"}:
                day = local.date() - timedelta(days=int(relative == "yesterday"))
                end = _local_end(day, local.tzinfo)
                invalid_cutoff = False
            else:
                span = _parse_date_span(value)
                if span is not None:
                    end = _local_end(span[1], local.tzinfo)
                    invalid_cutoff = False
                else:
                    invalid_cutoff = True
        except (ValueError, OverflowError):
            invalid_cutoff = True

    # `as of` is recognized as temporal intent even when its value is not a
    # supported date token, so preserve that limitation for the caller.
    as_of_intents = list(re.finditer(r"\bas\s+of\s+\S+", text, re.IGNORECASE))
    for intent in as_of_intents:
        if not any(match.start() <= intent.start() < match.end() for match in cutoff_matches):
            if not cutoff_matches or intent.end() > cutoff_matches[-1].end():
                invalid_cutoff = True

    windows = _window_matches(text)
    comparison = _comparison_bounds(text, local.date(), local.tzinfo)
    # A correction replaces an earlier duration. Comparisons need both sides.
    relevant = windows if _COMPARISON.search(text) else windows[-1:]
    unapplied_window = (
        invalid_range
        or invalid_cutoff
        or any(_window_count(item) is None for item in relevant)
    )
    calendar_period = _calendar_month_of_year(text)
    if valid_range:
        pass
    elif comparison is not None:
        comparison_since, comparison_until = comparison
        if comparison_since is not None:
            since = comparison_since
        if comparison_until is not None:
            end = comparison_until
    elif calendar_period is not None:
        since = _local_start(calendar_period[0], local.tzinfo)
        end = _local_end(calendar_period[1], local.tzinfo)
    elif since is None and _CALENDAR_YEAR.search(text):
        year_match = _CALENDAR_YEAR.search(text)
        try:
            year = int(year_match["year"])
            since = _local_start(date(year, 1, 1), local.tzinfo)
            end = _local_end(date(year, 12, 31), local.tzinfo)
        except (ValueError, OverflowError):
            pass

    anchor = min(end.date(), local.date()) if end is not None else local.date()
    if since is None:
        since, relative_end = _window_bounds(windows, anchor, local.tzinfo)
        if relative_end is not None:
            end = relative_end
    try:
        observed_local = clock.observed_at.astimezone(local.tzinfo)
    except (OverflowError, ValueError):
        observed_local = local
    explicit_period = (
        valid_range
        or comparison is not None
        or calendar_period is not None
        or _CALENDAR_YEAR.search(text) is not None
    )
    if since is not None and since > observed_local and not explicit_period:
        since = None
    return replace(
        clock, requested_until=end, requested_since=since,
        publication_cutoff=publication_cutoff if explicit_period else None,
        has_api_cutoff=publication_cutoff is not None,
        unapplied_window=unapplied_window,
    )
