---
name: lint-alertmanager
description: Lint, review and debug Prometheus Alertmanager configs with the amlint CLI. Use when the user asks to lint, check, validate or review an alertmanager.yml (or an Alertmanager config inside a Kubernetes Secret, Helm values, a Mimir/Cortex tenant config, AlertmanagerConfig resources or Grafana Alerting files); asks where an alert will be routed, which receiver gets it, or whether it will be inhibited; asks why nobody was paged for an alert; wants routing unit tests, or to see how a config change affects routing or the alerts that really fired; wants to see the Slack message an alert sends; or asks what an amlint finding means.
allowed-tools: Bash(amlint *) Bash(command -v amlint)
---

# Lint Alertmanager configs with amlint

amlint finds Alertmanager configs that are valid but behave wrong. Examples: alerts that
reach no receiver, routes that can never match, inhibit rules that mute too much,
contradictory timings. It also simulates routing and inhibition the way Alertmanager does,
replays alerts that really fired through a new config, and renders Slack messages.

## 1. Make sure amlint is installed

Run `command -v amlint`. If it's missing, tell the user and suggest one of these, then
stop and wait:

- `pip install amlint` (Python 3.9+)
- `pipx install amlint` or `uvx amlint ...` (no global install)
- `docker run --rm -v "$PWD":/cfg ghcr.io/danikdanik2013/amlint check /cfg/alertmanager.yml`

`why`, `replay`, `preview`, `route --at` and the address of a running Alertmanager need amlint
0.9. If `amlint --version` is older, say so and suggest an upgrade.

## 2. Find the config

Look for `alertmanager.yml` or `alertmanager.yaml`, or files containing `route:` and
`receivers:`. amlint also reads these directly and detects them from the content:

- Kubernetes Secrets or ConfigMaps with `alertmanager.yaml`
- Helm values of kube-prometheus-stack, and of the `prometheus` and `alertmanager` charts
- Mimir/Cortex configs with `alertmanager_config`
- `AlertmanagerConfig` resources (pipe a rendered set in with
  `kubectl kustomize dir/ | amlint check -`)
- Grafana Alerting provisioning files and exports

The address of a running Alertmanager, such as `http://alertmanager:9093`, works in place of a
file: amlint then reads the config it has loaded. It only reads. Use an address the user gave
you or confirmed. For a login, use `--http-config FILE`, so that no password or token ends up
in the command line.

## 3. Lint and explain

```bash
amlint check <file> --format json     # list of {file, line, column, level, code, message, where}
amlint explain <code>                 # why it matters and how to fix it, with examples
```

- Exit code 1 means at least one `error`. `--strict` also fails on `warn`.
- Report findings grouped by level, with `file:line`. For each one, say in one sentence what
  goes wrong in production (for example "critical alerts never reach the pager"), not just
  the code.
- When proposing a fix, use `amlint explain <code>`. After editing, re-run
  `amlint check` and confirm the finding is gone and nothing new appeared.
- If the user has Prometheus alerting rules, add `--rules 'path/to/rules/*.yml'`. This also
  catches routes on alert names that no rule produces.
- If they run an older Alertmanager, add `--alertmanager-version 0.32` (their version). Without
  it, amlint checks for the newest one it knows.

## 4. Answer routing questions with the simulator, not by reading YAML

```bash
amlint route <file> team=db severity=critical                 # receivers, path, group_by, timings
amlint route <file> alertname=DiskFull --firing alertname=NodeDown   # is it inhibited, and by which rule
amlint route <file> severity=critical --at 'sunday 03:00'      # who is notified then (UTC)
amlint tree <file>                                             # the whole route tree, findings inline
```

Routing has subtle rules: first match wins among siblings unless `continue: true`, settings
are inherited, and regexes are fully anchored. Always run `amlint route` instead of
reasoning about it by hand, and quote its output.

**"Why wasn't I paged?"** For an alert that fires now, ask the running Alertmanager:

```bash
amlint why http://alertmanager:9093 alertname=DiskFull                       # silence, inhibition, time interval
amlint why http://alertmanager:9093 alertname=DiskFull --receiver db-pager   # why it doesn't go there
```

Exit code 1 means no such alert fires. The problem is then before Alertmanager: the rule, or
Prometheus not sending the alert.

## 5. Changes and tests

- **Reviewing a change:** `amlint diff <old> <new>` lists new and fixed findings and every
  label set that now reaches different receivers. To get the old version from git, run
  `git show HEAD:path/alertmanager.yml > /tmp/old.yml`. `--format markdown` gives a
  PR-comment-sized report, and `--fail-on-lost` exits 1 if an alert loses a receiver.
- **On the alerts that really fired:** `amlint replay <old> <new> --prometheus
  http://prometheus:9090 --days 30` lists the ones that would lose a receiver or come later,
  and counts the notifications each receiver gets under both configs. It exits 1 if an alert
  loses a receiver. `--export alerts.json` saves the history for `--history alerts.json`; that
  file has label values from production, so don't commit it without asking.
- **Drift:** `amlint diff http://alertmanager:9093 <file>` compares what runs with the file.
- **Locking routing in:** offer a `tests.yml` for `amlint test <file> tests.yml`:

  ```yaml
  - name: critical db alerts page the db on-call
    labels: {team: db, severity: critical}
    expect: [db-pager]
  - name: disk alerts are muted while their node is down
    labels: {alertname: DiskFull, instance: db-1}
    firing: [{alertname: NodeDown, instance: db-1}]
    inhibited: true
  - name: only the pager is notified at night
    labels: {team: db, severity: critical}
    time: 2026-12-27 03:00    # a Sunday, in UTC; needs a date
    expect: [db-pager]
  ```

  `--coverage` lists routes that no test reaches, and `--fail-under 90` fails below 90%
  route coverage.
- **Team rules**, such as "every critical alert reaches PagerDuty", go under `policies:` in
  `.amlint.yml`: https://danikdanik2013.github.io/amlint/usage/#policies
- **CI:** suggest the GitHub Action (`uses: danikdanik2013/amlint@v0.9.0`, with
  `config-path:` and `strict: true`) or `amlint check <file> --strict --format github`. For
  GitLab: `amlint check --format gitlab` and `amlint test --format junit`.

## 6. See the Slack message before it is sent

```bash
amlint preview <file> alertname=DiskFull severity=critical --annotation 'summary=Disk is 95% full'
```

It routes the alert, runs the templates and draws the message. Nothing is sent. Use it after
you change a template or a field of `slack_configs`. Exit code 1 means a template fails: it
names the field, and shows what Slack would still get. `--alerts FILE` takes real alerts from
`amtool alert query -o json`.

## Limits

- amlint never contacts receivers. `preview` shows Slack messages only, not email, PagerDuty
  or other integrations.
- With `--rules`, it only knows alerts' static rule labels, not labels added at runtime.
- Docs: https://danikdanik2013.github.io/amlint/ (all checks:
  https://danikdanik2013.github.io/amlint/checks/).
