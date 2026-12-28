"""The alerts that really fired, for `amlint replay`: read from Prometheus' HTTP API, or from
a file `amlint replay --export` wrote.

While an alert fires, Prometheus stores a sample of `ALERTS{alertstate="firing"}` with the
alert's labels at every rule evaluation, and marks the series stale when it stops. A range
query therefore has a point at every step the alert was firing at. Points one step apart are
one alert; a missing step ends it, and the next point starts another.
"""

import http.client
import json
import ssl
import time
import urllib.error
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, Iterator, List, Optional, TextIO, Tuple
from urllib.parse import urlencode, urlsplit

from .httpconfig import Login

QUERY = 'ALERTS{alertstate="firing"}'
DAY = 86400
MAX_POINTS = 11000  # Prometheus refuses a range query with more points per series
TIMEOUT = 60  # seconds, for each request
FILE_VERSION = 1
_NOT_LABELS = ("__name__", "alertstate")
_TIME = "%Y-%m-%dT%H:%M:%SZ"

Progress = Callable[[int, int], None]


class HistoryError(ValueError):
    """The history can't be read, or there is nothing in it."""


@dataclass
class Alert:
    """One time an alert fired, from the first to the last step it was seen firing at."""
    labels: Dict[str, str]
    start: int  # Unix time, as is `end`
    end: int


@dataclass
class History:
    start: int
    end: int
    step: int  # seconds between two looks at Prometheus
    alerts: List[Alert]  # by start, then labels


def format_time(at: int) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime(_TIME)


def minute(at: int) -> str:
    """A time for people to read, in UTC, such as 2026-12-19 03:10."""
    return format_time(at)[:16].replace("T", " ")


def rough_duration(seconds: float) -> str:
    """A duration in its two biggest units, such as 2d 4h."""
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        n, seconds = divmod(round(seconds), size)
        if n or parts:
            parts.append(f"{n}{unit}" if n else "")
        if len(parts) == 2:
            break
    return " ".join(filter(None, parts))


def _parse_time(text: str) -> int:
    return int(datetime.strptime(text, _TIME).replace(tzinfo=timezone.utc).timestamp())


def _in_order(alerts: List[Alert]) -> List[Alert]:
    return sorted(alerts, key=lambda a: (a.start, sorted(a.labels.items())))


# ── From Prometheus ──────────────────────────────────────────────────

def fetch(url: str, days: int, step: int, now: Optional[int] = None,
          progress: Optional[Progress] = None,
          login: Optional[Login] = None) -> Tuple[History, List[str]]:
    """The alerts that fired in the last `days` days, and the warnings Prometheus gave.
    `progress` is called with the number of requests done and to do."""
    api = _api(url)
    # On multiples of the step, so the same moments are looked at whenever this runs.
    end = int(time.time() if now is None else now) // step * step
    start = end - days * DAY // step * step
    alerts: List[Alert] = []
    latest: Dict[tuple, Alert] = {}
    warnings: List[str] = []
    parts = list(chunks(start, end, step))
    for n, (begin, finish) in enumerate(parts):
        if progress:
            progress(n, len(parts))
        result, warned = _query_range(api, begin, finish, step, login or Login())
        warnings += [w for w in warned if w not in warnings]
        try:
            for series in result:
                _add(series, step, alerts, latest)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise HistoryError(f"{url} answered with something other than the time series "
                               f"Prometheus returns") from None
    if not alerts:
        raise HistoryError(
            f"no alert fired in the last {days} day{'s' if days != 1 else ''}: {QUERY} has no "
            f"data at {url}. Is this the Prometheus that evaluates your alerting rules?")
    return History(start, end, step, _in_order(alerts)), warnings


def chunks(start: int, end: int, step: int) -> Iterator[Tuple[int, int]]:
    """The range split into queries of a day each, which keeps every answer small, or less
    when a day has more points than Prometheus returns. Both ends of a query are included."""
    points = min(MAX_POINTS, max(1, DAY // step))
    while start <= end:
        yield start, min(end, start + (points - 1) * step)
        start += points * step


def _add(series: dict, step: int, alerts: List[Alert], latest: Dict[tuple, Alert]) -> None:
    """Adds one series of a chunk: its points extend the alert the last chunk ended with, or
    start new ones."""
    labels = {k: v for k, v in series["metric"].items() if k not in _NOT_LABELS}
    key = tuple(sorted(labels.items()))
    alert = latest.get(key)
    for at, _ in series["values"]:
        at = int(at)
        if alert is not None and at - alert.end <= step:
            alert.end = max(alert.end, at)
        else:
            alert = latest[key] = Alert(labels, at, at)
            alerts.append(alert)


def _api(url: str) -> str:
    """The query_range endpoint below a Prometheus address, which may have a path."""
    if "@" in url.split("//", 1)[-1].split("/", 1)[0]:  # don't print this one
        raise HistoryError("the Prometheus address has a user name or password in it. Put them "
                           "into a file for --http-config instead")
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError when it isn't a number
        valid = parts.scheme in ("http", "https") and parts.hostname \
            and not parts.query and not parts.fragment
    except ValueError:
        valid = False
    if not valid:
        raise HistoryError(f"{url!r} is not a Prometheus address, such as "
                           f"http://prometheus:9090")
    return url.rstrip("/") + "/api/v1/query_range"


def _query_range(api: str, start: int, end: int, step: int,
                 login: Login) -> Tuple[list, List[str]]:
    params = urlencode({"query": QUERY, "start": start, "end": end, "step": step})
    base = api[:-len("/api/v1/query_range")]
    try:
        with login.open(f"{api}?{params}", TIMEOUT) as response:
            body = response.read()
    except urllib.error.HTTPError as e:
        with e:
            detail = _error_of(e)
        if e.code in (401, 403):
            detail += (". It refused the login or the tenant" if login.headers else
                       ". It needs a login or a tenant: see --header and --http-config")
        raise HistoryError(f"{base} answered HTTP {e.code} {e.reason}{detail}") from None
    except (OSError, http.client.HTTPException) as e:  # URLError is an OSError
        reason = getattr(e, "reason", None) or e
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise HistoryError(f"can't reach Prometheus at {base}: its certificate isn't "
                               f"trusted: {reason.verify_message}. If a private CA signed it, "
                               f"give that as ca_file with --http-config") from None
        reason = getattr(reason, "strerror", None) or reason
        if "timed out" in str(reason):
            reason = "it took too long to answer. If the query is too heavy, use a larger --step"
        raise HistoryError(f"can't reach Prometheus at {base}: "
                           f"{str(reason) or type(e).__name__}") from None
    try:
        doc = json.loads(body)
    except ValueError:
        raise HistoryError(f"{base} didn't answer with JSON. Is this the address of "
                           f"Prometheus itself, and not of a login page or another "
                           f"service?") from None
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, dict) or doc.get("status") != "success" \
            or not isinstance(data.get("result"), list):
        raise HistoryError(f"{base} didn't answer like Prometheus' API")
    warned = doc.get("warnings")
    return data["result"], [str(w) for w in warned] if isinstance(warned, list) else []


def _error_of(response) -> str:
    """The reason in a Prometheus error answer: {"status": "error", "error": "..."}."""
    try:
        doc = json.loads(response.read())
        return f": {doc['error']}" if doc["error"] else ""
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
        return ""


# ── To and from a file ───────────────────────────────────────────────

def dump(history: History, out: TextIO) -> None:
    """Writes the history as JSON, one alert per line."""
    head = {"amlint_history": FILE_VERSION, "start": format_time(history.start),
            "end": format_time(history.end), "step": history.step}
    out.write(json.dumps(head, indent=2)[:-2] + ',\n  "alerts": [\n')
    out.write(",\n".join("    " + json.dumps(
        {"labels": a.labels, "start": format_time(a.start), "end": format_time(a.end)},
        ensure_ascii=False) for a in history.alerts))
    out.write("\n  ]\n}\n")


def parse(text: str) -> History:
    """The history in a file dump() wrote."""
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise HistoryError(f"not JSON: {e}") from None
    version = doc.get("amlint_history") if isinstance(doc, dict) else None
    if version is None:
        raise HistoryError("not a file written by amlint replay --export")
    if version != FILE_VERSION:
        raise HistoryError(f"it has format version {version}, and this amlint reads version "
                           f"{FILE_VERSION}. Upgrade amlint, or export the history again")
    try:
        alerts = []
        for a in doc["alerts"]:
            labels = {str(k): str(v) for k, v in a["labels"].items()}
            alerts.append(Alert(labels, _parse_time(a["start"]), _parse_time(a["end"])))
        history = History(_parse_time(doc["start"]), _parse_time(doc["end"]), int(doc["step"]),
                          _in_order(alerts))
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise HistoryError(f"damaged: {type(e).__name__}: {e}. Export the history "
                           f"again") from None
    if not alerts:
        raise HistoryError("no alerts in it")
    return history
