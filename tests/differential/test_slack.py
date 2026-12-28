"""`amlint preview` against the real thing: every template expression against `amtool template
render`, and whole messages against what a running Alertmanager posts to a fake Slack."""

import datetime
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from harness import Alertmanager, Webhooks, amlint_config, binary_version, write_config

from amlint import target
from amlint.gorender import CannotRun, Library, Text
from amlint.gotime import Time, parse_rfc3339
from amlint.govalues import KV, Alert, Alerts, Data, to_bytes
from amlint.preview import Firing, Templates, preview
from amlint.routing import Router
from amlint.templates import alertmanager, template_sources

PAYLOAD = {
    "receiver": "slack\\-db", "status": "firing", "notification_reason": "first notification",
    "alerts": [
        {"status": "firing", "fingerprint": "00f1a2b3c4d5e6f7",
         "labels": {"alertname": "DiskFull", "instance": "db-1:9100", "job": "node",
                    "severity": "critical", "team": "db"},
         "annotations": {"summary": 'Disk <90%> is "full" & hot',
                         "description": "line one\nline two — Привіт"},
         "startsAt": "2026-12-28T09:05:07.123456789Z", "endsAt": "0001-01-01T00:00:00Z",
         "generatorURL": "http://prom:9090/graph?g0.expr=up&x=1"},
        {"status": "firing", "fingerprint": "1",
         "labels": {"alertname": "DiskFull", "instance": "db-2:9100", "job": "node",
                    "severity": "warning", "team": "db"},
         "annotations": {"summary": "it's 5 o'clock", "runbook_url": "https://wiki/x_y?a=b c"},
         "startsAt": "2026-07-01T23:59:59.5+03:00", "endsAt": "0001-01-01T00:00:00Z",
         "generatorURL": ""},
        {"status": "resolved", "fingerprint": "2",
         "labels": {"alertname": "DiskFull", "instance": "db-3:9100", "job": "node",
                    "severity": "warning", "team": "db"},
         "annotations": {}, "startsAt": "2025-02-28T00:00:00Z",
         "endsAt": "2025-03-01T12:30:00Z", "generatorURL": ""}],
    "groupLabels": {"alertname": "DiskFull", "team": "db"},
    "commonLabels": {"alertname": "DiskFull", "job": "node", "team": "db"},
    "commonAnnotations": {}, "routeLabels": {"owner": "me"}, "externalURL": "http://am:9093",
}
FILE = """{{ define "slack.t" }}[{{ .Status | toUpper }}{{ if eq .Status "firing" -}}
:{{ .Alerts.Firing | len }}{{ end }}] {{ .CommonLabels.alertname }}{{ end }}
{{- define "each" }}{{ range $i, $a := . }}{{ if $i }}, {{ end }}{{ $a.Labels.instance }}
{{- end }}{{ end -}}
{{ define "empty" }}  {{ end }}{{ define "empty" }}full{{ end }}
file text {{ .Status }}
"""

# ── the expressions ──────────────────────────────────────────────────
VALUES = [
    ".Alerts", ".Alerts.Firing", ".GroupLabels", ".GroupLabels.SortedPairs", ".GroupLabels.Names",
    "(index .Alerts 0)", "(index .Alerts 1).StartsAt", "(index .Alerts 0).EndsAt", '"text"', '""',
    "5", "-3", "0", "1.5", "0.0", "1e6", "123456789.0", "0.00001", "true", "false", "nil", "'a'",
    '(list 1 "a" 2.5 nil true)', "(list)", '(dict "b" 1 "a" "x")', '(stringSlice "a" "b c")',
    '(safeHtml "<b>")', '(index "héllo" 1)', "(index .Alerts 0).StartsAt.Month", ".Nope",
    "((index .Alerts 1).StartsAt.Sub (index .Alerts 0).StartsAt)", ".CommonLabels.nope",
    "(index .Alerts 0).StartsAt.Unix", "(index .GroupLabels.SortedPairs 0)", "(dict).a",
]
USES = [
    "{{ %s }}", "{{ if %s }}y{{ else }}n{{ end }}", "{{ len %s }}", "{{ print %s }}",
    "{{ toJson %s }}", "{{ %s | toUpper }}", "{{ html %s }}", '{{ urlquery %s "a" }}',
    "{{ not %s }}", '{{ join "-" %s }}', "{{ range %s }}[{{ . }}]{{ else }}none{{ end }}",
    "{{ range $k, $v := %s }}[{{ $k }}={{ $v }}]{{ end }}", '{{ eq %s "text" }}', "{{ eq %s 5 }}",
    "{{ eq %s nil }}", "{{ lt %s 2 }}", "{{ index %s 0 }}", '{{ index %s "alertname" }}',
    "{{ slice %s 1 }}", "{{ slice %s 0 1 }}", '{{ and %s "x" }}', '{{ or %s "x" }}',
    "{{ humanizeDuration %s }}", "{{ with %s }}{{ . }}{{ else }}no{{ end }}",
]
VERBS = ["%v", "%s", "%d", "%q", "%t", "%f", "%.2f", "%g", "%x", "%5v|", "%-5v|", "%05v", "%+v",
         "%T", "%c", "%e", "%8.3s|", "%U", "%6.2f|", "%+d", "%o", "% d", "%+q"]
LAYOUTS = ["2006-01-02 15:04:05 MST", "Mon Jan _2 3:04PM", "January 2, 2006", "02.01.06 03:04 pm",
           "2006-01-02T15:04:05.000Z07:00", ".999 .00 ,000 .9", "Monday __2 002 1/2",
           "-0700 -07 -07:00 Z0700 Z07 -07:00:00 Z070000", "Januar Mond Janx", "_2006 200601021504",
           "", "at 10 o'clock 7 8 9", "PM pm P p", "5 4 05.000000"]
ZONES = ["UTC", "Europe/Kyiv", "America/New_York", "Asia/Kathmandu", "", "Nope/Zone",
         "America/St_Johns"]
TIMES = ["(index .Alerts 0).StartsAt", "(index .Alerts 1).StartsAt", "(index .Alerts 0).EndsAt",
         "(index .Alerts 2).EndsAt"]
TIME_METHODS = ["Year", "Month", "Day", "Hour", "Minute", "Second", "Nanosecond", "Weekday",
                "YearDay", "Unix", "UnixMilli", "IsZero", "UTC", "String", "Local", "Foo",
                'Format "15"', "Add 7200000000000", "Add 1e9", 'Add "1"', "AddDate 0 1 -3",
                "AddDate 1 -14 40", "Unix 5", "After (index .Alerts 2).EndsAt",
                "Before (index .Alerts 2).EndsAt", "Sub (index .Alerts 2).EndsAt"]
STRINGS = ['"node_exporter down"', '"HELLO wORLD"', '"it\'s o\'clock"', '"foo.bar.baz"',
           '"a:b c;d,e/f-g"', '"10gb 5Mb"', '"привіт СВІТЕ"', '"ßtraße ǆ"', '"a..b x\'\'y"',
           '"  trim \\t\\n"', '"ΟΔΥΣΣΕΥΣ ΣΑΣ"', '"i.e. U.S.A"', '"“quoted” text’s"',
           '"emoji😀face"', '"\\xff\\u00a0z"', "(index .Alerts 0).Annotations.description"]
STRING_USES = [
    *(f"{{{{ {f} %s }}}}" for f in (
        "title", "toUpper", "toLower", "trimSpace", "len", "html", "js", "urlquery", "toJson",
        "base64encode", "base64decode", "urlUnescape", "safeUrl", "humanizeDuration")),
    '{{ $s := %s }}{{ printf "%%q|%%x|%%.3s|%%-12s|%%12s|%%X|%%+q|%% x" $s $s $s $s $s $s $s $s }}',
    "{{ slice %s 1 4 }}", '{{ %s | reReplaceAll "([a-z]+)" "<$1>" }}',
    '{{ %s | reReplaceAll "\\\\b" "|" }}', '{{ %s | reReplaceAll "x*" "-" }}',
    '{{ %s | reReplaceAll "(?i)(?P<w>[A-Z])(o)?" "$w${2}$$$1x${1}x" }}',
    '{{ match "^[a-z_ ]+$" %s }}']
SECONDS = ["0", "1", "59", "60", "3600", "90061", "0.5", "0.0001234", "1.23456", "59.999", "-5",
           "-90", "1e-9"]
FORMATS = ["%", "%%", "%z", "%d %d", "%5", "%-+5d|", "%05d", "%+05d", "%.3d", "%8.3d|", "%*d",
           "%-*d|", "%.*f", "%s %s", "%5t", "%c%c", "%5%"]
WHOLE = """\
{{ template "slack.default.title" . }}
{{ template "slack.default.fallback" . }}
{{ template "slack.default.color" . }}{{ template "slack.default.username" . }}
{{ template "slack.default.text" . }}{{ template "__description" . }}
{{ template "__text_alert_list" .Alerts }}
{{ template "__text_alert_list" .Alerts.Resolved }}
{{ template "pagerduty.default.description" . }}{{ template "pushover.default.url" . }}
{{ template "slack.t" . }}{{ template "each" .Alerts }}{{ template "empty" . }}
{{ template "file.tmpl" . }}
{{ template "nope" . }}
{{ define "__subject" }}mine {{ .Status }}{{ end }}{{ template "slack.default.title" . }}
{{ range .Alerts }}{{ if eq .Status "resolved" }}{{ break }}{{ end }}{{ .Labels.job }},{{ end }}
{{ range .Alerts }}{{ if eq .Labels.severity "warning" }}{{ continue }}{{ end }}x{{ end }}
{{ range 3 }}{{ . }}{{ end }}{{ range $i := 3 }}{{ $i }}{{ end }}{{ range 0 }}a{{ else }}b{{ end }}
{{ range $i, $x := 3 }}{{ $i }}{{ end }}
{{ $x := 1 }}{{ if true }}{{ $x = 2 }}{{ $y := 3 }}{{ end }}{{ $x }}
{{ $i := 0 }}{{ $a := 0 }}{{ range $i, $a = .Alerts }}{{ end }}{{ $i }}{{ $a.Status }}
{{ with $s := .Status }}{{ $s }}{{ else with .Receiver }}{{ . }}{{ end }}
{{ with "" }}a{{ else with .Receiver }}{{ . }}{{ end }}
{{ if false }}a{{ else if eq .Status "firing" "x" }}b{{ else }}c{{ end }}
{{ block "b1" .GroupLabels }}{{ .team }}{{ end }}
{{ define "q" }}{{ . }}{{ $ }}{{ end }}{{ template "q" .Status }}{{ template "q" }}
a {{- /* c */ -}} b {{- " x " -}} c
{{ "a\\tb" }}{{ `raw\\n` }}{{ 'a' }}{{ 0x1F }}{{ 010 }}{{ 0b11 }}{{ 1_000 }}{{ 1e3 }}{{ .5 }}
{{ .CommonLabels.Remove (stringSlice "job") }}{{ .CommonLabels.Remove .GroupLabels.Names }}
{{ .CommonLabels.SortedPairs.Names.Join ", " }}{{ (.GroupLabels.SortedPairs).Values }}
{{ len .Alerts.Firing | printf "%d firing" }}
{{ .GroupLabels.Names.Foo }}
{{ index .Alerts 9 }}
{{ index .Alerts 3 }}
{{ index .Alerts -1 }}
{{ slice .Alerts 0 9 }}
{{ len (slice .Alerts 1) }}{{ len (slice .Alerts 0 2) }}{{ len (slice .Alerts.Firing 0 1) }}
{{ .Status "a" }}
{{ .GroupLabels.team "a" }}
{{ .Status.Foo }}
{{ $.Status }}{{ print "a" 1 2 "b" 3 }}{{ print 1 2 "a" "b" 3.5 4 nil nil }}{{ println 1 "a" }}
{{ and 1 0 "x" }}{{ or 0 "" "z" }}{{ and "" .Nope }}{{ "x" | and 1 }}{{ "x" | or "y" }}
{{ eq 1 1.0 }}
{{ eq "a" "b" "a" }}{{ ne "a" "b" }}{{ le 1 1 }}{{ ge 1 2 }}{{ gt "b" "a" }}
{{ eq 1 }}
{{ lt true false }}
{{ eq .Alerts .Alerts }}
{{ toJson (dict "z" (list 1 2.50 1e21 1e-7 "<&>\\u2028\\x01\\t") "a" nil "k" .GroupLabels) }}
{{ (dict "a" 1).a }}{{ (dict "a" 1).b }}
{{ (dict "a" 1).b.c }}
{{ dict 1 2 }}
{{ dict "a" }}
{{ append (list 1) 2 "x" }}{{ list | len }}{{ list 1 2 | toJson }}
{{ 5 | print "a" }}
{{ nil }}
{{ "a" "b" }}
{{ $x := nil }}
{{ 99999999999999999999 }}
{{ reReplaceAll "(" "" "a" }}
{{ stringSlice "a" 1 }}
{{ toUpper "a" "b" }}
{{ date "2006" "x" }}
{{ .Alerts.Labels }}
{{ range $k, $v := .CommonLabels }}{{ $k }}{{ $v }};{{ end }}
{{ range .CommonLabels.SortedPairs }}{{ .Name }}:{{ .Value }} {{ end }}
{{ .Status | }}{{ (print "a" | ) | len }}
{{ .NotificationReason }}{{ routeLabels "x" }}|
{{ template "slack.default.title" . }}{{- range .Alerts }}*{{ .Labels.alertname }}* {{ end }}
""".splitlines()


def _duration(seconds: str) -> str:
    return "{{ humanizeDuration %s }}{{ humanizeDuration \"%s\" }}" % (seconds, seconds)


CASES = [
    *(use % value for value in VALUES for use in USES
      if not ("range" in use and ("Unix" in value or "1e6" in value or "Sub" in value
                                  or "123456789" in value))),
    *('{{ printf "%s" %s }}' % (verb, value) for value in VALUES for verb in VERBS),
    *('{{ %s | tz "%s" | date "%s" }}' % (when, ZONES[(i + j) % len(ZONES)], layout)
      for i, when in enumerate(TIMES) for j, layout in enumerate(LAYOUTS)),
    *("{{ (%s.%s) }}" % (when, method) for when in TIMES for method in TIME_METHODS),
    *(use % text for text in STRINGS for use in STRING_USES),
    *map(_duration, SECONDS),
    *('{{ printf "%s" %s }}' % (form, args) for form in FORMATS
      for args in ("42", "7 3", '"s" 2.5', "")),
    *(line.replace("\\\\", "\\") for line in WHOLE),
]
# what amlint says it can't run, rather than guess
CANNOT = ("printing a time.Time with", "of a floating-point number")
# Go puts it in other words when the text is empty, or by the type a pointer points to
OTHER_WORDS = ("len nil", 'range ""', ':= ""', 'reReplaceAll "("')


def _data() -> Data:
    return Data(
        PAYLOAD["receiver"], PAYLOAD["status"], Alerts(
            Alert(a["status"], KV(a["labels"]), KV(a["annotations"]), parse_rfc3339(a["startsAt"]),
                  parse_rfc3339(a["endsAt"]), a["generatorURL"], a["fingerprint"])
            for a in PAYLOAD["alerts"]),
        PAYLOAD["notification_reason"], KV(PAYLOAD["groupLabels"]), KV(PAYLOAD["commonLabels"]),
        KV(PAYLOAD["commonAnnotations"]), KV(PAYLOAD["routeLabels"]), PAYLOAD["externalURL"])


def _aim(binary: str) -> None:
    version = target.parse_version(binary_version(binary).split()[-1].lstrip("v"))
    target.use(target.current()._replace(version=min(version, target.LATEST)))


def test_templates_render_as_amtool_renders_them(amtool, tmp_path):
    _aim(amtool.path)
    (tmp_path / "file.tmpl").write_text(FILE, encoding="utf-8")
    (tmp_path / "data.json").write_text(json.dumps(PAYLOAD), encoding="utf-8")
    command = [amtool.path, "template", "render", "--template.glob", str(tmp_path / "file.tmpl"),
               "--template.data", str(tmp_path / "data.json")]
    library = Library(alertmanager().funcs)
    library.add(Text("file.tmpl", FILE), "file.tmpl")
    data, now = _data(), Time(int(time.time()))

    def route_label(name: str) -> str:
        return data.route_labels.get(name, "")

    def real(text: str):
        return subprocess.run(command + [f"--template.text={text}"], capture_output=True,
                              timeout=60, env=dict(os.environ, TZ="UTC"))

    wrong = []
    with ThreadPoolExecutor(8) as pool:
        for text, theirs in zip(CASES, pool.map(real, CASES)):
            said = theirs.stderr.decode("utf-8", "replace").strip()
            try:
                ours = library.run(Text("", text), data, now, route_label)
            except CannotRun as e:
                if not str(e).endswith(CANNOT) and not str(e).startswith(CANNOT):
                    wrong.append(f"{text}: amlint can't run {e}, amtool gives "
                                 f"{theirs.stdout or said}")
                continue
            if bool(ours.error) != bool(theirs.returncode):
                wrong.append(f"{text}: amlint {ours}, amtool {theirs.stdout or said}")
            elif ours.error:
                why = str(ours.error).replace("*template.Data", "template.Data")
                if why.strip() not in said and not any(form in text for form in OTHER_WORDS):
                    wrong.append(f"{text}: amlint says {why!r}, amtool {said!r}")
            elif to_bytes(ours.text) != theirs.stdout:
                wrong.append(f"{text}: amlint {to_bytes(ours.text)}, amtool {theirs.stdout}")
    assert not wrong, f"{len(wrong)} of {len(CASES)}:\n" + "\n".join(wrong[:20])


# ── whole messages ───────────────────────────────────────────────────

LONG = "{{ range .Alerts }}{{ range $.Alerts }}" + "ї" * 200 + "{{ end }}{{ end }}"
SLACK = {
    "defaults": {},
    "resolved": {"send_resolved": True},
    "channel": {"channel": "#{{ .CommonLabels.team }}", "username": "", "icon_emoji": ":fire:",
                "link_names": True, "mrkdwn_in": ["text", "fields"]},
    "empty": {"title": "", "text": None, "fallback": "x", "color": "#439FE0"},
    "file": {"title": '{{ template "slack.t" . }}', "footer": '{{ template "each" .Alerts }}'},
    "fields": {"short_fields": True, "fields": [
        {"title": "Severity", "value": "{{ .CommonLabels.severity }}"},
        {"title": "{{ .Status }}", "value": "{{ len .Alerts }}", "short": False}]},
    "actions": {"actions": [
        {"type": "button", "text": "Open {{ .Receiver }}", "url": "{{ .ExternalURL }}",
         "name": "gone", "style": "danger"},
        {"type": "button", "text": "Ack", "name": "ack", "value": "{{ .Status }}",
         "confirm": {"text": "Sure, {{ .CommonLabels.job }}?", "ok_text": "Yes"}}]},
    "fails": {"pretext": "before {{ .Status }}", "text": "a{{ .CommonLabels.team }}b{{ .Nope }}c",
              "channel": "#gone", "send_resolved": True},
    "undefined": {"title": 'x{{ template "not.there" . }}'},
    "syntax": {"title": "{{ if }}", "channel": "#gone"},
    "username": {"channel": "#{{ .Status }}", "username": "{{ .Nope }}"},
    "long": {"title": LONG},
    "alerts": {"send_resolved": True, "text": (
        "{{ range .Alerts }}{{ .Fingerprint }} {{ .Status }} {{ .StartsAt }} {{ .EndsAt }} "
        "{{ .Labels }} {{ .Annotations }} {{ .GeneratorURL }}\n{{ end }}{{ .GroupLabels }}"
        " {{ .CommonLabels }} {{ .CommonAnnotations }}")},
    "bytes": {"title": r'x{{ "\xff" }}y', "text": r'{{ toJson "\xff" }}{{ "\xd0" }}'},
    "json": {"text": '{{ .Alerts | toJson }}{{ .NotificationReason }}', "send_resolved": True},
}


@pytest.mark.parametrize("group_by", [["alertname", "team"], ["..."]])
def test_messages_are_what_alertmanager_posts(alertmanager_binary, workdir, group_by):
    _aim(alertmanager_binary)
    with open(os.path.join(workdir, "file.tmpl"), "w", encoding="utf-8") as f:
        f.write(FILE)
    # with an older one, a group doesn't wait for its other alerts
    started = _after(0)
    alerts = [
        {"labels": {"alertname": "DiskFull", "team": "db", "job": "node", **labels},
         "annotations": {"summary": f'<{i}> & "full"', "same": "yes"},
         "startsAt": _zulu(started + datetime.timedelta(microseconds=i)),
         "generatorURL": f"http://prom:9090/graph?g0.expr={i}&x=1"}
        for i, labels in enumerate(({"instance": "b", "severity": "critical"},
                                    {"instance": "a", "severity": "critical", "x": "1"},
                                    {"severity": "critical", "zone": "z"}))]
    with Webhooks(0) as slack:
        cfg = {
            "templates": ["*.tmpl"],
            "route": {"receiver": "none", "group_by": group_by, "group_wait": "1s",
                      "group_interval": "1s", "repeat_interval": "1h",
                      "routes": [{"receiver": name, "continue": True} for name in SLACK]},
            "receivers": [{"name": "none"}] + [
                {"name": name, "slack_configs": [{"api_url": f"{slack.url}/{name}", **entry}]}
                for name, entry in SLACK.items()]}
        path = write_config(cfg, workdir)
        with Alertmanager(alertmanager_binary, path, "--web.external-url=http://am.example/x/",
                          "--web.route-prefix=/") as am:
            groups = 1 if group_by != ["..."] else len(alerts)
            sends = sum(e.get("send_resolved") is True for e in SLACK.values())
            am.post(alerts)
            _wait(slack, len(SLACK) * groups)
            first = _by_receiver(slack)
            ended = _zulu(_after(0.5))  # all of them at the same moment
            alerts = [dict(a, endsAt=ended) for a in alerts]
            am.post(alerts)
            _wait(slack, sends * groups)
            second = _by_receiver(slack)

    loaded = amlint_config(path)
    templates = Templates(template_sources(loaded, workdir, None))
    for posted, ends in ((first, None), (second, parse_rfc3339(ended))):
        shown = preview(loaded, Router(loaded["route"]), [
            Firing(a["labels"], a["annotations"], parse_rfc3339(a["startsAt"]), ends,
                   a["generatorURL"]) for a in alerts], templates,
            external_url="http://am.example/x/")
        for name in SLACK:
            ours = [m.payload for m in shown.messages if m.receiver == name and m.payload]
            assert sorted(ours, key=json.dumps) == sorted(posted.get(name, []), key=json.dumps), (
                f"{name} {'resolved' if ends else 'firing'}")


def _after(seconds: float) -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)


def _zulu(when: datetime.datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _wait(slack: Webhooks, count: int) -> None:
    deadline = time.monotonic() + 20
    while len(slack.received) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)  # for one too many
    assert len(slack.received) == count, [path for _, path, _ in slack.received]


def _by_receiver(slack: Webhooks) -> dict:
    out: dict = {}
    for _, path, payload in slack.received:
        out.setdefault(path.strip("/"), []).append(payload)
    slack.received.clear()
    return out
