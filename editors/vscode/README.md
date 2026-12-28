# amlint for VS Code

Catch Prometheus Alertmanager config mistakes while you edit: alerts that reach no
receiver, routes that never match, inhibit rules that mute too much. Hover a route to see
where its alerts go, and a Slack receiver to see the message it sends.

The extension runs [amlint](https://github.com/danikdanik2013/amlint), an open-source
linter for Alertmanager configs. It catches what `amtool check-config` catches, plus
configs that load fine but don't route the way you meant.

## Features

**Findings as you type.** The same findings as `amlint check`, on the same lines. amlint
lints the editor buffer, so you don't have to save first. Click a check code to read what
goes wrong and how to fix it.

**Hover a route** to see:

- its matchers, and the matchers on the way to it
- its receiver, `group_by` and timings, and where each comes from: set here, inherited
  from a parent route, or Alertmanager's default
- an example alert that ends on this route, and the receivers it goes to. The example comes
  from amlint's routing simulation, the same one behind `amlint route`.

**Hover an entry of `slack_configs`** to see the message it sends, before it is sent. amlint
runs your Go templates on an example alert, with the changes you haven't saved yet, in the
config and in the `.tmpl` files. If a template fails, the hover says where, and shows what
Slack would still get. Needs amlint 0.9.0.

**Find your way around.** Go to definition, find references and rename work on receivers and
time intervals. Their names complete as you type, and so do labels and their values. The
Outline view shows the route tree.

**Test coverage above each route**: "2 of 12 tests reach this route", from your
[`amlint test`](https://danikdanik2013.github.io/amlint/usage/#test) files, once `tests:` in
`.amlint.yml` says which config they test.

**Quick fixes.** Correct a misspelled receiver or time interval, rewrite deprecated `match:`
and `source_match:`, or remove a `continue: true` that does nothing. To silence a finding you
accept, add `# amlint: disable=<code>` to its line, or `# amlint: disable-file=<code>` to the
top of the file.

**Reads the file you deploy.** A plain `alertmanager.yml`, a Kubernetes Secret or
ConfigMap, the values of a Helm chart, a Mimir or Cortex tenant config, prometheus-operator
`AlertmanagerConfig` resources, or Grafana Alerting provisioning files. Findings point into
your file, even inside an embedded `alertmanager.yaml: |` block.

## Requirements

amlint 0.6.0 or newer, which has the `amlint lsp` command. Everything above needs amlint
0.9.0; an older one lacks some of it. The extension runs the amlint you have installed, so
upgrade amlint to get what is new:

```bash
brew tap danikdanik2013/amlint https://github.com/danikdanik2013/amlint
brew install danikdanik2013/amlint/amlint
```

or `pipx install amlint`. Check that it works: `amlint lsp --help`.

VS Code may not see your shell's `PATH`. If `amlint` isn't on it, the extension looks where
Homebrew and pipx install it (`/opt/homebrew/bin`, `/usr/local/bin`, `~/.local/bin`), and
in a trusted workspace in `.venv` first. Anywhere else, set `amlint.path` to the full path,
for example `${workspaceFolder}/.venv/bin/amlint`.

## Which files it lints

Every YAML file that holds an Alertmanager config:

- a document with `route:` or `receivers:` at the top
- a Secret or ConfigMap with an `alertmanager.yaml` key
- the values of the kube-prometheus-stack, `prometheus` and `alertmanager` Helm charts, or a
  Mimir config with `alertmanager_config:`
- `AlertmanagerConfig` resources
- Grafana Alerting provisioning files and exports, with `policies:` or `contactPoints:`

Other YAML files, such as Kubernetes manifests or Prometheus rule files, get no findings.

**Template files** (`.tmpl`) get the template findings of the configs that load them, on
the line where the problem is: a syntax error, a call to a template no file defines, or a
field the data doesn't have, such as `.Labels` outside `{{ range .Alerts }}`. amlint finds
those configs among the YAML files in the workspace folder, by their `templates:` globs. A
template file no config loads gets its syntax errors only, if it uses Alertmanager's data
(`.Alerts`, `.CommonLabels` and the like). Other `.tmpl` files, such as chezmoi or gomplate
templates, get nothing. Unsaved changes count, in the template and in the config.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `amlint.enable` | `true` | Turn amlint off without uninstalling the extension. |
| `amlint.path` | `amlint` | The amlint executable. `~` and `${workspaceFolder}` are expanded. Left at `amlint`, it is looked up on `PATH`, then where Homebrew and pipx install it. |
| `amlint.trace.server` | `off` | `messages` or `verbose` logs the traffic to the **amlint** output channel. |

In an untrusted workspace, `amlint.path` comes from your user settings only.

To ignore checks or change their severity for a whole repository, use `.amlint.yml` in the
workspace folder, as for the CLI. amlint re-lints open files when it changes:

```yaml
# .amlint.yml
ignore: [empty-receiver]
severity:
  unused-receiver: error
```

The same file takes the [version of Alertmanager you
run](https://danikdanik2013.github.io/amlint/usage/#alertmanager-version), your Prometheus rules
and routing tests, and [your team's own
rules](https://danikdanik2013.github.io/amlint/usage/#policies), such as "every critical alert
reaches PagerDuty". See [all its keys](https://danikdanik2013.github.io/amlint/usage/#project-config).

## Commands

- **amlint: Restart Server**: restart `amlint lsp`, for example after upgrading amlint.

## Troubleshooting

- **"can't find amlint"**: amlint isn't installed, or isn't on the `PATH` VS Code sees,
  which can differ from your terminal's, nor where Homebrew and pipx install it. Install it
  (see [Requirements](#requirements)) and run **amlint: Restart Server**, or run
  `which amlint` in a terminal and put that path in `amlint.path`. The **amlint** output
  channel lists where the extension looked.
- **"is amlint 0.x, and the editor needs 0.6.0 or newer"**: the amlint VS Code finds is too
  old for `amlint lsp`. Upgrade it (`brew upgrade danikdanik2013/amlint/amlint`,
  `pipx upgrade amlint` or `pip install -U amlint`), or point `amlint.path` at a newer one.
  Then run **amlint: Restart Server**.
- **"stopped 3 times in a few minutes"**: the server crashed. The **amlint** output channel
  has the error; please [open an issue](https://github.com/danikdanik2013/amlint/issues)
  with it.
- **No findings in a config**: check that the file's language mode (bottom right) is YAML.
  Then set `amlint.trace.server` to `messages` and look at the **amlint** output channel.

## Links

- [Docs](https://danikdanik2013.github.io/amlint/): every check, with examples and fixes
- [Editor setup](https://danikdanik2013.github.io/amlint/editors/), including Neovim and Helix
- [Playground](https://danikdanik2013.github.io/amlint/playground/): try amlint in the browser
- [Issues](https://github.com/danikdanik2013/amlint/issues)
