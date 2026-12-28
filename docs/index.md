# amlint

**A linter for Prometheus Alertmanager configs that finds the bugs nothing else complains about.**

`amtool check-config` tells you whether your config is *valid*. amlint tells you whether it
*does what you meant*. Does every alert reach someone? Can every route actually match? Does an
inhibit rule mute far more than you think? Configs with these bugs load fine and Alertmanager
runs without a warning, while alerts quietly go to the wrong place, or nowhere.

[Try it in your browser](playground/index.md){ .md-button .md-button--primary }
[Install](install.md){ .md-button }

The playground runs amlint inside the page, so your config never leaves your machine.

## In 30 seconds

```bash
pip install amlint
amlint check alertmanager.yml
```

```
  ✖  ERROR  [undefined-receiver]  ·  alertmanager.yml:7:7  ·  route.routes[1]
     Route references receiver 'pager' which is not defined in receivers.
     Alertmanager refuses to load this config.

  ⚠  WARN   [unreachable-route]  ·  alertmanager.yml:6:7  ·  route.routes[0]
     Catch-all route (no matchers) with continue:false will intercept all alerts
     — 1 subsequent sibling(s) are unreachable.

  ✖ 1 error  ·  ⚠ 1 warning
```

Each finding names the check, the exact spot in your file and what will go wrong. The exit
code is `1` on any error, so CI fails. Add `--strict` to fail on warnings too. To see how to
fix a finding, run `amlint explain <check>`, for example `amlint explain unreachable-route`.

## What you can do with it

| I want to… | Run | Read more |
|---|---|---|
| Find problems in a config | `amlint check alertmanager.yml` | [Usage](usage.md) |
| See where an alert would go | `amlint route alertmanager.yml team=db severity=critical` | [Usage](usage.md#route) |
| Check whether an alert gets muted | `amlint route … --firing alertname=NodeDown` | [Usage](usage.md#route) |
| See who gets an alert at 3 am on a Sunday | `amlint route … --at 'sunday 03:00'` | [Usage](usage.md#at) |
| Write unit tests for routing | `amlint test alertmanager.yml tests.yml` | [Usage](usage.md) |
| See what a change does to routing | `amlint diff old.yml new.yml` | [Usage](usage.md) |
| See whether Alertmanager runs the config in your repository | `amlint diff http://alertmanager:9093 alertmanager.yml` | [Usage](usage.md#running) |
| See why an alert that fires pages nobody | `amlint why http://alertmanager:9093 alertname=DiskFull` | [Usage](usage.md#why) |
| See the Slack message an alert sends | `amlint preview alertmanager.yml alertname=DiskFull` | [Usage](usage.md#preview) |
| Catch routes for alerts that don't exist | `amlint check … --rules 'rules/*.yml'` | [Prometheus rules](checks/rules.md) |
| Check for the Alertmanager you run, not the newest | `amlint check … --alertmanager-version 0.32` | [Usage](usage.md#alertmanager-version) |
| Make sure every critical alert pages somebody | `amlint check …` with `policies:` in `.amlint.yml` | [Usage](usage.md#policies) |
| Rewrite deprecated `match:` syntax as `matchers:` | `amlint fix alertmanager.yml` | [Usage](usage.md#fix) |
| Lint a Secret, Helm values or Mimir config | `amlint check alertmanager-secret.yaml` | [Kubernetes, Grafana & Mimir](kubernetes.md) |
| Lint Grafana Alerting's notification policies | `amlint check provisioning/alerting/*.yaml` | [Grafana Alerting](kubernetes.md#grafana) |
| Get findings and a routing diff on every PR | the GitHub Action | [GitHub Action](github-action.md) |
| See findings in your editor as you type | `amlint lsp`, started by the editor | [Editors](editors.md) |

## What it catches

There are 52 checks. 28 of them find configs that amtool accepts but that don't behave the
way you expect, or use syntax Alertmanager has deprecated:

- **Alerts that reach nobody.** A route points at a receiver with no integration, or a
  catch-all route sits above more specific ones.
- **Routes that can never match.** An earlier sibling route catches every alert first.
- **Notification templates that break when they're sent**: a missing `}`, a template name
  with a typo, or `.Labels` where the data has `.CommonLabels`.
- **Inhibit rules that mute too much.** No `equal` labels, or rules that mute each other.
- **Timings that contradict themselves.** For example, `group_wait` longer than `group_interval`.
- **Time intervals that never apply, or always do**, so a route never sends anything.
- **Matchers Alertmanager reads differently than you do.** For example, `code=~[0-9]{3}`
  without quotes loses its closing brace.
- **Routes for alerts that don't exist.** With `--rules`, a typo in an `alertname` stops
  being silent.
- **Deprecated syntax** such as `match:`, which [`amlint fix`](usage.md#fix) rewrites.
- **Your team's own rules**, once you write them in [`.amlint.yml`](usage.md#policies): critical
  alerts reach PagerDuty, staging never pages, no `repeat_interval` over 12 hours.
- **Secrets in plain text**: API keys and webhook URLs written into the config instead of
  read from a file.

The other 24 repeat what amtool already rejects, so one tool gives you one report.
[See all checks](checks/index.md).

## Why not just amtool?

Keep it. amtool is the reference for "is this config valid?", and amlint agrees with it
there. amlint adds what comes after that question:

| | amtool | amlint |
|---|:-:|:-:|
| Rejects invalid configs | ✅ | ✅ |
| Finds valid configs that misroute or over-mute alerts | — | ✅ |
| Where does one alert go? | ✅ | ✅ |
| A file of routing tests in CI, with route coverage | — | ✅ |
| Is this alert muted while that one fires? | — | ✅ |
| What does this change do to routing? | — | ✅ |
| Kubernetes, Helm, Mimir, AlertmanagerConfig and Grafana input | — | ✅ |
| PR annotations, SARIF, JSON, Markdown output | — | ✅ |

The simulation of routing, inhibition and notifications is
[checked in CI against real Alertmanager releases](fidelity.md), so `amlint route`,
`amlint test` and `amlint replay` give the same answers Alertmanager would.
