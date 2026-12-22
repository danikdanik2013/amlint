"""The notifications Alertmanager sends for alerts that fire and resolve over time, for the
counts in `amlint replay`.

Mirrors Alertmanager's dispatcher and notification pipeline:

  - dispatch.go: a route puts its alerts into groups by their group_by labels. A group is
    flushed group_wait after its first alert, then every group_interval, until a flush leaves
    no firing alert in it. The next alert starts a new group, with a group_wait of its own.
  - notify.go: a flush drops the inhibited alerts, and sends nothing outside the route's
    active_time_intervals or during its mute_time_intervals. Resolved alerts leave the group
    all the same, so nobody hears of an alert that resolves while it is muted.
  - dedup_stage.go: each integration of the receiver then compares the group with the last
    notification it sent for it. It sends another when an alert is new, when all alerts have
    resolved (or some, with send_resolved), or when repeat_interval has passed. That
    notification outlives the group: an alert that comes back before it was reported resolved
    isn't new.

A repeat_interval that is a multiple of group_interval ends just before the notification it
counts from was delivered, since that took a moment. So the repeat waits for the next flush:
with the defaults, a notification repeats every 4h5m, not every 4h.

Every notification is taken to arrive at once. Not simulated: silences, failed deliveries, a
restart or a reload of Alertmanager (which flushes the groups anew), and Prometheus sending a
resolved alert again for 15 minutes.

tests/differential/test_notifications.py checks this against a running Alertmanager.
"""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import ceil
from typing import Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from .linter import _INTEGRATION_KEYS, _parse_duration, _receivers, _scalar
from .routing import GROUP_BY_ALL, Inhibitor, RouteMatch, RouteOpts, Router, RoutingError
from .timeintervals import Entry, active_at

# How long Alertmanager remembers a notification: --data.retention, by default. An older one
# is sent again, even if repeat_interval is longer.
RETENTION = 5 * 86400

# Integrations that don't send resolved alerts unless `send_resolved: true` says so
_RESOLVED_OFF = {"email_configs", "rocketchat_configs", "slack_configs", "wechat_configs"}

# Why a notification is sent, in the words of Alertmanager's NotifyReason
FIRST = "first notification"
NEW_ALERTS = "new alerts added"
SOME_RESOLVED = "some alerts resolved"
ALL_RESOLVED = "all alerts resolved"
REPEAT = "repeat interval elapsed"

Key = Tuple[Tuple[str, str], ...]  # labels as a sorted tuple


@dataclass
class Firing:
    """One time an alert fired: from `start` until it resolved, in Unix time."""
    labels: Dict[str, str]
    start: float
    resolved: float
    key: Key = field(init=False)

    def __post_init__(self) -> None:
        # an empty label is the same as no label
        self.key = tuple(sorted((k, v) for k, v in self.labels.items() if v))


@dataclass(frozen=True)
class Integration:
    """One entry of a receiver's *_configs."""
    receiver: str
    kind: str  # "slack" for slack_configs
    index: int
    send_resolved: bool


@dataclass
class Notification:
    at: float
    integration: Integration
    group: Dict[str, str]  # the group labels
    reason: str
    firing: List[Dict[str, str]]
    resolved: List[Dict[str, str]]  # empty without send_resolved


@dataclass
class _Sent:
    """The last notification an integration sent for a group (nflog.go)."""
    at: float
    firing: Set[Key]
    resolved: Set[Key]


def integrations(cfg: dict) -> Dict[str, List[Integration]]:
    """The integrations of each receiver that has any."""
    out: Dict[str, List[Integration]] = {}
    for r in _receivers(cfg):
        name = _scalar(r.get("name"))
        for key in sorted(_INTEGRATION_KEYS):
            entries = r.get(key)
            for i, entry in enumerate(entries if isinstance(entries, list) else []):
                entry = entry if isinstance(entry, dict) else {}
                kind, send = key[:-len("_configs")], entry.get("send_resolved")
                if key == "grafana_managed_receiver_configs":
                    kind, send = _scalar(entry.get("type")), not entry.get("disableResolveMessage")
                elif send is None:
                    send = key not in _RESOLVED_OFF
                out.setdefault(name, []).append(Integration(name, kind, i, bool(send)))
    return out


class Notifier:
    """A config, ready to send notifications. Raises RoutingError for a timing Alertmanager
    refuses to load."""

    def __init__(self, cfg: dict, router: Router, inhibitor: Inhibitor,
                 intervals: Mapping[str, List[Entry]]) -> None:
        self._router = router
        self._inhibitor = inhibitor
        self._integrations = integrations(cfg)
        self._intervals = intervals
        self._active: Dict[Tuple[str, int], bool] = {}
        for _, route in router._paths():
            for key in ("group_interval", "repeat_interval"):
                if not _parse_duration(getattr(route.opts, key)):
                    raise RoutingError(f"{route.opts.origin[key]}: {key} cannot be zero")

    def notifications(self, alerts: Iterable[Firing], until: float) -> Iterator[Notification]:
        """What is sent up to `until`, group by group."""
        alerts = sorted(alerts, key=lambda a: a.start)
        inhibitions = _Inhibitions(self._inhibitor, alerts)
        routed: Dict[Key, List[RouteMatch]] = {}
        groups: Dict[Tuple[str, Key], Tuple[RouteOpts, List[Firing]]] = {}
        for alert in alerts:
            matches = routed.get(alert.key)
            if matches is None:
                matches = routed[alert.key] = [
                    m for m in self._router.match(dict(alert.key))
                    if m.receiver in self._integrations]
            for match in matches:
                by = match.opts.group_by
                labels = alert.key if GROUP_BY_ALL in by else tuple(
                    pair for pair in alert.key if pair[0] in by)
                groups.setdefault((match.path[-1], labels), (match.opts, []))[1].append(alert)
        for (_, labels), (opts, members) in groups.items():
            yield from self._group(opts, dict(labels), members, inhibitions, until)

    def _group(self, opts: RouteOpts, labels: Dict[str, str], alerts: Sequence[Firing],
               inhibitions: "_Inhibitions", until: float) -> Iterator[Notification]:
        """The notifications for one group; `alerts` are ordered by start."""
        wait, interval, repeat = (_parse_duration(d) for d in (
            opts.group_wait, opts.group_interval, opts.repeat_interval))
        remember = min(RETENTION, 2 * repeat)
        sent: Dict[Integration, _Sent] = {}
        arrived = 0
        while arrived < len(alerts):
            held: Dict[Key, Firing] = {}
            at = alerts[arrived].start + wait
            while True:
                if at > until:
                    return
                while arrived < len(alerts) and alerts[arrived].start <= at:
                    held[alerts[arrived].key] = alerts[arrived]
                    arrived += 1
                # When the next flush can differ from this one. The flushes before that send
                # nothing, so they are skipped.
                changes = [alerts[arrived].start] if arrived < len(alerts) else []
                if self._muted(opts, at):
                    changes.append((at // 60 + 1) * 60)  # time intervals change on the minute
                else:
                    firing: Dict[Key, Firing] = {}
                    resolved: Dict[Key, Firing] = {}
                    for key, alert in held.items():
                        inhibited = inhibitions.until(key, at)
                        if inhibited is not None:
                            changes.append(inhibited)
                        else:
                            (firing if alert.resolved > at else resolved)[key] = alert
                    for integration in self._integrations[opts.receiver]:
                        last = sent.get(integration)
                        if last and last.at + remember < at:
                            last = None
                        reason = _reason(last, set(firing), set(resolved), repeat, at,
                                         integration.send_resolved)
                        if reason:
                            last = sent[integration] = _Sent(at, set(firing), set(resolved))
                            # without send_resolved, only noted that all have resolved
                            if firing or integration.send_resolved:
                                yield Notification(
                                    at, integration, labels, reason,
                                    [a.labels for a in firing.values()],
                                    [a.labels for a in resolved.values()]
                                    if integration.send_resolved else [])
                        if firing:
                            changes.append(last.at + min(repeat, remember))
                held = {k: a for k, a in held.items() if a.resolved > at}
                if not held:
                    break
                changes.append(min(a.resolved for a in held.values()))
                change = min(changes)
                if change > until:
                    return
                at += interval * max(1, ceil((change - at) / interval))

    def _muted(self, opts: RouteOpts, at: float) -> bool:
        active = opts.active_time_intervals
        return bool(active and not any(self._is_active(n, at) for n in active)) or any(
            self._is_active(n, at) for n in opts.mute_time_intervals)

    def _is_active(self, name: str, at: float) -> bool:
        minute = int(at // 60)
        known = self._active.get((name, minute))
        if known is None:
            when = datetime.fromtimestamp(minute * 60, timezone.utc)
            known = self._active[name, minute] = active_at(self._intervals[name], when)
        return known


def _reason(last: Optional[_Sent], firing: Set[Key], resolved: Set[Key], repeat: float,
            at: float, send_resolved: bool) -> Optional[str]:
    """Why to send a notification now, or None: needsUpdate in dedup_stage.go."""
    if not firing and not resolved:
        return None  # every alert is inhibited
    if last is None:
        return FIRST if firing else None
    if not firing <= last.firing:
        return NEW_ALERTS if last.firing else FIRST
    if not firing:
        return ALL_RESOLVED if last.firing else None
    if send_resolved and not resolved <= last.resolved:
        return SOME_RESOLVED
    return REPEAT if last.at + repeat < at else None


class _Inhibitions:
    """When each alert is inhibited."""

    def __init__(self, inhibitor: Inhibitor, alerts: Iterable[Firing]) -> None:
        self._inhibitor = inhibitor
        self._sources: Dict[tuple, List[Tuple[float, float]]] = defaultdict(list)
        self._spans: Dict[Key, Tuple[List[float], List[float]]] = {}
        keys: Dict[Key, List[tuple]] = {}
        for alert in alerts:
            if alert.key not in keys:
                keys[alert.key] = inhibitor.source_keys(dict(alert.key))
            for key in keys[alert.key]:
                self._sources[key].append((alert.start, alert.resolved))

    def until(self, key: Key, at: float) -> Optional[float]:
        """When the inhibition of an alert ends, or None if it isn't inhibited at `at`."""
        spans = self._spans.get(key)
        if spans is None:
            spans = self._spans[key] = self._merged(key)
        starts, ends = spans
        i = bisect_right(starts, at) - 1
        return ends[i] if i >= 0 and at < ends[i] else None

    def _merged(self, key: Key) -> Tuple[List[float], List[float]]:
        """When any of the alert's sources fires, as starts and ends that don't overlap."""
        starts: List[float] = []
        ends: List[float] = []
        for start, end in sorted(span for k in self._inhibitor.target_keys(dict(key))
                                 for span in self._sources.get(k, ())):
            if ends and start <= ends[-1]:
                ends[-1] = max(ends[-1], end)
            else:
                starts.append(start)
                ends.append(end)
        return starts, ends
