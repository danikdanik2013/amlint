"""Tests for `amlint preview`: the Go templates it runs and the Slack messages it shows.
Run: python3 -m pytest test_preview.py -v

tests/differential/test_slack.py compares both with a real Alertmanager."""

import json
import sys
from io import StringIO

import pytest

from amlint import target
from amlint.cli import main
from amlint.gorender import MAX_STEPS, CannotRun, Library, Text
from amlint.gotime import ZERO_TIME, Time, parse_rfc3339
from amlint.govalues import KV, Alert, Alerts, Data
from amlint.preview import PreviewError, fingerprint, read_alerts, spans
from amlint.templates import alertmanager

NOW = parse_rfc3339("2026-12-28T20:30:00Z")


def alert(status="firing", **labels) -> Alert:
    return Alert(status, KV(labels), KV(summary=f"{labels.get('instance', '')} is full"),
                 parse_rfc3339("2026-12-28T09:05:07.5Z"), Time(ZERO_TIME), "http://prom/graph")


def data() -> Data:
    return Data("db", "firing", Alerts([
        alert(alertname="DiskFull", instance="db-1", severity="critical"),
        alert(alertname="DiskFull", instance="db-2", severity="warning"),
        alert("resolved", alertname="DiskFull", instance="db-3", severity="warning")]),
        "first notification", KV(alertname="DiskFull"), KV(alertname="DiskFull", job="node"), KV(),
        KV(), "http://am:9093")


def render(text: str, **files) -> str:
    library = Library(alertmanager().funcs)
    for name, body in files.items():
        library.add(Text(f"{name}.tmpl", body), f"{name}.tmpl")
    result = library.run(Text("", text), data(), NOW)
    return f"{result.text}!{result.error}" if result.error else result.text


# ── Go templates ─────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("{{ .Status | toUpper }}: {{ .Alerts.Firing | len }}", "FIRING: 2"),
    ("{{ range $i, $a := .Alerts }}{{ if $i }}, {{ end }}{{ $a.Labels.instance }}{{ end }}",
     "db-1, db-2, db-3"),
    ('{{ .Status | }}{{ (print "a" | ) }}', "firinga"),
    ("a {{- if false }} x {{ else if true }} y {{- end }} z", "a y z"),
    ("{{ range .Alerts }}{{ if eq .Labels.severity `warning` }}{{ break }}{{ end }}1{{ end }}",
     "1"),
    ("{{ with .CommonLabels.nope }}{{ . }}{{ else }}none{{ end }}", "none"),
    ("{{ .CommonLabels.nope }}|{{ .GroupLabels }}|{{ .CommonLabels.SortedPairs.Values }}",
     "|alertname=DiskFull|[DiskFull node]"),
    ('{{ (index .Alerts 0).StartsAt.Format "Mon Jan _2 15:04 2006" }}', "Mon Dec 28 09:05 2026"),
    ('{{ (index .Alerts 0).StartsAt | tz "Europe/Kyiv" | date "15:04 MST" }}', "11:05 EET"),
    ("{{ since (index .Alerts 0).StartsAt }}", "11h24m52.5s"),
    ("{{ humanizeDuration 93784 }}", "1d 2h 3m 4s"),
    ('{{ reReplaceAll "db-([0-9]+)" "n$1" "db-12 db-7" }}', "n12 n7"),
    ('{{ printf "%-5s|%05.1f|%q|%v" "ab" 3.14159 "x\\ty" (list 1 nil) }}',
     'ab   |003.1|"x\\ty"|[1 <nil>]'),
    ('{{ dict "b" 1 "a" (list "<") | toJson }}', '{"a":["\\u003c"],"b":1}'),
    ('{{ "it\'s node_exporter" | title }}', "It's Node_exporter"),
    ('{{ template "__subject" . }}', "[FIRING:2] DiskFull (node)"),
])
def test_templates(text, expected):
    assert render(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("a{{ .Nope }}b", "a!can't evaluate field Nope in type *template.Data"),
    ("a{{ .Status.Foo }}b", "a!can't evaluate field Foo in type string"),
    ("a{{ index .Alerts 9 }}", "a!error calling index: index out of range: 9"),
    ('a{{ template "nope" . }}', 'a!template "nope" not defined'),
    ("a{{ if }}b{{ end }}", "!missing value for if"),
    ("{{ 08 }}", '!integer overflow: "08"'),
])
def test_templates_that_fail(text, expected):
    assert render(text) == expected


def test_template_files_replace_each_other_and_alertmanagers_own():
    first = '{{ define "t" }}first{{ end }}{{ define "__subject" }}mine{{ end }}'
    assert render('{{ template "t" . }}', a=first, b='{{ define "t" }}second{{ end }}') == "second"
    assert render('{{ template "t" . }}', a=first, b='{{ define "t" }} {{ end }}') == "first"
    assert render('{{ template "slack.default.title" . }}', a=first) == "mine"
    assert render('{{ template "a.tmpl" . }}', a="whole {{ .Status }}") == "whole firing"


def test_what_amlint_does_not_run():
    for text in ('{{ printf "%[1]d" 1 }}', "{{ . }}",
                 f"{{{{ range {MAX_STEPS + 1} }}}}x{{{{ end }}}}"):
        with pytest.raises(CannotRun):
            render(text)


def test_older_versions():
    assert render(r'{{ toJson "\xffz" }}') == '"\ufffdz"'
    with target.scope():
        target.use(target.Target((0, 34)))
        assert render(r'{{ toJson "\xffz" }}') == r'"\ufffdz"'
        target.use(target.Target((0, 31)))
        assert "can't evaluate field NotificationReason" in render("{{ .NotificationReason }}")
        assert "Join" in render('{{ .CommonLabels.Names.Join "," }}')
        target.use(target.Target((0, 25)))
        assert render("{{ .GroupLabels }}") == "map[alertname:DiskFull]"


# ── The command ──────────────────────────────────────────────────────

CONFIG = """\
templates: [templates/*.tmpl]
route:
  receiver: mail
  group_by: [alertname]
  routes:
    - matchers: [team="db"]
      receiver: db
receivers:
  - name: mail
    email_configs: [{to: a@example.com}]
  - name: db
    slack_configs:
      - channel: '#db-{{ .CommonLabels.severity }}'
        title: '{{ template "slack.title" . }}'
        text: '{{ range .Alerts }}{{ .Annotations.summary }};{{ end }}'
        send_resolved: true
      - channel: '#second'
"""
TEMPLATE = '{{ define "slack.title" }}{{ .Status }} {{ .CommonLabels.instance }}{{ end }}'


@pytest.fixture()
def cfg(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "slack.tmpl").write_text(TEMPLATE)
    path = tmp_path / "alertmanager.yml"
    path.write_text(CONFIG)
    return path


def preview(capsys, *argv, code=0):
    assert main(["preview", *map(str, argv), "--format", "json"]) == code
    return json.loads(capsys.readouterr().out)


def test_messages(cfg, capsys):
    doc = preview(capsys, cfg, "alertname=DiskFull", "team=db", "severity=critical",
                  "instance=db-1", "--annotation", "summary=Disk is 95% full",
                  "--external-url", "https://am.example/")
    first, second = doc["messages"]
    assert (first["receiver"], first["integration"]) == ("db", "slack_configs[0]")
    assert (first["line"], first["column"]) == (13, 9)
    assert first["routes"] == ["route", "route.routes[0]"]
    assert first["group_labels"] == {"alertname": "DiskFull"}
    assert first["payload"]["channel"] == "#db-critical"
    attachment = first["payload"]["attachments"][0]
    assert attachment["title"] == "firing db-1"
    assert attachment["title_link"] == "https://am.example/#/alerts?receiver=db"
    assert attachment["text"] == "Disk is 95% full;"
    assert attachment["color"] == "danger"
    assert attachment["mrkdwn_in"] == ["fallback", "pretext", "text"]
    assert second["payload"]["attachments"][0]["title"] == \
        "[FIRING:1] DiskFull (db-1 critical db)"
    assert first["failed"] is None and first["cannot_run"] == {} and doc["others"] == []


def test_a_byte_that_is_not_utf_8(cfg, capsys):
    cfg.write_text(CONFIG.replace("{{ .Annotations.summary }};", r'{{ "\xff" }}'))
    first = preview(capsys, cfg, "alertname=X", "team=db")["messages"][0]
    assert first["payload"]["attachments"][0]["text"] == "\ufffd"


def test_other_integrations_have_no_preview(cfg, capsys):
    doc = preview(capsys, cfg, "alertname=DiskFull")
    assert doc == {"messages": [], "others": [{"receiver": "mail",
                                               "integration": "email_configs[0]"}]}


def test_resolved_alerts_are_only_sent_with_send_resolved(cfg, capsys):
    first, second = preview(capsys, cfg, "alertname=X", "team=db", "--resolved")["messages"]
    assert first["payload"]["attachments"][0]["color"] == "good"
    assert second["sent"] is False and second["payload"] is None


def test_a_field_that_fails_empties_the_ones_after_it(cfg, capsys):
    cfg.write_text(CONFIG.replace("{{ .Annotations.summary }};", "a{{ .Nope }}"))
    first, second = preview(capsys, cfg, "alertname=X", "team=db", code=1)["messages"]
    assert first["failed"] == {"field": "text",
                               "error": "can't evaluate field Nope in type template.Alert"}
    assert first["payload"]["attachments"][0]["text"] == "a"
    assert "color" not in first["payload"]["attachments"][0]
    assert "channel" not in first["payload"] and "username" not in first["payload"]
    assert second["failed"] is None and second["payload"]["channel"] == "#second"


def test_what_is_empty(cfg, capsys):
    loop = "{{ range .Alerts }}"
    cfg.write_text(CONFIG.replace(loop, "{{ .GroupLabels.team }}" + loop))
    notes = preview(capsys, cfg, "alertname=X", "team=db")["messages"][0]["notes"]
    assert notes == [
        "annotations the alert doesn't have are empty: summary",
        "labels the alert doesn't have are empty: instance, severity",
        "empty in .GroupLabels, as the route doesn't group by it: team",
    ]
    cfg.write_text(CONFIG.replace(loop, "**x** [a](https://b) " + loop))
    notes = " ".join(preview(capsys, cfg, "alertname=X", "team=db")["messages"][0]["notes"])
    assert "it wants *bold*" in notes and "it wants <url|text>" in notes


def test_alerts_from_a_file(cfg, capsys, tmp_path):
    alerts = [{"labels": {"alertname": "DiskFull", "team": "db", "instance": name},
               "annotations": {"summary": name}, "startsAt": "2026-12-28T10:00:00.000Z",
               "endsAt": end, "status": {"state": "active"}}
              for name, end in (("b", "2999-01-01T00:00:00Z"), ("a", "2026-12-28T11:00:00Z"))]
    path = tmp_path / "alerts.json"
    path.write_text(json.dumps(alerts))
    first, second = preview(capsys, cfg, "--alerts", path)["messages"]
    assert first["payload"]["attachments"][0]["text"] == "a;b;"
    assert [a["status"] for a in first["alerts"]] == ["resolved", "firing"]
    assert [a["labels"]["instance"] for a in second["alerts"]] == ["b"]  # no send_resolved
    first, _ = preview(capsys, cfg, "instance=b", "--alerts", path)["messages"]
    assert first["payload"]["attachments"][0]["text"] == "b;"
    assert main(["preview", str(cfg), "instance=c", "--alerts", str(path)]) == 2
    assert "has instance=c" in capsys.readouterr().err


def test_templates_that_amlint_cannot_read(cfg, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", StringIO(CONFIG))
    doc = preview(capsys, "-", "alertname=X", "team=db", "instance=i")
    assert "templates/*.tmpl" in doc["messages"][0]["cannot_run"]["title"]
    monkeypatch.setattr(sys, "stdin", StringIO(CONFIG))
    doc = preview(capsys, "-", "alertname=X", "team=db", "instance=i",
                  "--templates", cfg.parent / "templates" / "*")
    assert doc["messages"][0]["payload"]["attachments"][0]["title"] == "firing i"


def test_a_broken_template_file(cfg, capsys):
    (cfg.parent / "templates" / "slack.tmpl").write_text('{{ define "slack.title" }}')
    assert main(["preview", str(cfg), "alertname=X", "team=db"]) == 2
    assert "Alertmanager refuses to load this config" in capsys.readouterr().err


@pytest.mark.parametrize("argv, message", [
    ([], "give the labels of an alert"),
    (["alertname=X", "--receiver", "dbb"], "no receiver 'dbb'"),
    (["alertname=X", "--templates", "nope/*"], "matches no file"),
    (["alertname"], "label=value"),
    (["alertname=X", "--annotation", "summary"], "isn't NAME=VALUE"),
    (["--alerts", "ALERTS"], "no list of alerts"),
])
def test_usage_errors(cfg, capsys, tmp_path, argv, message):
    (tmp_path / "x.json").write_text('{"a": 1}')
    argv = [str(tmp_path / "x.json") if a == "ALERTS" else a for a in argv]
    assert main(["preview", str(cfg), *argv]) == 2
    assert message in capsys.readouterr().err


def test_text_output(cfg, capsys):
    assert main(["preview", str(cfg), "alertname=DiskFull", "team=db", "severity=critical",
                 "--annotation", "summary=*Disk* <https://wiki/x|full> \x1b[31m"]) == 0
    out = capsys.readouterr().out
    assert "Alertmanager  in #db-critical" in out
    assert "┃ Disk full (https://wiki/x) \ufffd[31m;" in out
    assert "labels the alert doesn't have are empty: instance" in out


def test_receiver_that_the_alert_does_not_reach(cfg, capsys):
    assert main(["preview", str(cfg), "alertname=X", "--receiver", "db"]) == 0
    assert "doesn't reach receiver 'db'" in capsys.readouterr().out


def test_grafana_has_no_preview(capsys, tmp_path):
    path = tmp_path / "g.yaml"
    path.write_text("apiVersion: 1\npolicies:\n  - orgId: 1\n    receiver: a\n"
                    "contactPoints:\n  - orgId: 1\n    name: a\n    receivers: []\n")
    assert main(["preview", str(path), "alertname=X"]) == 2
    assert "Grafana" in capsys.readouterr().err


# ── The parts ────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("a *b* c", [("a ", ()), ("b", ("bold",)), (" c", ())]),
    ("a*b*c 2 * 3 * 4 **x**", [("a*b*c 2 * 3 * 4 **x**", ())]),
    ("_*x* y_", [("x", ("italic", "bold")), (" y", ("italic",))]),
    ("`*x*` ```\ny\n```", [("*x*", ("code",)), (" ", ()), ("y", ("pre",))]),
    ("&lt;b&gt; &amp;amp;", [("<b> &amp;", ())]),
    ("<!here> <@U1> <#C1|ops>", [("@here", ("mention",)), (" ", ()), ("@U1", ("mention",)),
                                 (" ", ()), ("#ops", ("mention",))]),
    ("<|runbook>", [("<|runbook>", ())]),
])
def test_spans(text, expected):
    assert [(s.text, s.style) for s in spans(text)] == expected


def test_links():
    assert [(s.text, s.url) for s in spans("*<https://a?b=1&amp;c|x>* https://d", False)] == [
        ("*", ""), ("x", "https://a?b=1&c"), ("* ", ""), ("https://d", "https://d")]


def test_read_alerts():
    webhook = {"status": "resolved", "alerts": [
        {"status": "resolved", "labels": {"a": "b"}, "endsAt": "2026-12-28T10:00:00Z"},
        {"status": "firing", "labels": {"a": "c"}, "endsAt": "0001-01-01T00:00:00Z"}]}
    first, second = read_alerts(json.dumps(webhook))
    assert first.ends_at and not second.ends_at
    for text in ("[{}]", '[{"labels": {"a": 1}}]', "nope",
                 '[{"labels": {"a": "b"}, "startsAt": "x"}]'):
        with pytest.raises(PreviewError):
            read_alerts(text)


def test_fingerprint():
    assert fingerprint({}) == "cbf29ce484222325"  # FNV's offset basis
    assert fingerprint({"a": "1", "b": "2"}) == fingerprint({"b": "2", "a": "1"})
