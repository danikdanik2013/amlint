# Verified against Alertmanager

amlint simulates Alertmanager in Python instead of running it. This page shows how CI checks
that the simulation matches the real Alertmanager, and lists the few places where it doesn't.

[![Alertmanager differential](https://github.com/danikdanik2013/amlint/actions/workflows/differential.yml/badge.svg)](https://github.com/danikdanik2013/amlint/actions/workflows/differential.yml)

!!! success "The promise"
    On generated configs and alerts, amlint gives **the same receivers, the same inhibitions,
    the same notifications and the same rejected configs** as **Alertmanager 0.33.1, 0.34.2 and 0.35.1**. Where they
    differ from each other, amlint follows the newest.

    Each pull request that changes the simulation is checked on 300 routing configs (with
    several alerts each), 300 configs for config errors, 300 for a running Alertmanager to load
    and return (it accepts most of them), 40 inhibition scenarios and about 100 timelines of
    alerts that fire and resolve, against each of the three versions. A weekly run tries 1,500 + 1,500 + 1,500 + 150 + 200 new ones.

What this means for you:

- `amlint route`, `amlint test` and the routing part of `amlint diff` pick the receivers
  your Alertmanager would pick, in the same order.
- `amlint route --firing` and `firing:` in tests mute an alert exactly when Alertmanager
  would.
- `amlint replay` simulates the notifications your Alertmanager would send for the same alerts.
  They decide who gets each alert, and they are what it counts.
  [What replay can't see](usage.md#replay-limits) still applies.
- When `amlint check` reports an error that it marks as also caught by amtool (`amlint list`
  shows a ✓), Alertmanager refuses to load the config, and the other way round.
- Where amlint can't reproduce Alertmanager exactly, such as Unicode classes in regexes
  (`\pL`), `route` and `test` exit 2 and tell you to use `amtool config routes test`. They
  never guess.
- `amlint preview` shows the request that your Alertmanager would post to Slack.
- The exceptions are listed under [Known differences](#known-differences).

## What is compared

| | amlint | Alertmanager |
|---|---|---|
| **Routing** | the receivers amlint's router returns, in order | `amtool config routes test --config.file=… label=value …` |
| **Config errors** | an error-level finding whose code `amlint list` marks ✓ (also caught by amtool) | `amtool check-config` rejects the config |
| **Inhibition** | whether amlint's inhibitor mutes each alert | `status.inhibitedBy` from `GET /api/v2/alerts` on a running `alertmanager`, after `POST /api/v2/alerts` |
| **Notifications** | every notification amlint simulates: when it is sent, to which integration, for which group, and the firing and resolved alerts in it | the notifications a webhook receiver gets from a running `alertmanager` while alerts fire and resolve |
| **A [running config](usage.md#running)** | `amlint diff` shows no change between a file and the Alertmanager that loaded it, and `amlint check` finds nothing there that it doesn't find in the file | the config from `GET /api/v2/status`, after each generated file is loaded |
| **[`amlint why`](usage.md#why)** | what holds each alert back from each receiver | `mutedBy`, `silencedBy` and `inhibitedBy` from `GET /api/v2/alerts/groups`, for one config with every combination |
| **[Templates](usage.md#preview)** | the text of about 2,300 expressions, with every function, loops, times, `printf` and errors | `amtool template render` with the same alerts |
| **[Slack messages](usage.md#preview)** | the `payload` of `amlint preview --format json`, for 14 receivers that also have templates that fail | the requests a running `alertmanager` posts to a fake Slack, for firing and resolved alerts |
| **`send_resolved` defaults** | whether each kind of integration sends resolved alerts | the loaded config from `GET /api/v2/status` |

The inhibition test also compares each alert's receivers from the API, which is a second,
independent routing check against the server itself.

How the job runs (`.github/workflows/differential.yml`):

- **Versions:** the last two minor releases and the newest, 0.33.1, 0.34.2 and 0.35.1. It
  downloads the official release tarballs and checks their sha256 against values pinned in
  the workflow. Another workflow (`alertmanager-release.yml`) fails every week while a newer
  Alertmanager release isn't tested.
- **When:** on pull requests and pushes to `main` that change the simulation, the checks,
  how configs are read, or the tests, and weekly.
- **Cases:** [Hypothesis](https://hypothesis.readthedocs.io), a property-based testing
  library, generates the configs and alerts from a seed. Pull requests and pushes use seed
  0, so every run tests the same cases. The weekly run uses a fresh seed to find new ones.

## What the generated configs cover

- route trees up to four levels deep, with `continue: true` / `false` fan-out and inherited
  receivers
- `=`, `!=`, `=~` and `!~` matchers in every spelling Alertmanager accepts: `matchers:`
  entries with one or several matchers, with or without `{}`, quoted, loosely escaped
  (`"a\.b"`) or bare values, spaces around the operator, quoted label names
  (`"service.name"="api"`), and `match:` / `match_re:` maps
- regexes from a pool of real-world patterns and built from parts: alternations, groups,
  classes, quantifiers, `^ $ \A \z \b \B`, `(?i)`, `(?s)`, `(?m)`
- label values that stress quoting and matching: quotes, backslashes, commas, braces,
  newlines, non-ASCII letters (`é`, the Kelvin sign), and plain YAML scalars that YAML 1.1
  would type (`NO`, `1.10`, `0x1F`)
- label sets with labels missing, empty, or set to values the matchers look for
- configs with up to two of the mistakes `amtool check-config` rejects, including
  integration fields covered (or not) by a `_file` variant or a `global:` default,
  `matchers:` entries that neither matcher parser reads, `match:` / `match_re:` keys
  that aren't classic label names (`k8s.ns`, `1a`, a null key), and time intervals with
  times, weekdays, days, months, years and locations Alertmanager reads or rejects
- inhibit rules with `equal:`, rules matching both sides, and alerts that match several
  rules

- timelines of one to five alerts that fire and resolve several times within 16 seconds, under
  a route with up to two child routes: `group_by` with labels, without any, and `['...']`;
  timings from half a second up, inherited or not, with `repeat_interval` a multiple of
  `group_interval` or not; one or two integrations with and without `send_resolved`; inhibit
  rules; and mute and active time intervals that begin or end meanwhile

When amlint and Alertmanager disagree, the test reduces the case to a minimal config and
label set that still disagree. It prints both results and the `amtool` command that
reproduces it. To run the tests yourself, see
[Contributing](contributing.md#differential-tests-against-alertmanager).

## Known differences

Each of these is deliberate, depends on how Alertmanager was built, or is an Alertmanager
bug. The tests recognize each one narrowly and count it in their statistics, so none is
skipped silently.

- **An older Alertmanager.** amlint follows 0.35.1 unless you give it
  [your version](usage.md#alertmanager-version). Then keys, template functions, time intervals and
  label names are checked for that one. The tests compare this with the real `amtool` of each version
  they run on. For 0.24 to 0.32 it comes from Alertmanager's source code. Mimir and Cortex build on an
  Alertmanager release of their own choice.
- **Inhibition before Alertmanager 0.34.1.** Older releases keep one source alert per
  inhibit rule and `equal:` value. If that alert matches both sides of the rule, or has
  resolved, they miss the inhibition, even when another firing alert would inhibit. So the
  result depends on the order the alerts arrived. 0.34.1 fixed this (#5449, #5542, #5559),
  and amlint follows it. If you run 0.34.0 or older, Alertmanager may not mute an alert that
  amlint says is muted, but only when several alerts match the source side of the rule.
- **Regexes amlint declines.** Python can't evaluate Unicode classes (`\pL`, `\p{Greek}`) or
  negated POSIX classes (`[[:^alpha:]]`) the way Go does. For these, `amlint route` and
  `amlint test` exit 2 and point you to `amtool config routes test`. `amlint check` still
  accepts them as valid regexes.
- **Templates amlint declines.** `amlint preview` doesn't run `toDate`, `call`, complex numbers,
  `printf` with `%[1]d` or `%#v`, a template that prints the whole notification (`{{ . }}`), or a
  regex from the point above. It says so and leaves out the field.
- **Settings inside a receiver.** Alertmanager refuses a value of the wrong type anywhere. amlint
  reports them in routes, receivers, inhibit rules and time intervals
  ([`bad-value`](checks/routing.md#bad-value)), but not for each setting inside a receiver, such as
  a Slack `channel`. Keep `amtool check-config` in CI for these.
- **Unknown Unicode class names.** `amlint check` doesn't report a `\p{...}` class Go doesn't
  know, such as `\p{Foo}`, but Alertmanager rejects it ("invalid character class range").
  Which names are valid depends on the Go version Alertmanager was built with: Go 1.25 added
  aliases such as `\p{Letter}` and made names case-insensitive. So `\p{greek}` works in
  Alertmanager 0.32 to 0.35 (built with Go 1.26 or 1.27), but not in builds with older Go.
- **Configs Alertmanager won't load.** `amlint route` and `amlint test` still simulate a
  config with errors that `amlint check` reports, such as an undefined receiver or a root
  route without a receiver. `amlint diff` relies on this to compare a new file against an
  empty config. The config-error test covers these errors through `amlint check`.

- **Repeats of a notification that arrives at once.** Alertmanager counts `repeat_interval`
  from when the last notification was delivered. If `repeat_interval` is a multiple of
  `group_interval`, as with the defaults, the repeat therefore waits for one more
  `group_interval`: 4h5m, not 4h. amlint always counts it that way. A receiver that answers
  within a few milliseconds can get the repeat at 4h.

## Alertmanager behavior amlint matches { #differences-it-found-now-fixed }

The differential tests found these surprising Alertmanager behaviors. amlint now behaves the
same way, and `amlint check` reports the cases that are probably not what you meant.

- **YAML scalars.** Alertmanager reads `match: {country: NO}` as the string `NO`, although
  YAML 1.1 says `false`. `1.10`, `0x1F`, `yes` and the like keep their text too, in a plain
  config and in one held in a Secret or a Mimir config. Helm values are different: Helm
  reads `values.yaml` as YAML 1.1 before it renders the config, so there `NO` really is
  `false`, and amlint reads it that way.
- **Bare regexes with braces.** Alertmanager strips one trailing `}` from a `matchers:` entry
  even when the entry doesn't start with `{`. So a bare `code=~[0-9]{3}` is the regex
  `[0-9]{3`, which matches `1{3` and not `123`. Quote the value (`code=~"[0-9]{3}"`) to get
  what you meant. `amlint check` warns about it (`stripped-brace`).
- **Which matcher parser reads an entry.** Alertmanager has two matcher parsers: the classic
  one and a newer UTF-8 one. The classic parser reads an entry whenever it can, even where
  the UTF-8 one would read it differently. Only when it fails, for example on a quoted label
  name, does the UTF-8 parser read the whole entry, with Go string escapes: there `\t` is a
  tab and `\.` is an error. Bare values are unescaped like quoted ones (`a=x\\y` is `x\y`).
  `amlint check` reports an entry neither parser reads as `bad-matcher`.
  In [classic and UTF-8 strict mode](usage.md#matcher-mode) only one of them reads it. The tests run
  in all three modes.
- **Regex details.** `\b` and `\B` look at ASCII word characters only and ignore `(?i)`, and
  `\B` matches an empty value. `$` outside `(?m)` doesn't match before a final newline. A
  quantifier after an anchor (`^*`, `\b+`) is valid in Go; `[\b]` is not.
- **Config errors.** `group_by: ['...', alertname]` is an error, since Alertmanager refuses
  it. An empty `api_url: ""` in `slack_configs` is an error, even with
  `global.slack_api_url` set. `match:` keys that aren't classic label names (`k8s.ns`) are
  rejected (`bad-match-label`); use a quoted name in `matchers:` for those.

## Not covered yet

- Alerts use label names from a small pool.
- Timings are compared at a scale of seconds, not hours. `group_wait: 0s`, silences, failed
  deliveries, restarts, and clusters of several Alertmanagers aren't compared.
- When time intervals are active is compared only for `times:` that begin or end during the
  test. For weekdays, days, months, years and locations, only whether amtool accepts them is.
- Only `matchers:` entries, `match:` maps, receivers and inhibit rules are generated.
  Integration settings beyond the fields amlint checks, templates, and YAML features such as
  anchors and merge keys are not. The template parser is tested against Go's own parser
  tests instead.
