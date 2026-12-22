"""`amlint replay`: who got each alert that really fired, under an old and a new config, and how
many notifications each receiver got.

Every alert of a history (history.py) goes through both configs at the moment it started
firing, the way Alertmanager's notification pipeline decides (notify.go): an inhibited alert
reaches nobody, and a route sends nothing outside its active_time_intervals or during its
mute_time_intervals. The other alerts firing at that moment are the inhibition sources. What
happens later in the life of an alert, such as a mute interval that ends while it still fires,
doesn't change who gets it here.

The notifications are counted over the whole life of the alerts, with grouping and timings: see
notifications.py. Silences aren't known, so neither part has them.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import groupby
from typing import Dict, List, Optional, Sequence, Tuple

from .history import Alert, History
from .linter import (
    _INTEGRATION_KEYS,
    _interval_users,
    _receivers,
    _scalar,
    _time_intervals,
)
from .notifications import Firing, Notifier
from .routing import Inhibition, Inhibitor, Router, RoutingError
from .timeintervals import Entry, IntervalError, active_at, zone

# Why a receiver doesn't get an alert
NOT_ROUTED = "not-routed"          # no route takes the alert to it
INHIBITED = "inhibited"
MUTED = "muted"                    # during the route's mute_time_intervals
INACTIVE = "inactive"              # outside the route's active_time_intervals
NO_INTEGRATION = "no-integration"  # nothing configured in it, such as a "null" receiver


@dataclass(frozen=True)
class Missed:
    """A receiver that doesn't get an alert, and why."""
    receiver: str
    reason: str
    intervals: Tuple[str, ...] = ()  # the time intervals, for MUTED and INACTIVE
    rule: str = ""  # inhibit_rules[i], for INHIBITED
    # the firing alert that inhibits; not compared, so alerts that differ only in it are alike
    source: Optional[Dict[str, str]] = field(default=None, compare=False)


@dataclass
class Outcome:
    """Who gets one alert under one config."""
    receivers: List[str]  # in Alertmanager's order, each once
    missed: List[Missed]  # the receivers it was routed to that don't get it

    def why_not(self, receiver: str) -> Missed:
        return next((m for m in self.missed if m.receiver == receiver),
                    Missed(receiver, NOT_ROUTED))


class Side:
    """One of the two configs. Raises RoutingError when it can't be simulated."""

    def __init__(self, cfg: dict) -> None:
        self._router = Router(cfg.get("route"))
        self._inhibitor = Inhibitor(cfg.get("inhibit_rules"))
        self._intervals = _used_intervals(cfg)
        self.notifier = Notifier(cfg, self._router, self._inhibitor, self._intervals)
        self._empty = {_scalar(r.get("name")) for r in _receivers(cfg)
                       if not any(r.get(k) for k in _INTEGRATION_KEYS)}
        # "Local" is the time zone of the machine Alertmanager runs on
        self.local_time = any(e.location == "Local"
                              for entries in self._intervals.values() for e in entries)

    def outcomes(self, alerts: Sequence[Alert]) -> List[Outcome]:
        """The outcome of each alert; `alerts` must be ordered by start."""
        out = []
        firing: List[Alert] = []  # those that can inhibit
        for start, starting in groupby(alerts, key=lambda a: a.start):
            batch = list(starting)
            firing = [a for a in firing if a.end >= start]
            firing += [a for a in batch if self._inhibitor.can_inhibit(a.labels)]
            sources = [a.labels for a in firing]
            when = datetime.fromtimestamp(start, timezone.utc)
            active = {name for name, entries in self._intervals.items()
                      if active_at(entries, when)}
            for alert in batch:
                out.append(self._outcome(
                    alert.labels, self._inhibitor.inhibited_by(alert.labels, sources), active))
        return out

    def notifications(self, history: History) -> Dict[Tuple[str, str], int]:
        """How many notifications each (receiver, integration) sends for the alerts."""
        # An alert resolved at some point of the step after the last one it was seen at. One
        # that fires at the end of the history hasn't resolved in it.
        fired = (Firing(a.labels, a.start, a.end + history.step) for a in history.alerts)
        return Counter((n.integration.receiver, n.integration.kind)
                       for n in self.notifier.notifications(fired, history.end))

    def _outcome(self, labels: Dict[str, str], inhibition: Optional[Inhibition],
                 active: set) -> Outcome:
        got: List[str] = []
        missed: List[Missed] = []
        for match in self._router.match(labels):
            receiver, opts = match.receiver, match.opts
            if not receiver:
                continue
            muting = tuple(n for n in opts.mute_time_intervals if n in active)
            if receiver in self._empty:
                missed.append(Missed(receiver, NO_INTEGRATION))
            elif inhibition:
                missed.append(Missed(receiver, INHIBITED, rule=inhibition.rule,
                                     source=inhibition.source))
            elif opts.active_time_intervals and active.isdisjoint(opts.active_time_intervals):
                missed.append(Missed(receiver, INACTIVE, opts.active_time_intervals))
            elif muting:
                missed.append(Missed(receiver, MUTED, muting))
            elif receiver not in got:
                got.append(receiver)
        return Outcome(got, [m for m in missed if m.receiver not in got])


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


@dataclass
class Change:
    """Alerts with one alertname that lose and gain the same receivers for the same reasons."""
    alertname: str
    lost: List[Missed]    # receivers that no longer get them, and why the new config is why
    gained: List[Missed]  # receivers that get them now, and why they didn't before
    labels: Dict[str, str]  # the other labels all these alerts have in common
    count: int
    example: Alert  # the latest one, and its outcomes
    old: Outcome
    new: Outcome

    @property
    def undelivered(self) -> bool:
        """Whether these alerts reached somebody when they fired, and now reach nobody."""
        return bool(self.lost) and not self.new.receivers


@dataclass
class Count:
    """How many notifications an integration of a receiver sends under each config."""
    receiver: str
    integration: str  # "slack" for all of its slack_configs
    old: int
    new: int


@dataclass
class Replay:
    alerts: int
    changes: List[Change]  # alerts that lose a receiver first
    notifications: List[Count]  # the biggest changes first

    @property
    def losing(self) -> int:
        return sum(c.count for c in self.changes if c.lost)

    @property
    def gaining(self) -> int:
        """Alerts that only gain a receiver."""
        return sum(c.count for c in self.changes if not c.lost)

    @property
    def unchanged(self) -> int:
        return self.alerts - self.losing - self.gaining


def replay(history: History, old: Side, new: Side) -> Replay:
    changes: Dict[tuple, Change] = {}
    pairs = zip(history.alerts, old.outcomes(history.alerts), new.outcomes(history.alerts))
    for alert, before, after in pairs:
        lost = [after.why_not(r) for r in before.receivers if r not in after.receivers]
        gained = [before.why_not(r) for r in after.receivers if r not in before.receivers]
        if not lost and not gained:
            continue
        name = alert.labels.get("alertname", "")
        # an alert left with nobody isn't folded with one that still reaches somebody, or that
        # was held back for another reason
        nobody = None if after.receivers else frozenset(after.missed)
        key = (name, frozenset(lost), frozenset(gained), nobody)
        change = changes.get(key)
        if change is None:
            labels = {k: v for k, v in alert.labels.items() if k != "alertname"}
            changes[key] = Change(name, lost, gained, labels, 1, alert, before, after)
            continue
        change.count += 1
        change.labels = {k: v for k, v in change.labels.items() if alert.labels.get(k) == v}
        change.example, change.old, change.new = alert, before, after
        change.lost, change.gained = lost, gained
    sent_old, sent_new = old.notifications(history), new.notifications(history)
    counts = [Count(*who, sent_old.get(who, 0), sent_new.get(who, 0))
              for who in sorted({*sent_old, *sent_new})]
    return Replay(
        len(history.alerts),
        sorted(changes.values(), key=lambda c: (
            not c.lost, not c.undelivered, -c.count, c.alertname, sorted(c.labels.items()))),
        sorted(counts, key=lambda c: -abs(c.new - c.old)))
