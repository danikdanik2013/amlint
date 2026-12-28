# Roadmap

Where amlint is going after 0.8.6, release by release. This is a plan, not a promise: items
can move between releases or drop out. Want to work on one? Open an issue first, so two
people don't build the same thing.

Last updated: 2026-12-28.

## 0.9: proof on your real alerts

See what a config change does to the alerts you really get, and what their notifications
will look like.

- **`amlint replay`, the main feature.** Run the alerts that really fired through a new
  config before you merge it:
  `amlint replay old.yml new.yml --prometheus http://prometheus:9090 --days 30`.
  `amlint diff` shows which alerts *could* go somewhere else; replay shows which ones *would
  have*, such as three critical alerts that no longer reach PagerDuty. The history comes from
  the `ALERTS` series Prometheus already stores.
    - Who gets what, and when: receivers, inhibition and time intervals for each alert, until
      it resolves.
    - How many notifications each receiver gets, with `group_by`, `group_wait`,
      `group_interval` and `repeat_interval`.
    - An export to a file, for CI that can't reach Prometheus.
    - A Prometheus that needs a login: a token, a password, a tenant header such as
      `X-Scope-OrgID`, or a private CA.
    - The result as a pull-request comment, from the GitHub Action too.
- **A stricter `amlint diff`.** A flag that fails CI when an alert loses a receiver. And a new
  inhibit rule that can mute alerts shows up among the routing changes.
- **Routing at a given time.** "Who gets this alert at 3 am on a Sunday?" With
  `amlint route --at` and `time:` in the tests file.
- **Typos in the tests file are errors.** A test with `inhibitted: true` fails, instead of
  passing without checking anything.
- **Slack previews.** See the message a template produces, in VS Code and the playground,
  before it's sent. amlint checks templates today but doesn't run them, so this needs a Go
  template evaluator.
- **A running Alertmanager.** `amlint check http://alertmanager:9093` reads the loaded config
  through its API, and `amlint diff http://alertmanager:9093 alertmanager.yml` shows drift between
  the repository and what actually runs.
- **`amlint why`: "why didn't I get paged?"** For an alert in a running Alertmanager, it
  shows the route it took and what held it back: an inhibition, a silence or a time interval.
- **Policies in `.amlint.yml`, no code.** For example: every `severity=critical` alert
  reaches a PagerDuty receiver, every `group_by` includes `alertname`, no `repeat_interval`
  over 12h. Checked with the same routing simulation as `amlint route`.
- **Matcher parsing modes and versions.** Mirror Alertmanager's `utf8-strict-mode` and
  `classic-mode` feature flags, and add `--alertmanager-version` for checks that depend on it.
- **CI formats:** `--format gitlab` for GitLab Code Quality, and `amlint test --format junit`
  for test reports.

**0.9 is ready to release when:**

- Everything above works and is documented, with examples that are true for the CLI.
- The [differential tests](docs/fidelity.md) compare grouping and timings with a real
  Alertmanager, so replay's notification counts can be trusted.
- Slack previews give the same text as `amtool template render` for the same template and
  alerts.
- The docs say what replay can't see: `external_labels` and `alert_relabel_configs`, alerts
  shorter than the query step, and past silences.
- There are no new runtime dependencies, and Python 3.9 still works.
- A VS Code extension with the preview is on the Marketplace and Open VSX.

## 1.0: a stable contract

1.0 is less about new features and more about a promise not to break what works.

- **Stable without a major release:** check codes (renamed only with an alias), the JSON and
  SARIF output (with a published JSON Schema), exit codes, and the formats of `.amlint.yml`
  and of the tests file.
- **JSON Schemas for `.amlint.yml` and the tests file in SchemaStore**, so
  yaml-language-server completes and checks them.
- **Written policies:** which Alertmanager versions are supported, and how long a deprecated
  check code or flag keeps working.
- **Python API, or not:** either document `lint()`, `load_input()` and `Router` as public, or
  say amlint is CLI only.
- **Supply chain:** a signed Docker image (cosign), an SBOM, and multi-arch images.
- **Distribution:** Homebrew core instead of the tap, and conda-forge.
- **Docs per version** (mike), and the `Development Status :: 5 - Production/Stable`
  classifier.
- **Quiet on real configs:** run amlint on dozens of public configs (Helm charts,
  kube-prometheus) and fix the noise before the release.
