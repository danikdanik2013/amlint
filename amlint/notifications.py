"""The notifications Alertmanager sends for alerts that fire and resolve over time, and which
alerts reach their receivers with them, for `amlint replay`.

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
    isn't new, so nobody is told until repeat_interval has passed.

So a receiver gets an alert when a notification says that it fires, while it does. One that comes
back before the next flush of its group never seemed to stop, and needs no other notification.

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
from datetime import datetime, timezone, tzinfo
from math import ceil
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .linter import (
    _INTEGRATION_KEYS,
    _interval_users,
    _parse_duration,
    _receivers,
    _scalar,
    _time_intervals,
)
from .routing import GROUP_BY_ALL, Inhibitor, RouteMatch, RouteOpts, Router, RoutingError
from .timeintervals import Entry, IntervalError, active_at, zone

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

# Why a receiver doesn't get an alert, or gets it later
NOT_ROUTED = "not-routed"          # no route takes the alert to it
INHIBITED = "inhibited"
MUTED = "muted"                    # during the route's mute_time_intervals
INACTIVE = "inactive"              # outside the route's active_time_intervals
RESOLVED = "resolved"              # it resolved before its group was flushed
NOT_NEW = "not-new"                # the last notification still says that it fires, from before
NO_INTEGRATION = "no-integration"  # nothing configured in it, such as a "null" receiver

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


@dataclass(frozen=True)
class Missed:
    """A receiver that doesn't get an alert, or not at once, and why."""
    receiver: str
    reason: str
    intervals: Tuple[str, ...] = ()  # the time intervals, for MUTED and INACTIVE
    rule: str = ""  # inhibit_rules[i], for INHIBITED
    # the firing alert that inhibits; not compared, so alerts that differ only in it are alike
    source: Optional[Dict[str, str]] = field(default=None, compare=False)


@dataclass
class Fate:
    """What became of an alert on one of the routes it took."""
    receiver: str
    group_interval: float  # of the route
    got: Optional[float] = None  # when the receiver was first told that it fires
    held: Optional[Missed] = None  # what held it back at the first flush that did

    @property
    def missed(self) -> Missed:
        """Why the receiver didn't get it, if it didn't."""
        return self.held or Missed(self.receiver, RESOLVED)


@dataclass
class _Sent:
    """The last notification an integration sent for a group (nflog.go)."""
    at: float
    firing: Set[Key]
    resolved: Set[Key]
    # those of `firing` that have resolved since, at a flush that didn't say so
    unheard: Set[Key] = field(default_factory=set)


def integrations(cfg: dict) -> Dict[str, List[Integration]]:
    """The integrations of each receiver."""
    out: Dict[str, List[Integration]] = {}
    for r in _receivers(cfg):
        name = _scalar(r.get("name"))
        out.setdefault(name, [])
        for key in sorted(_INTEGRATION_KEYS):
            entries = r.get(key)
            for i, entry in enumerate(entries if isinstance(entries, list) else []):
                entry = entry if isinstance(entry, dict) else {}
                kind, send = key[:-len("_configs")], entry.get("send_resolved")
                if key == "grafana_managed_receiver_configs":
                    kind, send = _scalar(entry.get("type")), not entry.get("disableResolveMessage")
                elif send is None:
                    send = key not in _RESOLVED_OFF
                out[name].append(Integration(name, kind, i, bool(send)))
    return out


class Schedule:
    """When the routes of a config send nothing because of their time intervals. Raises
    RoutingError for an interval that a route uses and Alertmanager refuses to load."""

    def __init__(self, cfg: dict) -> None:
        self._intervals = _used_intervals(cfg)
        self._active: Dict[Tuple[str, int], bool] = {}
        # "Local" is the time zone of the machine Alertmanager runs on
        self.local_time = any(e.location == "Local"
                              for entries in self._intervals.values() for e in entries)

    def muting(self, opts: RouteOpts, at: float) -> Optional[Tuple[str, Tuple[str, ...]]]:
        """Why the route sends nothing at `at`, as a reason and the time intervals, or None if
        it does."""
        active, mute = opts.active_time_intervals, opts.mute_time_intervals
        if active and not any(self._is_active(n, at) for n in active):
            return INACTIVE, active
        muting = tuple(n for n in mute if self._is_active(n, at)) if mute else ()
        return (MUTED, muting) if muting else None

    def _is_active(self, name: str, at: float) -> bool:
        minute = int(at // 60)
        known = self._active.get((name, minute))
        if known is None:
            when = datetime.fromtimestamp(minute * 60, timezone.utc)
            known = self._active[name, minute] = active_at(self._intervals[name], when)
        return known

    def zones(self, opts: RouteOpts) -> List[Optional[tzinfo]]:
        """The time zones that the time intervals of the route are read in."""
        return [zone(e.location) for name in opts.active_time_intervals + opts.mute_time_intervals
                for e in self._intervals[name]]


def _used_intervals(cfg: dict) -> Dict[str, List[Entry]]:
    """The time intervals the routes use, by name."""
    defined = _time_intervals(cfg)
    out: Dict[str, List[Entry]] = {}
    for path, mute, active in _interval_users(cfg):
        for name in mute + active:
            if name in out:
                continue
            if name not in defined:
                raise RoutingError(f"{path}: time interval '{name}' is not defined in this "
                                   f"config, or more than once")
            where, entries = defined[name]
            if entries is None:
                raise RoutingError(f"{where}: time interval '{name}' is not valid; `amlint "
                                   f"check` says why")
            try:
                for e in entries:
                    zone(e.location)
            except IntervalError as e:
                raise RoutingError(f"{where}: {e}") from None
            out[name] = entries
    return out


class Notifier:
    """A config, ready to send notifications. Raises RoutingError for a timing Alertmanager
    refuses to load."""

    def __init__(self, cfg: dict, router: Router, inhibitor: Inhibitor,
                 schedule: Schedule) -> None:
        self._router = router
        self._inhibitor = inhibitor
        self._integrations = integrations(cfg)
        self._muting = schedule.muting
        for _, route in router._paths():
            for key in ("group_interval", "repeat_interval"):
                if not _parse_duration(getattr(route.opts, key)):
                    raise RoutingError(f"{route.opts.origin[key]}: {key} cannot be zero")

    def notifications(self, alerts: Iterable[Firing], until: float) -> List[Notification]:
        """What is sent up to `until`, group by group."""
        out: List[Notification] = []
        self.play(alerts, until, out.append)
        return out

    def play(self, alerts: Iterable[Firing], until: float,
             send: Callable[[Notification], None]) -> List[List[Fate]]:
        """Calls `send` with every notification up to `until`. Returns the fates of each alert,
        in the order of its routes."""
        alerts = list(alerts)
        fates: List[List[Fate]] = [[] for _ in alerts]
        ordered = sorted(zip(alerts, fates), key=lambda pair: pair[0].start)
        inhibitions = _Inhibitions(self._inhibitor, [alert for alert, _ in ordered])
        routed: Dict[Key, List[RouteMatch]] = {}
        groups: Dict[Tuple[str, Key], Tuple[RouteOpts, List[Tuple[Firing, Fate]]]] = {}
        for alert, its_fates in ordered:
            if alert.key not in routed:
                routed[alert.key] = [m for m in self._router.match(dict(alert.key)) if m.receiver]
            for match in routed[alert.key]:
                fate = Fate(match.receiver, _parse_duration(match.opts.group_interval))
                its_fates.append(fate)
                if self._integrations.get(match.receiver) == []:
                    fate.held = Missed(match.receiver, NO_INTEGRATION)
                    continue
                by = match.opts.group_by
                labels = alert.key if GROUP_BY_ALL in by else tuple(
                    pair for pair in alert.key if pair[0] in by)
                groups.setdefault((match.path[-1], labels), (match.opts, []))[1].append(
                    (alert, fate))
        for (_, labels), (opts, members) in groups.items():
            self._group(opts, dict(labels), members, inhibitions, until, send)
        return fates

    def _group(self, opts: RouteOpts, labels: Dict[str, str],
               members: Sequence[Tuple[Firing, Fate]], inhibitions: "_Inhibitions",
               until: float, send: Callable[[Notification], None]) -> None:
        """Plays one group; `members` are ordered by start."""
        wait, interval, repeat = (_parse_duration(d) for d in (
            opts.group_wait, opts.group_interval, opts.repeat_interval))
        remember = min(RETENTION, 2 * repeat)
        # An alert that starts just before `until` is told about after it. Such flushes only
        # decide whether the receiver gets it: their notifications aren't sent.
        last_flush = until + max(wait, interval)
        sent: Dict[Integration, _Sent] = {}
        arrived = 0
        while arrived < len(members):
            held: Dict[Key, Tuple[Firing, Fate]] = {}
            at = members[arrived][0].start + wait
            while True:
                if at > last_flush:
                    return
                arriving = arrived
                while arrived < len(members) and members[arrived][0].start <= at:
                    alert, fate = members[arrived]
                    held[alert.key] = members[arrived]
                    if any(alert.key in s.firing and alert.key not in s.unheard
                           and s.at + remember >= alert.start for s in sent.values()):
                        fate.got = alert.start  # back before a flush: it never seemed to stop
                    arrived += 1
                # When the next flush can differ from this one. The flushes before that send
                # nothing, so they are skipped.
                changes = [members[arrived][0].start] if arrived < len(members) else []
                muting = self._muting(opts, at)
                if muting:
                    changes.append((at // 60 + 1) * 60)  # time intervals change on the minute
                    # the others were in a flush before
                    for alert, fate in members[arriving:arrived]:
                        if alert.resolved > at and fate.got is None:
                            fate.held = (inhibitions.why(alert.key, at, opts.receiver)
                                         or Missed(opts.receiver, *muting))
                else:
                    firing: Dict[Key, Firing] = {}
                    resolved: Dict[Key, Firing] = {}
                    for key, (alert, fate) in held.items():
                        inhibited = inhibitions.until(key, at)
                        if inhibited is not None:
                            changes.append(inhibited)
                            if alert.resolved > at and fate.got is None and not fate.held:
                                fate.held = inhibitions.why(key, at, opts.receiver)
                        elif alert.resolved > at:
                            firing[key] = alert
                        else:
                            resolved[key] = alert
                    for integration in self._integrations.get(opts.receiver, ()):
                        last = sent.get(integration)
                        if last and last.at + remember < at:
                            last = None
                        reason = _reason(last, set(firing), set(resolved), repeat, at,
                                         integration.send_resolved)
                        if reason:
                            last = sent[integration] = _Sent(at, set(firing), set(resolved))
                            # without send_resolved, only noted that all have resolved
                            if at <= until and (firing or integration.send_resolved):
                                send(Notification(
                                    at, integration, labels, reason,
                                    [a.labels for a in firing.values()],
                                    [a.labels for a in resolved.values()]
                                    if integration.send_resolved else []))
                        if firing:
                            changes.append(last.at + min(repeat, remember))
                    for key in firing:
                        _, fate = held[key]
                        if fate.got is None:
                            if any(key in s.firing and key not in s.unheard
                                   for s in sent.values()):
                                fate.got = at
                            elif not fate.held:
                                fate.held = Missed(opts.receiver, NOT_NEW)
                gone = {k for k, (alert, _) in held.items() if alert.resolved <= at}
                for s in sent.values():
                    s.unheard |= gone & s.firing
                held = {k: m for k, m in held.items() if k not in gone}
                if not held:
                    break
                changes.append(min(alert.resolved for alert, _ in held.values()))
                change = min(changes)
                if change > last_flush:
                    return
                at += interval * max(1, ceil((change - at) / interval))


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
    """When each alert is inhibited; `alerts` must be ordered by start."""

    def __init__(self, inhibitor: Inhibitor, alerts: Iterable[Firing]) -> None:
        self._inhibitor = inhibitor
        self._sources: Dict[tuple, List[Firing]] = defaultdict(list)
        self._starts: Dict[tuple, List[float]] = {}
        # when any of the sources fires, as starts and ends that don't overlap
        self._spans: Dict[tuple, Tuple[List[float], List[float]]] = {}
        self._targets: Dict[Key, List[tuple]] = {}
        keys: Dict[Key, List[tuple]] = {}
        for alert in alerts:
            if alert.key not in keys:
                keys[alert.key] = inhibitor.source_keys(dict(alert.key))
            for key in keys[alert.key]:
                self._sources[key].append(alert)

    def until(self, key: Key, at: float) -> Optional[float]:
        """When what inhibits an alert at `at` ends, or None if it isn't inhibited. Another
        alert may inhibit it from then on."""
        ends = [self._end(k, at) for k in self._keys(key)]
        return max((end for end in ends if end is not None), default=None)

    def why(self, key: Key, at: float, receiver: str) -> Optional[Missed]:
        """The first rule that inhibits an alert at `at`, and the last source to fire."""
        for k in self._keys(key):
            if self._end(k, at) is not None:
                sources = self._sources[k]
                if k not in self._starts:
                    self._starts[k] = [a.start for a in sources]
                i = bisect_right(self._starts[k], at) - 1
                while sources[i].resolved <= at:
                    i -= 1
                return Missed(receiver, INHIBITED, rule=k[0], source=sources[i].labels)
        return None

    def _keys(self, key: Key) -> List[tuple]:
        keys = self._targets.get(key)
        if keys is None:
            keys = self._targets[key] = [
                k for k in self._inhibitor.target_keys(dict(key)) if k in self._sources]
        return keys

    def _end(self, key: tuple, at: float) -> Optional[float]:
        spans = self._spans.get(key)
        if spans is None:
            starts: List[float] = []
            ends: List[float] = []
            for alert in self._sources[key]:
                if ends and alert.start <= ends[-1]:
                    ends[-1] = max(ends[-1], alert.resolved)
                else:
                    starts.append(alert.start)
                    ends.append(alert.resolved)
            spans = self._spans[key] = starts, ends
        starts, ends = spans
        i = bisect_right(starts, at) - 1
        return ends[i] if i >= 0 and at < ends[i] else None
