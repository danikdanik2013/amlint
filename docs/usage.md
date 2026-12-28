# Usage

amlint finds mistakes in an Alertmanager config before they cost you a missed page. It also
shows where a given alert ends up, runs routing tests in CI, and shows how a change reroutes
alerts.

## In 60 seconds

```bash
amlint check alertmanager.yml                                # find mistakes
amlint route alertmanager.yml team=infra severity=critical   # where does this alert go?
amlint test alertmanager.yml routing-tests.yml               # run your routing tests
amlint diff main.yml alertmanager.yml                        # what does this change break or reroute?
amlint replay main.yml alertmanager.yml --prometheus http://prometheus:9090   # and for the alerts that really fired?
amlint diff http://alertmanager:9093 alertmanager.yml        # is this what Alertmanager runs?
amlint why http://alertmanager:9093 alertname=DiskFull       # this alert fires, so why no page?
amlint preview alertmanager.yml alertname=DiskFull           # what does its Slack message look like?
```

| Command | Use it to |
|---------|-----------|
| [`check`](#check) | find mistakes in one or more configs |
| [`tree`](#tree) | print the routing tree with problems marked on it |
| [`route`](#route) | see where an alert with given labels goes |
| [`test`](#test) | run routing unit tests from a file |
| [`diff`](#diff) | compare two configs: new and fixed findings, and alerts that now go elsewhere |
| [`replay`](#replay) | see which alerts that really fired would reach other receivers under a new config |
| [`why`](#why) | see what keeps an alert that fires now from its receivers |
| [`preview`](#preview) | see the Slack message an alert sends, before it is sent |
| [`fix`](#fix) | rewrite deprecated syntax (`match:`, `source_match:`, ...) in place |
| [`list`](#list), [`explain`](#explain) | see every check, or read about one |
| [`init`](#init) | print a minimal valid config to start from |
| [`lsp`](#lsp) | show findings in your editor as you type |
| `amlint --version` | print the installed version |

## Find mistakes in a config { #check }

`check` reviews the whole config: routes (the tree of label conditions, called matchers, that
decides where each alert goes), receivers (named notification targets, such as a Slack
channel), inhibit rules (rules that mute some alerts while a related alert fires), timings
and integration settings.

```bash
amlint check alertmanager.yml
amlint check prod.yml staging.yml        # several files
cat alertmanager.yml | amlint check -    # stdin
amlint check http://alertmanager:9093    # what a running Alertmanager has loaded
```

```
  ✖  ERROR  [undefined-receiver]  ·  alertmanager.yml:6:7  ·  route.routes[1]
     Route references receiver 'db-pager' which is not defined in receivers. Alertmanager refuses to load this config.

  ℹ  INFO   [global-resolve-timeout-missing]  ·  alertmanager.yml:1:1  ·  global
     global.resolve_timeout is not set, so Alertmanager uses 5m. It only applies to alerts sent without an end time; Prometheus always sets one.

────────────────────────────────────────
  ✖ 1 error  ·  ℹ 1 info
```

Each finding shows:

- its level: `ERROR`, `WARN` or `INFO`. By default only `ERROR` fails the run.
- the check code. `amlint explain <code>` tells you why it matters and how to fix it.
- `file:line:col`, which most terminals and editors turn into a link.
- the config path: `route.routes[1]` is the second child of the top-level route.

**Options**

| Flag | What it does |
|------|--------------|
| `--strict` | Exit `1` on WARN findings too, not only ERROR |
| `--exit-zero` | Always exit `0` when the config could be read, whatever amlint finds. For report-only CI runs |
| `--ignore CODE` | Skip these checks. Comma-separate the codes or repeat the flag |
| `--only CODE` | Report only these checks. Comma-separate the codes or repeat the flag |
| `--format FORMAT` | `text` (default), `json`, `sarif` ([Code Scanning](#sarif-github-code-scanning)), `github` ([PR annotations](#github-annotations)) or `gitlab` ([Code Quality](#gitlab)) |
| `--rules GLOB` | Also check against your Prometheus alerting rules. Quote the glob; repeat the flag for more ([details](#checking-against-prometheus-rules)) |
| `--input-format FORMAT` | What the file is: `auto` (default, detected), `alertmanager`, `secret`, `helm`, `mimir` or `alertmanagerconfig` ([details](#kubernetes-helm-and-mimir)) |
| `--matcher-strategy STRATEGY` | `alertmanagerConfigMatcherStrategy` for `AlertmanagerConfig` resources: `OnNamespace`, `OnNamespaceExceptForAlertmanagerNamespace` or `None`. Default: the one on the Alertmanager resource in the input, else `OnNamespace` |
| `--alertmanager-version VERSION` | Check for this Alertmanager, such as `0.32` ([details](#alertmanager-version)) |
| `--matcher-mode MODE` | How your Alertmanager reads matchers: `fallback` (default), `classic` or `utf8-strict` ([details](#matcher-mode)) |

**Good to know**

- The line is where that part of the config starts: the `- ` entry of a route, receiver or
  inhibit rule, or a key such as `global:`. If the part is missing (no `global:` block), the
  finding points at the nearest part that exists. JSON and SARIF carry the same line and
  column.
- With several files, text output has one section per file.
- A misspelled code in `--ignore`, `--only` or a [config file](#project-config) prints a
  warning with a "did you mean" suggestion instead of being silently ignored.

### Kubernetes, Helm, Mimir and Grafana

Besides a plain `alertmanager.yml`, amlint reads a Kubernetes Secret or ConfigMap holding
`alertmanager.yaml`, the values of a Helm chart, a Mimir or Cortex tenant config,
prometheus-operator `AlertmanagerConfig` resources, which it merges the way the operator
does, and Grafana Alerting's provisioning files and exports. It detects the format; `--input-format` overrides that. Findings point at the line in
the file you passed. `diff`, `tree`, `route` and `test` take `--input-format` and
`--matcher-strategy` too. See [Kubernetes, Grafana & Mimir](kubernetes.md).

### Get JSON output { #json-output }

```bash
amlint check alertmanager.yml --format json
```

The output is a list with one object per finding:

```json
{
  "file": "alertmanager.yml",
  "line": 6,
  "column": 7,
  "level": "error",
  "code": "undefined-receiver",
  "message": "Route references receiver 'db-pager' which is not defined in receivers. Alertmanager refuses to load this config.",
  "where": "route.routes[1]"
}
```

`level` is `error`, `warn` or `info`. `file` is `-` for stdin.

### Set defaults for a repo { #project-config }

amlint reads settings from `.amlint.yml` (or `.amlint.yaml`) in the directory you run it
from. If there is none, it reads `[tool.amlint]` from `pyproject.toml` in that directory.

=== ".amlint.yml"
    ```yaml
    ignore:
      - empty-receiver
      - unused-receiver
    strict: true
    severity:
      empty-receiver: info      # downgrade warn → info
      unused-receiver: error    # upgrade info → error
    rules:
      - rules/*.yml             # Prometheus alerting rules, like --rules
    alertmanager_version: "0.32"
    ```

=== "pyproject.toml"
    ```toml
    [tool.amlint]
    ignore = ["empty-receiver", "unused-receiver"]
    strict = true
    rules = ["rules/*.yml"]
    alertmanager_version = "0.32"

    [tool.amlint.severity]
    empty-receiver = "info"
    unused-receiver = "error"
    ```

| Key | What it does | Used by |
|-----|--------------|---------|
| `ignore` | Checks to skip, added to any `--ignore` codes | `check`, `diff`, `tree`, `lsp` |
| `strict` | Same as `--strict` | `check` |
| `severity` | Sets a check's level to `error`, `warn` or `info` | `check`, `diff`, `tree`, `lsp` |
| `rules` | Globs of [Prometheus rule files](#checking-against-prometheus-rules), relative to the config file's directory. Added to any `--rules` | `check`, `lsp` |
| `tests` | Maps config files to their [`amlint test`](#test) files (a glob or a list of globs), relative to the config file's directory | `test`, `lsp` |
| `policies` | [Your team's own rules](#policies) for every config | `check`, `diff`, `tree`, `lsp` |
| `alertmanager_version` | [The Alertmanager you run](#alertmanager-version) | every command that reads a config |
| `matcher_mode` | [How it reads matchers](#matcher-mode) | every command that reads a config |

**Good to know:** amlint doesn't look in parent directories or next to the config file. Only
the first file found is read, so `pyproject.toml` is ignored when `.amlint.yml` exists.

### Check for the Alertmanager you run { #alertmanager-version }

amlint checks a config for Alertmanager 0.35. If yours is older, it can refuse a config that amlint
finds nothing wrong with. Tell amlint the version:

```bash
amlint check alertmanager.yml --alertmanager-version 0.28
```

```
  ✖  ERROR  [unknown-key]  ·  alertmanager.yml:6:9  ·  receivers[team].pushover_configs[0].monospace
     'monospace' came with Alertmanager 0.29, and this config is for 0.28. Alertmanager will refuse to load this config.
```

Better, put it in `.amlint.yml`, so that everybody and the editor check for the same one:

```yaml
alertmanager_version: "0.28"   # in quotes: YAML reads 0.30 as 0.3
```

The version decides which of these amlint accepts:

- keys, such as `mattermost_configs`, which came with 0.30
- template functions, template data and Alertmanager's own templates, such as `now`, which came with
  0.33
- weekday ranges that wrap around the end of the week, from 0.35 on, and month numbers outside 1 to
  12, before 0.35
- quoted label names in `matchers:`, from 0.27 on

**Good to know**

- amlint knows Alertmanager 0.24 to 0.35. The patch version makes no difference.
- For the address of [a running Alertmanager](#running), amlint asks it for its version. In `diff` and
  `replay` the file on the other side is checked for that version too.
- Who gets an alert is simulated the same way for every version. The one difference is
  [inhibition before 0.34.1](fidelity.md#known-differences).
- Both settings are for Alertmanager itself. Grafana's files have rules of their own.

#### Matcher modes { #matcher-mode }

Alertmanager has two matcher parsers. By default it uses the classic one and falls back to the newer
UTF-8 one. If you start it with `--enable-feature=utf8-strict-mode` or `classic-mode`, it uses only
one of them, so some matchers mean something else or stop the config from loading. Tell amlint:

```bash
amlint check alertmanager.yml --matcher-mode utf8-strict
```

This also shows what to change before you turn strict mode on:

```
  ✖  ERROR  [bad-matcher]  ·  alertmanager.yml:5:7  ·  route.routes[0]
     matchers entry 'mount=~"/data\.old"' is not a matcher Alertmanager can parse in UTF-8 strict mode, so it will reject this config. Write mount=~"/data\\.old".

  ⚠  WARN   [bad-matcher]  ·  alertmanager.yml:6:7  ·  route.routes[1]
     matchers entry 'host=~"\bdb"' has escapes that UTF-8 strict mode reads like a Go string, so it matches something else than by default. Write host=~"\\bdb" to keep what it matches by default.
```

What amlint suggests to write works in every mode, so you can change the config first and the mode
later. In `.amlint.yml` the setting is `matcher_mode: utf8-strict`.

### Write your team's own rules { #policies }

Some mistakes are only mistakes for your team: a critical alert that pages nobody, or a
reminder that comes once a day. Write such rules under `policies:` in `.amlint.yml`:

```yaml title=".amlint.yml"
policies:
  - name: Critical alerts page somebody
    matchers: [severity="critical"]
    reach: {integration: pagerduty}

  - name: Staging never pages
    matchers: [env="staging"]
    never_reach: {integration: [pagerduty, opsgenie]}

  - name: Group by alert, remind twice a day
    group_by: [alertname]
    repeat_interval: {max: 12h}
```

amlint sends alerts through the routes, as [`amlint route`](#route) does. For each route that
breaks a rule, it shows an alert that proves it:

```text
  ✖  ERROR  [policy]  ·  alertmanager.yml:11:7  ·  route.routes[1]
     Policy 'Critical alerts page somebody': an alert with severity=critical, team=web reaches
only web-slack, which has no pagerduty integration.
```

Each policy has a `name`, and at least one thing to ask for:

| Key | What it asks for |
|-----|------------------|
| `matchers` | Which alerts the policy is about, written as in a route. Without it, all alerts |
| `reach` | At least one receiver of the alert has this `integration`, or is this `receiver` |
| `never_reach` | No receiver of the alert has this `integration`, or is this `receiver` |
| `group_by` | The alerts are grouped by at least these labels. `['...']` passes |
| `group_wait`, `group_interval`, `repeat_interval` | The time is at least `min` and at most `max`. Alertmanager's defaults count too |

`integration` is the name of a receiver's key without `_configs`: `pagerduty`, `slack`,
`webhook`. For Grafana, it is the type of the contact point. `integration` and `receiver` take
one name or a list, and any of them is enough.

- **To allow an exception,** put `# amlint: disable=policy` on the line amlint prints, or leave
  the alert out of the policy: `matchers: [severity="critical", alertname!="Watchdog"]`.
- **To start gently,** set `severity: {policy: warn}`. Warnings fail the build only with
  `--strict`.
- **A mistake in a policy stops amlint** with exit code `2`, so a typo can't switch a rule off.
- **Only routes count.** Inhibitions, silences and time intervals can still hold an alert back.
  Check those with [`amlint test`](#test).
- **On a big route tree** amlint tries 5000 combinations of the labels in your routes for each
  policy, picked so that they cover every route.

=== "pyproject.toml"
    ```toml
    [[tool.amlint.policies]]
    name = "Critical alerts page somebody"
    matchers = ['severity="critical"']
    reach = {integration = "pagerduty"}
    ```

### Silence one finding in the config { #inline-suppressions }

Turn a check off for one spot with a comment. The exception and its reason then live next to
the config, not in a global `ignore:` list:

```yaml
# amlint: disable-file=global-resolve-timeout-missing

route:
  receiver: default
  routes:
    - receiver: catch-all   # amlint: disable=unreachable-route
    - matchers: [team="infra"]
      receiver: infra

receivers:
  # amlint: disable=empty-receiver, unused-receiver
  # drops alerts on purpose
  - name: blackhole
```

| Comment | Where | Silences |
|---------|-------|----------|
| `# amlint: disable=code1,code2` | at the end of a line | those codes for findings on that line |
| `# amlint: disable=code1,code2` | on a line of its own | those codes for findings on the next line of YAML (other comment lines in between are fine) |
| `# amlint: disable-file=code1,code2` | in the comment block at the top of the file, before any YAML | those codes for the whole file |

**Good to know**

- A finding's line is the one shown in the output.
- An unknown code gets the same "did you mean" warning as `--ignore`. A `disable-file`
  comment further down the file is ignored, with a warning.
- Suppressions also apply to `diff`, `tree` and the [editor](#lsp), which can add the
  comment for you.

### Check routes against your Prometheus rules { #checking-against-prometheus-rules }

On its own, amlint only sees the Alertmanager config. Give it your alerting rules with
`--rules`, and it also checks that routes and inhibit rules match alerts that actually exist:

```bash
amlint check alertmanager.yml --rules 'rules/*.yml'
amlint check alertmanager.yml --rules 'rules/**/*.yml' --rules 'manifests/*-prometheusrule.yaml'
```

```
  ⚠  WARN   [route-unknown-alertname]  ·  alertmanager.yml:7:7  ·  route.routes[0]
     Route matches alertname 'HighCpuUsage', which no alerting rule in the rule files produces — did you mean 'HighCPUUsage'? Unless such alerts come from another source, this branch is dead.
```

`--rules` adds three checks:

| Code | Level | What it catches |
|------|-------|-----------------|
| [`route-unknown-alertname`](checks/rules.md#route-unknown-alertname) | warn | A route matches an `alertname` no rule produces (typo, renamed or removed rule), with a "did you mean" |
| [`inhibit-unknown-alertname`](checks/rules.md#inhibit-unknown-alertname) | warn | The same for an inhibit rule's source and target matchers |
| [`alert-hits-default-receiver`](checks/rules.md#alert-hits-default-receiver) | info | Based on their static labels, alerts match no child route and go to the root receiver (one finding per `severity=…` etc.) |

**Good to know**

- Put the globs under `rules:` in [`.amlint.yml`](#project-config) to use them on every
  `check` without the flag, and in the [editor](editors.md). `--rules` adds more.
- `--rules` reads Prometheus rule files (`groups:`) and prometheus-operator `PrometheusRule`
  manifests (`spec.groups:`). Recording rules are skipped. `**` matches subdirectories.
- Quote the glob. Unquoted, the shell expands it, and the extra files are either rejected as
  unknown arguments or linted as Alertmanager configs, depending on where `--rules` sits.
  amlint warns when a config looks like a rule file.
- A glob that matches no files, a directory instead of a glob, or a rule file that doesn't
  parse exits `2`. If the files hold no alerting rules, amlint warns and skips the three
  checks.
- amlint only knows `alertname` and the rule's `labels:`. Real alerts also get labels from
  their PromQL series and Prometheus' `external_labels`, so a templated label value counts as
  unknown, and a result that depends on an unknown label is skipped rather than guessed. See
  [Prometheus rules checks](checks/rules.md).

## See the routing tree { #tree }

`tree` prints the route tree with problems marked inline, so you can see how alerts flow
without reading the YAML:

```bash
amlint tree alertmanager.yml
cat alertmanager.yml | amlint tree -   # stdin
```

```
   (root)  →  default
├──    {team="infra"}  →  infra-slack  [continue]
├── ⚠  (catch-all)  →  catch-all  (unreachable-route)
└── ✖  {severity="critical"}  →  pager-team  (undefined-receiver)

  2 routing issues flagged above — run 'amlint check alertmanager.yml' for full details.

  2 more issues outside routing (receivers, global, timing) — run 'amlint check alertmanager.yml' for full details.
```

Each line is one route:

- its matchers, or `(catch-all)` if it has none,
- `→` the receiver it sends to, or `(inherited)` if it doesn't set one,
- `[continue]` when the route has `continue: true`, which tells Alertmanager to keep checking
  the next sibling routes after this one matches,
- the level icon and check codes when a routing check (`undefined-receiver`,
  `unreachable-route`, `route-match-collision`, `bad-regex`, `groupby-ellipsis` and similar)
  fired on that route.

Findings that don't belong to one route (receivers, global settings, timing) are counted
below the tree.

**Options**

| Flag | What it does |
|------|--------------|
| `--ignore CODE` | Don't mark these checks on the tree. Comma-separate the codes or repeat the flag |
| `--format mermaid` | Print a [Mermaid](#tree-mermaid) flowchart instead of the text tree |
| `--input-format`, `--matcher-strategy` | As for [`check`](#check) |

**Good to know:** `tree` exits `0` even when it marks problems. Use `check` to fail CI.

### Draw the tree as a diagram { #tree-mermaid }

`--format mermaid` prints the tree as a [Mermaid](https://mermaid.js.org) flowchart. Put it in
a ` ```mermaid ` block and GitHub, GitLab and MkDocs draw it:

```bash
amlint tree broken.yml --format mermaid
```

```
flowchart LR
    r["(root)<br/>→ default-team<br/>✖ groupby-ellipsis"]
    r_0["(catch-all)<br/>→ catch-all-team<br/>⚠ unreachable-route"]
    r --> r_0
    r_1["{severity=#34;critical#34;}<br/>→ pager-team<br/>✖ undefined-receiver"]
    r --> r_1
    r_2["{service=~#34;auth([#34;}<br/>→ default-team<br/>✖ bad-regex"]
    r --> r_2
    classDef error fill:#ffebe9,stroke:#cf222e,color:#1f2328
    class r,r_1,r_2 error
    classDef warn fill:#fff8c5,stroke:#9a6700,color:#1f2328
    class r_0 warn
```

- Each node shows the matchers, the receiver and `continue`. Routes with an error are red,
  routes with a warning are yellow, and the check codes are on the node.
- Text from the config is written as Mermaid entity codes (`#34;` is a quote), so a receiver
  name can't break the diagram.
- A tree with more than 150 routes stops there, with `…and N more routes`.

## See where an alert goes { #route }

`route` simulates Alertmanager's routing for one alert. It shows which routes the alert
matches, which receivers get it, and the grouping and timings it ends up with: `group_by`
(the labels Alertmanager uses to batch alerts into one notification), `group_wait` (how long
it waits before sending the first notification for a new batch), `group_interval` and
`repeat_interval`.

```bash
amlint route alertmanager.yml team=infra severity=critical alertname=DiskFull
```

```
  Labels  team=infra, severity=critical, alertname=DiskFull

  1. route → route.routes[0] → route.routes[0].routes[0]
    receiver          infra-pager          set here
    group_by          alertname, cluster   inherited from route
    group_wait        10s                  inherited from route.routes[0]
    group_interval    5m                   Alertmanager default
    repeat_interval   1h                   set here

  2. route → route.routes[1]
    receiver          pager                set here
    group_by          alertname, cluster   inherited from route
    group_wait        30s                  Alertmanager default
    group_interval    5m                   Alertmanager default
    repeat_interval   4h                   Alertmanager default

────────────────────────────────────────
  Delivered to: infra-pager, pager
```

Here `route.routes[0]` has `continue: true`. So after the alert reaches its critical child,
`route.routes[1]` is checked too, and matches as well. The last column says where each value
comes from. `mute_time_intervals` and `active_time_intervals` show up when the matched route
sets them. To see who is notified at a given time, add [`--at`](#at).

Pass labels as `label=value`. With no labels, amlint routes an alert that has none. Unlike
`amtool config routes test`, `route` also shows the effective grouping and timings and where
each comes from, and it needs no Go binary.

**How amlint matches**, following Alertmanager:

- Routes are checked depth-first, children in order. A route matches when all its matchers
  match. The first matching child ends the search at its level, unless it has
  `continue: true`. If no child matches, the parent itself is the match.
- `receiver`, `group_by` and the timings are inherited from the parent. Alertmanager's
  defaults are 30s / 5m / 4h. `group_by: []` means no grouping, and `group_by: ['...']`
  groups by every label. Time intervals are not inherited: each route has only its own.
- A label the alert doesn't have matches as the empty string. So `env!="prod"` and `env=""`
  both match an alert without `env`.
- Regexes are fully anchored: `service=~"api"` matches `api`, not `api-gateway`. They follow
  Go RE2, as in Alertmanager: `(?i)` flags, ASCII-only `\d`, `\w`, `\s`, and POSIX classes
  such as `[[:alpha:]]`.
- Matchers are parsed the way Alertmanager parses them, quirks included.
  [Verified against Alertmanager](fidelity.md) shows how this is tested against
  Alertmanager itself.

**Options**

| Flag | What it does |
|------|--------------|
| `--firing 'label=value,...'` | Another alert firing at the same time. Repeat for more alerts. Shows whether an inhibit rule mutes this alert ([details](#inhibition)) |
| `--at 'sunday 03:00'` | Who is notified at this time, given the time intervals of the routes ([details](#at)) |
| `--format json` | JSON output. `text` is the default |
| `--input-format`, `--matcher-strategy` | As for [`check`](#check) |

`--format json` prints `labels`, `receivers`, and for every matched route its `path`, the
effective settings, and `set_by`: the route that set each value. A value missing from
`set_by` is Alertmanager's default. It also has `firing`, `inhibited` and `inhibited_by`
(`rule`, `line`, `column`, and the `source` alert that matched). With `--at`, it has the time as
`at`, the receivers that are `notified`, and for each route what it is `held` back by: a `reason`
(`muted` or `inactive`) and the `time_intervals`.

**Limits**

- A config Alertmanager would refuse to load exits `2` and names the route at fault: a regex
  RE2 rejects, a malformed duration, matchers on the root route. So does a label that isn't
  `label=value`.
- A regex with Unicode classes such as `\pL` also exits `2`, since amlint can't evaluate it
  the way Go does. Check those routes with `amtool config routes test`.

### Check whether an alert is muted { #inhibition }

`--firing` adds another alert that fires at the same time, as comma-separated `label=value`
pairs. Quote a value that contains a comma: `summary="a, b"`. Repeat the flag for more
alerts. amlint then checks the config's `inhibit_rules` and shows the rule that mutes
(inhibits) the alert, if any:

```bash
amlint route alertmanager.yml alertname=DiskFull instance=db-1 team=infra \
  --firing 'alertname=NodeDown,instance=db-1'
```

```
  Labels  alertname=DiskFull, instance=db-1, team=infra
  Firing  alertname=NodeDown, instance=db-1

  route → route.routes[0]
    receiver          infra-slack          set here
    group_by          alertname, cluster   inherited from route
    group_wait        10s                  set here
    group_interval    5m                   Alertmanager default
    repeat_interval   4h                   Alertmanager default

────────────────────────────────────────
  Inhibited by inhibit_rules[1]  ·  alertmanager.yml:42:5
     while firing: alertname=NodeDown, instance=db-1
  Routed to: infra-slack, but no notification is sent while it is inhibited.
```

The alert is muted when, for some rule:

- the alert matches the rule's `target_matchers`,
- a firing alert matches its `source_matchers`, and
- every label in `equal` has the same value on both alerts. A label missing on both counts
  as equal, since Alertmanager compares missing labels as `""`.

**Good to know**

- An alert never mutes itself, and alerts that match both sides of a rule don't mute each
  other.
- A firing alert still mutes others when it is muted or silenced itself, as in Alertmanager.
- Rules are checked in order. The first one that applies is shown.
- `source_matchers` / `target_matchers` and the older `source_match` / `source_match_re` /
  `target_match` / `target_match_re` both work, with the same anchored RE2 regexes as routes.
- Muting doesn't change routing: the alert lands on the same routes, but Alertmanager sends
  no notification for it.
- An inhibit rule amlint can't evaluate exits `2`, but only when you pass `--firing`.

### Check who gets an alert at a given time { #at }

A route with `mute_time_intervals` or `active_time_intervals` doesn't always notify its receiver.
`--at` answers "who gets this at 3 am on a Sunday?":

```yaml
route:
  receiver: default
  routes:
    - matchers: [team="db"]
      receiver: db-pager
      continue: true
    - matchers: [team="db"]
      receiver: db-slack
      active_time_intervals: [office-hours]
time_intervals:
  - name: office-hours
    time_intervals:
      - weekdays: ['monday:friday']
        times: [{start_time: '09:00', end_time: '18:00'}]
        location: Europe/Kyiv
```

```bash
amlint route alertmanager.yml team=db --at 'sunday 03:00'
```

```
  Labels  team=db
  At      Sunday 2027-01-03 03:00 UTC  ·  Sunday 2027-01-03 05:00 Europe/Kyiv
  ...
────────────────────────────────────────
  Held back: db-slack, outside office-hours
  Delivered to: db-pager
  A receiver held back gets the alert once its time intervals allow it, if it still fires then.
```

| Time | Means |
|------|-------|
| `2026-12-27 03:00` | That moment in **UTC**, which is also what Alertmanager uses for an interval without `location:` |
| `2026-12-27 03:00 Europe/Kyiv` | The same, in a time zone. An offset works too: `2026-12-27T03:00+02:00` |
| `sunday 03:00` | The next Sunday, today included. Also with a time zone |
| `now` | This moment |

- The output repeats the time in the time zone of the route's intervals, when that is another one.
- It is about a notification sent at that moment. Grouping still delays a new alert by
  `group_wait`. To see when alerts that really fired arrived, use [`replay`](#replay).
- With `--firing` too, an inhibited alert reaches nobody, whatever the time.
- A time interval that isn't defined, or that Alertmanager would refuse to load, exits `2`, but
  only when you pass `--at`.
- `location: Local` is read as the time zone of your machine, which may not be Alertmanager's.
  amlint prints a note then.

## Test your routing { #test }

`test` runs unit tests for your routing tree. For each set of alert labels, you state which
receivers the alert must reach. It uses the same simulation as [`route`](#route), against
the local file: no running Alertmanager or Go toolchain needed.

```bash
amlint test alertmanager.yml routing-tests.yml
```

`routing-tests.yml` is a list of cases:

```yaml
- name: critical infra alerts page infra and the on-call
  labels: {team: infra, severity: critical}
  expect: [infra-pager, pager]

- name: warning infra alerts go to slack only
  labels: {team: infra, severity: warning}
  expect: [infra-slack]

- name: unrelated alerts aren't swallowed
  labels: {team: unknown}
  expect: [default]
```

```
  ✓  critical infra alerts page infra and the on-call
  ✓  warning infra alerts go to slack only
  ✓  unrelated alerts aren't swallowed
────────────────────────────────────────
  3 passed
```

Each case has `labels:`, an optional `name:`, and exactly one of these assertions:

| Key | Passes when the alert reaches |
|-----|-------------------------------|
| `expect: [a, b]` | exactly these receivers, in any order |
| `receiver: name` | exactly this one receiver |
| `receivers: [a, b]` | exactly these receivers, in this order (`continue: true` fan-out follows definition order) |
| `drop: true` | no receiver at all |

With [`time:`](#time-in-tests), only the receivers that are notified at that time count.

The cases can also sit under a top-level `tests:` key.

A case with a key amlint doesn't know fails, so a typo can't switch off what the case checks:

```
  ✗  disk alerts are muted while their node is down
     routing-tests.yml:4: unknown key inhibitted:, did you mean inhibited:?
```

For a remark, use a YAML comment. Keys next to a top-level `tests:` are free, for example for YAML
anchors that several cases share.

A failing case shows what differs, and which routes the alert matched. Had the second case
said `expect: [infra-slack, pager]`:

```
  ✓  critical infra alerts page infra and the on-call
  ✗  warning infra alerts go to slack only
     labels:    team=infra, severity=warning
     expected:  infra-slack, pager
     actual:    infra-slack
       - pager  expected, not delivered
     routes:    route.routes[0]

────────────────────────────────────────
  1 failed  ·  1 passed
```

`test` exits `1` if any case fails, and `2` if the config can't be simulated (see
[`route`](#route)) or the tests file isn't a list of cases.

Map each config to its tests under `tests:` in [`.amlint.yml`](#project-config), and you
can leave the tests file out. The editor uses the same mapping to show above each route
how many cases reach it:

```yaml
# .amlint.yml
tests:
  alertmanager.yml: routing-tests.yml           # a file, a glob, or a list of them
  k8s/alertmanager-secret.yaml: [tests/k8s/*.yml]
```

```bash
amlint test alertmanager.yml                    # runs routing-tests.yml
```

**Options**

| Flag | What it does |
|------|--------------|
| `--coverage` | List the routes no case reaches, with `file:line:col`, and the coverage percentage ([details](#coverage)) |
| `--fail-under N` | Exit `1` if route coverage is below N% (0 to 100). Turns on `--coverage` |
| `--format FORMAT` | `text` (default), `json`, or `junit` ([test report for CI](#junit)) |
| `--input-format`, `--matcher-strategy` | As for [`check`](#check) |

`--format json` gives one object per case, with `passed`, `expected`, `actual`, `missing`,
`unexpected`, the matched `routes`, and the inhibition fields (`firing`,
`expected_inhibited`, `inhibited`, `inhibited_by`). `time` is the time of the case, and `held`
lists the receivers that time intervals hold back then, each with `reason` and `time_intervals`. A
malformed case has `error` instead.

### Test inhibition { #inhibition-in-tests }

A case can list `firing:`, the labels of other alerts firing at the same time, and assert
`inhibited: true` or `inhibited: false`. amlint checks it the same way as
[`route --firing`](#inhibition):

```yaml
- name: disk alerts are muted while their node is down
  labels: {alertname: DiskFull, instance: db-1, team: db}
  firing:
    - {alertname: NodeDown, instance: db-1}
  expect: [db-slack]       # where it is routed
  inhibited: true          # ...and that nothing is sent

- name: another node's outage doesn't mute it
  labels: {alertname: DiskFull, instance: db-1, team: db}
  firing:
    - {alertname: NodeDown, instance: db-2}
  expect: [db-slack]       # firing: without inhibited: expects inhibited: false
```

- `inhibited:` goes next to a receiver assertion, which still checks routing, or on its own.
- With `firing:` and no `inhibited:`, the case expects the alert not to be muted.
- A case that fails on inhibition names the rule. Had the second case listed `NodeDown` on
  `db-1`:

```
  ✗  another node's outage doesn't mute it
     labels:    alertname=DiskFull, instance=db-1, team=db
     firing:    alertname=NodeDown, instance=db-1
     expected:  db-slack
     actual:    db-slack
     inhibited: expected no, actual yes
       by inhibit_rules[1]  ·  alertmanager.yml:42:5  ·  while firing: alertname=NodeDown, instance=db-1
     routes:    route.routes[2]
```

### Test a given time { #time-in-tests }

With `time:`, a case checks who is notified at that moment, as [`route --at`](#at) does. A receiver
that a time interval holds back doesn't count as reached:

```yaml
- name: at night only the pager
  labels: {team: db}
  time: 2026-12-27 03:00 Europe/Kyiv
  expect: [db-pager]

- name: Slack too in office hours
  labels: {team: db}
  time: 2026-12-28 10:00 Europe/Kyiv
  expect: [db-pager, db-slack]
```

- The time is UTC unless a time zone or an offset follows.
- It needs a date. `sunday 03:00` and `now` don't work here, since the result could depend on the
  day you run the tests.
- Without `time:`, a case ignores time intervals, as before.
- `drop: true` passes when nobody is notified at that time.
- `inhibited:` is a check of its own: `expect:` still lists the receivers the alert would reach if
  it weren't inhibited.
- A route that is held back still counts for [coverage](#coverage).

A failing case names the intervals. Had the first case expected `db-slack` too:

```
  ✗  at night only the pager
     labels:    team=db
     time:      Sunday 2026-12-27 03:00 Europe/Kyiv
     expected:  db-pager, db-slack
     actual:    db-pager
       - db-slack  expected, not delivered
     held back: db-slack, outside office-hours
     routes:    route.routes[0], route.routes[1]
```

### Measure route coverage { #coverage }

`--coverage` lists the routes no case reaches, so you can see what your tests miss:

```bash
amlint test alertmanager.yml routing-tests.yml --coverage
```

```
  ✓  critical infra alerts page infra and the on-call
  ✓  warning infra alerts go to slack only
  ✓  unrelated alerts aren't swallowed
────────────────────────────────────────
  3 passed

  Route coverage  4 of 6 routes  ·  66.7%
  Not matched by any test case:
    route.routes[2]             alertmanager.yml:18:7    {team="db"}  →  db-slack
    route.routes[2].routes[0]   alertmanager.yml:21:11   {severity="critical"}  →  db-pager
```

- A route is covered when a case's alert passes through it: the route it lands on, that
  route's parents, and every branch of a `continue: true` fan-out. The root route counts too.
- Failing cases count. Malformed ones don't, since they aren't routed.
- Some routes can't be covered. Above, `route.routes[2].routes[0]` is unreachable:
  `route.routes[1]` takes every critical alert first. A case for
  `{team: db, severity: critical}` shows it going to `pager`.
- `--fail-under N` exits `1` when coverage is below N%. The percentage is rounded to one
  decimal before the comparison, and is only 100 when every route is covered.

With `--format json` and coverage on, the output is an object instead of a list:

```json
{
  "tests": [ ... ],
  "coverage": {
    "routes": 6, "covered": 4, "percent": 66.7, "fail_under": 90.0,
    "uncovered": [
      {"path": "route.routes[2]", "line": 18, "column": 7},
      {"path": "route.routes[2].routes[0]", "line": 21, "column": 11}
    ]
  }
}
```

## Review a config change { #diff }

`diff` compares two versions of a config, old first. It shows the findings the change fixed
or added, and the alerts it routes differently. Use it on pull requests to catch
regressions.

```bash
amlint diff main.yml alertmanager.yml
```

```
  FIXED  [undefined-receiver]  ·  main.yml:6:7  ·  route.routes[1]
     Route references receiver 'db-pager' which is not defined in receivers. Alertmanager refuses to load this config.

  NEW    [empty-receiver]  ·  alertmanager.yml:15:5  ·  receivers[db-slack]
     Receiver 'db-slack' has no integration configured (no slack_configs, pagerduty_configs, webhook_configs, etc.). Alerts sent here will be silently dropped.

────────────────────────────────────────
  1 fixed  ·  1 new  ·  1 unchanged

──────────────── Routing ────────────────

  team=infra
    infra-slack  group_wait   30s → 10s
    and 1 more label set with the same change

  team=db, severity=critical
    receivers   db-pager → db-slack

  2 routing changes  · 6 label sets checked
```

`diff` exits `1` if the new config has any **new** finding, and `0` otherwise. Routing changes
fail it only with [`--fail-on-lost`](#fail-on-lost).

**Options**

| Flag | What it does |
|------|--------------|
| `--format FORMAT` | `text` (default), `json`, or `markdown` ([PR comment](#markdown-report)) |
| `--fail-on-lost` | Exit `1` also if an alert [loses a receiver](#fail-on-lost) |
| `--no-routing` | Compare findings only; skip the routing comparison |
| `--ignore CODE` | Skip these checks. Comma-separate the codes or repeat the flag |
| `--only CODE` | Consider only these checks. Comma-separate the codes or repeat the flag |
| `--input-format`, `--matcher-strategy` | As for [`check`](#check) |

`--format json` gives the `added` and `fixed` findings (lines from the new file for `added`,
the old one for `fixed`), the `unchanged` count, and a `routing` object: `checked`,
`truncated`, `changes` (each with `labels`, `differences`, the `lost` receivers, the full `old` /
`new` routes and the number of `similar` label sets), `losing` (how many changes lose a receiver)
and [`inhibition`](#diff-inhibition), or `skipped` with the reason.

**Good to know**

- A finding counts as unchanged when its code and config path (such as `route.routes[1]`)
  are the same in both files. Moving a route can show its findings as fixed and new.
- An empty old file (`/dev/null`, or a config that is new in a PR) counts as no config at
  all: every finding is new, none is fixed, and every label set's receivers were `(none)`
  before.

### Routing changes { #routing-changes }

After the findings, `diff` sends the same label sets (sample alerts) through both configs,
with the same simulation as [`route`](#route), and lists the ones that come out differently.

- A label set shows up when its receivers change, or when a receiver it reaches gets a
  different `group_by`, `group_wait`, `group_interval`, `repeat_interval` or time intervals.
- Edits that still deliver every alert the same way don't show up: `match:` rewritten as
  `matchers:`, or reordered siblings that never match the same alert.
- Label sets with exactly the same change are folded into one, shown with the smallest label
  set.
- Routing changes don't affect the exit code, since a PR that edits routing usually means
  to. [`--fail-on-lost`](#fail-on-lost) changes that.
- If either config can't be simulated (see [`route`](#route)), the section says why, and the
  findings diff still runs.

??? note "How amlint picks the label sets"
    The label sets come from the matchers of both configs: for every label, the values used
    with `=` and `!=`, a few strings each `=~` / `!~` regex fully matches, and the label
    being absent. A matcher such as `team!=""` adds a made-up value, `x`. Small configs get
    every combination. Larger ones get, for every route, a label set that reaches it and one
    that stops on it, then single-label variations of those, spread evenly over the routes
    and capped at 5000 label sets. The summary says when the cap was hit.

### Fail CI when an alert loses a receiver { #fail-on-lost }

With `--fail-on-lost`, `diff` also exits `1` if some alert no longer goes to a receiver it went to
before. Here the new config pages only for `env="production"`:

```bash
amlint diff main.yml alertmanager.yml --fail-on-lost
```

```
  team=db, severity=critical
    receivers   db-pager → db-slack

  1 routing change  · 1 loses a receiver  · 8 label sets checked
```

- Renaming a receiver, or moving alerts on purpose, fails too. Use the flag where such a change
  should wait for a second look, not where it is routine.
- One more receiver for an alert is fine, and so are new timings. An alert can't lose a receiver
  that has no integration, such as `null`.
- Only routes count. [Inhibit rules](#diff-inhibition) and time intervals hold an alert back for a
  while, so they show up but don't fail. [`replay`](#replay) counts the alerts they really stopped.
- If the routing can't be compared, `diff` exits `2`.

### Inhibit rules { #diff-inhibition }

An inhibit rule can silence a pager without touching a route. `diff` lists the rules that inhibit
more alerts than the old config did, or fewer, and who gets those alerts:

```
  severity=~"warning|critical"  inhibited in more cases
    while       alertname="ClusterDown" fires with the same cluster
    receivers   default, db-pager, db-slack
    rule        inhibit_rules[0]  alertmanager.yml:16:5

  No routing changes  · 1 inhibition change  · 4 label sets checked
```

- Rules are compared by what they do. A new order, `source_match:` rewritten as
  `source_matchers:`, or one rule with `severity=~"warning|info"` in place of two rules doesn't
  show up. Neither does a rule that can't inhibit anything.
- A rule that you widen is listed with `more cases`, and one that you narrow with `fewer cases`.
  A rule that now does something else is listed twice, the new one and the old one.
- Now and then a rule is listed that changes nothing, when amlint can't prove that the other rules
  already cover it.
- With `--format json`, each has `inhibited` (`more` or `less`), the `target`, `source` and `equal`
  labels, the `receivers`, and the `rule` with its `line` and `column`.
- They don't affect the exit code.

### Post the diff as a PR comment { #markdown-report }

`--format markdown` prints a compact report for a pull-request comment:

```bash
amlint diff main.yml alertmanager.yml --format markdown
```

````markdown
### amlint diff

**2 routing changes** · **1 new finding** · 1 fixed · 1 unchanged · 6 label sets checked

#### Receivers

| labels | before | after |
| --- | --- | --- |
| `team=db, severity=critical` | `db-pager` | `db-slack` |

#### Grouping and timings

| labels | receiver | setting | before | after |
| --- | --- | --- | --- | --- |
| `team=infra` (+1 similar) | `infra-slack` | `group_wait` | `30s` | `10s` |

#### Changed routes

Green: added · yellow: changed · red, dashed: removed · grey: unchanged routes, folded.

```mermaid
flowchart LR
    r["(root)<br/>→ default"]
    r_0["{team=#34;infra#34;}<br/>→ infra-slack<br/>group_wait: unset → 10s"]
    r --> r_0
    r_1["{team=#34;db#34;, severity=#34;critical#34;}<br/>→ db-slack<br/>receiver: db-pager → db-slack"]
    r --> r_1
    classDef changed fill:#fff8c5,stroke:#9a6700,color:#1f2328
    class r_0,r_1 changed
```

#### New findings

| level | check | location | message |
| --- | --- | --- | --- |
| ⚠ warning | `empty-receiver` | `alertmanager.yml:15:5` (`receivers[db-slack]`) | Receiver 'db-slack' has no integration configured (no slack\_configs, pagerduty\_configs, webhook\_configs, etc.). Alerts sent here will be silently dropped. |

#### Fixed findings

| level | check | location | message |
| --- | --- | --- | --- |
| ✖ error | `undefined-receiver` | `main.yml:6:7` (`route.routes[1]`) | Route references receiver 'db-pager' which is not defined in receivers. Alertmanager refuses to load this config. |
````

- The summary line always comes first. Each table appears only when it has rows, so an
  unchanged config gives just the heading and the summary.
- `(+1 similar)` means one more label set with exactly the same change.
- **Changed routes** is a Mermaid diagram, which GitHub draws in the comment. It shows the
  routes that were added, removed or changed, with what changed, and the routes above them.
  Unchanged siblings fold into one grey node. Routes are matched by their matchers, so a
  route inserted at the top doesn't make every route below it look changed, but a new
  order of the same routes does: the first match wins. It stops after 40 routes.
- New findings point into the new file, fixed ones into the old file.
- Each table stops after 50 rows with `…and N more`, so a large config can't produce a huge
  comment.
- The output is deterministic. Names from the config are escaped, so a receiver called
  `@team` doesn't ping anyone.
- Changed [inhibit rules](#diff-inhibition) get a table of their own.
- Exit codes are the same as for text output.

The [GitHub Action](github-action.md#routing-diff-as-a-pr-comment) posts this report as a PR
comment and keeps it up to date.

## Compare with a running Alertmanager { #running }

A config that is merged isn't always the one that runs. When a reload fails, Alertmanager keeps the
old config, and somebody may have edited the file on the server. Give `diff` the address of
Alertmanager in place of the old file:

```bash
amlint diff http://alertmanager:9093 alertmanager.yml
```

```
  Compares what happens to alerts: routes, timings and inhibit rules. Not findings, and not the settings inside receivers and time intervals.

──────────────── Routing ────────────────

  severity=critical, team=db
    receivers   db-pager → db-slack

  severity=~"warning|critical"  inhibited in more cases
    while       alertname="ClusterDown" fires with the same cluster
    receivers   default, db-slack
    rule        inhibit_rules[0]  alertmanager.yml:16:5

  1 routing change  · 1 loses a receiver  · 1 inhibition change  · 4 label sets checked
```

On the left is what Alertmanager does now, on the right what it will do with your file. If they are
the same, it says `No routing changes`.

The address works in place of a config in `check`, `route`, `tree`, `test` and `replay` too:

```bash
amlint route http://alertmanager:9093 team=db severity=critical   # who gets this alert right now?
amlint test http://alertmanager:9093 routing-tests.yml            # do the tests hold in production?
amlint replay http://alertmanager:9093 alertmanager.yml --prometheus http://prometheus:9090
```

**Options** of `check`, `diff`, `route`, `tree` and `test`

| Flag | What it does |
|------|--------------|
| `--header 'NAME: VALUE'` | Send this header to Alertmanager, for a login or a tenant such as `X-Scope-OrgID`. Repeat for more headers |
| `--http-config FILE` | Log in to Alertmanager as this file says. It is [the same file](#replay-login) that `replay` takes |

**Good to know**

- The address can have a path, as in `https://mimir.example.com/alertmanager`. You can also paste one
  from the browser, such as `http://alertmanager:9093/#/status`.
- Alertmanager doesn't return your file. It writes out what it has loaded, with all defaults, without
  comments and with `<secret>` for each secret. Its **Status** page shows the same text, and the line
  numbers amlint prints are lines of that text.
- So `check` can't see plain-text secrets, template files or `# amlint:` comments there. Check the file
  for those.
- `diff` doesn't compare what is inside a receiver, such as the Slack channel, or the hours of a time
  interval. It doesn't between two files either.
- Alertmanager leaves `group_by: []` out of what it returns. `diff` skips the ones in your file and says
  so. `route`, `tree` and `replay` show such a route with the `group_by` of its parent.
- The other end of the comparison can be any [format amlint reads](kubernetes.md), such as Helm values.
- Your file is read for [the version](#alertmanager-version) of that Alertmanager. If it has a key or
  a template function that came later, amlint warns about it on stderr.
- In `replay`, `--header` and `--http-config` are the login for Prometheus. Alertmanager gets it only if
  it is on the same host, as with Mimir. Otherwise save its config to a file first.

**In a nightly job**, a difference doesn't change the exit code by itself. `--fail-on-lost` makes it `1`
when an alert would [lose a receiver](#fail-on-lost). To fail on any difference, ask `jq`:

```bash
amlint diff http://alertmanager:9093 alertmanager.yml --format json \
  | jq -e '.routing.changes + .routing.inhibition == []'
```

## Find out why nobody was paged { #why }

An alert fires, but no message comes. `why` asks the running Alertmanager for the alert, and shows
its route and what holds it back:

```bash
amlint why http://alertmanager:9093 alertname=ReplicationLag
```

```
  Alert   alertname=ReplicationLag, cluster=eu-1, severity=critical, team=db
  Firing  since Monday 2026-12-28 16:46 UTC, for 1h 6m

  Inhibited  by inhibit_rules[0] (http://alertmanager:9093, line 40) while alertname=ClusterDown, cluster=eu-1, severity=critical fires

  route → route.routes[0]   db-pager
  route → route.routes[1]   db-slack

  Nobody is notified while it is inhibited.
```

It finds:

- a **silence**: until when, who made it, and its comment
- an **inhibition**: the rule, and the alert that inhibits this one
- a **time interval** of the route: `muted by nights`, or `outside business-hours`
- a receiver with **no integration**
- an alert that is **too new**: Alertmanager still waits for `group_wait` or `group_interval`

If nothing holds the alert back, Alertmanager sent it, or tried to. Look for errors in its log, or at
its metric `alertmanager_notifications_failed_total`.

Give at least one label. Several alerts with the same answer are shown as one.

**It went to somebody else.** Add the receiver you expected, and `why` explains each route that leads
there:

```bash
amlint why http://alertmanager:9093 alertname=SlowQueries --receiver db-pager
```

```
  Alert   alertname=SlowQueries, cluster=eu-2, severity=warning, team=db
  Firing  since Monday 2026-12-28 16:29 UTC, for 1h 23m

  route → route.routes[1]   db-slack   notified, again every 4h

  Nothing holds it back.
  If the first message never came, Alertmanager couldn't deliver it. See its log, or its metric alertmanager_notifications_failed_total.

  Why not db-pager
    route.routes[0]  ·  http://alertmanager:9093, line 24
      needs severity="critical", but the alert has severity=warning
```

**There is no such alert.** Then `why` exits `1` and shows the closest ones, since a label often has
another value than you think:

```
  No alert with these labels fires in http://alertmanager:9093.

  The closest ones:
    alertname=SlowQueries, cluster=eu-2, severity=warning, team=db  has severity=warning
```

**Options**

| Flag | What it does |
|------|--------------|
| `--receiver NAME` | Also show why the alert isn't routed to this receiver |
| `--header 'NAME: VALUE'`, `--http-config FILE` | A login or a tenant, [as for the other commands](#running) |
| `--format json` | JSON output. `text` is the default |

**Good to know**

- Alertmanager only knows alerts that fire now. For last night's alert, use [`replay`](#replay). It
  can't see past silences.
- `why` tells what holds the alert back now. A silence that has ended doesn't show, and neither does
  a message that was sent before a silence began.
- Silences and inhibitions come from Alertmanager. Routes and time intervals come from amlint's
  simulation of the config that Alertmanager runs.
- `why` only reads. It doesn't change silences or alerts.
- `--format json` gives the `alerts`, each with its `labels`, `starts_at`, `silenced_by`,
  `inhibited_by`, `routes` (each with what `held` it back, and whether the alert is `new`), the
  `notified` receivers, and how many `similar` alerts have the same answer. `--receiver` adds
  `not_routed`. With no such alert, `closest` has the ones that come near.

## See the message in Slack { #preview }

A typo in a template doesn't stop Alertmanager. It sends a message with half of it missing, and you
notice during an incident. `preview` runs your templates and shows the message in the terminal.
Nothing is sent:

```bash
amlint preview alertmanager.yml alertname=DiskFull instance=db-1 cluster=eu severity=critical \
  --annotation 'summary=Disk is 95% full'
```

```text
  db-slack  slack_configs[0] at alertmanager.yml:8  ·  route

  Alertmanager  in #db-alerts
  ┃ FIRING: DiskFull in
  ┃ http://localhost:9093/#/alerts?receiver=db-slack
  ┃ Disk is 95% full on db-1, see the <|runbook>
  ┃ Severity: critical

  ℹ annotations the alert doesn't have are empty: runbook_url. Set one with --annotation runbook_url='…'
  ℹ empty in .GroupLabels, as the route doesn't group by it: cluster
```

The title ends in "in", because it uses `.GroupLabels.cluster` and the route groups only by
`alertname`. The alert has the label, so `.CommonLabels.cluster` works.

**A template that fails.** `{{ .Label.severity }}` instead of `.Labels` ends the text there. Every
field that Alertmanager renders after it is empty too, often the color, the sender and the channel,
and the message still goes out. `preview` shows that message, names the field and exits `1`, so it
also works in CI.

**With real alerts.** Take the ones that fire now, annotations included:

```bash
amtool alert query -o json --alertmanager.url=http://alertmanager:9093 > alerts.json
amlint preview alertmanager.yml --alerts alerts.json
```

They are routed and grouped as Alertmanager does it, so you also see how a message with 20 alerts
looks. Labels before `--alerts` choose some of them:
`amlint preview alertmanager.yml team=db --alerts alerts.json`.

**In your editor and the browser.** [Hover an entry of `slack_configs`](editors.md) to see its
message while you write it. The [playground](playground/index.md) shows it under **Route an alert**.

**Options**

| Flag | What it does |
|------|--------------|
| `--annotation NAME=VALUE` | An annotation of the alert. Can be repeated |
| `--alerts FILE` | Read the alerts from JSON: `amtool alert query -o json`, `/api/v2/alerts`, or the body of a webhook notification. `-` is stdin |
| `--resolved` | Show the message when the alerts resolve. Without `send_resolved: true` there is none |
| `--receiver NAME` | Only the messages of this receiver |
| `--templates GLOB` | Use these template files instead of the ones in the config, for example when the config has the paths of a server. Can be repeated |
| `--external-url URL` | Alertmanager's `--web.external-url`, for the links. The default is `http://localhost:9093` |
| `--format json` | JSON output, with the request that Alertmanager posts to Slack as `payload` |

**Good to know**

- Only Slack has a preview. For other receivers, `preview` says which integrations are notified.
- The text is what Alertmanager sends. CI [compares it](fidelity.md) with a real one. How Slack draws
  it is an approximation: emoji names stay as they are, and images are shown as links.
- It is the first notification of the group. An alert from the command line started 5 minutes ago.
- Times are in UTC, as in Alertmanager's Docker image, unless the template uses `tz`.
- `preview` doesn't look at silences, inhibitions and time intervals. For these there are
  [`route`](#route) and [`why`](#why).
- For a few rare things, such as `toDate` or `printf "%[1]d"`, amlint says that it can't run them
  and leaves out the field. It doesn't guess.
- The config can also be the address of [a running Alertmanager](#running). Its template files are
  on the server, so give amlint a copy with `--templates`.

## Replay the alerts that really fired { #replay }

`diff` shows which alerts *could* go somewhere else. `replay` shows which ones *would have*:
it takes the alerts that fired in the last 30 days from Prometheus and sends each one through
both configs, old first. It also counts the notifications each receiver would have got.

```bash
amlint replay main.yml alertmanager.yml --prometheus http://prometheus:9090 --days 30
```

```
  10 alerts fired from 2026-11-22 19:30 to 2026-12-22 19:30 UTC, the first at 2026-11-23 19:30

───── Alerts that lose a receiver ──────

  DiskFilling  severity=warning, team=infra  ·  2 alerts
    - infra-slack  muted by weekends
    nobody gets it
    latest at 2026-12-19 22:05 UTC, instance=web-4

  PostgresDown  env=prod, severity=critical, team=db  ·  3 alerts
    - db-pager
    + db-slack
    latest at 2026-12-20 03:12 UTC, instance=db-1

──────── Alerts that come later ────────

  ReplicationLag  instance=db-2, severity=warning, team=db  ·  1 alert
    ~ db-slack  40m later: inhibited by inhibit_rules[0] (alertmanager.yml:18:5) while alertname=NodeDown, instance=db-2, severity=critical, team=infra fires
    at 2026-12-09 11:05 UTC

─── Notifications each receiver gets ───

  receiver         integration    old    new
  db-pager         pagerduty        6      0    -6
  db-slack         slack            2      5    +3
  infra-slack      slack            4      2    -2
  all receivers                   183    178    -5
  1 other gets as many as before

────────────────────────────────────────
  5 lose a receiver  ·  1 comes later  ·  0 only gain one  ·  4 unchanged
```

Here the new config pages the database team only for `env="production"`, but the alerts say
`env=prod`. Three real outages would have gone to Slack, and the pager would have stayed
silent.

- `-` is a receiver that no longer gets the alerts, `+` one that gets them now. The reason
  follows when a route still leads there: the alert is inhibited, the route is muted, the
  receiver has no integration, or the alert [resolved too soon](#replay-alert) or
  [isn't new](#replay-not-new).
- `~` is a receiver that still gets the alerts, but later: they are inhibited or muted at
  first, and still fire when that ends. It says `sooner, before:` when the old config held them
  back. For several alerts, the time is the longest one.
- Alerts that lose a receiver come first, and among them those nobody gets any more.
- Alerts with the same name and the same change are one entry. It shows the labels they have
  in common, how many there were, and the latest one with its other labels.
- The table counts [notifications](#replay-notifications), not alerts: one can hold a whole
  group. It lists only the receivers that get more or fewer of them. `all receivers` is the
  total, with the ones it doesn't list.

`replay` exits `1` if an alert **loses** a receiver, and `0` otherwise, even if some alerts come
later: check that list yourself. Use `--exit-zero` when a change moves alerts on purpose.

**Options**

| Flag | What it does |
|------|--------------|
| `--prometheus URL` | Read the alerts from this Prometheus. The address may have a path, as in `https://example.com/prometheus` |
| `--header 'NAME: VALUE'` | Send this header to Prometheus, for a [login or a tenant](#replay-login). Repeat for more headers |
| `--http-config FILE` | Log in to Prometheus as this [file](#replay-login) says |
| `--history FILE` | Read the alerts from a file instead ([details](#replay-export)) |
| `--days N` | How far back to look. The default is 30 |
| `--step DURATION` | How often to look for firing alerts, such as `30s` or `5m`. The default is `1m` |
| `--export FILE` | Also save the alerts to a file. Without configs, only save them |
| `--format json` | JSON output. `text` is the default |
| `--format markdown` | A report for a [pull-request comment](#replay-markdown) |
| `--exit-zero` | Exit `0` even if an alert loses a receiver |
| `--input-format`, `--matcher-strategy` | As for [`check`](#check) |

`--format json` gives the `history` period, the number of `alerts`, the `changes` and the
`notifications`. Every alert counts in one of `losing` (a receiver), `later`, `gaining`,
`sooner` and `unchanged`, the first that fits. Each change has:

- `alertname`, the common `labels`, and the `count` of alerts
- the `lost` and `gained` receivers. For a lost one, `reason` says why the new config doesn't
  deliver to it, and for a gained one, why the old config didn't: `not-routed`, `inhibited`,
  `muted`, `inactive` (outside its `active_time_intervals`), `resolved` (before its group was
  sent), [`not-new`](#replay-not-new) or `no-integration`
- the receivers that get them `later` or `sooner`, with the `reason` they were held back and the
  difference in `seconds`, the longest one for several alerts
- `undelivered`: whether nobody gets these alerts any more
- the latest alert as `example`, with its `old` and `new` receivers

`notifications` has the `old` and `new` count for every `receiver` and `integration`, the ones
that don't change too.

### How an alert is replayed { #replay-alert }

- The history is the `ALERTS{alertstate="firing"}` series, which Prometheus stores for every
  alerting rule. `replay` only reads it, through `/api/v1/query_range`, in queries of a day or
  less.
- Each alert is followed from the moment it fires until it resolves, through the notifications
  Alertmanager would send. It is routed as in [`route`](#route). A receiver gets the alert if
  a notification says that it fires, while it does.
- An alert that is [inhibited](#inhibition) or muted at first is sent when that ends, if it
  still fires. It is lost if it resolves before that, or if the history ends.
- An alert that resolves before the next notification of its group is lost too. That is up to
  `group_wait` for a new group and up to `group_interval` for one that exists, so a wider
  `group_by` can lose short alerts.
- "Later" means later by a `group_interval` or more, because of an inhibition, a time interval
  or an alert that [isn't new](#replay-not-new). Smaller differences depend only on when the
  group happens to be sent.
- An alert that stops and fires again counts as two. If it is back before the next notification
  of its group, it never seemed to stop, and whoever got the first one has the second too.
- A receiver without any integration, such as `null`, gets nothing, so no alert can lose it.
- An empty old file means nothing was routed before, as in [`diff`](#diff).

#### Alerts that aren't new { #replay-not-new }

Alertmanager stays silent about an alert that comes back if the last notification still says
that it fires. This happens when nobody was told that it had resolved:

- it resolved while it was inhibited, or while the route was muted
- the integration has no `send_resolved`, and other alerts of the group still fired

```
  DiskFilling  severity=warning, team=infra, instance=web-4  ·  1 alert
    - infra-slack  not new, the last notification still said it fires
    nobody gets it
    at 2026-12-19 10:05 UTC
```

The receiver hears of the alert only when `repeat_interval` has passed. If it still fires then,
it is listed as coming later, and if not, as lost. A shorter `repeat_interval` helps, and so does
`send_resolved: true` in the second case.

### How many notifications you get { #replay-notifications }

A new `group_by` or `repeat_interval` doesn't change who gets an alert, but it can turn 10
Slack messages a day into 200. `replay` counts them by simulating how Alertmanager groups and
repeats alerts:

- **Grouping.** Alerts with the same `group_by` labels go out together. The first notification
  of a group waits for `group_wait`, and changes to the group are sent every `group_interval`.
- **Short alerts.** One that resolves within `group_wait` is never sent. The list of alerts
  shows it if only one of the configs is too slow for it.
- **Repeats.** While nothing changes, the notification is repeated after `repeat_interval`, at
  the next `group_interval`. With the defaults that is every 4h5m, not every 4h. Alertmanager
  forgets a notification after 5 days (`--data.retention`), so a longer `repeat_interval`
  still repeats after 5 days.
- **Resolved messages** count too, for integrations with `send_resolved`. It is off by default
  for Slack, email, WeChat and Rocket.Chat, and on for the others.
- **Inhibitions and time intervals** are checked at every notification. An alert that still
  fires when its inhibition or mute interval ends is sent then, and counts.
- **Each integration counts.** A receiver with Slack and PagerDuty sends two notifications.

These rules are [tested against a real Alertmanager](fidelity.md). Expect small differences
from your own numbers all the same: `replay` knows when an alert fired only to the step, 1
minute by default, so two alerts seconds apart may share a notification in one and not in the
other. For the same reason, an alert of a minute or two may be lost in one and sent in the
other. Compare the two columns with each other rather than with your Slack channel.

### Post the replay as a PR comment { #replay-markdown }

`--format markdown` prints the same report for a pull-request comment:

```bash
amlint replay main.yml alertmanager.yml --history alerts.json --format markdown
```

```markdown
### amlint replay

**5 alerts lose a receiver** · **2 reach nobody** · 1 comes later · 0 only gain one · 4 unchanged

10 alerts fired from 2026-11-22 19:30 to 2026-12-22 19:30 UTC, the first at 2026-11-23 19:30.

#### Alerts that lose a receiver

| alert | times | what changes | latest, UTC |
| --- | --- | --- | --- |
| **DiskFilling** `severity=warning, team=infra` | 2 | no longer `infra-slack`: muted by `weekends`<br>**nobody gets it** | 2026-12-19 22:05, `instance=web-4` |
| **PostgresDown** `env=prod, severity=critical, team=db` | 3 | no longer `db-pager`<br>now `db-slack` | 2026-12-20 03:12, `instance=db-1` |

#### Alerts that come later

| alert | times | what changes | latest, UTC |
| --- | --- | --- | --- |
| **ReplicationLag** `instance=db-2, severity=warning, team=db` | 1 | `db-slack` 40m later: inhibited by `inhibit_rules[0]` (`alertmanager.yml:18:5`) while `alertname=NodeDown, instance=db-2, severity=critical, team=infra` fires | 2026-12-09 11:05 |

#### Notifications each receiver gets

| receiver | integration | before | after | change |
| --- | --- | --- | --- | --- |
| `db-pager` | pagerduty | 6 | 0 | -6 |
| `db-slack` | slack | 2 | 5 | +3 |
| `infra-slack` | slack | 4 | 2 | -2 |
| **all receivers** |  | 183 | 178 | -5 |

1 other gets as many as before.
```

- Each table has at most 50 rows, the worst first. A line below it says how many it leaves out.
- The labels are those of real alerts, so anyone who can read the pull request sees them.

The [GitHub Action](github-action.md#replay) posts this report for you.

### A Prometheus that needs a login { #replay-login }

For a token or a tenant, a header is enough:

```bash
amlint replay main.yml alertmanager.yml --prometheus https://mimir.example.com/prometheus \
  --header "Authorization: Bearer $TOKEN" --header "X-Scope-OrgID: team-a"
```

Other users of the machine can see the arguments of a command. To keep a secret out of them, or
for a password or a private CA, use a file:

```yaml
# http.yml
basic_auth:
  username: "123456"
  password_file: grafana-token   # next to this file
http_headers:
  X-Scope-OrgID:
    values: [team-a]
tls_config:
  ca_file: ca.pem
```

```bash
amlint replay main.yml alertmanager.yml --prometheus https://prometheus.example.com \
  --http-config http.yml
```

It is the file `amtool` and `promtool` read with `--http.config.file`, so you may have one
already. amlint reads these keys, and stops at any other, such as `oauth2`:

| Key | What amlint reads in it |
|-----|-------------------------|
| `basic_auth` | `username`, `password`, or `username_file`, `password_file` |
| `authorization` | `credentials` or `credentials_file`, and `type` (default `Bearer`) |
| `bearer_token`, `bearer_token_file` | The old way to write `authorization` |
| `http_headers` | `values`, `secrets` or `files` for each header |
| `tls_config` | `ca_file` or `ca`, `cert_file` with `key_file`, `insecure_skip_verify` |
| `follow_redirects`, `proxy_from_environment` | Both are on unless they say `false` |

- With both flags, a `--header` replaces the same header from the file.
- A redirect to another host, such as a login page, doesn't get the login.
- A proxy comes from `HTTPS_PROXY` and `NO_PROXY`, as for most tools.

### Replay in CI without access to Prometheus { #replay-export }

Save the history where Prometheus can be reached, for example in a nightly job:

```bash
amlint replay --prometheus http://prometheus:9090 --days 30 --export alerts.json
```

Then replay from the file, on any machine:

```bash
amlint replay main.yml alertmanager.yml --history alerts.json
```

!!! warning "The file holds production data"
    `alerts.json` has the labels of every alert that fired, with their values: host names,
    namespaces, customer names, whatever your rules put there. Keep it as private as
    Prometheus itself. Don't commit it to a public repository or upload it as a public build
    artifact. The address of Prometheus is not in it.

### What replay can't see { #replay-limits }

- **`external_labels` and `alert_relabel_configs`.** Prometheus applies both when it sends an
  alert, so `ALERTS` doesn't have them. If your routes match on an external label such as
  `cluster`, replay treats it as missing.
- **Alerts shorter than the step.** An alert that started and stopped between two looks isn't
  counted, and one that paused for less than a step counts once. Use a smaller `--step`.
- **Rules evaluated less often than every 5 minutes.** Prometheus shows a sample for only 5
  minutes, unless `--query.lookback-delta` says otherwise. With `interval: 10m` on a rule
  group, an alert that fires all the time seems to stop between evaluations. Replay then
  counts it once per evaluation, with more notifications than you got, and in the gaps it
  doesn't inhibit other alerts. A smaller `--step` doesn't help.
- **Silences.** Past silences aren't replayed: an alert somebody had silenced counts as
  delivered, and so do its notifications.
- **What happened before the history.** An alert that was already firing when the history starts
  is taken to start then.
- **Restarts and failures.** Notifications are counted as if one Alertmanager ran all the time
  and every delivery worked.
- **More than Prometheus keeps.** Its default retention is 15 days. The first line of the
  output shows when the first alert was seen.
- **A login with OAuth 2.0.** Get a token first, and pass it as a
  [header](#replay-login).

## Run amlint in CI { #ci-integration }

The [GitHub Action](github-action.md) does all of this for GitHub with a few inputs. To run
the CLI yourself:

### Fail the build on findings

```yaml
# .github/workflows/alertmanager.yml
name: Lint Alertmanager config

on: [push, pull_request]

jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: pip install amlint
      - run: amlint check alertmanager.yml --strict
```

`--strict` fails the build on WARN findings too. For a report that never fails the build,
use `--exit-zero` instead.

### Exit codes { #exit-codes }

| Command | `0` | `1` | `2` |
|---------|-----|-----|-----|
| `check` | No ERROR findings (WARN and INFO pass unless `--strict`) | An ERROR finding, or a WARN with `--strict` | Input can't be read (see below) |
| `diff` | No new findings | A new finding, or with `--fail-on-lost` an alert that loses a receiver | Input can't be read, or with `--fail-on-lost` the routing can't be compared |
| `replay` | No alert loses a receiver | An alert loses a receiver | Input can't be read, a config can't be simulated, or there is no alert history |
| `test` | Every case passes and coverage meets `--fail-under` | A case fails or has an unknown key, or coverage is below `--fail-under` | Input can't be read, the config can't be simulated, or the tests file isn't a list of cases |
| `route` | The alert was routed, delivered or not | — | Input can't be read, the config can't be simulated, or a label isn't `label=value` |
| `why` | The alert fires, notified or not | No alert with these labels fires | Alertmanager can't be read, its config can't be simulated, a label isn't `label=value`, or there is no such receiver |
| `preview` | The messages are shown, or the alert reaches no Slack receiver | A template of a message fails | Input can't be read, the config can't be simulated, a template file doesn't parse, or there is no such receiver |
| `tree` | Always, findings or not | — | No root route, or input can't be read |
| `fix` | Done, or with `--diff`, nothing to change | With `--diff`: something to change | Input can't be read |

"Input can't be read" means: file not found or not readable, a directory instead of a file, YAML
that doesn't parse, a file that isn't an Alertmanager config in the format given or detected, a
[running Alertmanager](#running) that doesn't answer or needs a login, or,
for `check --rules`, a glob that matches no files or a rule file that can't be read. `--exit-zero`
turns `1` into `0`, but not `2`. To check a whole directory, use a glob:
`amlint check k8s/*.yml`.

### Annotate the PR diff { #github-annotations }

`--format github` prints
[workflow commands](https://docs.github.com/en/actions/reference/workflow-commands-for-github-actions)
that GitHub shows as annotations on the PR diff. You don't need SARIF or Code Scanning:

```yaml
- name: Lint Alertmanager config
  run: amlint check alertmanager.yml --strict --format github
```

```
::error file=alertmanager.yml,line=6,col=7,title=amlint undefined-receiver::Route references receiver 'db-pager' which is not defined in receivers. Alertmanager refuses to load this config. (route.routes[1])
::notice file=alertmanager.yml,line=1,col=1,title=amlint global-resolve-timeout-missing::global.resolve_timeout is not set, so Alertmanager uses 5m. It only applies to alerts sent without an end time; Prometheus always sets one. (global)
```

ERROR becomes `::error`, WARN `::warning` and INFO `::notice`. Paths are made relative to
`$GITHUB_WORKSPACE`, so annotations land on the right file even when you pass an absolute
path. Exit codes are the same as for text output.

### Upload to GitHub Code Scanning { #sarif-github-code-scanning }

SARIF output lets GitHub Code Scanning show findings on the PR diff, on the line each finding
points at. The job needs the `security-events: write` permission:

```yaml
- name: Run amlint
  run: amlint check alertmanager.yml --format sarif --exit-zero > results.sarif

- name: Upload to GitHub Code Scanning
  uses: github/codeql-action/upload-sarif@v4
  with:
    sarif_file: results.sarif
```

`--exit-zero` keeps the upload step running when amlint finds errors. Fail the build in a
separate `amlint check` step.

### Show findings in a GitLab merge request { #gitlab }

`--format gitlab` prints a [Code Quality](https://docs.gitlab.com/ci/testing/code_quality/) report.
GitLab shows in the merge request which findings are new and which are fixed:

```yaml
# .gitlab-ci.yml
amlint:
  image: python:3.12-slim
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
  script:
    - pip install amlint
    - amlint check alertmanager.yml --format gitlab --exit-zero > gl-code-quality-report.json
    - amlint check alertmanager.yml --strict
  artifacts:
    reports:
      codequality: gl-code-quality-report.json
```

The first `amlint check` writes the report. The second prints the findings in the job log and fails
the job.

**Good to know**

- The job has to run on the default branch too. GitLab compares the two reports, and without one from
  the default branch the merge request shows no findings.
- A finding stays the same one when lines move or a route is added above it.
- ERROR becomes `critical`, WARN `major` and INFO `info`.
- Findings on the lines of the diff need GitLab Ultimate. The list in the merge request doesn't.

### Show routing tests as a test report { #junit }

`amlint test --format junit` prints JUnit XML, which GitLab, Jenkins, CircleCI, Azure DevOps and others
read. For GitLab, add this job next to the one above:

```yaml
routing-tests:
  image: python:3.12-slim
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
  script:
    - pip install amlint
    - amlint test alertmanager.yml routing-tests.yml --format junit > routing-tests.xml
  artifacts:
    when: always
    reports:
      junit: routing-tests.xml
```

A case that fails says what it expected and which routes matched:

```xml
<testcase classname="alertmanager.yml" name="db alerts page the db team" file="routing-tests.yml" line="1">
  <failure message="expected db-pager, got db-slack">labels:    team=db, severity=critical
expected:  db-pager
actual:    db-slack
  - db-pager  expected, not delivered
  + db-slack  delivered, not expected
routes:    route.routes[0]</failure>
</testcase>
```

- A case that amlint can't run, such as one with a misspelled key, is an `<error>`.
- Cases with the same name get a number, as in `db alerts (2)`. GitLab would show only one of them.
- With [`--coverage` or `--fail-under`](#coverage) there is one more test, `route coverage`. It lists
  the routes no case reaches, and fails when the coverage is below `--fail-under`.

### Catch regressions on a PR { #in-ci-pr-check }

```yaml
- name: Check for regressions
  run: |
    git show origin/main:alertmanager.yml > /tmp/main.yml
    amlint diff /tmp/main.yml alertmanager.yml
```

To get the routing diff as a PR comment, use the GitHub Action's
[`diff-base`](github-action.md#routing-diff-as-a-pr-comment) input.

## Rewrite deprecated syntax { #fix }

`amlint fix` rewrites the syntax Alertmanager has deprecated. `match:` and `match_re:` become
`matchers:`, an inhibition rule's `source_match:` and `target_match:` become
`source_matchers:` and `target_matchers:`, and the top-level `mute_time_intervals:` list
becomes `time_intervals:`.

```bash
amlint fix alertmanager.yml          # rewrite the file
amlint fix --diff alertmanager.yml   # print the changes, write nothing
```

```console
$ amlint fix --diff alertmanager.yml
  ✔ fixed  [deprecated-match]  ·  alertmanager.yml:4:7  ·  route.routes[0].match
  ✔ fixed  [deprecated-match]  ·  alertmanager.yml:9:7  ·  route.routes[1].match
  ✔ fixed  [deprecated-match]  ·  alertmanager.yml:19:5  ·  inhibit_rules[0].source_match
  ✔ fixed  [deprecated-match]  ·  alertmanager.yml:20:5  ·  inhibit_rules[0].target_match
--- alertmanager.yml
+++ alertmanager.yml
@@ -1,12 +1,11 @@
 route:
   receiver: default
   routes:
-    - match:
-        team: db        # the database team
-      match_re:
-        service: pg-.*|mysql
+    - matchers:
+        - team="db"  # the database team
+        - service=~"pg-.*|mysql"
       receiver: db-pager
-    - match: {team: web}
+    - matchers: [team="web"]
       receiver: web
 receivers:
   - name: default
@@ -16,6 +15,6 @@
   - name: web
     webhook_configs: [{url: http://alerts.example.com/web}]
 inhibit_rules:
-  - source_match: {severity: critical}
-    target_match: {severity: warning}
+  - source_matchers: [severity="critical"]
+    target_matchers: [severity="warning"]
     equal: [alertname]
```

**Good to know**

- Before it writes, amlint reads the new config back and checks that every route and
  inhibition rule has the same matchers as before, and that nothing else changed. When it
  can't make such a change, it leaves that spot as it was and prints `✗ left`.
- Only the rewritten keys change. Comments on the `match:` entries move to the new ones.
- `--diff` exits `1` when there is something to change, so CI can require the new syntax.
- It rewrites plain configs and Helm values. A config inside a Secret,
  a ConfigMap or a Mimir string is checked, but not rewritten.
- `# amlint: disable=deprecated-match` comments and `ignore:` in the
  [project config](#project-config) keep a spot as it is.
- `amlint fix -` reads the config from stdin and prints the fixed config.

The [editor](#lsp) offers the same rewrite as a quick fix.

## See findings in your editor { #lsp }

`amlint lsp` is a language server. Your editor starts it and shows amlint's findings as you
type, on the lines `amlint check` reports. You don't run it yourself.

- **Findings** come from the editor buffer, so you don't have to save first. Each check code
  links to its docs.
- **Hover on a route** shows its matchers, receiver, `group_by` and timings, where each
  value comes from, and an example alert that ends there. It is the same simulation as
  [`route`](#route).
- **Hover on an entry of `slack_configs`** shows the message it sends, with your unsaved changes in
  the config and the template files. It is the same as [`preview`](#preview) for an example alert.
- **Quick fixes** rewrite deprecated syntax the way [`fix`](#fix) does, or add
  `# amlint: disable=<code>` to the line, or `# amlint: disable-file=<code>` to the top of the
  file.
- **Template files** (`.tmpl`) show `bad-template-file`, `undefined-template` and
  `template-unknown-field` on the line where the problem is, for every config in the
  workspace folder whose `templates:` globs load the file. A template file no config loads
  gets its syntax errors only, if it uses Alertmanager's data (`.Alerts`, `.CommonLabels`
  and the like); other `.tmpl` files get nothing.

It reads every format `check` reads. YAML files without an Alertmanager config, such as
Kubernetes manifests, get no findings.

`ignore` and `severity` come from the [project config](#project-config) in the workspace
folder, or next to the file when it isn't in one. The `--rules` checks don't run in the
editor.

Setup for VS Code, Neovim and Helix: [Editors](editors.md).

## Look up a check

### List all checks { #list }

```bash
amlint list
```

Prints every check code with its level, a one-line description, and a ✓ in the `amtool`
column when `amtool check-config` catches it too. Those are configs Alertmanager refuses to
load. The rest load fine but don't behave as intended. Details for each check are in
[Checks](checks/index.md).

### Explain one check { #explain }

```bash
amlint explain undefined-receiver
amlint explain inhibit-no-equal
```

Shows the check's level, whether amtool catches it, why it matters, and a bad and a fixed
example. Useful when a finding is unfamiliar, or for onboarding. An unknown code exits `2`
and lists the valid ones.

## Start a new config { #init }

`init` prints a minimal valid `alertmanager.yml` to start from:

```bash
amlint init > alertmanager.yml
```
