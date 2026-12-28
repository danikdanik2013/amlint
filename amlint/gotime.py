"""Go's time.Time and time.Duration, as far as notification templates use them: the layouts of
Time.Format, the text they print as, and moving a time to another time zone.

A time is kept as seconds and nanoseconds rather than a datetime, because the zero time an alert
that still fires has as its end is in the year 1, and west of Greenwich that is the year 0.
"""

import datetime
import math
import re
from functools import lru_cache
from typing import NamedTuple, Optional, Tuple

SECOND = 10 ** 9
MINUTE, HOUR = 60 * SECOND, 3600 * SECOND
_EPOCH = 719162  # days from 0001-01-01 to 1970-01-01
ZERO_TIME = -_EPOCH * 86400  # time.Time{} in Unix seconds
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")
WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


class Duration(int):
    """Nanoseconds."""

    def __str__(self) -> str:
        ns, sign = abs(int(self)), "-" if self < 0 else ""
        if ns == 0:
            return "0s"
        if ns < SECOND:
            unit, size = (("ns", 1) if ns < 1000 else ("µs", 1000) if ns < 10 ** 6
                          else ("ms", 10 ** 6))
            return sign + _decimal(ns, size) + unit
        minutes, rest = divmod(ns, MINUTE)
        text = _decimal(rest, SECOND) + "s"
        if minutes:
            hours, minutes = divmod(minutes, 60)
            text = f"{minutes}m{text}"
            if hours:
                text = f"{hours}h{text}"
        return sign + text


def _decimal(value: int, unit: int) -> str:
    whole, rest = divmod(value, unit)
    digits = str(rest).rjust(len(str(unit)) - 1, "0").rstrip("0") if rest else ""
    return f"{whole}.{digits}" if digits else str(whole)


_UNITS = {"ns": 1, "us": 1000, "µs": 1000, "μs": 1000, "ms": 10 ** 6, "s": SECOND, "m": MINUTE,
          "h": HOUR}
_DURATION_PART = re.compile(r"(\d+\.?\d*|\.\d+)(ns|us|µs|μs|ms|s|m|h)", re.ASCII)


def parse_duration(text: str) -> Optional[Duration]:
    """time.ParseDuration, or None if it fails."""
    body = text[1:] if text[:1] in ("+", "-") else text
    if body == "0":
        return Duration(0)
    total, at = 0, 0
    while at < len(body):
        part = _DURATION_PART.match(body, at)
        if part is None:
            return None
        whole, _, fraction = part[1].partition(".")
        unit = _UNITS[part[2]]
        total += int(whole or 0) * unit
        total += int(fraction or 0) * unit // 10 ** len(fraction)
        at = part.end()
    if not body or total >= 2 ** 63:
        return None
    return Duration(-total if text[:1] == "-" else total)


class Fixed(NamedTuple):
    """A time zone that is only an offset, such as the +02:00 of a timestamp."""
    offset: int
    name: str = ""


UTC = Fixed(0, "UTC")


@lru_cache(maxsize=4096)
def _offset(zone, seconds: int) -> Tuple[int, str]:
    """(seconds east of UTC, abbreviation) of a zoneinfo time zone at that moment."""
    # the first and last days of datetime can't be moved to another zone
    low, high = -62135510400, 253402214400
    moment = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(
        seconds=min(max(seconds, low), high))
    there = moment.astimezone(zone)
    return round(there.utcoffset().total_seconds()), there.tzname() or ""


def _civil(days: int) -> Tuple[int, int, int]:
    """(year, month, day) that many days after 1970-01-01, in any year."""
    era, day = divmod(days + 719468, 146097)
    year = (day - day // 1460 + day // 36524 - day // 146096) // 365
    day -= 365 * year + year // 4 - year // 100
    month = (5 * day + 2) // 153
    day -= (153 * month + 2) // 5 - 1
    month += 3 if month < 10 else -9
    return year + era * 400 + (month <= 2), month, day


def _days(year: int, month: int, day: int) -> int:
    """The inverse of _civil; the month and the day may be out of their ranges."""
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    year -= month <= 2
    era, of_era = divmod(year, 400)
    of_year = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5
    return era * 146097 + of_era * 365 + of_era // 4 - of_era // 100 + of_year + day - 1 - 719468


class Time:
    """A time.Time: Unix seconds, nanoseconds and a time zone."""
    __slots__ = ("seconds", "nanos", "zone")

    def __init__(self, seconds: int, nanos: int = 0, zone=UTC) -> None:
        self.seconds, self.nanos, self.zone = seconds, nanos, zone

    def __eq__(self, other) -> bool:
        return isinstance(other, Time) and (self.seconds, self.nanos, self.zone) == (
            other.seconds, other.nanos, other.zone)

    def __hash__(self) -> int:
        return hash((self.seconds, self.nanos))

    def unix_nanos(self) -> int:
        return self.seconds * SECOND + self.nanos

    def is_zero(self) -> bool:
        return self.seconds == ZERO_TIME and self.nanos == 0

    def within(self, zone) -> "Time":
        return Time(self.seconds, self.nanos, zone)

    def add(self, nanos: int) -> "Time":
        seconds, rest = divmod(self.nanos + nanos, SECOND)
        return Time(self.seconds + seconds, rest, self.zone)

    def offset(self) -> Tuple[int, str]:
        if isinstance(self.zone, Fixed):
            return self.zone
        return _offset(self.zone, self.seconds)

    def local(self) -> Tuple[int, int]:
        """(days since 1970-01-01, second of the day) on the clocks of its zone."""
        return divmod(self.seconds + self.offset()[0], 86400)

    def date(self) -> Tuple[int, int, int]:
        return _civil(self.local()[0])

    def clock(self) -> Tuple[int, int, int]:
        second = self.local()[1]
        return second // 3600, second // 60 % 60, second % 60

    def weekday(self) -> int:
        return (self.local()[0] + 4) % 7

    def year_day(self) -> int:
        return self.local()[0] - _days(self.date()[0], 1, 1) + 1

    def add_date(self, years: int, months: int, days: int) -> "Time":
        year, month, day = self.date()
        local = _days(year + years, month + months, 1) + day - 1 + days
        seconds = local * 86400 + self.local()[1]
        offset = self.offset()[0]
        # like time.Date: the offset on the other side of a change of the clocks
        moved = Time(seconds - offset, self.nanos, self.zone).offset()[0]
        return Time(seconds - moved, self.nanos, self.zone)

    def __str__(self) -> str:
        return self.format("2006-01-02 15:04:05.999999999 -0700 MST")

    def rfc3339(self) -> str:
        return self.format("2006-01-02T15:04:05.999999999Z07:00")

    def format(self, layout: str) -> str:
        """Time.Format."""
        out, at = [], 0
        for hit in _LAYOUT.finditer(layout):
            out.append(layout[at:hit.start()])
            out.append(self._part(hit[0]))
            at = hit.end()
        return "".join(out) + layout[at:]

    def _part(self, std: str) -> str:
        if std[0] in ".,":
            digits = f"{self.nanos:09d}"[:len(std) - 1].ljust(len(std) - 1, "0")
            if std[1] == "9":
                digits = digits.rstrip("0")
            return std[0] + digits if digits else ""
        if std in _DATE_PARTS:
            return _DATE_PARTS[std](*self.date())
        if std in _CLOCK_PARTS:
            return _CLOCK_PARTS[std](*self.clock())
        if std in ("Monday", "Mon"):
            return WEEKDAYS[self.weekday()][:len(std) if std == "Mon" else None]
        if std in ("002", "__2"):
            return str(self.year_day()).rjust(3, "0" if std == "002" else " ")
        offset, name = self.offset()
        if std == "MST":
            return name or _numeric_zone(offset, "-0700")
        return "Z" if std[0] == "Z" and offset == 0 else _numeric_zone(offset, std)


def _numeric_zone(offset: int, std: str) -> str:
    # Go cuts the seconds of a negative offset toward zero
    sign, size = "-" if offset <= -60 else "+", abs(offset)
    colon = ":" if ":" in std else ""
    text = f"{sign}{size // 3600:02d}"
    digits = len(std.replace(":", "")) - 1
    if digits > 2:
        text += f"{colon}{size // 60 % 60:02d}"
    if digits > 4:
        text += f"{colon}{size % 60:02d}"
    return text


# nextStdChunk: what Go recognizes in a layout, the longest first
_LAYOUT = re.compile(
    r"January|Jan(?![a-z])|Monday|Mon(?![a-z])|MST|0[1-6]|002|15|1|2006|2|(?<=_)2006|_2(?!006)|__2"
    r"|3|4|5|PM|pm|[-Z]07:00:00|[-Z]070000|[-Z]07:00|[-Z]0700|[-Z]07"
    r"|[.,](?:0+|9+)(?![0-9])")


def _twelve(hour: int) -> int:
    return hour % 12 or 12


def _year(year: int) -> str:
    return f"-{-year:04d}" if year < 0 else f"{year:04d}"


_DATE_PARTS = {
    "January": lambda y, m, d: MONTHS[m - 1], "Jan": lambda y, m, d: MONTHS[m - 1][:3],
    "1": lambda y, m, d: str(m), "01": lambda y, m, d: f"{m:02d}",
    "2006": lambda y, m, d: _year(y), "06": lambda y, m, d: f"{abs(y) % 100:02d}",
    "2": lambda y, m, d: str(d), "02": lambda y, m, d: f"{d:02d}",
    "_2": lambda y, m, d: f"{d:2d}",
}
_CLOCK_PARTS = {
    "15": lambda h, m, s: f"{h:02d}", "3": lambda h, m, s: str(_twelve(h)),
    "03": lambda h, m, s: f"{_twelve(h):02d}", "4": lambda h, m, s: str(m),
    "04": lambda h, m, s: f"{m:02d}", "5": lambda h, m, s: str(s),
    "05": lambda h, m, s: f"{s:02d}", "PM": lambda h, m, s: "PM" if h >= 12 else "AM",
    "pm": lambda h, m, s: "pm" if h >= 12 else "am",
}

_RFC3339 = re.compile(r"(\d{4})-(\d\d)-(\d\d)[Tt](\d\d):(\d\d):(\d\d)(?:[.,](\d+))?"
                      r"(?:[Zz]|([+-])(\d\d):(\d\d))", re.ASCII)


def parse_rfc3339(text: str) -> Time:
    """A timestamp as the APIs of Prometheus and Alertmanager write it. ValueError otherwise."""
    hit = _RFC3339.fullmatch(text.strip())
    if hit is None:
        raise ValueError(f"'{text}' is not a time such as 2026-12-28T10:00:00Z")
    year, month, day, hour, minute, second = (int(hit[i]) for i in range(1, 7))
    datetime.datetime(max(year, 1), month, day, hour, minute, second)  # ValueError if there's none
    offset = 0
    if hit[8]:
        offset = (int(hit[9]) * 3600 + int(hit[10]) * 60) * (-1 if hit[8] == "-" else 1)
    nanos = int((hit[7] or "")[:9].ljust(9, "0"))
    seconds = _days(year, month, day) * 86400 + hour * 3600 + minute * 60 + second - offset
    return Time(seconds, nanos, Fixed(offset) if offset else UTC)


def humanize_duration(seconds: float) -> str:
    """HumanizeDuration of prometheus/common."""
    from .govalues import format_float

    def short(value: float) -> str:
        return format_float(value, "g", 4)

    if math.isnan(seconds) or math.isinf(seconds):
        return short(seconds)
    if seconds == 0:
        return short(seconds) + "s"
    if abs(seconds) >= 2 ** 63:
        raise OverflowError
    if abs(seconds) >= 1:
        sign, seconds = "-" if seconds < 0 else "", abs(seconds)
        whole = int(seconds)
        days, hours = whole // 86400, whole // 3600 % 24
        minutes, rest = whole // 60 % 60, whole % 60
        if days:
            return f"{sign}{days}d {hours}h {minutes}m {rest}s"
        if hours:
            return f"{sign}{hours}h {minutes}m {rest}s"
        if minutes:
            return f"{sign}{minutes}m {rest}s"
        return f"{sign}{short(seconds)}s"
    prefix = ""
    for unit in "munpfazy":
        if abs(seconds) >= 1:
            break
        prefix, seconds = unit, seconds * 1000
    return f"{short(seconds)}{prefix}s"
