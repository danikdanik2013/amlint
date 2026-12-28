# GitHub Action

Run amlint on every push and pull request with one workflow step. Findings show up as
annotations on the pull request diff, the job fails on errors, and the action can post a
comment that shows which alerts a change routes differently.

## Quickstart

```yaml
# .github/workflows/alertmanager.yml
name: Lint Alertmanager config

on: [push, pull_request]

jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: danikdanik2013/amlint@v0.9.0
        with:
          config-path: alertmanager.yml
```

Each finding becomes an annotation on the line it points at. The job fails on ERROR
findings; add `strict: true` to fail on WARN findings too.

`config-path` can be a plain `alertmanager.yml` or any file from
[Kubernetes & Mimir](kubernetes.md): a Secret, Helm values, a Mimir config or
`AlertmanagerConfig` resources. amlint detects the format from the content.

## Inputs

| Input | Default | What it does |
|---|---|---|
| `config-path` | required | The file to lint (one file) |
| `strict` | `false` | Fail on WARN as well as ERROR (`--strict`) |
| `ignore` | `""` | Comma-separated check codes to skip (`--ignore`) |
| `only` | `""` | Comma-separated check codes to run, and no others (`--only`) |
| `format` | `github` | `github`: findings become annotations. `text`: the console report in the job log |
| `sarif` | `false` | Also upload findings to GitHub code scanning as SARIF ([below](#with-code-scanning-annotations)) |
| `diff-base` | `""` | Git ref to compare `config-path` against; posts the routing diff as a PR comment ([below](#routing-diff-as-a-pr-comment)) |
| `fail-on-lost` | `false` | Also fail the job if an alert loses a receiver compared with `diff-base` ([below](#fail-on-lost)) |
| `replay-history` | `""` | File with the alerts that really fired; the PR comment shows which of them lose a receiver ([below](#replay)) |
| `replay-prometheus` | `""` | Address of a Prometheus to read them from, in place of a file |
| `replay-days` | `""` (30) | How many days back to read from Prometheus |
| `replay-headers` | `""` | Headers for Prometheus, one `Name: value` per line: a token, a tenant |
| `replay-http-config` | `""` | File with the [login for Prometheus](usage.md#replay-login) |
| `github-token` | `github.token` | Token used to post the PR comment |
| `version` | `""` (latest) | amlint version to install from PyPI, e.g. `0.9.0` ([below](#pinning-a-version)) |

## Post the routing diff on pull requests { #routing-diff-as-a-pr-comment }

Set `diff-base` to the pull request's base commit. The action then compares your config with
its version at that commit, using
[`amlint diff --format markdown`](usage.md#markdown-report), and posts the result as one PR
comment. Each push updates the same comment. When routes changed, the comment includes a
diagram of them.

```yaml
# .github/workflows/alertmanager.yml
name: Lint Alertmanager config

on: [push, pull_request]

permissions:
  contents: read
  pull-requests: write   # to create and update the comment

jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0   # the base commit has to be in the checkout
      - uses: danikdanik2013/amlint@v0.9.0
        with:
          config-path: alertmanager.yml
          diff-base: ${{ github.event.pull_request.base.sha }}
```

The comment has a summary line, then the label sets (combinations of alert labels) whose
receivers changed, changed `group_by` and timings,
[inhibit rules](usage.md#diff-inhibition) that now inhibit more or fewer alerts, and new and fixed
findings with their `file:line:col`. Sections with nothing in them are left out. For example:

> ### amlint diff
>
> **2 routing changes** · **1 loses a receiver** · no new findings · 0 fixed · 0 unchanged · 6 label sets checked
>
> #### Receivers
>
> | labels | before | after |
> | --- | --- | --- |
> | `team=db, severity=critical` | `pagerduty-db` | `slack-db` |
>
> #### Grouping and timings
>
> | labels | receiver | setting | before | after |
> | --- | --- | --- | --- | --- |
> | `team=infra` (+1 similar) | `infra-slack` | `group_wait` | `30s` | `10s` |
>
> <sub>Compared with `alertmanager.yml` at 3f2c1a9d8e7b. Updated on every push.</sub>

`(+1 similar)` means one more label set has exactly the same change.

How it behaves:

- **Pull requests only.** It runs on `pull_request` and `pull_request_target` events. On
  other events, such as a push, the step is skipped.
- **One comment.** The comment starts with a hidden `<!-- amlint-routing-diff -->` marker,
  which is how the action finds it again. It posts with `curl` and the GitHub REST API, with
  no third-party actions.
- **New config.** If the file doesn't exist at the base commit, it is new in the PR. The
  diff runs against an empty config, so every finding is new and every receiver was
  `(none)` before.
- **No change.** If the file is the same as at the base and there is no comment yet,
  nothing is posted. An existing comment is still updated, so it doesn't go stale after a
  revert.
- **Job summary.** The report is also written to the job summary. Look there on pull
  requests from forks: their `GITHUB_TOKEN` is read-only, so the comment can't be posted,
  and the step logs a warning instead of failing.
- **Never fails on findings.** The routing diff is informational, unless you set
  [`fail-on-lost`](#fail-on-lost). If `amlint diff` can't read a config, the step logs a warning
  and posts nothing.
- **Needs the base commit.** If the base commit isn't in the checkout, the step fails and
  says how to fix it. `fetch-depth: 0` is the simplest fix. Fetching only the base commit
  works too:

    ```yaml
          - uses: actions/checkout@v7
          - run: git fetch --no-tags --depth=1 origin ${{ github.event.pull_request.base.sha }}
    ```

- `ignore` and `only` apply to the findings in the comment too.
- A report longer than GitHub allows in a comment is cut at 65,000 characters. Run
  `amlint` locally for the rest, or see the job summary.

### Fail the job when an alert loses a receiver { #fail-on-lost }

The comment is easy to scroll past. With `fail-on-lost: true` the job fails if some alert no longer
goes to a receiver it went to before, as with
[`amlint diff --fail-on-lost`](usage.md#fail-on-lost):

```yaml
      - uses: danikdanik2013/amlint@v0.9.0
        with:
          config-path: alertmanager.yml
          diff-base: ${{ github.event.pull_request.base.sha }}
          fail-on-lost: true
```

- The comment is posted first, so it shows what was lost.
- With a [replay](#replay), the job also fails if an alert that really fired loses a receiver. That
  includes alerts that a new inhibit rule or time interval would have stopped.
- It also fails if the routing can't be compared. A replay that can't read its alerts only logs a
  warning.
- A change that moves alerts on purpose fails too. If the check is required in your repository,
  somebody has to be able to merge past it.

## Show the alerts that really fired { #replay }

The routing diff shows which alerts *could* go elsewhere. The action can also take the alerts that
fired in the last 30 days, run them through both versions of the config with
[`amlint replay`](usage.md#replay), and show at the top of the same comment which of them would
have lost a receiver:

```yaml
      - uses: danikdanik2013/amlint@v0.9.0
        with:
          config-path: alertmanager.yml
          diff-base: ${{ github.event.pull_request.base.sha }}
          replay-prometheus: https://prometheus.example.com
          replay-headers: |
            Authorization: Bearer ${{ secrets.PROMETHEUS_TOKEN }}
            X-Scope-OrgID: team-a
```

The comment then starts like this:

> ### amlint replay
>
> **3 alerts lose a receiver** · 0 only gain one · 4 unchanged
>
> 7 alerts fired from 2026-11-22 19:30 to 2026-12-22 19:30 UTC, the first at 2026-11-23 19:30.
>
> #### Alerts that lose a receiver
>
> | alert | times | what changes | latest, UTC |
> | --- | --- | --- | --- |
> | **PostgresDown** `env=prod, severity=critical, team=db` | 3 | no longer `db-pager`<br>now `db-slack` | 2026-12-20 03:12, `instance=db-1` |

!!! warning "The comment shows production data"
    It has labels of alerts that really fired, such as host names, and so does the job summary.
    In a public repository everyone can read them.

If the runner can't reach Prometheus, [export the alerts](usage.md#replay-export) where it can be
reached, and get the file in a step before this one. Give its path as `replay-history` in place of
`replay-prometheus`:

```yaml
          replay-history: alerts.json
```

- **It needs `diff-base`**, the version of the config to compare with, and amlint `0.9.0`.
- **It doesn't fail the job**, unless you set [`fail-on-lost`](#fail-on-lost). If it can't read the
  alerts, the comment says that they weren't replayed, and the log says why.
- **Pull requests from forks** don't get secrets, so a Prometheus with a login refuses them.
- **No change, no replay.** If the config is the same as at the base, Prometheus isn't asked.
- For a password, a private CA or a client certificate, write a
  [login file](usage.md#replay-login) and give its path as `replay-http-config`.

## Upload to code scanning { #with-code-scanning-annotations }

To also see findings in the repository's **Security** tab, turn on `sarif`. The repository
needs GitHub code scanning (free for public repositories).

```yaml
jobs:
  lint:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      security-events: write
    steps:
      - uses: actions/checkout@v7
      - uses: danikdanik2013/amlint@v0.9.0
        with:
          config-path: alertmanager.yml
          sarif: true
```

- The SARIF upload runs even when the check finds problems, so code scanning shows them on
  the same run that fails.
- The job still fails on ERROR findings. To get code scanning annotations only, without the
  `github` format's annotations, also set `format: text`.
- `ignore` and `only` apply to the SARIF upload too.

## Pin the amlint version { #pinning-a-version }

By default the action installs the latest amlint from PyPI, so a new release with new
checks can start failing your build. To choose when you upgrade, set `version`:

```yaml
      - uses: danikdanik2013/amlint@v0.9.0
        with:
          config-path: alertmanager.yml
          version: '0.9.0'
```

Don't pin below `0.4.1`: the default `format: github` needs `0.4.0`, and `diff-base` needs
`0.4.1`. The formats on the [Kubernetes & Mimir](kubernetes.md) page need `0.5.0` or later, and the
**Changed routes** diagram in the PR comment needs `0.6.0`. The `replay-` inputs and
`fail-on-lost` need `0.9.0`.

## Limits

- `config-path` takes one file. To lint several, add a step per file.
- There are no inputs for `--input-format`, `--matcher-strategy` or `--rules`. If you need
  them, install amlint and run it yourself:

    ```yaml
          - uses: actions/setup-python@v7
            with:
              python-version: '3.12'
          - run: pip install amlint
          - run: amlint check values.yaml --input-format helm --format github
    ```
