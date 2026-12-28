"""amlint's simulation of grouping and timings against a running Alertmanager: alerts fire and
resolve over some seconds, and a webhook receiver keeps every notification Alertmanager sends.

All the timelines run at the same time, on one Alertmanager: each has its own label `case`, and
its own route, receivers and inhibit rules for it. Alerts change on whole seconds, and groups
are flushed half a second away from them, so small delays don't change who is in a flush. Time
intervals change on whole minutes, so the run is timed to have one of those in the middle.
"""

import random
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple

from conftest import SEED, TIMELINES
from harness import (
    Alertmanager,
    Webhooks,
    amlint_config,
    binary_version,
    dump,
    format_labels,
    version_tuple,
    write_config,
)

from amlint.linter import _INTEGRATION_KEYS
from amlint.notifications import Firing, integrations
from amlint.replay import Side
from amlint.routing import Inhibitor

SECONDS = 16  # how long alerts change for
MINUTE = 8  # the second of the run at which a minute ends
TAIL = 5  # seconds to wait for the last notifications
# The receiver takes this long to answer, and Alertmanager counts repeat_interval from then: a
# quarter of a second away from any flush, whether or not it is a multiple of group_interval.
DELAY = 0.25

Event = Tuple[int, int, Dict[str, str]]  # from, to, labels: one time an alert fires


def timeline(rng: random.Random, case: str) -> Tuple[dict, List[Event]]:
    """A part of a config, and what fires."""
    receivers, names = [], iter("abcdef")

    def receiver() -> str:
        name = f"{case}{next(names)}"
        receivers.append({"name": name, "webhook_configs": [
            {"url": f"/{name}/{i}", **rng.choice(({}, {"send_resolved": False},
                                                 {"send_resolved": True}))}
            for i in range(rng.choice((1, 1, 2)))]})
        return name

    def settings(root: bool) -> dict:
        out = {
            "group_by": rng.choice((["svc"], ["svc"], ["sev", "svc"], ["none"], [], ["..."])),
            "group_wait": rng.choice(("500ms", "1s500ms", "2s500ms")),
            "group_interval": rng.choice(("1s", "2s", "3s")),
            "repeat_interval": rng.choice(("1s500ms", "2s", "2s500ms", "3s", "4s", "1h", "1h")),
        }
        if not root:  # a child inherits some of them
            out = {k: v for k, v in out.items() if rng.random() < 0.4}
        for key in ("mute_time_intervals", "active_time_intervals"):
            if rng.random() < 0.15:
                out[key] = [rng.choice(("before", "after"))]
        return out

    route = {"receiver": receiver(), "matchers": [f'case="{case}"'], **settings(True)}
    children = rng.sample(('sev="crit"', 'sev="warn"', 'svc="api"', 'svc=~"api|db"', 'inst="1"'),
                          rng.choice((0, 0, 1, 2)))
    if children:
        route["routes"] = [
            {"matchers": [m], "continue": rng.random() < 0.5, **settings(False),
             **({"receiver": receiver()} if rng.random() < 0.7 else {})} for m in children]
    rules = []
    if rng.random() < 0.4:
        target = rng.choice(('sev="warn"', 'svc="api"'))
        rules.append({"source_matchers": [f'case="{case}"', 'sev="crit"'],
                      "target_matchers": [f'case="{case}"', target],
                      "equal": rng.choice((["svc"], []))})

    events: List[Event] = []
    alerts = {(sev, svc, inst) for sev, svc, inst in (
        (rng.choice(("crit", "warn")), rng.choice(("api", "db")), rng.choice(("", "1", "2")))
        for _ in range(rng.randint(1, 5)))}
    for sev, svc, inst in sorted(alerts):
        labels = {"alertname": "A", "case": case, "sev": sev, "svc": svc}
        if inst:
            labels["inst"] = inst
        at = rng.randint(0, 6)
        while at < SECONDS:
            end = at + rng.choice((1, 2, 3, 5, 8, 30))
            events.append((at, end, labels))
            at = end + rng.choice((1, 1, 2, 4, 30))
    return {"route": route, "receivers": receivers, "inhibit_rules": rules}, events


def chosen(case: str) -> List[Tuple[dict, List[Event]]]:
    """Timelines for what random ones seldom show; `case` starts the name of each."""
    crit, warn, other = ({"alertname": "A", "sev": sev, "inst": inst}
                         for sev, inst in (("crit", "1"), ("warn", "1"), ("warn", "2")))
    out = []
    for settings, events in (
        # warn resolves while crit inhibits it, and the notification about it is older than
        # 2 * repeat_interval by then: Alertmanager has forgotten it and says nothing
        ({"repeat_interval": "1s500ms"}, [(0, 9, warn), (3, 9, crit)]),
        # the same, but it still remembers, and says that warn has resolved
        ({"repeat_interval": "1h"}, [(0, 9, warn), (3, 9, crit)]),
        # nobody hears that warn resolved, so it isn't new when it comes back
        ({"repeat_interval": "1h"}, [(0, 5, warn), (3, 7, crit), (10, 30, warn)]),
        # nor when it resolved, or comes back, while the route is muted
        ({"mute_time_intervals": ["after"]}, [(0, 10, warn), (12, 30, warn)]),
        # an alert that resolved while the route was muted isn't in the first notification
        ({"mute_time_intervals": ["before"]}, [(0, 5, warn), (0, 30, other)]),
        # an alert that resolves within group_wait is never sent
        ({"group_wait": "3s500ms"}, [(0, 3, warn), (5, 30, other)]),
        # without send_resolved, an alert that comes back while another fires isn't new
        ({"send_resolved": False}, [(0, 30, other), (0, 4, warn), (7, 30, warn)]),
    ):
        name = f"{case}{len(out)}"
        webhook = {"url": f"/{name}a/0"}
        if "send_resolved" in settings:
            webhook["send_resolved"] = settings.pop("send_resolved")
        route = {"receiver": f"{name}a", "matchers": [f'case="{name}"', 'sev="warn"'],
                 "group_by": ["sev"], "group_wait": "500ms", "group_interval": "1s", **settings}
        out.append(({"route": route,
                     "receivers": [{"name": f"{name}a", "webhook_configs": [webhook]}],
                     "inhibit_rules": [{"source_matchers": ['sev="crit"', f'case="{name}"'],
                                        "target_matchers": ['sev="warn"', f'case="{name}"']}]},
                    [(start, end, {**labels, "case": name}) for start, end, labels in events]))
    return out


def whole_config(parts: List[dict], minute: datetime, url: str) -> dict:
    """The timelines' parts as one config; `minute` is when the time intervals change."""
    at = minute.strftime("%H:%M")
    receivers = [{**r, "webhook_configs": [{**w, "url": url + w["url"]}
                                           for w in r["webhook_configs"]]}
                 for p in parts for r in p["receivers"]]
    return {
        "route": {"receiver": "none", "routes": [p["route"] for p in parts]},
        "receivers": [{"name": "none"}, *receivers],
        "inhibit_rules": [r for p in parts for r in p["inhibit_rules"]],
        "time_intervals": [
            {"name": "before", "time_intervals": [
                {"times": [{"start_time": "00:00", "end_time": at}]}]},
            {"name": "after", "time_intervals": [
                {"times": [{"start_time": at, "end_time": "24:00"}]}]},
        ],
    }


def next_run() -> Tuple[float, datetime]:
    """When to start, at least a second from now, and the minute that ends MINUTE seconds
    later. Not midnight, when an interval of the day before would have to end."""
    minute = datetime.fromtimestamp(time.time() + 1 + MINUTE, timezone.utc).replace(
        second=0, microsecond=0) + timedelta(minutes=1)
    if minute.hour == minute.minute == 0:
        minute += timedelta(minutes=1)
    return minute.timestamp() - MINUTE, minute


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def run(binary: str, workdir: str, cases: Dict[str, Tuple[dict, List[Event]]]):
    """Plays the timelines. Returns the notifications of each, from Alertmanager and from
    amlint, as lines of text, and how late the latest change reached Alertmanager."""
    changes: Dict[int, List[tuple]] = defaultdict(list)
    for _, events in cases.values():
        for start, end, labels in events:
            changes[start].append((labels, start, None))
            if end < SECONDS:
                changes[end].append((labels, start, end))
    late = 0.0
    with Webhooks(DELAY) as hooks:
        begin, minute = next_run()
        path = write_config(whole_config([part for part, _ in cases.values()], minute, hooks.url),
                            workdir, "notifications.yml")
        # forget notifications as soon as they are 2 * repeat_interval old
        with Alertmanager(binary, path, "--data.maintenance-interval=100ms") as am:
            for second in sorted(changes):
                time.sleep(max(0.0, begin + second - time.time()))
                am.post([{"labels": labels, "startsAt": iso(begin + start),
                          **({"endsAt": iso(begin + end)} if end is not None else {})}
                         for labels, start, end in changes[second]])
                late = max(late, time.time() - begin - second)
            time.sleep(max(0.0, begin + SECONDS + TAIL + DELAY - time.time()))
            received = list(hooks.received)

    got: Dict[str, List[str]] = {case: [] for case in cases}
    for at, url, payload in received:
        name, index = url.strip("/").split("/")
        alerts = {status: [a["labels"] for a in payload["alerts"] if a["status"] == status]
                  for status in ("firing", "resolved")}
        # flushes are on the half second: the one just before the notification arrived
        second = int(at - begin + 0.5) - 0.5
        if second < SECONDS + TAIL:
            got[name[:-1]].append(line(second, name, index, payload["groupLabels"], **alerts))

    side = Side(amlint_config(path))
    want: Dict[str, List[str]] = {case: [] for case in cases}
    fired = [Firing(labels, begin + start, begin + end if end < SECONDS else float("inf"))
             for _, events in cases.values() for start, end, labels in events]
    for n in side.notifier.notifications(fired, begin + SECONDS + TAIL):
        name = n.integration.receiver
        want[name[:-1]].append(line(n.at - begin, name, n.integration.index, n.group, n.firing,
                                    n.resolved))
    return {case: (sorted(got[case]), sorted(want[case])) for case in cases}, late


def line(at: float, receiver: str, index, group, firing, resolved) -> str:
    def alerts(items) -> str:
        return " ".join(sorted(format_labels({k: v for k, v in a.items() if k not in (
            "alertname", "case")}) for a in items)) or "-"
    return (f"{at:5.1f}s  {receiver}[{index}]  group {format_labels(group)}  "
            f"firing {alerts(firing)}  resolved {alerts(resolved)}")


def older_inhibitor_bug(part: dict, events: List[Event]) -> bool:
    """Whether Alertmanager before 0.34.1 may miss an inhibition. It keeps one source alert per
    rule and `equal:` values, and forgets the others: when that one resolves, or matches both
    sides of the rule, it doesn't inhibit, even while another one fires. See test_inhibition.py."""
    inhibitor = Inhibitor(part["inhibit_rules"])
    sources = defaultdict(set)
    for _, _, labels in events:
        for rule, equal, both_sides in inhibitor.source_keys(labels):
            sources[rule, equal].add(format_labels(labels))
            if both_sides:
                return True
    return any(len(alerts) > 1 for alerts in sources.values())


def test_notifications_match_alertmanager(alertmanager_binary, workdir):
    rng = random.Random(SEED)
    cases = {f"c{i}": timeline(rng, f"c{i}") for i in range(TIMELINES)}
    cases.update((f"x{i}", c) for i, c in enumerate(chosen("x")))
    version = version_tuple(binary_version(alertmanager_binary))
    if version and version < (0, 34, 1):
        cases = {case: c for case, c in cases.items() if not older_inhibitor_bug(*c)}
    results, late = run(alertmanager_binary, workdir, cases)
    sent = sum(len(got) for got, _ in results.values())
    print(f"{len(cases)} timelines, {sent} notifications, changes at most {late:.3f}s late")
    # A busy machine can delay a flush past a change, so what differs has to differ again.
    for _ in range(2):
        wrong = {case: cases[case] for case, (got, want) in results.items() if got != want}
        if not wrong:
            break
        print(f"{len(wrong)} differ, trying them again: {', '.join(wrong)}")
        results, late = run(alertmanager_binary, workdir, wrong)
    assert sent > len(cases), "hardly any notifications arrived"

    for case, (got, want) in results.items():
        if got == want:
            continue
        part, events = cases[case]
        raise AssertionError("\n".join([
            "amlint and Alertmanager send different notifications "
            f"(Alertmanager {binary_version(alertmanager_binary)}, changes at most {late:.3f}s "
            "late)", "",
            "only Alertmanager:", *(f"  {n}" for n in got if n not in want),
            "only amlint:", *(f"  {n}" for n in want if n not in got),
            "both:", *(f"  {n}" for n in got if n in want), "",
            "firing:", *(f"  from {start}s to {end}s  {format_labels(labels)}"
                         for start, end, labels in events), "",
            f"a minute ends at {MINUTE}s; config:", dump(part)]))


def test_send_resolved_defaults_match_alertmanager(alertmanager_binary, workdir):
    """Which integrations send resolved alerts when send_resolved isn't set."""
    url, secret = "http://127.0.0.1/", "x"
    fields = {
        "discord": {"webhook_url": url},
        "email": {"to": "a@b.c", "from": "a@b.c", "smarthost": "127.0.0.1:25"},
        "incidentio": {"url": url, "alert_source_token": secret},
        "jira": {"api_url": url, "project": "P", "issue_type": "Bug"},
        "mattermost": {"webhook_url": url},
        "msteams": {"webhook_url": url},
        "msteamsv2": {"webhook_url": url},
        "opsgenie": {"api_key": secret},
        "pagerduty": {"routing_key": secret},
        "pushover": {"user_key": secret, "token": secret},
        "rocketchat": {"token": secret, "token_id": secret, "channel": "#c"},
        "slack": {"api_url": url},
        "sns": {"topic_arn": "arn:aws:sns:us-east-2:123456789012:T",
                "sigv4": {"region": "us-east-2"}},
        "telegram": {"bot_token": secret, "chat_id": 1},
        "victorops": {"api_key": secret, "routing_key": secret},
        "webex": {"room_id": secret, "http_config": {"authorization": {"credentials": secret}}},
        "webhook": {"url": url},
        "wechat": {"api_secret": secret, "corp_id": secret},
    }
    kinds = {key[:-len("_configs")] for key in _INTEGRATION_KEYS} - {"grafana_managed_receiver"}
    assert set(fields) == kinds
    path = write_config({"route": {"receiver": "all"}, "receivers": [
        {"name": "all", **{f"{kind}_configs": [entry] for kind, entry in fields.items()}}]},
        workdir, "send-resolved.yml")
    with Alertmanager(alertmanager_binary, path) as am:
        loaded = am.loaded_config()["receivers"][0]
    assert {i.kind: i.send_resolved for i in integrations(amlint_config(path))["all"]} == {
        kind: loaded[f"{kind}_configs"][0]["send_resolved"] for kind in kinds}
