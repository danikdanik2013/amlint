# AGENTS.md

Guidance for AI coding agents working in this repository. For humans, see
[CONTRIBUTING.md](CONTRIBUTING.md); for using amlint itself, see [README.md](README.md) and
[docs/llms.txt](docs/llms.txt).

## What this is

amlint is a Python CLI that lints Prometheus Alertmanager configs and simulates their
routing and inhibition. It is published to PyPI (`amlint`), as a Docker image
(`ghcr.io/danikdanik2013/amlint`), as a GitHub Action (`action.yml`) and as a Homebrew
formula (`Formula/amlint.rb`). A VS Code extension in `editors/vscode/` runs `amlint lsp`;
it is on the Marketplace as `dpyly.amlint`, published by workflows that a maintainer starts by
hand (`editors/vscode/PUBLISHING.md`).
Runtime dependencies are only PyYAML and Rich, and it supports Python 3.9+, so don't use
newer syntax or add dependencies casually.

## Layout

| Path | What lives there |
|---|---|
| `amlint/cli.py` | argparse CLI: `check`, `diff`, `replay`, `tree`, `route`, `why`, `preview`, `test`, `init`, `list`, `explain`, `lsp`, and the output formats |
| `amlint/linter.py` | every check (`check_*` functions) and `lint()`, which runs them |
| `amlint/explains.py` | `amlint explain` text per check code, `ALSO_CAUGHT_BY_AMTOOL`, and each check's docs page (`_DOCS_PAGES`) |
| `amlint/lsp.py` | `amlint lsp`: the language server (diagnostics, hover on routes and Slack messages, quick fixes), standard library only |
| `amlint/routing.py` | the Alertmanager routing and inhibition simulation behind `route`, `test` and `diff` |
| `amlint/history.py`, `amlint/replay.py` | `amlint replay`: the alerts that fired, from Prometheus' HTTP API or an exported file, and who gets each under two configs |
| `amlint/markdown.py`, `amlint/replay_markdown.py` | `--format markdown` of `diff` and `replay`, the reports for a PR comment |
| `amlint/reports.py` | the reports for CI servers: `check --format gitlab` and `test --format junit` |
| `amlint/live.py` | the API of a running Alertmanager: the config it has loaded, when a command gets its address in place of a file, and the alerts that fire |
| `amlint/why.py` | `amlint why`: what keeps the alerts of a running Alertmanager from their receivers |
| `amlint/preview.py` | `amlint preview`: the Slack messages some alerts send, rendered as Alertmanager's notifier does, and Slack's formatting |
| `amlint/gorender.py` | runs Go templates (text/template/exec.go) with Alertmanager's functions and its own templates for Slack; `CannotRun` for what it leaves out |
| `amlint/govalues.py`, `amlint/gotime.py` | the values templates work on, printed as Go prints them (fmt, encoding/json, strconv), and Go's times and durations |
| `amlint/httpconfig.py` | requests to Prometheus and Alertmanager and their login: `--header`, and the `--http-config` file, read the way amtool and promtool read it |
| `amlint/notifications.py` | grouping, timings and the notification log, simulated over time: who gets each alert in `replay`, when, and the notification counts |
| `amlint/implication.py` | matcher implication for `shadowed-route` and `inhibition.py` |
| `amlint/inhibition.py` | what the inhibit rules of two configs do differently, for `diff` |
| `amlint/formats.py` | input formats: Secret, ConfigMap, Helm values, Mimir/Cortex, AlertmanagerConfig |
| `amlint/grafana.py` | Grafana Alerting provisioning files, exports and Alertmanager config, read as a config |
| `amlint/keys.py` | every key Alertmanager has at each place, the version it came with, and the type of the ones amlint checks |
| `amlint/target.py` | the Alertmanager a config is for: `--alertmanager-version` and `--matcher-mode`, read by the checks and the simulation where versions differ |
| `amlint/values.py` | the checks `bad-value` and `unknown-key`, and the config without what Alertmanager can't read, which everything else works on |
| `amlint/policies.py` | `policies:` in `.amlint.yml`: a team's own rules, checked with the routing simulation |
| `amlint/rules.py` | Prometheus alerting rules for `--rules` |
| `amlint/gotemplate.py`, `amlint/templates.py` | Go template parser (a port of text/template/parse) and the template checks |
| `amlint/timeintervals.py` | time intervals read and evaluated the way timeinterval.go does |
| `amlint/fixes.py` | `amlint fix` and the editor's rewrites, checked by reading the result back |
| `amlint/source.py` | maps findings to `file:line:col`; inline `# amlint: disable=` comments |
| `amlint/goyaml.py` | YAML parsed the way Alertmanager (Go yaml.v2) parses it |
| `test_linter.py`, `test_formats.py`, `test_lsp.py`, `test_replay.py`, `test_preview.py` | the main test suites; `test_lsp.py` drives `amlint lsp` over stdio, `test_replay.py` runs a fake Prometheus on localhost |
| `tests/differential/` | tests against a real `amtool` and `alertmanager` (`scripts/differential.sh`) |
| `docs/` | MkDocs site; `docs/checks/*.md` documents every check |
| `playground/`, `docs/playground/` | browser playground (Pyodide) |
| `docs/llms.txt`, `scripts/build_llms_full.py` | summary for AI assistants; `llms-full.txt` is generated in the docs workflow |
| `editors/vscode/` | VS Code extension (TypeScript) that starts `amlint lsp`; `PUBLISHING.md` for the Marketplace |
| `Formula/amlint.rb`, `scripts/bump_formula.py` | the Homebrew formula (this repository is the tap); the release workflow points it at each new sdist |
| `.claude-plugin/`, `plugins/amlint/` | Claude Code marketplace and plugin; the skill that teaches Claude to use amlint |

## Commands

```bash
pip install -e ".[dev]"
pytest test_linter.py test_formats.py test_lsp.py test_replay.py test_preview.py -q    # what CI runs
ruff check .                                # lint; line length 100
scripts/differential.sh                     # optional: compare with real Alertmanager
```

## Conventions

- **Adding a check.** Add a `check_*` function in `linter.py` and register it in `lint()`.
  Add an entry in `explains.py`, and in `ALSO_CAUGHT_BY_AMTOOL` only if `amtool
  check-config` rejects the same config. Add the code to `_DOCS_PAGES` there too: editors
  link findings to that docs section. Add tests for both a positive and a negative case.
  Add a section in the right `docs/checks/*.md` page with the heading exactly the check code.
  Add a row in `docs/checks/index.md`, and update the check counts in README.md and
  docs/index.md.
- **Findings must be quiet on real configs.** Run `amlint check` on
  `testdata/real-world/*` and `testdata/formats/*`, and don't add noise there.
- **The simulation must match Alertmanager.** Change `routing.py` and `notifications.py` only
  together with a test. If behaviour could differ from Alertmanager, run the differential tests.
- **CHANGELOG.md:** add every user-visible change under `## [Unreleased]`.
- **Docs are written for busy SREs.** Use short sentences and lead with what goes wrong
  and how to fix it. Every example must be true for the current CLI.
- **Releases.** Bump `version` in `pyproject.toml`, move `[Unreleased]` to the new version
  in CHANGELOG.md, and push a `vX.Y.Z` tag. CI then publishes to PyPI and the Docker image,
  creates the GitHub release, and commits "Homebrew: amlint X.Y.Z" to main, which points
  `Formula/amlint.rb` at the new sdist (`scripts/bump_formula.py`). That job fails when the
  runtime dependencies in `pyproject.toml` changed: then refresh the formula's `resource`
  blocks and its `# dependencies:` comment by hand.
