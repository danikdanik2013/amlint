"""`amlint replay`: who got each alert that really fired, under an old and a new config, and how
many notifications each receiver got.

The alerts of a history (history.py) go through both configs the way Alertmanager would notify
about them, from the moment they fire until they resolve: see notifications.py. A receiver gets
an alert if a notification tells it that the alert fires. One that is inhibited or muted at first
still arrives, later, if it fires for long enough.

Silences aren't known, so they aren't simulated.
"""

from collections import Counter
from dataclasses import dataclass, field
from math import inf
from typing import Dict, List, Mapping, Sequence, Tuple

from .history import Alert, History
from .linter import _interval_users, _time_intervals
from .notifications import NOT_ROUTED, Fate, Firing, Missed, Notification, Notifier
from .routing import Inhibitor, Router, RoutingError
from .timeintervals import Entry, IntervalError, zone


@dataclass
class Outcome:
    """Who gets one alert under one config."""
    got: Dict[str, Fate]  # by receiver, in Alertmanager's order: how it got the alert first
    missed: List[Missed]  # the receivers it was routed to that don't get it

    @property
    def receivers(self) -> List[str]:
        return list(self.got)

    def why_not(self, receiver: str) -> Missed:
        return next((m for m in self.missed if m.receiver == receiver),
                    Missed(receiver, NOT_ROUTED))


def _outcome(fates: Sequence[Fate]) -> Outcome:
    got: Dict[str, Fate] = {}
    for fate in fates:
        if fate.got is not None and (
                fate.receiver not in got or fate.got < got[fate.receiver].got):
            got[fate.receiver] = fate
    return Outcome(got, [f.missed for f in fates if f.receiver not in got])


class Side:
    """One of the two configs. Raises RoutingError when it can't be simulated."""

    def __init__(self, cfg: dict) -> None:
        intervals = _used_intervals(cfg)
        self.notifier = Notifier(cfg, Router(cfg.get("route")),
                                 Inhibitor(cfg.get("inhibit_rules")), intervals)
        # "Local" is the time zone of the machine Alertmanager runs on
        self.local_time = any(e.location == "Local"
                              for entries in intervals.values() for e in entries)

    def play(self, history: History) -> Tuple[List[Outcome], Mapping[Tuple[str, str], int]]:
        """The outcome of each alert, and how many notifications each (receiver, integration)
        sends."""
        fired = []
        for a in history.alerts:
            # It resolved at some point of the step after the last one it was seen at. One that
            # fires at the end of the history hasn't resolved in it.
            resolved = a.end + history.step
            fired.append(Firing(a.labels, a.start, resolved if resolved <= history.end else inf))
        counts: Counter = Counter()

        def count(n: Notification) -> None:
            counts[n.integration.receiver, n.integration.kind] += 1
        fates = self.notifier.play(fired, history.end, count)
        return [_outcome(f) for f in fates], counts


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
class Shift:
    """A receiver that gets an alert under both configs, but not at the same time."""
    held: Missed  # what held the alert back, under the config where it comes later
    # how long it came later, for the alert of a Change where that was the longest
    seconds: float = field(compare=False)


@dataclass
class Change:
    """Alerts with one alertname that lose and gain the same receivers for the same reasons."""
    alertname: str
    lost: List[Missed]    # receivers that no longer get them, and why the new config is why
    gained: List[Missed]  # receivers that get them now, and why they didn't before
    later: List[Shift]    # receivers that get them, but later, as the new config holds them back
    sooner: List[Shift]   # receivers that get them sooner, as the old config held them back
    labels: Dict[str, str]  # the other labels all these alerts have in common
    count: int
    example: Alert  # the latest one, and its outcomes
    old: Outcome
    new: Outcome

    @property
    def undelivered(self) -> bool:
        """Whether these alerts reached somebody, and now reach nobody."""
        return bool(self.lost) and not self.new.receivers

    @property
    def kind(self) -> str:
        """The worst that happens to these alerts, one of KINDS."""
        return ("losing" if self.lost else "later" if self.later else
                "gaining" if self.gained else "sooner")


KINDS = ("losing", "later", "gaining", "sooner")
# How the reports list the changes: a title, and the kinds below it
SECTIONS = (("Alerts that lose a receiver", ("losing",)),
            ("Alerts that come later", ("later",)),
            ("Other changes", ("gaining", "sooner")))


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

    def count(self, kind: str) -> int:
        """How many alerts have a change of this kind."""
        return sum(c.count for c in self.changes if c.kind == kind)

    @property
    def unchanged(self) -> int:
        return self.alerts - sum(c.count for c in self.changes)


def _held_back(before: Outcome, after: Outcome) -> List[Shift]:
    """The receivers that get an alert later in `after`, because it was inhibited or muted."""
    out = []
    for receiver, fate in after.got.items():
        if fate.held and receiver in before.got:
            seconds = fate.got - before.got[receiver].got
            # Less than that can come from the moment the group happens to be flushed.
            if seconds >= fate.group_interval:
                out.append(Shift(fate.held, seconds))
    return out


def replay(history: History, old: Side, new: Side) -> Replay:
    changes: Dict[tuple, Change] = {}
    (outcomes_old, sent_old), (outcomes_new, sent_new) = old.play(history), new.play(history)
    for alert, before, after in zip(history.alerts, outcomes_old, outcomes_new):
        lost = [after.why_not(r) for r in before.got if r not in after.got]
        gained = [before.why_not(r) for r in after.got if r not in before.got]
        later, sooner = _held_back(before, after), _held_back(after, before)
        if not (lost or gained or later or sooner):
            continue
        name = alert.labels.get("alertname", "")
        # an alert left with nobody isn't folded with one that still reaches somebody, or that
        # was held back for another reason
        nobody = None if after.got else frozenset(after.missed)
        key = (name, frozenset(lost), frozenset(gained), frozenset(s.held for s in later),
               frozenset(s.held for s in sooner), nobody)
        change = changes.get(key)
        if change is None:
            labels = {k: v for k, v in alert.labels.items() if k != "alertname"}
            changes[key] = Change(name, lost, gained, later, sooner, labels, 1, alert, before,
                                  after)
            continue
        change.count += 1
        change.labels = {k: v for k, v in change.labels.items() if alert.labels.get(k) == v}
        change.example, change.old, change.new = alert, before, after
        change.lost, change.gained = lost, gained
        change.later, change.sooner = _longest(change.later, later), _longest(change.sooner, sooner)
    counts = [Count(*who, sent_old.get(who, 0), sent_new.get(who, 0))
              for who in sorted({*sent_old, *sent_new})]
    return Replay(
        len(history.alerts),
        sorted(changes.values(), key=lambda c: (
            KINDS.index(c.kind), not c.undelivered, -c.count, c.alertname,
            sorted(c.labels.items()))),
        sorted(counts, key=lambda c: -abs(c.new - c.old)))


def _longest(known: List[Shift], shifts: List[Shift]) -> List[Shift]:
    """The shifts of the latest alert, each with the longest time so far."""
    seconds = {s.held: s.seconds for s in known}
    return [Shift(s.held, max(s.seconds, seconds[s.held])) for s in shifts]
