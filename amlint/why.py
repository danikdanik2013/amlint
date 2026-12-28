"""`amlint why`: what became of the alerts that fire in a running Alertmanager.

Alertmanager's API says who silenced or inhibited an alert. It doesn't say which route or time
interval keeps it from a receiver, so that comes from the simulation, with the config it runs.
"""

import difflib
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .linter import _parse_duration
from .live import Alert
from .notifications import NO_INTEGRATION, Missed, Schedule, integrations
from .routing import Detour, Inhibition, Inhibitor, RouteMatch, Router

MAX_CLOSEST = 3


@dataclass
class Way:
    """A route that an alert takes."""
    match: RouteMatch
    held: Optional[Missed]  # what keeps the alert from its receiver
    new: bool  # the alert started so lately that its group may not have been sent yet


@dataclass
class Answer:
    """An alert, and what keeps it from the receivers of its routes."""
    alert: Alert
    inhibited_by: List[Inhibition]  # `rule` is "" if no rule of the config explains it
    ways: List[Way]
    detours: List[Detour]  # why it doesn't reach the receiver that was asked for
    similar: int = 0  # further alerts with the same answer

    @property
    def notified(self) -> List[str]:
        if self.alert.silenced_by or self.inhibited_by:
            return []
        return [w.match.receiver for w in self.ways if w.match.receiver and not w.held]


def differences(wanted: Mapping[str, str], labels: Mapping[str, str]) -> List[str]:
    """The names of the `wanted` labels that an alert doesn't have, or with another value."""
    return [name for name, value in wanted.items() if labels.get(name, "") != value]


def explain(alerts: Sequence[Alert], cfg: dict, router: Router, inhibitor: Inhibitor,
            schedule: Schedule, now: datetime, receiver: Optional[str] = None) -> List[Answer]:
    """An answer for each of the alerts. Those with the same one are folded into the latest. The
    ones nobody gets are first."""
    sends = integrations(cfg)
    answers: Dict[tuple, Answer] = {}
    for alert in sorted(alerts, key=lambda a: a.starts_at, reverse=True):
        age = (now - alert.starts_at).total_seconds()
        ways = []
        for match in router.match(alert.labels):
            muting = schedule.muting(match.opts, now.timestamp())
            held = Missed(match.receiver, *muting) if muting else None
            if not sends.get(match.receiver):
                held = Missed(match.receiver, NO_INTEGRATION)
            wait = max(map(_parse_duration, (match.opts.group_wait, match.opts.group_interval)))
            ways.append(Way(match, held, age < wait))
        inhibited: Dict[str, Inhibition] = {}
        for source in alert.inhibited_by:
            why = source and inhibitor.inhibited_by(alert.labels, [source]) \
                or Inhibition("", source)
            inhibited.setdefault(why.rule, why)
        detours = [] if receiver is None else router.detours(alert.labels, receiver)
        key = (tuple(s.id for s in alert.silenced_by), tuple(inhibited),
               tuple((w.match.path, w.held, w.new) for w in ways),
               tuple((d.route, tuple(d.failed), d.taken_by) for d in detours))
        if key in answers:
            answers[key].similar += 1
        else:
            answers[key] = Answer(alert, list(inhibited.values()), ways, detours)
    return sorted(answers.values(), key=lambda a: bool(a.notified))


def closest(alerts: Sequence[Alert], wanted: Mapping[str, str]) -> List[Tuple[Alert, List[str]]]:
    """The alerts that have most of the `wanted` labels, and the names of the others."""
    found = [(a, differences(wanted, a.labels)) for a in alerts]
    fewest = min((len(names) for _, names in found), default=0)
    if fewest == len(wanted):
        return []
    found = [f for f in found if len(f[1]) == fewest]
    named = [f for f in found if "alertname" not in f[1]]
    return (named or found)[:MAX_CLOSEST]


def similar_name(alerts: Sequence[Alert], wanted: Mapping[str, str]) -> Optional[str]:
    names = sorted({a.labels.get("alertname", "") for a in alerts})
    close = difflib.get_close_matches(wanted.get("alertname", ""), names, n=1)
    return close[0] if close else None
