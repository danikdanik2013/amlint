"""Tests for `amlint replay`, with a small fake Prometheus on localhost.
Run: python3 -m pytest test_replay.py -v"""

import json
import random
import socket
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from amlint import history, notifications
from amlint.cli import main
from amlint.history import DAY, MAX_POINTS, Alert, History, HistoryError, chunks, fetch
from amlint.notifications import Firing
from amlint.replay import Side, replay


def at(text: str) -> int:
    """Unix time of a UTC time such as "2026-12-19 03:10"."""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())


NOW = at("2026-12-22 19:30")  # a Tuesday


class FakePrometheus:
    """Answers query_range like Prometheus does, for alerts given as (labels, start, end)."""

    def __init__(self) -> None:
        self.alerts = []
        self.requests = []  # (path, {parameter: value}) of every request
        self.answer = None  # (status, body) to send instead of the data
        self.warnings = []
        self.delay = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                fake.requests.append((url.path, query))
                time.sleep(fake.delay)
                status, body = fake.answer or fake.query_range(query)
                try:
                    self.send_response(status)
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
    monkeypatch.setenv("no_proxy", "127.0.0.1")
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


def side(**cfg):
    cfg.setdefault("route", {"receiver": "default"})
    return Side(cfg)


def receivers(cfg_side, *alerts):
    """The receivers of each (labels, start, end), under one config."""
    ordered = sorted((Alert(*a) for a in alerts), key=lambda a: a.start)
    return [o.receivers for o in cfg_side.outcomes(ordered)]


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


def test_inhibited_by_an_alert_that_fires_at_the_same_time():
    s = side(receivers=RECEIVERS, inhibit_rules=[NODE_DOWN])
    disk = {"alertname": "DiskFull", "instance": "a"}
    node = {"alertname": "NodeDown", "instance": "a"}
    assert receivers(s, (node, 0, 600), (disk, 300, 900)) == [["default"], []]
    assert receivers(s, (node, 300, 600), (disk, 300, 900)) == [["default"], []]  # both start
    assert receivers(s, (node, 0, 300), (disk, 300, 900)) == [["default"], []]  # last seen then
    # the source was over, isn't there yet, or is on another instance
    assert receivers(s, (node, 0, 240), (disk, 300, 900)) == [["default"], ["default"]]
    assert receivers(s, (disk, 300, 900), (node, 360, 900)) == [["default"], ["default"]]
    assert receivers(s, ({**node, "instance": "b"}, 0, 600), (disk, 300, 900)) \
        == [["default"], ["default"]]


def test_inhibition_shows_its_rule_and_source():
    s = side(receivers=RECEIVERS, inhibit_rules=[NODE_DOWN])
    node = {"alertname": "NodeDown", "instance": "a", "severity": "critical"}
    alerts = [Alert(node, 0, 600), Alert({"alertname": "DiskFull", "instance": "a"}, 60, 600)]
    (missed,) = s.outcomes(alerts)[1].missed
    assert (missed.receiver, missed.reason, missed.rule, missed.source) \
        == ("default", "inhibited", "inhibit_rules[0]", node)


def test_mute_and_active_time_intervals_when_the_alert_fired():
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
        (outcome,) = s.outcomes([Alert({"team": team}, at(when), at(when) + 60)])
        return outcome.receivers, [(m.receiver, m.reason, m.intervals) for m in outcome.missed]
    assert got("a", "2026-12-18 23:59") == (["slack"], [])  # Friday
    assert got("a", "2026-12-19 00:00") == ([], [("slack", "muted", ("weekends",))])
    # 09:00 in Kyiv is 07:00 UTC in winter and 06:00 in summer
    outside = ([], [("pager", "inactive", ("office",))])
    assert got("b", "2026-12-18 06:59") == outside
    assert got("b", "2026-12-18 07:00") == (["pager"], [])
    assert got("b", "2026-12-18 16:00") == outside  # the end is excluded
    assert got("b", "2026-07-17 06:00") == (["pager"], [])


def test_a_receiver_reached_twice_gets_the_alert_unless_both_routes_are_muted():
    always = {"name": "always", "time_intervals": [{}]}
    muted = {"receiver": "slack", "continue": True, "mute_time_intervals": ["always"]}
    s = side(receivers=RECEIVERS, time_intervals=[always],
             route={"receiver": "default", "routes": [muted, {"receiver": "slack"}]})
    (outcome,) = s.outcomes([Alert({}, 0, 60)])
    assert (outcome.receivers, outcome.missed) == (["slack"], [])


def _replay(old, new, *alerts):
    ordered = sorted((Alert(*a) for a in alerts), key=lambda a: a.start)
    return replay(History(0, 1000, 60, ordered), old, new)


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
    old = side(receivers=RECEIVERS, route={"receiver": "pager"})
    new = side(receivers=RECEIVERS, route={"receiver": "pager", "routes": [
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
    assert (result.alerts, result.losing, result.gaining, result.unchanged) == (4, 3, 0, 1)


def test_alerts_left_with_nobody_come_first_then_other_losses_then_gains():
    def routes(*children):
        return side(receivers=[*RECEIVERS, {"name": "null"}],
                    route={"receiver": "default", "routes": list(children)})

    def to(name, receiver, **more):
        return {"receiver": receiver, "matchers": [f'alertname="{name}"'], **more}
    old = routes(to("Moved", "pager"), to("Gone", "pager"))
    new = routes(to("Moved", "slack"), to("Gone", "null"),
                 to("More", "default", **{"continue": True}), to("More", "slack"))
    result = _replay(old, new, *(({"alertname": name}, t, t) for t, name in enumerate(
        ["More", "More", "More", "Moved", "Moved", "Gone", "Same"])))
    assert [c.alertname for c in result.changes] == ["Gone", "Moved", "More"]
    assert (result.losing, result.gaining, result.unchanged) == (3, 3, 1)


# ── Notifications ────────────────────────────────────────────────────

MINUTE, HOUR = 60, 3600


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
    assert side.notifications(history) == {
        ("r", "slack"): 1, ("r", "pagerduty"): 2, ("r", "webhook"): 3}


def test_grafana_contact_points_are_counted_by_their_type():
    side = Side({"route": {"receiver": "r"}, "receivers": [
        {"name": "r", "grafana_managed_receiver_configs": [
            {"type": "slack"}, {"type": "email", "disableResolveMessage": True}]}]})
    history = History(0, DAY, 60, [Alert({"alertname": "A"}, 0, HOUR)])
    assert side.notifications(history) == {("r", "slack"): 2, ("r", "email"): 1}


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
    night = [{"name": "night", "time_intervals": [
        {"times": [{"start_time": "00:00", "end_time": "06:00"}]}]}]
    alerts = [("A", 0, 7 * HOUR), ("B", 0, HOUR)]  # from midnight, 1970-01-01
    assert sent({"mute_time_intervals": ["night"]}, *alerts, time_intervals=night)[0] == (
        6 * HOUR + 30, "A", "")
    assert sent({"active_time_intervals": ["night"]}, *alerts, time_intervals=night) == [
        (30, "A B", ""), (HOUR + 30, "A", "B"), (5 * HOUR + 5 * MINUTE + 30, "A", "")]


def test_skipping_quiet_flushes_changes_nothing(monkeypatch):
    rng = random.Random(3)
    cfg = {"route": {"receiver": "r", "group_by": ["alertname"], "routes": [
               {"matchers": ['team="x"'], "receiver": "s", "group_by": [], "continue": True,
                "repeat_interval": "50m", "mute_time_intervals": ["odd"]},
               {"matchers": ['team=~"x|y"'], "group_interval": "3m", "repeat_interval": "40m",
                "active_time_intervals": ["odd"]}]},
           "receivers": [{"name": "r", "webhook_configs": [{"url": "http://r"}]},
                         {"name": "s", "slack_configs": [{"channel": "#s"}],
                          "webhook_configs": [{"url": "http://s"}]}],
           "inhibit_rules": [{"source_matchers": ['alertname="A"'],
                              "target_matchers": ['team=~".+"'], "equal": ["team"]}],
           "time_intervals": [{"name": "odd", "time_intervals": [
               {"times": [{"start_time": "01:00", "end_time": "02:07"},
                          {"start_time": "05:03", "end_time": "07:00"}]}]}]}
    fired = []
    for name in "ABC":
        for team in ("x", "y", ""):
            at = 0
            while at < DAY:
                start = at + rng.randrange(1, 90) * MINUTE
                at = start + rng.randrange(1, 200) * MINUTE
                fired.append(Firing({"alertname": name, "team": team}, start, at))
    side = Side(cfg)
    quick = list(side.notifier.notifications(fired, DAY))
    assert len(quick) > 100
    assert {n.reason for n in quick} == {
        notifications.FIRST, notifications.NEW_ALERTS, notifications.SOME_RESOLVED,
        notifications.ALL_RESOLVED, notifications.REPEAT}
    monkeypatch.setattr(notifications, "ceil", lambda flushes: 1)  # visit every one
    assert list(side.notifier.notifications(fired, DAY)) == quick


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
    assert side.notifications(History(0, HOUR, 60, [Alert(alert, 0, HOUR)])) == {
        ("a", "webhook"): 1}
    assert side.notifications(History(0, HOUR, 60, [Alert(alert, 0, HOUR - 600)])) == {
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
    prometheus.fire("2026-12-20 03:00", alertname="NodeDown", team="db", severity="info")
    prometheus.fire("2026-12-20 03:05", alertname="Slow", team="db", severity="warning")
    code, doc = run_json(capsys, "--prometheus", prometheus.url, "--days", "7")
    assert code == 1
    assert doc["history"] == {"start": "2026-12-15T19:30:00Z", "end": "2026-12-22T19:30:00Z",
                              "step": 60, "first_alert": "2026-12-20T03:00:00Z"}
    assert [doc[k] for k in ("alerts", "losing", "gaining", "unchanged")] == [2, 1, 0, 1]
    missed = {"receiver": "db-slack", "reason": "inhibited", "inhibited_by": {
        "rule": "inhibit_rules[0]", "line": 16, "column": 5,
        "source": {"alertname": "NodeDown", "team": "db", "severity": "info"}}}
    assert doc["changes"] == [{
        "alertname": "Slow", "labels": {"team": "db", "severity": "warning"}, "count": 1,
        "lost": [missed], "gained": [], "undelivered": True,
        "example": {"labels": {"alertname": "Slow", "team": "db", "severity": "warning"},
                    "start": "2026-12-20T03:05:00Z", "end": "2026-12-20T03:15:00Z"},
        "old": {"receivers": ["db-slack"], "missed": []},
        "new": {"receivers": [], "missed": [missed]},
    }]
    # Slow is in the second one under both: at once, or when NodeDown has resolved
    assert doc["notifications"] == [
        {"receiver": "db-slack", "integration": "slack", "old": 2, "new": 2}]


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
    assert "    - db-slack  muted by weekends\n    nobody gets it when it fires\n" in out
    assert "    at 2026-12-19 03:05 UTC\n" in out
    files(old=muted, new=OLD)
    code, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert code == 0  # gaining a receiver is fine
    assert "Alerts that lose a receiver" not in out
    assert "    + db-slack  before: muted by weekends\n" in out
    files(new=OLD + "inhibit_rules:\n  - source_matchers: [alertname=\"Up\"]\n"
                    "    target_matchers: [alertname=\"Slow\"]\n", old=OLD)
    prometheus.fire("2026-12-21 03:00", alertname="Up", x="[red]")
    _, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert ("    - db-slack  inhibited by inhibit_rules[0] (new.yml:16:5) while alertname=Up, "
            "x=[red] fires\n") in out
    files(new=OLD.replace("receiver: db-slack\n", 'receiver: "null"\n') + "  - name: 'null'\n")
    _, out, _ = run(capsys, "old.yml", "new.yml", "--prometheus", prometheus.url)
    assert "    - db-slack\n    nobody gets it when it fires  null has no integration\n" in out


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


def test_local_time_zone_is_noted(prometheus, files, capsys):
    prometheus.fire("2026-12-20 03:05", alertname="A")
    files(old="route: {receiver: a, routes: [{mute_time_intervals: [x]}]}\n"
              "time_intervals: [{name: x, time_intervals: [{location: Local}]}]\n")
    _, _, err = run(capsys, "old.yml", "old.yml", "--prometheus", prometheus.url)
    assert "old.yml: location: Local is read as this machine's time zone" in err
