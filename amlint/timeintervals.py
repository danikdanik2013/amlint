"""Alertmanager time intervals: read and validated the way timeinterval.go does it in
Alertmanager 0.35, and evaluated for one moment, or day by day, to tell when an interval is
active.

An interval is a list of entries; it is active when any entry is. An entry is active when
each field it sets matches (an entry with no fields always is). Fields are lists of
ranges; an explicit empty list matches nothing. Only a weekday range may wrap around:
friday:monday is Friday to Monday.
"""

import calendar
import datetime
import re
from functools import lru_cache
from typing import Dict, List, NamedTuple, Optional, Tuple

from .target import current

Range = Tuple[int, int]  # inclusive, except times: [start, end) in minutes of the day

WEEKDAYS = {"sunday": 0, "monday": 1, "tuesday": 2, "wednesday": 3, "thursday": 4,
            "friday": 5, "saturday": 6}
MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_TIME = re.compile(r"^(([01][0-9])|(2[0-3])):[0-5][0-9]$|^24:00$")
_INT = re.compile(r"[+-]?[0-9]+")
_FIELDS = ("times", "weekdays", "days_of_month", "months", "years", "location")
DAY = 24 * 60

# How many years of days to evaluate: weekdays and dates repeat every 28 years (until 2100).
CYCLE = 28


class Entry(NamedTuple):
    times: Optional[List[Range]]
    weekdays: Optional[List[Range]]
    days_of_month: Optional[List[Range]]
    months: Optional[List[Range]]
    years: Optional[List[Range]]
    location: Optional[str]


class Reader(NamedTuple):
    """Who reads a time interval, where that differs from Alertmanager 0.35."""
    refuses: str        # what happens to an interval it can't read, for messages
    wrapped_week: bool  # reads weekdays: ['friday:monday'], as Alertmanager 0.35 does (#5579)
    any_month: bool     # reads month numbers outside 1 to 12, as it did until 0.35 (#5626)


ALERTMANAGER = Reader("Alertmanager refuses to load this config", True, False)
ALERTMANAGER_BEFORE_0_35 = Reader("Alertmanager refuses to load this config", False, True)
# Grafana's fork of Alertmanager 0.27 (timeinterval.go in grafana/prometheus-alertmanager)
GRAFANA = Reader("Grafana refuses to load this config", False, True)
# The Prometheus operator checks an AlertmanagerConfig's intervals itself (validation.go in
# pkg/apis/monitoring) before Alertmanager sees them.
OPERATOR = Reader("The Prometheus operator rejects this AlertmanagerConfig", False, False)


class Interval(dict):
    """A time interval of a config, with a `reader` other than Alertmanager."""
    reader: Reader


def read_by(reader: Reader, interval: dict) -> Interval:
    out = Interval(interval)
    out.reader = reader
    return out


def reader_of(interval: dict) -> Reader:
    return getattr(interval, "reader",
                   ALERTMANAGER_BEFORE_0_35 if current().lacks(35) else ALERTMANAGER)


class IntervalError(ValueError):
    def __init__(self, message: str, where: str, since: Optional[str] = None) -> None:
        super().__init__(message)
        self.where = where  # path below the entry, such as "times[0]"
        self.since = since  # the first Alertmanager that refuses it, when older ones don't


def _text(value) -> Optional[str]:
    if isinstance(value, bool) or value is None:
        return None
    return str(value)


def _go_int(text: str) -> Optional[int]:
    return int(text) if _INT.fullmatch(text) else None


def _range(text: str, member) -> Range:
    """stringableRangeFromString: `a` or `a:b`, lower-cased, each end read by `member`."""
    text = text.lower()
    if ":" in text:
        parts = text.split(":")
        if len(parts) != 2:
            raise ValueError(f"couldn't parse range {text}, invalid format")
        return member(parts[0]), member(parts[1])
    value = member(text)
    return value, value


def _weekday(text: str) -> int:
    if text not in WEEKDAYS:
        raise ValueError(f"{text} is not a valid weekday")
    return WEEKDAYS[text]


def _month(text: str) -> int:
    if text in MONTHS:
        return MONTHS[text]
    value = _go_int(text)
    if value is None:
        raise ValueError(f"{text} is not a valid month")
    return value


def _number(text: str) -> int:
    value = _go_int(text)
    if value is None:
        raise ValueError(f'strconv.Atoi: parsing "{text}": invalid syntax')
    return value


def _minutes(text: str) -> int:
    if not _TIME.match(text):
        raise ValueError(f"couldn't parse timestamp {text}, invalid format")
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


def _list(entry: dict, key: str, parse) -> Optional[List[Range]]:
    """The ranges of one field, None when the field isn't set."""
    if key not in entry or entry[key] is None:
        return None
    items = entry[key]
    if not isinstance(items, list):
        raise IntervalError(f"{key} must be a list", key)
    out = []
    for i, item in enumerate(items):
        try:
            out.append(parse(item))
        except ValueError as e:
            raise IntervalError(str(e), f"{key}[{i}]", getattr(e, "since", None)) from None
    return out


def _times(item) -> Range:
    if not isinstance(item, dict):
        raise ValueError("times entries need start_time and end_time")
    start, end = _text(item.get("start_time")), _text(item.get("end_time"))
    if not start or not end:
        raise ValueError("both start and end times must be provided")
    begin, finish = _minutes(start), _minutes(end)
    if begin >= finish:
        raise ValueError("start time cannot be equal or greater than end time")
    return begin, finish


def _weekdays(item, reader: Reader) -> Range:
    """Begins after it ends when it wraps around the end of the week (friday:monday)."""
    begin, end = _range(_text(item) or "", _weekday)
    if begin > end and not reader.wrapped_week:
        raise ValueError("start day cannot be before end day" + (
            "; only Alertmanager 0.35 and later read a range that wraps around the end of the week"
            if reader is ALERTMANAGER_BEFORE_0_35 else ""))
    return begin, end


def _days(item) -> Range:
    if isinstance(item, dict):  # an AlertmanagerConfig daysOfMonth entry: {start, end}
        item = f"{item.get('start')}:{item.get('end', item.get('start'))}"
    begin, end = _range(_text(item) or "", _number)
    for day in (begin, end):
        if day == 0 or not -31 <= day <= 31:
            raise ValueError(f"{day} is not a valid day of the month: out of range")
    if begin < 0 < end:
        raise ValueError("end day must be negative if start day is negative")
    if (28 + begin if begin < 0 else begin) > (28 + end if end < 0 else end):
        raise ValueError(f"end day {end} is always before start day {begin}")
    return begin, end


def _months(item, reader: Reader) -> Range:
    begin, end = _range(_text(item) or "", _month)
    for month in (begin, end):
        if not 1 <= month <= 12 and not reader.any_month:
            raise IntervalError(f"{month} is not a valid month: out of range", "", "0.35")
    if begin > end:
        names = {v: k for k, v in MONTHS.items()}
        raise ValueError(f"end month {names.get(end, '')} is before start month "
                         f"{names.get(begin, '')}")
    return begin, end


def _years(item) -> Range:
    begin, end = _range(_text(item) or "", _number)
    if begin > end:
        raise ValueError(f"end year {end} is before start year {begin}")
    return begin, end


def parse_entry(entry, reader: Reader = ALERTMANAGER) -> Entry:
    """One entry of an interval's time_intervals: list; IntervalError if `reader` rejects
    it. Locations are not checked here (see location_problem)."""
    if not isinstance(entry, dict):
        raise IntervalError("an entry must be a mapping", "")
    location = entry.get("location")
    return Entry(
        times=_list(entry, "times", _times),
        weekdays=_list(entry, "weekdays", lambda item: _weekdays(item, reader)),
        days_of_month=_list(entry, "days_of_month", _days),
        months=_list(entry, "months", lambda item: _months(item, reader)),
        years=_list(entry, "years", _years),
        location=None if location is None else _text(location),
    )


_ZONES = None


def location_problem(name: str) -> Optional[str]:
    """Why time.LoadLocation fails for `name`, or None if it works (or amlint can't tell:
    there is no time zone database here)."""
    global _ZONES
    if name in ("", "UTC", "Local"):
        return None
    if _ZONES is None:
        try:
            import zoneinfo
            _ZONES = zoneinfo.available_timezones()
        except Exception:
            _ZONES = set()
    if not _ZONES or name in _ZONES:
        return None
    return f"unknown time zone {name}"


# ── When an entry is active ────────────────────────────────────────────

def _in(ranges: List[Range], value: int) -> bool:
    return any(begin <= value <= end for begin, end in ranges)


def _on_weekday(ranges: List[Range], day: int) -> bool:
    """`day` is Go's Weekday: Sunday is 0. A range that begins after it ends wraps around
    the end of the week."""
    return any(begin <= day <= end if begin <= end else day >= begin or day <= end
               for begin, end in ranges)


def _day_matches(e: Entry, day: datetime.date) -> bool:
    if e.days_of_month is not None:
        size = calendar.monthrange(day.year, day.month)[1]
        hit = False
        for begin, end in e.days_of_month:
            begin = size + begin + 1 if begin < 0 else begin
            end = size + end + 1 if end < 0 else end
            if begin > size:
                continue
            begin, end = max(-size, min(begin, size)), max(-size, min(end, size))
            if begin <= day.day <= end:
                hit = True
                break
        if not hit:
            return False
    if e.months is not None and not _in(e.months, day.month):
        return False
    if e.weekdays is not None and not _on_weekday(e.weekdays, (day.weekday() + 1) % 7):
        return False
    if e.years is not None and not _in(e.years, day.year):
        return False
    return True


def minutes_on(e: Entry, day: datetime.date) -> List[Range]:
    """The minutes of `day` (in the entry's location) during which the entry is active."""
    if not _day_matches(e, day):
        return []
    if e.times is None:
        return [(0, DAY)]
    return list(e.times)


@lru_cache(maxsize=None)
def zone(location: Optional[str]) -> Optional[datetime.tzinfo]:
    """The time zone an entry is read in, for datetime.astimezone: UTC when it names none, and
    None (this machine's) for "Local". IntervalError if it can't be loaded."""
    if location in (None, "", "UTC"):
        return datetime.timezone.utc
    if location == "Local":
        return None
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(location)
    except Exception:  # an unknown name, or no time zone database on this machine
        raise IntervalError(f"can't load the time zone {location} (on a machine without a time "
                            f"zone database, run `pip install tzdata`)", "location") from None


_WHEN = re.compile(r"(?P<day>\d{4}-\d\d-\d\d|[A-Za-z]+)[ T]+"
                   r"(?P<time>\d?\d:\d\d)(?::\d\d(?:\.\d+)?)? *"
                   r"(?P<zone>[+-][01]\d:?[0-5]\d|[A-Za-z][\w+/-]*)?", re.ASCII)


def parse_when(text: str, now: Optional[datetime.datetime] = None) -> datetime.datetime:
    """A moment such as `2026-12-27 03:00`, in UTC as time intervals are, unless an offset or a
    time zone follows. With `now` (aware), also `now` and the next `sunday 03:00`. ValueError if
    it is anything else."""
    text = text.strip()
    if now and text.lower() == "now":
        return now.astimezone(datetime.timezone.utc)
    m = _WHEN.fullmatch(text)
    weekday = None
    if m and m["day"][0].isalpha():
        weekday = next((n for name, n in WEEKDAYS.items() if m["day"].lower() in (name, name[:3])),
                       None)
    if not m or m["day"][0].isalpha() and (weekday is None or not now):
        raise ValueError("expected a date and a time, such as '2026-12-27 03:00' or "
                         "'2026-12-27 03:00 Europe/Kyiv'" + (
                             ", a day of the week, such as 'sunday 03:00', or now" if now else ""))
    place = _place(m["zone"] or "UTC")

    def on(day: str) -> datetime.datetime:
        when = datetime.datetime.fromisoformat(f"{day} {m['time']:0>5}")
        if not 1970 <= when.year < 9999:
            raise ValueError("the year must be from 1970 to 9998")
        # through UTC, for the times a clock skips when it goes forward
        return when.replace(tzinfo=place).astimezone(datetime.timezone.utc).astimezone(place)
    if weekday is None:
        return on(m["day"])
    today = now.astimezone(place).date()
    ahead = (weekday - (today.weekday() + 1)) % 7
    when = on(str(today + datetime.timedelta(days=ahead)))
    return when if when > now else on(str(today + datetime.timedelta(days=ahead + 7)))


def _place(name: str) -> Optional[datetime.tzinfo]:
    """The time zone of a moment: Z, an offset such as +02:00, or a name."""
    if name[0] in "+-":
        offset = datetime.timedelta(hours=int(name[1:3]), minutes=int(name[-2:]))
        return datetime.timezone(-offset if name[0] == "-" else offset)
    if name in ("Z", "z"):
        return datetime.timezone.utc
    problem = location_problem(name)
    if problem:
        raise ValueError(problem)
    return zone(name)


def describe(when: datetime.datetime) -> str:
    return f"{when:%A %Y-%m-%d %H:%M} {when.tzinfo}"


def active_at(entries: List[Entry], when: datetime.datetime) -> bool:
    """Whether the interval is active at `when`, which must be aware: ContainsTime in
    timeinterval.go, for any entry."""
    for e in entries:
        local = when.astimezone(zone(e.location))
        minute = local.hour * 60 + local.minute
        if any(begin <= minute < end for begin, end in minutes_on(e, local.date())):
            return True
    return False


def days(entries: List[Entry], today: datetime.date) -> List[datetime.date]:
    """The days to evaluate: from today for CYCLE years, or to the last year an entry
    names, at most 400 years on."""
    last = today.year + CYCLE
    for e in entries:
        for _, end in e.years or ():
            last = max(last, min(end, today.year + 400))
    count = (datetime.date(last, 12, 31) - today).days + 1
    return [today + datetime.timedelta(days=n) for n in range(max(count, 0))]


def ever_active(entries: List[Entry], today: datetime.date) -> bool:
    """Whether the interval is active at any time from today on."""
    return any(minutes_on(e, day) for day in days(entries, today) for e in entries)


def union(ranges: List[Range]) -> List[Range]:
    out: List[Range] = []
    for begin, end in sorted(ranges):
        if out and begin <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((begin, end))
    return out


def never_sends(mute: List[List[Entry]], active: List[List[Entry]],
                today: datetime.date) -> bool:
    """Whether a route muted by the `mute` intervals, and active only during the `active`
    ones (if any), has no minute left to send from today on. All entries must share one
    location: their days are compared as calendar days."""
    every = [e for interval in mute + active for e in interval]
    for day in days(every, today):
        muted = union([r for interval in mute for e in interval for r in minutes_on(e, day)])
        if active:
            open_ = union([r for interval in active for e in interval
                           for r in minutes_on(e, day)])
        else:
            open_ = [(0, DAY)]
        if _minus(open_, muted):
            return False
    return True


def _minus(ranges: List[Range], cut: List[Range]) -> bool:
    """Whether any minute of `ranges` is outside `cut` (both unions)."""
    for begin, end in ranges:
        at = begin
        for c_begin, c_end in cut:
            if c_end <= at or c_begin >= end:
                continue
            if c_begin > at:
                return True
            at = max(at, c_end)
            if at >= end:
                break
        if at < end:
            return True
    return False


def always_active(entries: List[Entry]) -> bool:
    """Whether an interval is active at every minute, wherever it is evaluated."""
    for e in entries:
        if all(getattr(e, f) is None for f in ("days_of_month", "months", "years")) \
                and (e.weekdays is None or all(_on_weekday(e.weekdays, d) for d in range(7))) \
                and (e.times is None or union(e.times) == [(0, DAY)]):
            return True
    return False


def same_location(intervals: Dict[str, List[Entry]]) -> bool:
    places = {e.location or "UTC" for entries in intervals.values() for e in entries}
    return len(places) <= 1
