"""`amlint why` on a running Alertmanager: what it says keeps each alert from each receiver is what
GET /api/v2/alerts/groups shows after the groups were due, silences and time intervals included."""

import contextlib
import io
import json
import time
from datetime import datetime, timedelta, timezone

from harness import Alertmanager, dump

from amlint.cli import main

HOOK = {"webhook_configs": [{"url": "http://127.0.0.1:9/"}]}  # nothing listens there
CONFIG = {
    "route": {"receiver": "default", "group_wait": "0s", "routes": [
        {"receiver": "plain", "matchers": ['team="db"'], "continue": True},
        {"receiver": "muted", "matchers": ['team="db"'], "continue": True,
         "mute_time_intervals": ["never", "always"]},
        {"receiver": "inactive", "matchers": ['team=~"db|web"'],
         "active_time_intervals": ["never"]},
        {"receiver": "late", "matchers": ['team="web"']},
    ]},
    "inhibit_rules": [
        {"source_matchers": ['alertname="Other"'], "target_matchers": ['severity="warning"']},
        {"source_matchers": ['alertname="Down"'], "target_matchers": ['severity="warning"'],
         "equal": ["team"]},
    ],
    "time_intervals": [
        {"name": "always", "time_intervals": [
            {"times": [{"start_time": "00:00", "end_time": "24:00"}]}]},
        {"name": "never", "time_intervals": [{"years": ["2001"]}]},
    ],
    "receivers": [{"name": "default", **HOOK}, {"name": "plain", **HOOK},
                  {"name": "muted", **HOOK}, {"name": "inactive", **HOOK},
                  {"name": "late", **HOOK}],
}
ALERTS = [
    {"alertname": "Down", "team": "db", "severity": "critical"},
    {"alertname": "Lag", "team": "db", "severity": "warning"},
    {"alertname": "Lag", "team": "web", "severity": "warning"},
    {"alertname": "Slow", "team": "db", "severity": "critical"},
    {"alertname": "Slow", "team": "db", "severity": "warning"},
    {"alertname": "Disk"},
]


def why(url: str, *argv: str) -> dict:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main(["why", url, *argv, "--format", "json"])
    return json.loads(out.getvalue())


def test_why_agrees_with_alertmanager(alertmanager_binary, workdir):
    path = f"{workdir}/why.yml"
    with open(path, "w", encoding="utf-8") as f:
        f.write(dump(CONFIG))
    with Alertmanager(alertmanager_binary, path) as am:
        now = datetime.now(timezone.utc)
        am.silence([{"name": "alertname", "value": "Slow", "isRegex": False, "isEqual": True}],
                   now, now + timedelta(hours=1), "ann", "deploy")
        am.post_alerts(ALERTS)
        deadline = time.monotonic() + 10
        while True:  # Alertmanager knows which groups are muted once it was due to send them
            groups = am.groups()
            there = [(g["receiver"]["name"], a) for g in groups for a in g["alerts"]]
            if len(there) == 14 and all(a["status"]["mutedBy"] for name, a in there
                                        if name in ("muted", "inactive")):
                break
            assert time.monotonic() < deadline, groups
            time.sleep(0.2)

        real = {(g["receiver"]["name"], frozenset(a["labels"].items())): a["status"]
                for g in groups for a in g["alerts"]}
        seen = set()
        for labels in ALERTS:
            [answer] = why(am.url, *(f"{k}={v}" for k, v in labels.items()))["alerts"]
            assert answer["labels"] == labels
            silenced, inhibited = bool(answer["silenced_by"]), bool(answer["inhibited_by"])
            for route in answer["routes"]:
                status = real.pop((route["receiver"], frozenset(labels.items())))
                held = route["held"] or {"time_intervals": []}
                assert held["time_intervals"] == status["mutedBy"], (labels, route)
                assert silenced == bool(status["silencedBy"]), (labels, route)
                assert inhibited == bool(status["inhibitedBy"]), (labels, route)
                sent = route["receiver"] in answer["notified"]
                assert sent == (status["state"] == "active"), (labels, route)
                seen.add((silenced, inhibited, bool(held["time_intervals"])))
            for by in answer["inhibited_by"]:
                assert by["rule"] == "inhibit_rules[1]"
                assert by["source"] == ALERTS[0]
            for by in answer["silenced_by"]:
                assert (by["created_by"], by["comment"]) == ("ann", "deploy")
        assert not real, "routes that amlint doesn't know of"
        assert len(seen) == 8, f"the scenario doesn't have every combination: {seen}"
