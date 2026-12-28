"""
Markdown report for `amlint replay --format markdown`, sized for a pull-request comment.

As in markdown.py, everything that comes from a config or an alert renders as the literal text.
"""

from typing import Callable, List

from .history import History, minute, rough_duration
from .markdown import MAX_ROWS, _labels, _plural, _table, code, text
from .notifications import Missed
from .replay import SECTIONS, Change, Replay

Why = Callable[[Missed], str]  # the reason in Markdown, or an empty text


def _effects(change: Change, why_old: Why, why_new: Why) -> str:
    """What the new config does to some alerts, a line for each receiver."""
    lines = []
    for m in change.lost:
        why = why_new(m)
        lines.append(f"no longer {code(m.receiver)}" + (f": {why}" if why else ""))
    if change.undelivered:
        known = {m.receiver for m in change.lost}
        others = "; ".join(f"{code(m.receiver)}: {why_new(m)}"
                           for m in change.new.missed if m.receiver not in known)
        lines.append("**nobody gets it**" + (f" ({others})" if others else ""))
    for m in change.gained:
        why = why_old(m)
        lines.append(f"now {code(m.receiver)}" + (f", before: {why}" if why else ""))
    up_to = "up to " if change.count > 1 else ""
    for shifts, how, reason in ((change.later, "later:", why_new),
                                (change.sooner, "sooner, before:", why_old)):
        lines += [f"{code(s.held.receiver)} {up_to}{rough_duration(s.seconds)} {how} "
                  f"{reason(s.held)}" for s in shifts]
    return "<br>".join(lines)


def _change_row(change: Change, why_old: Why, why_new: Why) -> List[str]:
    name = f"**{text(change.alertname or '(no alertname)')}**"
    if change.labels:
        name += f" {code(_labels(change.labels))}"
    latest = minute(change.example.start)
    other = {k: v for k, v in change.example.labels.items()
             if k != "alertname" and k not in change.labels}
    if other:
        latest += f", {code(_labels(other))}"
    return [name, str(change.count), _effects(change, why_old, why_new), latest]


def replay_report(result: Replay, history: History, why_old: Why, why_new: Why) -> str:
    """The report: a summary line, the alerts that other receivers get or that come at another
    time, the worst first, then the receivers that get more or fewer notifications. `why_old` /
    `why_new` say why a receiver doesn't get an alert under that config."""
    changed = [n for n in result.notifications if n.old != n.new]
    if result.changes:
        losing, later, gaining, sooner = (result.count(k) for k in
                                          ("losing", "later", "gaining", "sooner"))
        nobody = sum(c.count for c in result.changes if c.undelivered)
        line = f"{_plural(losing, 'alert')} lose{'s' if losing == 1 else ''} a receiver"
        summary = [f"**{line}**" if losing else line]
        if nobody:
            summary.append(f"**{nobody} reach{'es' if nobody == 1 else ''} nobody**")
        if later:
            summary.append(f"{later} come{'s' if later == 1 else ''} later")
        summary.append(f"{gaining} only gain{'s' if gaining == 1 else ''} one")
        if sooner:
            summary.append(f"{sooner} come{'s' if sooner == 1 else ''} sooner")
        summary.append(f"{result.unchanged} unchanged")
    else:
        summary = ["Every alert reaches the same receivers"]
    if not changed:
        summary.append("every receiver gets as many notifications as before")
    out = ["### amlint replay", "", " · ".join(summary), "",
           f"{_plural(result.alerts, 'alert')} fired from {minute(history.start)} to "
           f"{minute(history.end)} UTC, the first at {minute(history.alerts[0].start)}.", ""]
    for title, kinds in SECTIONS:
        rows = [_change_row(c, why_old, why_new) for c in result.changes if c.kind in kinds]
        if rows:
            out += [f"#### {title}", ""]
            out += _table(["alert", "times", "what changes", "latest, UTC"], rows,
                          "kinds of alerts")
    if changed:
        rows = [[code(n.receiver), text(n.integration), str(n.old), str(n.new),
                 f"{n.new - n.old:+d}"] for n in changed]
        same = len(result.notifications) - len(changed)
        table = _table(["receiver", "integration", "before", "after", "change"], rows, "receivers")
        if same or len(changed) > 1:
            old, new = (sum(getattr(n, side) for n in result.notifications)
                        for side in ("old", "new"))
            total = f"| **all receivers** |  | {old} | {new} | {new - old:+d} |"
            table.insert(2 + min(len(rows), MAX_ROWS), total)
        out += ["#### Notifications each receiver gets", "", *table]
        if same:
            out.append(f"{_plural(same, 'other')} get{'s' if same == 1 else ''} as many as before.")
    return "\n".join(out).rstrip("\n") + "\n"
