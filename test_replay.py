"""Tests for `amlint replay`, with a small fake Prometheus on localhost.
Run: python3 -m pytest test_replay.py -v"""

import json
import os
import random
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from amlint import history, notifications
from amlint.cli import main
from amlint.history import (
    DAY,
    MAX_POINTS,
    Alert,
    History,
    HistoryError,
    chunks,
    fetch,
    rough_duration,
)
from amlint.httpconfig import HTTPConfigError, Login, load, parse_header
from amlint.notifications import Firing
from amlint.replay import KINDS, Side, replay


def at(text: str) -> int:
    """Unix time of a UTC time such as "2026-12-19 03:10"."""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())


NOW = at("2026-12-22 19:30")  # a Tuesday


class FakePrometheus:
    """Answers query_range like Prometheus does, for alerts given as (labels, start, end)."""

    def __init__(self) -> None:
        self.alerts = []
        self.requests = []  # (path, {parameter: value}) of every request
        self.headers = []  # the headers of every request
        self.wants = {}  # headers it answers 401 without
        self.moved = None  # the address to redirect every request to, before the path
        self.answer = None  # (status, body) to send instead of the data
        self.warnings = []
        self.delay = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                fake.requests.append((url.path, query))
                fake.headers.append(self.headers)
                time.sleep(fake.delay)
                if any(self.headers[name] != value for name, value in fake.wants.items()):
                    status, body = 401, "no org id"
                elif fake.moved:
                    status, body = 302, ""
                else:
                    status, body = fake.answer or fake.query_range(query)
                try:
                    self.send_response(status)
                    if status == 302:
                        self.send_header("Location", fake.moved + self.path)
                    self.end_headers()
                    self.wfile.write(body.encode())
                except OSError:
                    pass  # amlint gave up waiting

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def fire(self, start, minutes=10, **labels):
        """An alert first seen firing at `start` ("2026-12-19 03:10"), for some minutes."""
        begin = at(start) if isinstance(start, str) else start
        self.alerts.append((labels, begin, begin + minutes * 60))

    def query_range(self, query):
        start, end, step = (int(query[k]) for k in ("start", "end", "step"))
        assert query["query"] == 'ALERTS{alertstate="firing"}'
        if (end - start) / step > 11000:
            return 400, json.dumps({
                "status": "error", "errorType": "bad_data",
                "error": "exceeded maximum resolution of 11,000 points per timeseries."})
        series = {}
        for labels, begin, finish in self.alerts:
            first = max(start, start + -((start - begin) // step) * step)
            points = [[t, "1"] for t in range(first, min(end, finish) + 1, step)]
            if points:
                metric = {"__name__": "ALERTS", "alertstate": "firing", **labels}
                series.setdefault(tuple(sorted(metric.items())), []).extend(points)
        doc = {"status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": dict(k), "values": sorted(v)} for k, v in series.items()]}}
        if self.warnings:
            doc["warnings"] = self.warnings
        return 200, json.dumps(doc)


@pytest.fixture
def prometheus(monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(history, "time", SimpleNamespace(time=lambda: NOW + 17))
    fake = FakePrometheus()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


OLD = """\
route:
  receiver: default
  routes:
    - receiver: db-pager
      matchers: [team="db", severity="critical"]
    - receiver: db-slack
      matchers: [team="db"]
receivers:
  - name: default
    webhook_configs: [{url: "http://hooks.internal/default"}]
  - name: db-pager
    pagerduty_configs: [{routing_key_file: /etc/pagerduty}]
  - name: db-slack
    slack_configs: [{api_url_file: /etc/slack, channel: "#db"}]
"""
# critical db alerts go to Slack instead of the pager
NEW = OLD.replace("receiver: db-pager\n      matchers", "receiver: db-slack\n      matchers")


@pytest.fixture
def files(tmp_path, monkeypatch):
    """Writes files into a directory of the test, which is the current one."""
    monkeypatch.chdir(tmp_path)

    def write(**contents):
        for name, text in contents.items():
            (tmp_path / f"{name}.yml").write_text(text)
        return tmp_path
    write(old=OLD, new=NEW)
    return write


def run(capsys, *argv):
    """(exit code, stdout, stderr) of amlint replay; argparse's own errors exit 2 as well."""
    try:
        code = main(["replay", *argv])
    except SystemExit as e:
        code = e.code
    out, err = capsys.readouterr()
    return code, out, err


def run_json(capsys, *argv):
    code, out, err = run(capsys, "old.yml", "new.yml", "--format", "json", *argv)
    return code, json.loads(out)


MINUTE, HOUR = 60, 3600


def side(**cfg):
    cfg.setdefault("route", {"receiver": "default"})
    return Side(cfg)


def _history(*alerts):
    """A history of alerts given as (labels, start, end), that ends a day after the last one."""
    ordered = sorted((Alert(*a) for a in alerts), key=lambda a: a.start)
    return History(0, max(a.end for a in ordered) + DAY, 60, ordered)


def outcomes(cfg_side, *alerts):
    return cfg_side.play(_history(*alerts))[0]


def receivers(cfg_side, *alerts):
    """The receivers of each (labels, start, end), under one config."""
    return [o.receivers for o in outcomes(cfg_side, *alerts)]


# ── Reading the history ──────────────────────────────────────────────

@pytest.mark.parametrize("step", [1, 5, 15, 60, 3600, 7200, 2 * DAY])
def test_chunks_cover_the_period_once_within_the_limit(step):
    end = NOW // step * step
    start = end - 3 * DAY // step * step
    points = []
    for begin, finish in chunks(start, end, step):
        assert 0 <= (finish - begin) // step < MAX_POINTS
        points += range(begin, finish + 1, step)
    assert points == list(range(start, end + 1, step))


def test_fetch_asks_for_the_period_in_chunks(prometheus):
    # 5s has 17,280 points a day, more than Prometheus returns at once
    prometheus.fire("2026-12-21 12:00", alertname="A")
    got, _ = fetch(prometheus.url, days=2, step=5)
    assert (got.start, got.end, got.step) == (NOW + 15 - 2 * DAY, NOW + 15, 5)
    assert len(prometheus.requests) == 4
    assert {path for path, _ in prometheus.requests} == {"/api/v1/query_range"}
    assert int(prometheus.requests[0][1]["start"]) == got.start
    assert int(prometheus.requests[-1][1]["end"]) == got.end


def test_points_in_a_row_are_one_alert_across_chunks(prometheus):
    prometheus.fire(NOW - 3 * DAY, minutes=3 * 1440, alertname="Watchdog")  # all the time
    got, _ = fetch(prometheus.url, days=3, step=60)
    assert len(prometheus.requests) > 1
    assert got.alerts == [Alert({"alertname": "Watchdog"}, NOW - 3 * DAY, NOW)]


def test_a_gap_starts_another_alert_and_labels_lose_the_series_ones(prometheus):
    prometheus.fire("2026-12-22 10:00", minutes=5, alertname="A", instance="a")
    prometheus.fire("2026-12-22 10:07", minutes=1, alertname="A", instance="a")
    prometheus.fire("2026-12-22 10:03", minutes=1, alertname="A", instance="b")
    got, _ = fetch(prometheus.url, days=1, step=60)
    assert got.alerts == [
        Alert({"alertname": "A", "instance": "a"}, at("2026-12-22 10:00"), at("2026-12-22 10:05")),
        Alert({"alertname": "A", "instance": "b"}, at("2026-12-22 10:03"), at("2026-12-22 10:04")),
        Alert({"alertname": "A", "instance": "a"}, at("2026-12-22 10:07"), at("2026-12-22 10:08")),
    ]


def test_an_alert_shorter_than_the_step_can_be_missed(prometheus):
    prometheus.fire("2026-12-22 10:01", minutes=2, alertname="Short")
    prometheus.fire("2026-12-22 10:04", minutes=2, alertname="Seen")
    got, _ = fetch(prometheus.url, days=1, step=300)
    assert [a.labels["alertname"] for a in got.alerts] == ["Seen"]


def test_prometheus_below_a_path(prometheus):
    prometheus.fire("2026-12-22 10:00", alertname="A")
    fetch(prometheus.url + "/prometheus/", days=1, step=60)
    assert prometheus.requests[0][0] == "/prometheus/api/v1/query_range"


# ── Who gets an alert ────────────────────────────────────────────────

RECEIVERS = [{"name": n, "webhook_configs": [{"url": f"http://hooks/{n}"}]}
             for n in ("default", "slack", "pager")]
NODE_DOWN = {"source_matchers": ['alertname="NodeDown"'],
             "target_matchers": ['alertname="DiskFull"'], "equal": ["instance"]}


def test_an_alert_inhibited_until_it_resolves_reaches_nobody():
    s = side(receivers=RECEIVERS, inhibit_rules=[NODE_DOWN],
             route={"receiver": "default", "group_by": ["alertname"]})
    disk = {"alertname": "DiskFull", "instance": "a"}
    node = {"alertname": "NodeDown", "instance": "a"}
    assert receivers(s, (node, 0, 900), (disk, 300, 900)) == [["default"], []]
    assert receivers(s, (node, 300, 900), (disk, 300, 900)) == [["default"], []]  # both start
    # the source was over, came after the notification, or is on another instance
    assert receivers(s, (node, 0, 240), (disk, 300, 900)) == [["default"], ["default"]]
    assert receivers(s, (disk, 300, 900), (node, 360, 900)) == [["default"], ["default"]]
    assert receivers(s, ({**node, "instance": "b"}, 0, 900), (disk, 300, 900)) \
        == [["default"], ["default"]]


def test_an_alert_that_outlives_its_inhibition_comes_later():
    s = side(receivers=RECEIVERS, inhibit_rules=[NODE_DOWN],
             route={"receiver": "default", "group_by": ["alertname"]})
    node = {"alertname": "NodeDown", "instance": "a"}
    disk = {"alertname": "DiskFull", "instance": "a"}
    fate = outcomes(s, (node, 0, 600), (disk, 300, 1800))[1].got["default"]
    # resolved at some point before 660, so it is in the flush after that
    assert (fate.got, fate.held.reason, fate.held.source) == (330 + 600, "inhibited", node)
    # the first notification had it, so what inhibits it later makes no difference
    fate = outcomes(s, (disk, 300, 1800), (node, 360, 900), ({**disk, "instance": "b"}, 500, 1800)
                    )[0].got["default"]
    assert (fate.got, fate.held) == (330, None)


def test_inhibition_shows_its_rule_and_source():
    s = side(receivers=RECEIVERS, inhibit_rules=[
        {"source_matchers": ['alertname="Other"'], "target_matchers": ['alertname="DiskFull"']},
        NODE_DOWN])
    node = {"alertname": "NodeDown", "instance": "a", "severity": "critical"}
    (missed,) = outcomes(s, (node, 0, 900), ({**node, "severity": "none"}, 60, 120),
                         ({"alertname": "DiskFull", "instance": "a"}, 360, 600))[2].missed
    assert (missed.receiver, missed.reason, missed.rule, missed.source) \
        == ("default", "inhibited", "inhibit_rules[1]", node)


def test_mute_and_active_time_intervals():
    s = side(
        receivers=RECEIVERS,
        route={"receiver": "default", "routes": [
            {"receiver": "slack", "matchers": ['team="a"'], "mute_time_intervals": ["weekends"]},
            {"receiver": "pager", "matchers": ['team="b"'], "active_time_intervals": ["office"]},
        ]},
        time_intervals=[
            {"name": "weekends", "time_intervals": [{"weekdays": ["saturday", "sunday"]}]},
            {"name": "office", "time_intervals": [
                {"weekdays": ["monday:friday"], "location": "Europe/Kyiv",
                 "times": [{"start_time": "09:00", "end_time": "18:00"}]}]},
        ],
    )

    def got(team, when):
        (outcome,) = outcomes(s, ({"team": team}, at(when), at(when) + 60))
        return outcome.receivers, [(m.receiver, m.reason, m.intervals) for m in outcome.missed]
    assert got("a", "2026-12-18 23:59") == (["slack"], [])  # Friday
    assert got("a", "2026-12-19 00:00") == ([], [("slack", "muted", ("weekends",))])
    # 09:00 in Kyiv is 07:00 UTC in winter and 06:00 in summer
    outside = ([], [("pager", "inactive", ("office",))])
    assert got("b", "2026-12-18 06:59") == outside
    assert got("b", "2026-12-18 07:00") == (["pager"], [])
    assert got("b", "2026-12-18 16:00") == outside  # the end is excluded
    assert got("b", "2026-07-17 06:00") == (["pager"], [])
    # one that fires all weekend comes on Monday, at the first flush after the interval
    (outcome,) = outcomes(s, ({"team": "a"}, at("2026-12-19 10:01"), at("2026-12-21 10:00")))
    fate = outcome.got["slack"]
    assert (fate.got, fate.held.reason) == (at("2026-12-21 00:01") + 30, "muted")


NIGHT = [{"name": "night", "time_intervals": [
    {"times": [{"start_time": "00:00", "end_time": "06:00"}]}]}]


@pytest.mark.parametrize("hours", [1, 8])
def test_a_receiver_reached_twice_gets_the_alert_from_the_first_route_that_sends_it(hours):
    muted = {"receiver": "slack", "continue": True, "mute_time_intervals": ["night"]}
    open_ = {"receiver": "slack", "continue": True}
    for routes in ([muted, open_], [open_, muted]):
        s = side(receivers=RECEIVERS, time_intervals=NIGHT,
                 route={"receiver": "default", "routes": routes})
        (outcome,) = outcomes(s, ({}, 0, hours * HOUR))
        assert (outcome.receivers, outcome.missed) == (["slack"], [])
        assert (outcome.got["slack"].got, outcome.got["slack"].held) == (30, None)


def test_the_reason_is_the_first_thing_that_stops_an_alert():
    s = side(receivers=RECEIVERS, time_intervals=NIGHT, inhibit_rules=[NODE_DOWN],
             route={"receiver": "slack", "group_by": ["..."], "group_wait": "2m",
                    "mute_time_intervals": ["night"]})
    node = {"alertname": "NodeDown", "instance": "a"}
    got = outcomes(s, (node, 0, HOUR), ({"alertname": "DiskFull", "instance": "a"}, 0, HOUR),
                   ({"alertname": "Brief"}, 0, 60))
    # as in Alertmanager: gone before the flush, then inhibited, then muted
    assert [o.missed[0].reason for o in got] == ["muted", "inhibited", "resolved"]


def _replay(old, new, *alerts):
    return replay(_history(*alerts), old, new)


def counts(result):
    return {kind: result.count(kind) for kind in KINDS if result.count(kind)}


def test_a_receiver_without_integrations_gets_nothing():
    empty = [*RECEIVERS, {"name": "null"}]
    to_null = side(receivers=empty, route={"receiver": "null"})
    to_slack = side(receivers=empty, route={"receiver": "slack"})
    alert = ({"alertname": "A"}, 0, 60)
    # nobody misses the "null" receiver
    (change,) = _replay(to_null, to_slack, alert).changes
    assert ([m.receiver for m in change.lost], [m.receiver for m in change.gained]) \
        == ([], ["slack"])
    (change,) = _replay(to_slack, to_null, alert).changes
    assert [m.receiver for m in change.lost] == ["slack"] and change.gained == []
    assert change.undelivered and change.new.missed[0].reason == "no-integration"
    # the same name, with its integration gone
    bare = side(receivers=[{"name": "slack"}], route={"receiver": "slack"})
    (change,) = _replay(to_slack, bare, alert).changes
    assert change.lost[0].reason == "no-integration"


def test_alerts_with_the_same_change_are_one_entry_with_their_common_labels():
    each = {"receiver": "pager", "group_by": ["..."]}
    old = side(receivers=RECEIVERS, route=each)
    new = side(receivers=RECEIVERS, route={**each, "routes": [
        {"receiver": "slack", "matchers": ['severity="warning"']}]})
    result = _replay(
        old, new,
        ({"alertname": "A", "severity": "warning", "team": "x", "pod": "1"}, 0, 60),
        ({"alertname": "A", "severity": "warning", "team": "x", "pod": "2"}, 120, 180),
        ({"alertname": "B", "severity": "warning", "team": "x"}, 60, 180),
        ({"alertname": "A", "severity": "critical", "team": "x"}, 240, 300),
    )
    assert [(c.alertname, c.labels, c.count) for c in result.changes] == [
        ("A", {"severity": "warning", "team": "x"}, 2),
        ("B", {"severity": "warning", "team": "x"}, 1),
    ]
    assert result.changes[0].example.start == 120  # the latest
    assert (result.alerts, counts(result), result.unchanged) == (4, {"losing": 3}, 1)


def test_alerts_left_with_nobody_come_first_then_other_losses_then_gains():
    def routes(*children):
        return side(receivers=[*RECEIVERS, {"name": "null"}],
                    route={"receiver": "default", "routes": list(children)})

    def to(name, receiver, **more):
        return {"receiver": receiver, "matchers": [f'alertname="{name}"'], **more}
    old = routes(to("Moved", "pager"), to("Gone", "pager"))
    new = routes(to("Moved", "slack"), to("Gone", "null"),
                 to("More", "default", **{"continue": True}), to("More", "slack"))
    result = _replay(old, new, *(({"alertname": name, "n": str(t)}, t, t) for t, name in enumerate(
        ["More", "More", "More", "Moved", "Moved", "Gone", "Same"])))
    assert [c.alertname for c in result.changes] == ["Gone", "Moved", "More"]
    assert (counts(result), result.unchanged) == ({"losing": 3, "gaining": 3}, 1)


def test_an_alert_held_back_comes_later_or_is_lost():
    route = {"receiver": "slack", "group_by": ["..."]}
    plain = side(receivers=RECEIVERS, route=route)
    muted = side(receivers=RECEIVERS, time_intervals=NIGHT,
                 route={**route, "mute_time_intervals": ["night"]})
    alerts = [({"alertname": "A", "pod": "1"}, HOUR, 7 * HOUR),
              ({"alertname": "A", "pod": "2"}, 5 * HOUR, 7 * HOUR),
              ({"alertname": "A", "pod": "3"}, 2 * HOUR, 3 * HOUR),
              ({"alertname": "A", "pod": "4"}, 8 * HOUR, 9 * HOUR)]
    result = _replay(plain, muted, *alerts)
    lost, later = result.changes
    assert (lost.count, lost.undelivered, lost.lost[0].reason) == (1, True, "muted")
    assert (later.count, later.undelivered, later.lost, later.sooner) == (2, False, [], [])
    # the longest wait, though the latest alert is the example
    (shift,) = later.later
    assert (shift.held.receiver, shift.held.intervals, shift.seconds) \
        == ("slack", ("night",), 5 * HOUR)
    assert later.example.labels["pod"] == "2"
    assert (counts(result), result.unchanged) == ({"losing": 1, "later": 2}, 1)
    # and the other way around
    result = _replay(muted, plain, *alerts)
    assert [(c.kind, c.count) for c in result.changes] == [("gaining", 1), ("sooner", 2)]
    assert result.changes[1].sooner == later.later and result.changes[1].later == []


def test_an_alert_that_comes_back_while_it_is_held_back_is_lost():
    # The receiver hears of the first one, but not that it resolves, as that happens during the
    # mute or the inhibition. So the last notification still says that the alert fires.
    route = {"receiver": "slack", "group_by": ["alertname"]}
    disk, node = ({"alertname": name, "instance": "a"} for name in ("DiskFull", "NodeDown"))
    plain = side(receivers=RECEIVERS, route=route)
    muted = side(receivers=RECEIVERS, time_intervals=NIGHT,
                 route={**route, "mute_time_intervals": ["night"]})
    ruled = side(receivers=RECEIVERS, route=route, inhibit_rules=[NODE_DOWN])
    first = (disk, DAY - 10 * MINUTE, DAY + 10 * MINUTE)
    second, third = ((disk, DAY + h * HOUR, DAY + (h + 1) * HOUR) for h in (2, 4))
    for new, alerts, reason in (
            (muted, [first, second, third], "muted"),
            (ruled, [first, (node, DAY, DAY + 6 * HOUR), second, third], "inhibited")):
        assert [o.receivers for o in outcomes(new, *alerts) if not o.receivers] == [[], []]
        result = _replay(plain, new, *alerts)
        (change,) = result.changes
        assert (change.alertname, change.count, change.undelivered) == ("DiskFull", 2, True)
        assert [(m.receiver, m.reason) for m in change.lost] == [("slack", reason)]
        assert (counts(result), result.unchanged) == ({"losing": 2}, len(alerts) - 2)


@pytest.mark.parametrize("repeat, kind, later", [
    ("12h", "losing", None), ("7h", "later", 25 * MINUTE)])
def test_an_alert_whose_last_end_nobody_heard_of_is_not_new(repeat, kind, later):
    # It resolved during the night. When it comes back in the morning, Alertmanager compares it
    # with the notification from before the night, and waits for repeat_interval.
    route = {"receiver": "slack", "group_by": ["alertname"], "repeat_interval": repeat}
    plain = side(receivers=RECEIVERS, route=route)
    muted = side(receivers=RECEIVERS, time_intervals=NIGHT,
                 route={**route, "mute_time_intervals": ["night"]})
    result = _replay(plain, muted,
                     ({"alertname": "A"}, DAY - 10 * MINUTE, DAY + 10 * MINUTE),
                     ({"alertname": "A"}, DAY + 6 * HOUR + 30 * MINUTE, DAY + 8 * HOUR))
    (change,) = result.changes
    assert (change.kind, change.count, result.unchanged) == (kind, 1, 1)
    if later is None:
        assert [(m.receiver, m.reason) for m in change.lost] == [("slack", "not-new")]
    else:
        (shift,) = change.later
        assert (shift.held.reason, shift.seconds) == ("not-new", later)


def test_an_alert_back_before_the_next_flush_never_seemed_to_stop():
    s = side(receivers=RECEIVERS, route={"receiver": "slack", "group_by": ["alertname"]})
    # sent at 0:30, and the next flush is at 5:30: gone by then, or still there
    for end in (4 * MINUTE, HOUR):
        fate = outcomes(s, ({"alertname": "A"}, 0, 60), ({"alertname": "A"}, 180, end)
                        )[1].got["slack"]
        assert (fate.got, fate.held) == (180, None)


def test_without_send_resolved_an_alert_back_in_a_busy_group_is_not_new():
    alerts = [({"alertname": "Long"}, 0, 3 * HOUR), ({"alertname": "Flaky"}, 0, 10 * MINUTE),
              ({"alertname": "Flaky"}, HOUR, 2 * HOUR)]

    def by(*group_by, **webhook):
        return side(route={"receiver": "r", "group_by": list(group_by)}, receivers=[
            {"name": "r", "webhook_configs": [{"url": "http://r", **webhook}]}])
    # Slack's default: it was never told that Flaky had resolved, as Long still fired
    quiet = by(send_resolved=False)
    (change,) = _replay(by("alertname", send_resolved=False), quiet, *alerts).changes
    assert (change.alertname, change.count, change.lost[0].reason) == ("Flaky", 1, "not-new")
    assert not _replay(by("alertname"), by(), *alerts).changes
    # another new alert brings a notification with all that fires
    got = outcomes(quiet, *alerts, ({"alertname": "New"}, HOUR + 20 * MINUTE, 2 * HOUR))
    assert got[2].got["r"].got == HOUR + 20 * MINUTE + 30


def test_a_wait_that_both_configs_have_is_no_change():
    def muted(**more):
        return side(receivers=RECEIVERS, time_intervals=NIGHT, route={
            "receiver": "slack", "mute_time_intervals": ["night"], **more})
    # the groups are flushed at other moments, which says nothing about the alerts
    alerts = [({"alertname": name}, HOUR + start, 7 * HOUR)
              for name, start in (("A", 0), ("B", 100), ("C", 200))]
    old, new = muted(), muted(group_by=["alertname"])
    got = [[o.got["slack"].got for o in outcomes(s, *alerts)] for s in (old, new)]
    assert got[0] != got[1]
    assert not _replay(old, new, *alerts).changes and not _replay(new, old, *alerts).changes


def test_only_a_wait_for_an_inhibition_or_interval_is_listed():
    def with_rules(*rules, **more):
        return side(receivers=RECEIVERS, inhibit_rules=list(rules), route={
            "receiver": "slack", "group_by": ["alertname"], **more})
    alerts = [({"alertname": "NodeDown", "instance": "a"}, 0, 120),
              ({"alertname": "DiskFull", "instance": "a"}, 0, HOUR)]
    # held back for one group_interval, the shortest there is
    (change,) = _replay(with_rules(), with_rules(NODE_DOWN), *alerts).changes
    assert (change.alertname, change.later[0].seconds) == ("DiskFull", 5 * MINUTE)
    slow = with_rules(group_wait="20m")
    (change,) = _replay(with_rules(), slow, *alerts).changes
    assert (change.alertname, change.lost[0].reason) == ("NodeDown", "resolved")


def test_a_short_alert_that_joins_a_group_is_lost():
    alerts = [({"alertname": "Long"}, 0, HOUR), ({"alertname": "Short"}, 60, 120)]
    apart = side(receivers=RECEIVERS, route={"receiver": "slack", "group_by": ["alertname"]})
    together = side(receivers=RECEIVERS, route={"receiver": "slack"})
    (change,) = _replay(apart, together, *alerts).changes
    assert (change.alertname, change.lost[0].reason, change.undelivered) \
        == ("Short", "resolved", True)


# ── Notifications ────────────────────────────────────────────────────

def sent(route, *alerts, until=30 * DAY, receivers=None, **cfg):
    """What the receiver "r" gets, as (time, firing, resolved) with the alerts' names, for alerts
    given as (name, from, to) or (name, from, to, labels). Times are in seconds from 0."""
    receivers = receivers or [{"name": "r", "webhook_configs": [{"url": "http://r"}]}]
    notifier = Side({"route": {"receiver": "r", **route}, "receivers": receivers, **cfg}).notifier
    fired = [Firing({"alertname": name, **(more[0] if more else {})}, start, end)
             for name, start, end, *more in alerts]

    def names(items):
        return " ".join(sorted(a["alertname"] for a in items))
    return [(n.at, names(n.firing), names(n.resolved))
            for n in sorted(notifier.notifications(fired, until), key=lambda n: n.at)]


def test_a_group_waits_then_reports_changes_every_group_interval():
    # A and B fire within group_wait, C later; the defaults are 30s, 5m and 4h
    assert sent({}, ("A", 0, 7 * MINUTE), ("B", 20, 20 * MINUTE), ("C", 60, 20 * MINUTE)) == [
        (30, "A B", ""),
        (30 + 5 * MINUTE, "A B C", ""),
        (30 + 10 * MINUTE, "B C", "A"),
        (30 + 20 * MINUTE, "", "B C"),
    ]


def test_group_by_decides_how_many_groups_there_are():
    alerts = [(name, 0, HOUR, {"team": team}) for name, team in (
        ("A", "x"), ("B", "x"), ("C", "y"), ("D", ""))]

    def first(group_by):
        return sorted(firing for at, firing, _ in sent({"group_by": group_by}, *alerts,
                                                       until=MINUTE))
    assert first([]) == ["A B C D"]
    assert first(["team"]) == ["A B", "C", "D"]
    assert first(["..."]) == ["A", "B", "C", "D"]


def test_a_repeat_waits_for_the_flush_after_repeat_interval():
    # the notification took a moment to arrive, so at 4h it isn't 4h old yet
    assert [at for at, _, _ in sent({}, ("A", 0, DAY), until=9 * HOUR)] == [
        30, 30 + 4 * HOUR + 5 * MINUTE, 30 + 8 * HOUR + 10 * MINUTE]
    # not a multiple of group_interval: the next flush after it
    assert [at for at, _, _ in sent({"repeat_interval": "7m"}, ("A", 0, DAY), until=HOUR / 2)] == [
        30, 30 + 10 * MINUTE, 30 + 20 * MINUTE]


def test_a_repeat_interval_longer_than_alertmanager_remembers():
    times = [at for at, _, _ in sent({"repeat_interval": "30d"}, ("A", 0, 30 * DAY),
                                     until=11 * DAY)]
    assert times == [30, 30 + 5 * DAY + 5 * MINUTE, 30 + 10 * DAY + 10 * MINUTE]


def test_an_alert_that_resolves_within_group_wait_is_not_sent():
    assert sent({"group_wait": "2m"}, ("A", 0, MINUTE)) == []


def test_a_new_group_starts_after_all_alerts_resolved():
    assert sent({}, ("A", 0, 60), ("A", 6 * MINUTE, 7 * MINUTE)) == [
        (30, "A", ""), (30 + 5 * MINUTE, "", "A"),
        (6 * MINUTE + 30, "A", ""), (11 * MINUTE + 30, "", "A")]
    # back before the group's next flush, it never seemed to stop
    assert sent({}, ("A", 0, 60), ("A", 3 * MINUTE, HOUR), until=HOUR) == [(30, "A", "")]


def test_only_integrations_with_send_resolved_say_so():
    receivers = [{"name": "r", "slack_configs": [{"channel": "#a"}],
                  "pagerduty_configs": [{"routing_key": "k"}],
                  "webhook_configs": [{"url": "http://a", "send_resolved": False},
                                      {"url": "http://b"}]}]
    side = Side({"route": {"receiver": "r"}, "receivers": receivers})
    history = History(0, DAY, 60, [Alert({"alertname": "A"}, 0, HOUR)])
    assert side.play(history)[1] == {
        ("r", "slack"): 1, ("r", "pagerduty"): 2, ("r", "webhook"): 3}


def test_grafana_contact_points_are_counted_by_their_type():
    side = Side({"route": {"receiver": "r"}, "receivers": [
        {"name": "r", "grafana_managed_receiver_configs": [
            {"type": "slack"}, {"type": "email", "disableResolveMessage": True}]}]})
    history = History(0, DAY, 60, [Alert({"alertname": "A"}, 0, HOUR)])
    assert side.play(history)[1] == {("r", "slack"): 2, ("r", "email"): 1}


INHIBIT = {"inhibit_rules": [{"source_matchers": ['alertname="Source"'],
                              "target_matchers": ['alertname=~"A|B"']}]}


def test_an_inhibited_alert_is_sent_when_the_inhibition_ends():
    route = {"group_by": ["alertname"]}
    source = ("Source", 0, 10 * MINUTE)
    got = [n for n in sent(route, source, ("A", 0, HOUR), **INHIBIT) if "Source" not in str(n)]
    assert got == [(30 + 10 * MINUTE, "A", ""), (30 + HOUR, "", "A")]
    # nobody hears of one that is gone by then
    got = [n for n in sent(route, source, ("A", 0, 5 * MINUTE), **INHIBIT)
           if "Source" not in str(n)]
    assert got == []


def test_an_alert_that_resolved_unseen_is_not_new_when_it_comes_back():
    alerts = [("A", 0, 20 * MINUTE), ("Source", 10 * MINUTE, 30 * MINUTE), ("A", HOUR, 9 * HOUR)]
    got = [n for n in sent({"group_by": ["alertname"]}, *alerts, until=5 * HOUR, **INHIBIT)
           if "Source" not in str(n)]
    # it was reported as firing at 30s, and never as resolved, so what comes at 4h is a repeat
    assert got == [(30, "A", ""), (HOUR + 30 + 3 * HOUR + 5 * MINUTE, "A", "")]


def test_a_muted_route_sends_when_the_interval_ends():
    alerts = [("A", 0, 7 * HOUR), ("B", 0, HOUR)]  # from midnight, 1970-01-01
    assert sent({"mute_time_intervals": ["night"]}, *alerts, time_intervals=NIGHT)[0] == (
        6 * HOUR + 30, "A", "")
    assert sent({"active_time_intervals": ["night"]}, *alerts, time_intervals=NIGHT) == [
        (30, "A B", ""), (HOUR + 30, "A", "B"), (5 * HOUR + 5 * MINUTE + 30, "A", "")]


def _busy_day(seed):
    """A config with everything that can hold alerts back, and a random day of alerts."""
    rng = random.Random(seed)
    cfg = {"route": {"receiver": "r", "group_by": ["alertname"], "routes": [
               {"matchers": ['team="x"'], "receiver": "s", "group_by": [], "continue": True,
                "repeat_interval": "50m", "mute_time_intervals": ["odd"]},
               {"matchers": ['team=~"x|y"'], "receiver": "t", "group_interval": "3m",
                "repeat_interval": "40m", "active_time_intervals": ["odd"]}]},
           "receivers": [{"name": name, "webhook_configs": [{"url": "http://" + name}]}
                         for name in "rst"],
           "inhibit_rules": [{"source_matchers": ['alertname="A"'],
                              "target_matchers": ['team=~".+"'], "equal": ["team"]}],
           "time_intervals": [{"name": "odd", "time_intervals": [
               {"times": [{"start_time": "01:00", "end_time": "02:07"},
                          {"start_time": "05:03", "end_time": "07:00"}]}]}]}
    fired = []
    for name in "ABC":
        for team in ("x", "y", ""):
            end = 0
            while end < DAY:
                start = end + rng.choice([1, 3, 90]) * MINUTE + rng.randrange(60)
                end = start + rng.choice([1, 4, 30, 200]) * MINUTE + rng.randrange(60)
                fired.append(Firing({"alertname": name, "team": team}, start, end))
    return cfg, sorted(fired, key=lambda a: a.start)


def test_skipping_quiet_flushes_changes_nothing(monkeypatch):
    cfg, fired = _busy_day(3)
    cfg["receivers"][1]["slack_configs"] = [{"channel": "#s"}]
    notifier = Side(cfg).notifier

    def play():
        sent = []
        return notifier.play(fired, DAY, sent.append), sent
    fates, quick = play()
    assert len(quick) > 100
    assert {n.reason for n in quick} == {
        notifications.FIRST, notifications.NEW_ALERTS, notifications.SOME_RESOLVED,
        notifications.ALL_RESOLVED, notifications.REPEAT}
    monkeypatch.setattr(notifications, "ceil", lambda flushes: 1)  # visit every one
    assert play() == (fates, quick)


def test_the_order_of_the_alerts_makes_no_difference():
    cfg, fired = _busy_day(1)
    notifier = Side(cfg).notifier
    mixed = random.Random(1).sample(fired, len(fired))

    def play(alerts):
        sent = []
        fates = notifier.play(alerts, DAY, lambda n: sent.append(
            (n.at, n.integration.receiver, sorted(map(str, n.firing)))))
        return sorted(sent), sorted(zip([(a.key, a.start) for a in alerts], map(str, fates)))
    assert play(mixed) == play(fired)


def test_who_gets_an_alert_agrees_with_what_is_sent():
    remember = {"r": 8 * HOUR, "s": 100 * MINUTE, "t": 80 * MINUTE}
    interval = {"r": 5 * MINUTE, "s": 5 * MINUTE, "t": 3 * MINUTE}
    seen = set()
    for cfg, fired in map(_busy_day, range(10)):
        cfg["receivers"][1]["webhook_configs"][0]["send_resolved"] = False
        ended = {}  # when each alert resolved the time before
        sent = defaultdict(list)  # by receiver, which has one route, and group
        fates = Side(cfg).notifier.play(fired, 2 * DAY, lambda n: sent[
            n.integration.receiver, n.group.get("alertname")].append(
                (n.at, [Firing(labels, 0, 0).key for labels in n.firing])))
        for alert, fate in ((a, f) for a, routes in zip(fired, fates) for f in routes):
            group = alert.labels["alertname"] if fate.receiver != "s" else None
            known, told = False, None
            for when, firing in sent[fate.receiver, group]:
                if when < alert.start:  # does it still seem to fire, from the last time it did?
                    known = alert.key in firing and when + remember[fate.receiver] >= alert.start
                elif when < alert.resolved and alert.key in firing and told is None:
                    told = when
            if fate.got != told:  # only if it came back before the next flush of its group
                assert fate.got == alert.start and known, (alert, fate)
                assert alert.start - ended[alert.key, fate.receiver] < interval[fate.receiver]
            seen.add((fate.got is not None, fate.held.reason if fate.held else None))
            ended[alert.key, fate.receiver] = alert.resolved
    # everything that can happen to an alert is in there
    assert seen == {(got, why) for got in (True, False)
                    for why in (None, "inhibited", "muted", "inactive", "not-new")}


def test_an_alert_too_new_for_its_notification_is_not_lost():
    s = side(receivers=RECEIVERS)
    end = HOUR + 60
    alerts = [Alert({"alertname": "Old"}, 0, end), Alert({"alertname": "New"}, end, end)]
    got, sent = s.play(History(0, end, 60, alerts))
    # its group is sent 4m30s after the end of the history, which counts no notification
    assert [o.receivers for o in got] == [["default"], ["default"]]
    assert sum(sent.values()) == 1


def test_notifications_are_compared_by_receiver_and_integration():
    old = {"route": {"receiver": "a", "group_by": ["..."]}, "receivers": [
        {"name": "a", "pagerduty_configs": [{"routing_key": "k"}]}]}
    new = {"route": {"receiver": "a"}, "receivers": [
        {"name": "a", "pagerduty_configs": [{"routing_key": "k"}],
         "slack_configs": [{"channel": "#a"}]}]}
    alerts = [Alert({"alertname": name}, 0, 600) for name in "ABC"]
    result = replay(History(0, DAY, 60, alerts), Side(old), Side(new))
    assert not result.changes
    assert [(n.receiver, n.integration, n.old, n.new) for n in result.notifications] == [
        ("a", "pagerduty", 6, 2), ("a", "slack", 0, 1)]


def test_an_alert_still_firing_at_the_end_has_not_resolved():
    side = Side({"route": {"receiver": "a"}, "receivers": [
        {"name": "a", "webhook_configs": [{"url": "http://a"}]}]})
    alert = {"alertname": "A"}
    assert side.play(History(0, HOUR, 60, [Alert(alert, 0, HOUR)]))[1] == {
        ("a", "webhook"): 1}
    assert side.play(History(0, HOUR, 60, [Alert(alert, 0, HOUR - 600)]))[1] == {
        ("a", "webhook"): 2}


# ── The command ──────────────────────────────────────────────────────

def test_cli_shows_alerts_that_lose_a_receiver(prometheus, files, capsys):
    prometheus.fire("2026-12-10 08:00", alertname="Down", team="db", severity="critical",
                    instance="db-1")
    prometheus.fire("2026-12-20 03:12", alertname="Down", team="db", severity="critical",
                    instance="db-2")
    prometheus.fire("2026-12-20 03:12", alertname="Slow", team="db", severity="warning")
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 1
    assert out.splitlines()[1] == ("  3 alerts fired from 2026-11-22 19:30 to 2026-12-22 19:30 "
                                   "UTC, the first at 2026-12-10 08:00")
    assert "Alerts that lose a receiver" in out and "Other changes" not in out
    assert ("  Down  severity=critical, team=db  ·  2 alerts\n"
            "    - db-pager\n"
            "    + db-slack\n"
            "    latest at 2026-12-20 03:12 UTC, instance=db-2\n") in out
    assert "2 lose a receiver  ·  0 only gain one  ·  1 unchanged" in out
    table = out[out.index("Notifications each receiver gets"):].splitlines()[2:6]
    assert [line.split() for line in table] == [
        ["receiver", "integration", "old", "new"],
        ["db-pager", "pagerduty", "4", "0", "-4"],
        ["db-slack", "slack", "1", "3", "+2"],
        ["all", "receivers", "5", "3", "-2"]]
    assert "Slow" not in out and err == ""
    assert run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url, "--exit-zero")[0] == 0


def test_cli_json(prometheus, files, capsys):
    files(new=NEW + """\
inhibit_rules:
  - source_matchers: [alertname="NodeDown"]
    target_matchers: [alertname="Slow"]
    equal: [team]
""")
    prometheus.fire("2026-12-20 03:00", 20, alertname="NodeDown", team="db", severity="info")
    prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db", severity="warning")
    code, doc = run_json(capsys, "--prometheus", prometheus.url, "--days", "7")
    assert code == 1
    assert doc["history"] == {"start": "2026-12-15T19:30:00Z", "end": "2026-12-22T19:30:00Z",
                              "step": 60, "first_alert": "2026-12-20T03:00:00Z"}
    assert [doc[k] for k in ("alerts", "losing", "later", "gaining", "sooner", "unchanged")] \
        == [2, 1, 0, 0, 0, 1]
    missed = {"receiver": "db-slack", "reason": "inhibited", "inhibited_by": {
        "rule": "inhibit_rules[0]", "line": 16, "column": 5,
        "source": {"alertname": "NodeDown", "team": "db", "severity": "info"}}}
    assert doc["changes"] == [{
        "alertname": "Slow", "labels": {"team": "db", "severity": "warning"}, "count": 1,
        "lost": [missed], "gained": [], "later": [], "sooner": [], "undelivered": True,
        "example": {"labels": {"alertname": "Slow", "team": "db", "severity": "warning"},
                    "start": "2026-12-20T03:05:00Z", "end": "2026-12-20T03:15:00Z"},
        "old": {"receivers": ["db-slack"], "missed": []},
        "new": {"receivers": [], "missed": [missed]},
    }]
    # under the new config, only the one for NodeDown
    assert doc["notifications"] == [
        {"receiver": "db-slack", "integration": "slack", "old": 2, "new": 1}]


def test_cli_text_says_why(prometheus, files, capsys):
    weekends = ("time_intervals:\n  - name: weekends\n    time_intervals:\n"
                "      - weekdays: [saturday, sunday]\n")
    muted = OLD.replace('matchers: [team="db"]',
                        'matchers: [team="db"]\n      mute_time_intervals: [weekends]') + weekends
    prometheus.fire("2026-12-19 03:05", alertname="Slow", team="db")  # Saturday
    prometheus.fire("2026-12-21 03:05", alertname="Slow", team="db")
    files(new=muted)
    code, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 1
    assert "    - db-slack  muted by weekends\n    nobody gets it\n" in out
    assert "    at 2026-12-19 03:05 UTC\n" in out
    files(old=muted, new=OLD)
    code, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 0  # gaining a receiver is fine
    assert "Alerts that lose a receiver" not in out
    assert "    + db-slack  before: muted by weekends\n" in out
    files(new=OLD + "inhibit_rules:\n  - source_matchers: [alertname=\"Up\"]\n"
                    "    target_matchers: [alertname=\"Slow\"]\n", old=OLD)
    prometheus.fire("2026-12-21 03:00", 30, alertname="Up", x="[red]")
    _, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert ("    - db-slack  inhibited by inhibit_rules[0] (new.yml:16:5) while alertname=Up, "
            "x=[red] fires\n") in out
    files(new=OLD.replace("receiver: db-slack\n", 'receiver: "null"\n') + "  - name: 'null'\n")
    _, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert "    - db-slack\n    nobody gets it  null: no integration\n" in out


def test_cli_shows_alerts_that_come_later(prometheus, files, capsys):
    muted = OLD.replace("team=\"db\"]\nreceivers", """team="db"]
      mute_time_intervals: [weekends]
time_intervals:
  - name: weekends
    time_intervals:
      - weekdays: [saturday, sunday]
receivers""")
    assert muted != OLD
    files(new=muted)
    prometheus.fire("2026-12-18 23:00", 60 * 60, alertname="Slow", team="db", pod="0")  # Friday
    prometheus.fire("2026-12-19 20:00", 40 * 60, alertname="Full", team="db", pod="1")
    prometheus.fire("2026-12-20 20:00", 40 * 60, alertname="Full", team="db", pod="2")
    code, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 0  # it isn't lost
    assert "Alerts that come later" in out and "lose a receiver ─" not in out
    assert ("  Full  team=db  ·  2 alerts\n"
            "    ~ db-slack  up to 1d 4h later: muted by weekends\n"
            "    latest at 2026-12-20 20:00 UTC, pod=2\n") in out
    assert "  0 lose a receiver  ·  2 come later  ·  0 only gain one  ·  1 unchanged\n" in out
    code, doc = run_json(capsys, "--prometheus", prometheus.url)
    assert code == 0 and [doc["later"], doc["unchanged"]] == [2, 1]
    (shift,) = doc["changes"][0]["later"]
    assert shift == {"receiver": "db-slack", "reason": "muted", "time_intervals": ["weekends"],
                     "seconds": 28 * HOUR}

    files(old=muted, new=OLD)
    code, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 0 and "Other changes" in out
    assert "    ~ db-slack  up to 1d 4h sooner, before: muted by weekends\n" in out
    assert "  0 only gain one  ·  2 come sooner  ·  1 unchanged\n" in out


@pytest.mark.parametrize("seconds, text", [
    (45, "45s"), (300, "5m"), (330, "5m 30s"), (3 * HOUR, "3h"), (3 * HOUR + 59, "3h"),
    (2 * DAY + 5 * HOUR + 60, "2d 5h"), (DAY + 60, "1d")])
def test_rough_durations(seconds, text):
    assert rough_duration(seconds) == text


def test_cli_equal_configs_change_nothing(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db")
    code, out, _ = run(capsys, "old.yml", "old.yml", "--prometheus", prometheus.url)
    assert code == 0 and "Every alert reaches the same receivers." in out
    assert "Every receiver gets as many notifications as before." in out
    assert "  1 alert fired from" in out


def test_cli_counts_notifications_when_only_the_grouping_changes(prometheus, files, capsys):
    files(new=OLD.replace("  receiver: default\n", "  receiver: default\n  group_by: [instance]\n"))
    for instance in ("db-1", "db-2", "db-3"):
        prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db", instance=instance)
    prometheus.fire("2026-12-20 03:05", alertname="Other")
    code, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 0 and "Every alert reaches the same receivers." in out
    assert "lose a receiver" not in out
    table = out[out.index("Notifications each receiver gets"):].splitlines()[3:6]
    assert [line.split() for line in table] == [
        ["db-slack", "slack", "1", "3", "+2"], ["all", "receivers", "3", "5", "+2"],
        "1 other gets as many as before".split()]


def test_cli_reads_the_formats_diff_reads(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:05", alertname="Down", team="db", severity="critical")
    secret = ("apiVersion: v1\nkind: Secret\nmetadata: {name: alertmanager}\nstringData:\n"
              "  alertmanager.yaml: |\n" + "".join(f"    {line}\n" for line in NEW.splitlines()))
    files(new=secret)
    code, doc = run_json(capsys, "--prometheus", prometheus.url)
    assert code == 1 and doc["changes"][0]["new"]["receivers"] == ["db-slack"]
    files(old="", new=NEW)  # a new config: nothing was routed before
    code, doc = run_json(capsys, "--prometheus", prometheus.url)
    assert code == 0 and doc["changes"][0]["old"] == {"receivers": [], "missed": []}


def test_cli_passes_on_warnings_from_prometheus(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:05", alertname="A")
    prometheus.warnings = ["a store is [down]"]
    _, _, err = run(capsys, "old.yml", "old.yml", "--prometheus", prometheus.url)
    assert err == "warning: from Prometheus: a store is [down]\n"


# ── The report for a pull request ────────────────────────────────────

WEEKENDS = ("time_intervals:\n  - name: weekends\n    time_intervals:\n"
            "      - weekdays: [saturday, sunday]\n")
MUTED = OLD.replace('matchers: [team="db"]\n',
                    'matchers: [team="db"]\n      mute_time_intervals: [weekends]\n') + WEEKENDS


def markdown(capsys, *argv):
    code, out, err = run(capsys, "old.yml", "new.yml", "--format", "markdown", *argv)
    assert err == ""
    return code, out


def test_markdown_report(prometheus, files, capsys):
    prometheus.fire("2026-12-10 08:00", alertname="Down", team="db", severity="critical",
                    instance="db-1")
    prometheus.fire("2026-12-20 03:12", alertname="Down", team="db", severity="critical",
                    instance="db-2")
    prometheus.fire("2026-12-20 03:12", alertname="Slow", team="db", severity="warning")
    prometheus.fire("2026-12-20 03:12", alertname="Other")
    code, out = markdown(capsys, "--prometheus", prometheus.url)
    assert code == 1
    assert out == """\
### amlint replay

**2 alerts lose a receiver** · 0 only gain one · 2 unchanged

4 alerts fired from 2026-11-22 19:30 to 2026-12-22 19:30 UTC, the first at 2026-12-10 08:00.

#### Alerts that lose a receiver

| alert | times | what changes | latest, UTC |
| --- | --- | --- | --- |
| **Down** `severity=critical, team=db` | 2 | no longer `db-pager`<br>now `db-slack` | \
2026-12-20 03:12, `instance=db-2` |

#### Notifications each receiver gets

| receiver | integration | before | after | change |
| --- | --- | --- | --- | --- |
| `db-pager` | pagerduty | 4 | 0 | -4 |
| `db-slack` | slack | 1 | 3 | +2 |
| **all receivers** |  | 7 | 5 | -2 |

1 other gets as many as before.
"""
    assert run(capsys, "old.yml", "new.yml", "--format", "markdown", "--exit-zero",
               "--prometheus", prometheus.url)[0] == 0


def test_markdown_says_why(prometheus, files, capsys):
    prometheus.fire("2026-12-19 03:05", alertname="Slow", team="db")  # Saturday
    prometheus.fire("2026-12-18 23:58", 60 * 60, alertname="Full", team="db", pod="0")
    prometheus.fire("2026-12-19 20:00", 40 * 60, alertname="Late", team="db", pod="1")
    prometheus.fire("2026-12-20 20:00", 40 * 60, alertname="Late", team="db", pod="2")
    files(new=MUTED)
    code, out = markdown(capsys, "--prometheus", prometheus.url)
    assert code == 1
    assert "\n**1 alert loses a receiver** · **1 reaches nobody** · 2 come later · " in out
    assert ("| **Slow** `team=db` | 1 | no longer `db-slack`: muted by `weekends`<br>"
            "**nobody gets it** | 2026-12-19 03:05 |\n") in out
    assert ("#### Alerts that come later\n\n"
            "| alert | times | what changes | latest, UTC |\n| --- | --- | --- | --- |\n"
            "| **Late** `team=db` | 2 | `db-slack` up to 1d 4h later: muted by `weekends` | "
            "2026-12-20 20:00, `pod=2` |\n") in out

    files(old=MUTED, new=OLD)
    code, out = markdown(capsys, "--prometheus", prometheus.url)
    assert code == 0 and "lose a receiver\n\n|" not in out
    assert "\n0 alerts lose a receiver · 1 only gains one · 2 come sooner · 1 unchanged\n" in out
    assert "#### Other changes\n" in out
    assert "| now `db-slack`, before: muted by `weekends` |" in out
    assert "| `db-slack` up to 1d 4h sooner, before: muted by `weekends` |" in out

    files(old=OLD, new=OLD.replace("receiver: db-slack\n", 'receiver: "null"\n')
          + "  - name: 'null'\n")
    _, out = markdown(capsys, "--prometheus", prometheus.url)
    assert "no longer `db-slack`<br>**nobody gets it** (`null`: no integration) |" in out


def test_markdown_of_equal_configs_is_short(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db")
    files(new=OLD)
    assert markdown(capsys, "--prometheus", prometheus.url) == (0, """\
### amlint replay

Every alert reaches the same receivers · every receiver gets as many notifications as before

1 alert fired from 2026-11-22 19:30 to 2026-12-22 19:30 UTC, the first at 2026-12-20 03:05.
""")
    # only the grouping changes
    files(new=OLD.replace("  receiver: default\n", "  receiver: default\n  group_by: [pod]\n"))
    prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db", pod="1")
    code, out = markdown(capsys, "--prometheus", prometheus.url)
    assert code == 0 and "\nEvery alert reaches the same receivers\n" in out
    assert "| `db-slack` | slack | 1 | 2 | +1 |\n" in out
    assert "all receivers" not in out and "as many as before" not in out


def test_markdown_shows_alert_and_config_text_as_it_is(prometheus, files, capsys):
    files(new=OLD + "inhibit_rules:\n  - source_matchers: [alertname=~\"@org.*\"]\n"
                    "    target_matchers: [team=\"db\"]\n")
    prometheus.fire("2026-12-21 03:00", 30, alertname="@org/team #1", x="a|b`c")
    prometheus.fire("2026-12-21 03:05", alertname="<b>*Slow*|", team="db", pod="see #12 @me")
    prometheus.fire("2026-12-21 13:05", alertname="", team="db", pod="1")
    code, out = markdown(capsys, "--prometheus", prometheus.url)
    assert code == 1
    row = next(line for line in out.splitlines() if "Slow" in line)
    assert row == (
        "| **\\<b\\>\\*Slow\\*\\|** `pod=see #12 @me, team=db` | 1 | no longer `db-slack`: "
        "inhibited by `inhibit_rules[0]` (`new.yml:16:5`) while "
        "``alertname=@org/team #1, x=a\\|b`c`` fires<br>**nobody gets it** | 2026-12-21 03:05 |")


def test_markdown_tables_are_capped(prometheus, files, capsys):
    for i in range(60):
        prometheus.fire("2026-12-21 03:05", alertname=f"A{i:02}", team="db", severity="critical")
    _, out = markdown(capsys, "--prometheus", prometheus.url)
    assert "**60 alerts lose a receiver**" in out
    assert out.count("no longer `db-pager`") == 50 and "\n…and 10 more kinds of alerts\n" in out


# ── The GitHub Action ────────────────────────────────────────────────

REPOSITORY = Path(__file__).resolve().parent
ACTION = yaml.safe_load((REPOSITORY / "action.yml").read_text())


def test_the_action_declares_and_documents_its_inputs():
    used = set(re.findall(r"inputs\.([a-z-]+)", json.dumps(ACTION["runs"])))
    assert used == set(ACTION["inputs"])
    table = (REPOSITORY / "docs" / "github-action.md").read_text()
    assert sorted(re.findall(r"^\| `([a-z-]+)` \| ", table, re.M)) == sorted(ACTION["inputs"])


@pytest.fixture
def pull_request(files, tmp_path, monkeypatch):
    """Runs the step of the Action that writes the comment, in a pull request that changes
    alertmanager.yml from OLD to `new`. Returns (exit code, log, comment)."""
    if not (shutil.which("bash") and shutil.which("git")):
        pytest.skip("needs bash and git")
    (step,) = (s for s in ACTION["runs"]["steps"] if s.get("id") == "routing-diff")
    repo, tools = tmp_path / "repo", tmp_path / "bin"
    repo.mkdir()
    tools.mkdir()
    for name, args in (("amlint", "-m amlint.cli"), ("python", "")):
        (tools / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" {args} "$@"\n')
        (tools / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
           "PYTHONPATH": str(REPOSITORY), "RUNNER_TEMP": str(tmp_path),
           "GITHUB_OUTPUT": str(tmp_path / "output"), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    for who in ("AUTHOR", "COMMITTER"):
        env.update({f"GIT_{who}_NAME": "test", f"GIT_{who}_EMAIL": "test@example.com"})

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                              capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    (repo / "alertmanager.yml").write_text(OLD)
    git("add", ".")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")

    def go(new=NEW, **inputs):
        (repo / "alertmanager.yml").write_text(new)
        given = {"config-path": "alertmanager.yml", "diff-base": base,
                 **{k.replace("_", "-"): v for k, v in inputs.items()}}
        values = {name: re.sub(
            r"\$\{\{ inputs\.([a-z-]+) \}\}",
            lambda m: given.get(m[1], ACTION["inputs"][m[1]].get("default", "")), value)
            for name, value in step["env"].items()}
        report = tmp_path / "amlint-routing-diff.md"
        if report.exists():
            report.unlink()
        (tmp_path / "output").write_text("")
        p = subprocess.run(["bash", "-c", step["run"]], cwd=repo, env={**env, **values},
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        assert not (repo / "alertmanager.yml@base").exists()
        return p.returncode, p.stdout, report.read_text() if report.exists() else ""
    return go


def test_the_action_replays_from_a_file(prometheus, files, capsys, pull_request, tmp_path):
    prometheus.fire("2026-12-20 03:12", alertname="Down", team="db", severity="critical")
    assert run(capsys, "--prometheus", prometheus.url, "--export", "alerts.json")[0] == 0
    code, log, comment = pull_request(replay_history=str(tmp_path / "alerts.json"))
    assert (code, log) == (0, "")
    lines = comment.splitlines()
    assert lines[:4] == ["<!-- amlint-routing-diff -->", "### amlint replay", "",
                         "**1 alert loses a receiver** · 0 only gain one · 0 unchanged"]
    assert lines.index("### amlint diff") > lines.index("#### Notifications each receiver gets")
    assert lines[lines.index("### amlint diff") - 1] == ""
    assert lines[-1].startswith("<sub>Compared with `alertmanager.yml` at ")
    assert (tmp_path / "summary").read_text() == comment
    # without the inputs, and when the config is the same, there is only the diff
    assert "amlint replay" not in pull_request()[2]
    assert "amlint replay" not in pull_request(
        new=OLD, replay_history=str(tmp_path / "alerts.json"))[2]


def test_the_action_replays_from_prometheus_with_a_login(prometheus, files, pull_request, tmp_path):
    # the server's clock is the one of the test, the Action's is not
    prometheus.fire(int(time.time()) // 60 * 60 - 2 * HOUR, alertname="Down", team="db",
                    severity="critical")
    prometheus.wants = {"Authorization": "Bearer hunter2", "X-Scope-OrgID": "team-a"}
    login = "Authorization: Bearer hunter2\n\nX-Scope-OrgID: team-a\n"
    code, log, comment = pull_request(replay_prometheus=prometheus.url, replay_days="2",
                                      replay_headers=login)
    assert (code, log) == (0, "") and "**1 alert loses a receiver**" in comment
    assert int(prometheus.requests[-1][1]["end"]) - int(prometheus.requests[0][1]["start"]) \
        == 2 * DAY
    (tmp_path / "http.yml").write_text(
        "bearer_token: hunter2\nhttp_headers: {X-Scope-OrgID: {values: [team-a]}}")
    code, log, comment = pull_request(replay_prometheus=prometheus.url, replay_days="2",
                                      replay_http_config=str(tmp_path / "http.yml"))
    assert (code, log) == (0, "") and "**1 alert loses a receiver**" in comment


def test_the_action_says_so_when_the_replay_fails(prometheus, files, pull_request):
    prometheus.wants = {"Authorization": "Bearer hunter2"}
    # as in a pull request from a fork, where secrets are empty
    for headers in ("", "Authorization: Bearer "):
        code, log, comment = pull_request(replay_prometheus=prometheus.url, replay_days="1",
                                          replay_headers=headers)
        assert code == 0 and "::warning title=amlint replay::" in log
        assert ("needs a login" if not headers else "has no value") in " ".join(log.split())
        assert "### amlint replay\n\nThe alerts that really fired were not replayed" in comment
        assert "\n\n### amlint diff\n\n**1 routing change**" in comment


@pytest.mark.parametrize("given", [{"replay_history": "alerts.json"}, {"fail_on_lost": "true"}])
def test_the_action_needs_a_base(pull_request, given):
    code, log, comment = pull_request(diff_base="", **given)
    assert code == 1 and comment == ""
    assert log.startswith("::error title=amlint diff-base::") and "need diff-base" in log


def test_the_action_fails_on_lost_receivers(prometheus, files, capsys, pull_request, tmp_path):
    def outputs(**inputs):
        code, log, comment = pull_request(**inputs)
        assert (code, log) == (0, "") and "### amlint diff" in comment  # it is posted either way
        return dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert "lost" not in outputs()
    assert outputs(fail_on_lost="true")["lost"].startswith("An alert can lose a receiver")
    # it is routed as before, but the alert that fired is inhibited
    inhibited = OLD + ("inhibit_rules:\n  - source_matchers: [alertname=\"NodeDown\"]\n"
                       "    target_matchers: [alertname=\"Slow\"]\n    equal: [team]\n")
    assert "lost" not in outputs(new=inhibited, fail_on_lost="true")
    prometheus.fire("2026-12-20 03:00", 60, alertname="NodeDown", team="db")
    prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db")
    run(capsys, "--prometheus", prometheus.url, "--export", "alerts.json")
    history = str(tmp_path / "alerts.json")
    assert "lost" not in outputs(new=inhibited, replay_history=history)
    assert outputs(new=inhibited, replay_history=history, fail_on_lost="true")["lost"].startswith(
        "Alerts that really fired lose a receiver")
    # the last step of the Action reads it
    last = ACTION["runs"]["steps"][-1]
    assert "|| steps.routing-diff.outputs.lost != ''" in last["if"]
    p = subprocess.run(["bash", "-c", last["run"]], env={**os.environ, "AMLINT_LOST": "why"},
                       capture_output=True, text=True)
    assert (p.returncode, p.stdout) == (1, "::error title=amlint fail-on-lost::why\n")


def test_the_action_fails_when_it_cannot_tell_if_a_receiver_is_lost(pull_request, tmp_path):
    unreadable = OLD.replace('team="db", severity="critical"', 'team=~"\\\\pN"')
    code, log, comment = pull_request(new=unreadable)
    assert code == 0 and "Routing not compared" in comment
    assert "lost=" not in (tmp_path / "output").read_text()
    for new, posted in ((unreadable, "Routing not compared"), ("route: [", "")):
        code, log, comment = pull_request(new=new, fail_on_lost="true")
        assert code == 0 and posted in comment
        (lost,) = (line for line in (tmp_path / "output").read_text().splitlines()
                   if line.startswith("lost="))
        assert "can't tell if an alert loses a receiver" in lost


# ── Export and import ────────────────────────────────────────────────

def test_export_then_import_gives_the_same_result(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:00", alertname="Down", team="db", severity="critical",
                    summary='"é", \\ and\nmore')
    prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db")
    code, _, err = run(capsys, "--prometheus", prometheus.url, "--export", "alerts.json")
    assert code == 0 and err == "Wrote 2 alerts to alerts.json\n"
    asked = len(prometheus.requests)
    live = run_json(capsys, "--prometheus", prometheus.url, "--export", "again.json")
    asked_twice = len(prometheus.requests)
    saved = run_json(capsys, "--history", "alerts.json")
    assert asked_twice == 2 * asked and len(prometheus.requests) == asked_twice
    assert live == saved and saved[0] == 1
    with open("alerts.json", encoding="utf-8") as a, open("again.json", encoding="utf-8") as b:
        text = a.read()
        assert text == b.read()
    assert prometheus.url not in text and "127.0.0.1" not in text
    doc = json.loads(text)
    assert (doc["amlint_history"], doc["start"], doc["step"]) == (1, "2026-11-22T19:30:00Z", 60)
    assert doc["alerts"][1] == {"labels": {"alertname": "Slow", "team": "db"},
                                "start": "2026-12-20T03:05:00Z", "end": "2026-12-20T03:15:00Z"}


def test_import_puts_an_edited_file_in_order(files, capsys):
    line = '{"labels": {"alertname": "%s"}, "start": "2026-12-20T03:%s:00Z", ' \
           '"end": "2026-12-20T04:00:00Z"}'
    text = ('{"amlint_history": 1, "start": "2026-12-20T00:00:00Z", "end": '
            '"2026-12-21T00:00:00Z", "step": 60, "alerts": [%s, %s]}')
    got = history.parse(text % (line % ("B", "05"), line % ("A", "00")))
    assert [a.labels["alertname"] for a in got.alerts] == ["A", "B"]


@pytest.mark.parametrize("text, message", [
    ("{", "not JSON"),
    ("[]", "not a file written by amlint replay --export"),
    ('{"status": "success"}', "not a file written by amlint replay --export"),
    ('{"amlint_history": 2}', "format version 2"),
    ('{"amlint_history": 1, "alerts": [{"labels": {}}]}', "damaged: KeyError: 'start'"),
    ('{"amlint_history": 1, "alerts": [], "start": "2026-12-20T00:00:00Z", '
     '"end": "2026-12-20T00:00:00Z", "step": 60}', "no alerts in it"),
])
def test_import_refuses_other_files(files, capsys, tmp_path, text, message):
    (tmp_path / "alerts.json").write_text(text)
    code, out, err = run(capsys, "old.yml", "new.yml", "--history", "alerts.json")
    assert code == 2 and out == ""
    assert err.startswith("Cannot read the alert history (alerts.json): ") and message in err


def test_missing_files(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:05", alertname="A")
    code, _, err = run(capsys, "old.yml", "new.yml", "--history", "nope.json")
    assert code == 2 and "(nope.json): No such file or directory" in err
    code, _, err = run(capsys, "--prometheus", prometheus.url, "--export", "nope/alerts.json")
    assert code == 2 and "Cannot write the alert history (nope/alerts.json)" in err
    code, _, err = run(capsys, "old.yml", "nope.yml", "--prometheus", prometheus.url)
    assert code == 2 and "File not found: nope.yml" in err


# ── Logins ───────────────────────────────────────────────────────────

def test_a_login_from_the_command_line(prometheus, files, capsys):
    prometheus.fire("2026-12-22 10:00", alertname="A", team="db", severity="critical")
    prometheus.wants = {"Authorization": "Bearer hunter2", "X-Scope-OrgID": "team-a"}
    args = ["old.yml", "new.yml", "--prometheus", prometheus.url, "--days", "2"]
    code, out, err = run(capsys, *args)
    assert (code, out) == (2, "")
    assert err.endswith("answered HTTP 401 Unauthorized. It needs a login or a tenant: see "
                        "--header and --http-config\n")
    login = ["--header", "Authorization: Bearer hunter2", "--header", "X-Scope-OrgID:team-a"]
    code, out, err = run(capsys, *args, *login)
    assert (code, err) == (1, "") and "db-pager" in out
    prometheus.wants["X-Scope-OrgID"] = "team-b"
    code, out, err = run(capsys, *args, *login)
    assert err.endswith("HTTP 401 Unauthorized. It refused the login or the tenant\n")
    assert "hunter2" not in out + err


@pytest.mark.parametrize("config, wants", [
    ("basic_auth: {username: me, password: 0123}", {"Authorization": "Basic bWU6MDEyMw=="}),
    ("basic_auth: {username: me, password_file: token}",
     {"Authorization": "Basic bWU6aHVudGVyMg=="}),
    ("authorization: {credentials_file: token}", {"Authorization": "Bearer hunter2"}),
    ("authorization: {type: Token, credentials: abc}", {"Authorization": "Token abc"}),
    ("bearer_token: abc", {"Authorization": "Bearer abc"}),
    ("bearer_token_file: token", {"Authorization": "Bearer hunter2"}),
    ("http_headers: {X-Scope-OrgID: {values: [a, b]}, X-Key: {files: [token]}}",
     {"X-Scope-OrgID": "a, b", "X-Key": "hunter2"}),
    ("follow_redirects: true\nenable_http2: true\nproxy_from_environment: true", {}),
    ("", {}),
])
def test_a_login_from_the_file_amtool_reads(prometheus, files, capsys, tmp_path, config, wants):
    # the same headers amtool 0.34.1 sends with --http.config.file, from the same files
    prometheus.fire("2026-12-22 10:00", alertname="A")
    prometheus.wants = wants
    (tmp_path / "http").mkdir()
    (tmp_path / "http" / "login.yml").write_text(config)
    (tmp_path / "http" / "token").write_text(" hunter2\n")  # next to the config
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url,
                         "--http-config", "http/login.yml")
    assert (code, err) == (0, "")


def test_a_header_replaces_the_one_from_the_file(prometheus, files, capsys):
    prometheus.fire("2026-12-22 10:00", alertname="A")
    prometheus.wants = {"X-Scope-OrgID": "b", "X-Other": "c"}
    files(login="http_headers: {X-Scope-OrgID: {values: [a]}, X-Other: {values: [c]}}")
    code, _, err = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url,
                       "--http-config", "login.yml", "--header", "x-scope-orgid: b")
    assert (code, err) == (0, "")


@pytest.mark.parametrize("config, message", [
    ("basic_auth: {username: me, password: hunter2}\nauthorization: {credentials: hunter2}",
     "more than one of basic_auth, authorization"),
    ("basic_auth: {username: me, password: hunter2, password_file: token}",
     "both basic_auth.password and basic_auth.password_file"),
    ("authorization: {type: Basic, credentials: hunter2}", "use basic_auth for a password"),
    ("authorization: {type: Bearer}", "authorization has no credentials"),
    ("authorization: {credentials: ''}", "the Authorization header has no value"),
    ("authorization: {credentials_file: missing}", "missing: No such file or directory"),
    ("http_headers: {Authorization: {values: [hunter2]}}", "use authorization or basic_auth"),
    ("http_headers: {'X Y': {values: [hunter2]}}", "'X Y' is not the name of a header"),
    ("http_headers: {X-Key: hunter2}", "http_headers.X-Key must be a mapping"),
    ("http_headers: {X-Key: {values: hunter2}}", "http_headers.X-Key.values must be a list"),
    ("oauth2: {client_id: a, client_secret: hunter2}", "amlint doesn't support oauth2"),
    ("basic_auth: {username: me, pasword: hunter2}", "doesn't support basic_auth.pasword"),
    ("tls_config: {server_name: a}", "amlint doesn't support tls_config.server_name"),
    ("tls_config: {cert_file: a}", "tls_config needs both cert_file and key_file"),
    ("tls_config: {ca_file: missing}", "missing: No such file or directory"),
    ("tls_config: {ca_file: token}", "token: "),
    ("tls_config: {insecure_skip_verify: maybe}", "insecure_skip_verify must be true or false"),
    ("[hunter2]", "must be a mapping"),
    ("a: 'hunter2\nb: {", "not valid YAML, at line"),
])
def test_a_login_that_cannot_be_used(files, capsys, tmp_path, config, message):
    files(login=config)
    (tmp_path / "token").write_text("hunter2")
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", "http://127.0.0.1:1",
                         "--http-config", "login.yml")
    assert (code, out) == (2, "") and message in err
    assert err.startswith("Cannot use the login (login.yml): ") and "hunter2" not in err


@pytest.mark.parametrize("header, message", [
    ("hunter2", "expected a header such as 'X-Scope-OrgID: team-a'"),
    ("Two Words: hunter2", "expected a header such as"),
    ("Authorization: Bearer ", "the Authorization header has no value. Is the variable it comes"),
    ("X-Scope-OrgID:", "the X-Scope-OrgID header has no value"),
    ("X-Key: hunter2\nX-Other: 1", "the X-Key header has a character that isn't allowed"),
    ("X-Key: hunter2\u2026", "the X-Key header has a character that isn't allowed"),
])
def test_bad_headers_are_not_printed(files, capsys, header, message):
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", "x", "--header", header)
    assert (code, out) == (2, "") and message in " ".join(err.split())
    assert "hunter2" not in err


def test_a_redirect_to_another_host_does_not_get_the_login(prometheus):
    prometheus.fire("2026-12-22 10:00", alertname="A")
    other = FakePrometheus()
    other.alerts = prometheus.alerts
    login = Login({"authorization": "Bearer hunter2", "x-scope-orgid": "a"})

    def follow(url):
        prometheus.moved = url
        fetch(prometheus.url, days=1, step=60, login=login)
        return [other.headers[-1][name] for name in ("Authorization", "X-Scope-OrgID")]
    try:
        port = other.server.server_port
        assert follow(f"http://localhost:{port}") == [None, None]
        # the same host, as from http to https
        assert follow(f"http://127.0.0.1:{port}") == ["Bearer hunter2", "a"]
        # over another host and back: only the host it was meant for gets it
        other.moved, prometheus.wants = prometheus.url, {}
        back = FakePrometheus()
        back.alerts, other.moved = prometheus.alerts, None
        prometheus.moved, other.moved = f"http://localhost:{port}", back.url
        fetch(prometheus.url, days=1, step=60, login=login)
        assert other.headers[-1]["Authorization"] is None
        assert back.headers[-1]["Authorization"] == "Bearer hunter2"
        back.server.shutdown()
        back.server.server_close()
        login.follow_redirects = False
        with pytest.raises(HistoryError, match="answered HTTP 302 Found"):
            fetch(prometheus.url, days=1, step=60, login=login)
    finally:
        other.server.shutdown()
        other.server.server_close()


def test_a_login_is_not_sent_unencrypted_after_https():
    from amlint.httpconfig import same_server
    assert same_server("http://a/x", "https://a:8443/y")
    assert same_server("https://A/x", "https://a/y")
    assert not same_server("https://a/x", "http://a/x")
    assert not same_server("http://a/x", "http://a.b/x")


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """A self-signed certificate for 127.0.0.1 and its key, as files."""
    if not shutil.which("openssl"):
        pytest.skip("needs openssl to make a certificate")
    where = tmp_path_factory.mktemp("tls")
    cert, key = where / "cert.pem", where / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=amlint test", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert, key


def test_private_ca_and_client_certificate(prometheus, files, capsys, certificate):
    cert, key = certificate
    prometheus.fire("2026-12-22 10:00", alertname="A")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.load_verify_locations(cert)
    context.verify_mode = ssl.CERT_OPTIONAL
    prometheus.server.socket = context.wrap_socket(prometheus.server.socket, server_side=True)
    url = prometheus.url.replace("http:", "https:")

    def replay_with(**tls):
        files(login=json.dumps({"tls_config": tls}))
        return run(capsys, "old.yml", "new.yml", "--prometheus", url, "--days", "1",
                   "--http-config", "login.yml")
    code, _, err = replay_with()
    assert code == 2 and "its certificate isn't trusted: self" in err
    assert err.endswith("If a private CA signed it, give that as ca_file with --http-config\n")
    assert replay_with(insecure_skip_verify=True)[0] == 0
    assert replay_with(ca_file=str(cert))[0] == 0
    assert replay_with(ca=cert.read_text())[0] == 0
    context.verify_mode = ssl.CERT_REQUIRED
    assert replay_with(ca_file=str(cert))[0] == 2
    assert replay_with(ca_file=str(cert), cert_file=str(cert), key_file=str(key))[0] == 0


def test_login_errors_and_defaults(tmp_path):
    with pytest.raises(HTTPConfigError, match="No such file or directory"):
        load(str(tmp_path / "missing.yml"))
    assert parse_header("X-A:  b: c ") == ("X-A", "b: c")
    assert Login().headers == {} and Login().context is None


# ── Errors ───────────────────────────────────────────────────────────

def test_unreachable_server(files, capsys, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with socket.socket() as s:  # a port nothing listens on, once this is closed
        s.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{s.getsockname()[1]}"
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", url)
    assert code == 2 and out == ""
    assert err == f"No alert history: can't reach Prometheus at {url}: Connection refused\n"


@pytest.mark.parametrize("status, body, message", [
    (422, '{"status": "error", "errorType": "execution", "error": "too many [samples]"}',
     "answered HTTP 422 Unprocessable Entity: too many [samples]"),
    (502, "<html>Bad Gateway</html>", "answered HTTP 502 Bad Gateway\n"),
    (404, "404 page not found", "answered HTTP 404 Not Found\n"),
    (200, "<html>Sign in</html>", "didn't answer with JSON"),
    (200, '{"hello": "world"}', "didn't answer like Prometheus' API"),
    (200, '{"status": "success", "data": {"result": [{"metric": {}, "value": 1}]}}',
     "something other than the time series"),
])
def test_bad_answers(prometheus, files, capsys, status, body, message):
    prometheus.answer = status, body
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 2 and out == ""
    # Python 3.13 renamed the reason of 422
    assert message in err.replace("Unprocessable Content", "Unprocessable Entity")
    assert err.startswith("No alert history: ") and prometheus.url in err


def test_slow_server(prometheus, monkeypatch):
    monkeypatch.setattr(history, "TIMEOUT", 0.1)
    prometheus.delay = 0.5
    with pytest.raises(HistoryError, match="took too long to answer.*--step"):
        fetch(prometheus.url, days=1, step=60)


def test_empty_history(prometheus, files, capsys, tmp_path):
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url,
                         "--export", "alerts.json", "--days", "1")
    assert code == 2 and out == ""
    assert "no alert fired in the last 1 day: ALERTS{alertstate=\"firing\"} has no data" in err
    assert not (tmp_path / "alerts.json").exists()


@pytest.mark.parametrize("url", [
    "prometheus:9090", "prometheus", "ftp://prometheus", "http://", "http://prometheus:port",
    "http://prometheus:9090/graph?g0.expr=ALERTS", "http://[::1",
])
def test_not_an_address(url):
    with pytest.raises(HistoryError, match="is not a Prometheus address"):
        fetch(url, days=1, step=60)


def test_a_password_in_the_address_is_refused_and_not_printed():
    for url in ("https://me:hunter2@prometheus", "https://me:hunter2@prometheus:x",
                "me:hunter2@prometheus:9090"):
        with pytest.raises(HistoryError) as e:
            fetch(url, days=1, step=60)
        assert "hunter2" not in str(e.value)


@pytest.mark.parametrize("argv, message", [
    (["old.yml", "new.yml"], "one of the arguments --prometheus --history is required"),
    (["old.yml", "new.yml", "--prometheus", "x", "--history", "x"], "not allowed with"),
    (["old.yml", "--prometheus", "x"], "give two configs"),
    (["--prometheus", "x"], "give the old and the new config, or --export"),
    (["old.yml", "new.yml", "--history", "x", "--export", "y"], "--export writes what"),
    (["old.yml", "new.yml", "--history", "x", "--days", "3"], "--days and --step go with"),
    (["old.yml", "new.yml", "--history", "x", "--header", "A: b"], "--header and --http-config go"),
    (["old.yml", "new.yml", "--history", "x", "--http-config", "y"], "--header and --http-config"),
    (["old.yml", "new.yml", "--prometheus", "x", "--days", "0"], "expected a number of days"),
    (["old.yml", "new.yml", "--prometheus", "x", "--step", "500ms"], "expected a duration"),
])
def test_flags_that_do_not_go_together(files, capsys, argv, message):
    code, _, err = run(capsys, *argv)
    assert code == 2 and message in " ".join(err.split())


@pytest.mark.parametrize("new, message", [
    ("receivers: []\n", "no root 'route' defined"),
    ("route: {receiver: a, routes: [{mute_time_intervals: [x]}]}\n",
     "route.routes[0]: time interval 'x' is not defined in this config"),
    ("route: {receiver: a, routes: [{mute_time_intervals: [x]}]}\n"
     "time_intervals: [{name: x, time_intervals: [{months: ['13']}]}]\n",
     "time_intervals[0]: time interval 'x' is not valid"),
    ("route: {receiver: a, routes: [{group_interval: 0s}]}\n",
     "route.routes[0]: group_interval cannot be zero"),
    ("route: {receiver: a}\ninhibit_rules: [{source_matchers: ['a=~\"(\"']}]\n",
     "inhibit_rules[0]"),
])
def test_configs_that_cannot_be_replayed(prometheus, files, capsys, new, message):
    files(new=new)
    code, out, err = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 2 and out == "" and not prometheus.requests
    assert err.startswith("Cannot replay the new config (new.yml): ") and message in err


def test_replay_on_a_running_alertmanager(prometheus, files, capsys, monkeypatch):
    """The login is for Prometheus. A running config on another server doesn't get it."""
    from amlint import live
    logins = []

    def fetch(url, login):
        logins.append((url, login.headers, login.hint))
        return live.Running(files.old, "0.35.1")
    monkeypatch.setattr(live, "fetch", fetch)
    prometheus.fire("2026-12-20 03:05", alertname="A")
    files(old="route: {receiver: a}\nreceivers: [{name: a, webhook_configs: [{url: 'http://a'}]}]\n")
    files.old = "route: {receiver: a}\nreceivers: [{name: a, webhook_configs: [{url: 'http://a'}]}]\n"
    same = prometheus.url.rsplit(":", 1)[0] + ":9093"
    argv = ("old.yml", "--prometheus", prometheus.url, "--header", "Authorization: Bearer t0k")
    for url in (same, "http://alertmanager:9093"):
        code, _, err = run(capsys, url, *argv)
        assert (code, err) == (0, "")
    (_, sent, _), (_, kept, hint) = logins
    assert sent == {"authorization": "Bearer t0k"} and kept == {}
    assert hint.startswith("save its config to a file and replay that")


def test_local_time_zone_is_noted(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:05", alertname="A")
    files(old="route: {receiver: a, routes: [{mute_time_intervals: [x]}]}\n"
              "time_intervals: [{name: x, time_intervals: [{location: Local}]}]\n")
    _, _, err = run(capsys, "old.yml", "old.yml", "--prometheus", prometheus.url)
    assert "old.yml: location: Local is read as this machine's time zone" in err
