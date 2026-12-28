#!/usr/bin/env python3
"""amlint CLI."""

import argparse
import difflib
import glob
import io
import json
import os
import sys
import textwrap
from collections import Counter

try:
    import yaml
except ImportError:
    print("pyyaml is required:  pip install pyyaml", file=sys.stderr)
    sys.exit(2)

try:
    from importlib.metadata import version as _pkg_version
    _VERSION = _pkg_version("amlint")
except Exception:
    _VERSION = "unknown"  # running from a source checkout that isn't pip-installed

try:
    import argcomplete
    _ARGCOMPLETE = True
except ImportError:
    _ARGCOMPLETE = False

from rich.console import Console
from rich.markup import escape
from rich.padding import Padding
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from . import mermaid, target
from .config import ConfigError, load_project_config, tests_for_config
from .formats import FORMATS, MATCHER_STRATEGIES, FormatError, apply_locations, load_input
from .goyaml import AlertmanagerLoader
from .linter import (
    ERROR,
    INFO,
    WARN,
    _dict_items,
    _matchers,
    _parse_duration,
    _receivers,
    _scalar,
    _split_matchers,
    _unquote,
    _walk_routes,
    lint,
)
from .markdown import diff_report, is_url, position, some
from .reports import Case, gitlab, junit, repo_path
from .routing import GROUP_BY_ALL, Inhibitor, Router, RoutingError, diff_routing, route_coverage
from .rules import CONFIG_SOURCE, RulesError, load_rules, project_rule_patterns, rule_files

console = Console(highlight=False)
err_console = Console(stderr=True, highlight=False)

ICON  = {ERROR: "✖", WARN: "⚠", INFO: "ℹ"}
STYLE = {ERROR: "bold red", WARN: "bold yellow", INFO: "bold cyan"}


def _build_ignore(args_ignore, project_ignore) -> set:
    codes = set(project_ignore or [])
    for val in (args_ignore or []):
        for code in val.split(","):
            if code.strip():
                codes.add(code.strip())
    return codes


def _build_only(args_only) -> set:
    codes: set = set()
    for val in (args_only or []):
        for code in val.split(","):
            if code.strip():
                codes.add(code.strip())
    return codes


def _warn_unknown_codes(codes, source: str) -> None:
    """A typo in --ignore/--only/severity: would otherwise be silently ignored."""
    from .explains import EXPLAINS
    for code in sorted(set(codes) - set(EXPLAINS)):
        hint = difflib.get_close_matches(code, list(EXPLAINS), n=1)
        suffix = f" — did you mean '{hint[0]}'?" if hint else ""
        err_console.print(
            f"[yellow]warning:[/yellow] unknown check code '{escape(code)}' in {source}{suffix}",
            soft_wrap=True,  # one line, so the suggested code can be copied as-is
        )


def _project_settings(args):
    """Merge .amlint.yml / pyproject.toml with CLI flags; warn about unknown codes."""
    proj = load_project_config()
    ignore = _build_ignore(args.ignore, proj.get("ignore"))
    only = _build_only(getattr(args, "only", None))
    severity = proj.get("severity") or {}
    _warn_unknown_codes(ignore, "ignore list")
    _warn_unknown_codes(only, "--only")
    _warn_unknown_codes(severity, "severity config")
    return proj, ignore, only, severity


def _aim(args) -> None:
    """Set the Alertmanager the configs are for, from the options and the project config. Exits 2
    if that makes no sense."""
    try:
        try:
            proj = load_project_config()
        except yaml.YAMLError:
            raise ConfigError("it isn't valid YAML") from None
        if not isinstance(proj, dict):
            raise ConfigError("it must be a mapping such as 'strict: true'")
        aim = target.of_project(proj, args.alertmanager_version, args.matcher_mode)
    except ConfigError as e:
        err_console.print(f"[red]Cannot use the project config:[/red] {escape(str(e))}",
                          soft_wrap=True)
        sys.exit(2)
    target.use(aim)
    if aim.version > target.LATEST:
        latest = target.name(target.LATEST)
        err_console.print(f"[yellow]warning:[/yellow] amlint knows Alertmanager up to {latest}, so "
                          f"it checks the config for that one, not for {target.name(aim.version)}",
                          soft_wrap=True)


def _policies(proj: dict) -> list:
    """The team's own rules in the project config. Exits 2 if one can't be used."""
    if not proj.get("policies"):
        return []
    from .policies import parse_policies
    try:
        return parse_policies(proj)
    except ConfigError as e:
        err_console.print(f"[red]Cannot use the project config:[/red] {escape(str(e))}",
                          soft_wrap=True)
        sys.exit(2)


def _basedir(path):
    return None if path == "-" or is_url(path) else os.path.dirname(os.path.abspath(path))


def _read(path, newline=None) -> str:
    """Text of a file, or stdin for "-"; exits 2 if it can't be read."""
    try:
        if path == "-":
            return sys.stdin.read()
        with open(path, newline=newline) as f:
            return f.read()
    except FileNotFoundError:
        err_console.print(f"[red]File not found:[/red] {escape(str(path))}", soft_wrap=True)
        sys.exit(2)
    except UnicodeDecodeError:
        why = "it isn't UTF-8 text"
    except OSError as e:
        why = e.strerror or str(e)
        if os.path.isdir(path):
            inside = sorted(glob.glob(os.path.join(glob.escape(path), "*.y*ml")))
            why = "it's a directory. Name the file to read" + (
                f", such as {inside[0]}" if inside else "") + "."
    err_console.print(f"[red]Cannot read[/red] {escape(_display(path))}: {escape(why)}",
                      soft_wrap=True)
    sys.exit(2)


def _read_yaml(path, content=None, loader=yaml.SafeLoader):
    """Parse a YAML file, or stdin for "-"; exits 2 if it is missing or unparsable."""
    if content is None:
        content = _read(path)
    try:
        return yaml.load(content, Loader=loader)
    except yaml.YAMLError as e:
        err_console.print(f"[red]Failed to parse YAML[/red] ({escape(str(path))}): "
                          f"{escape(str(e))}")
        sys.exit(2)


def load(path, content=None):
    """Load an Alertmanager config; exits 2 unless its top level is a mapping. Strings
    Alertmanager reads as written (`match: {country: NO}`) keep their text."""
    cfg = _read_yaml(path, content, AlertmanagerLoader)
    if cfg is None:
        return {}
    if not isinstance(cfg, dict):
        err_console.print(
            f"[red]Not an Alertmanager config[/red] ({escape(str(path))}): "
            f"top level must be a mapping, got {type(cfg).__name__}"
        )
        sys.exit(2)
    return cfg


def _display(path) -> str:
    if is_url(path):
        return path.partition("#")[0].rstrip("/")
    return "<stdin>" if path == "-" else path


def _load_input(path, content, input_format=None, matcher_strategy=None):
    """The config in `content`, read in its format (a plain alertmanager.yml, a Kubernetes
    Secret, Helm values, a Mimir config, AlertmanagerConfig resources); exits 2 if it can't
    be read. Notes about how it was read go to stderr."""
    try:
        loaded = load_input(content, input_format, matcher_strategy,
                            path=None if path == "-" or is_url(path) else path)
    except FormatError as e:
        err_console.print(f"[red]{e.title}[/red] ({escape(path)}): {escape(str(e))}",
                          soft_wrap=True)
        sys.exit(2)
    where = escape(_display(path))
    for line, note in loaded.notes:
        at = f"{where}:{line}" if line else where
        err_console.print(f"[yellow]note:[/yellow] {at}: {escape(note)}", soft_wrap=True)
    return loaded


def _load_config(path, input_format=None, matcher_strategy=None, login=None, linted=False):
    """The config at `path`: a file, "-" for stdin, or the address of a running Alertmanager,
    which gets the `login`. Exits 2 if it can't be read. Warns about values Alertmanager can't
    read, unless the config is `linted` next."""
    if not is_url(path):
        loaded = _load_input(path, _read(path), input_format, matcher_strategy)
        for f in () if linted else apply_locations(loaded.unreadable, loaded):
            err_console.print(f"[yellow]warning:[/yellow] {escape(_display(path))}:{f.line}: "
                              f"{escape(f.msg)}", soft_wrap=True)
        return loaded
    from . import live
    running = _ask("the running config", live.fetch, path, login)
    target.use_running(running.version)
    loaded = _load_input(path, running.config, "alertmanager")
    live.restore_empty_regexes(loaded.cfg)
    loaded.unreadable = []  # it has loaded this config: a newer one may have keys of its own
    return loaded


def _both(load, old, new) -> tuple:
    """load(old) and load(new). A running Alertmanager goes first, as a file that is compared with
    it is read for its version."""
    if is_url(new) and not is_url(old):
        second = load(new)
        return load(old), second
    return load(old), load(new)


def _ask(what: str, request, url, login):
    """The answer of a running Alertmanager to a request of live.py. Exits 2 if there is none."""
    from .httpconfig import RequestError
    try:
        return request(url, login)
    except RequestError as e:
        err_console.print(f"[red]Cannot read {what}:[/red] {escape(str(e))}", soft_wrap=True)
        sys.exit(2)


def _input_options(args, *paths) -> dict:
    """How to read the configs at `paths`, as options of _load_config. Exits 2 if a login is
    given that can't be used."""
    options = {"input_format": args.input_format, "matcher_strategy": args.matcher_strategy}
    if any(map(is_url, paths)):
        options["login"] = _login(args)
        if options["login"] is None:
            sys.exit(2)
    elif args.header or args.http_config:
        err_console.print("[red]Cannot use --header or --http-config:[/red] they are the login for "
                          "a running Alertmanager, and no config here is an address",
                          soft_wrap=True)
        sys.exit(2)
    return options


def _lint_file(path, input_format=None, matcher_strategy=None, login=None, **kwargs):
    """Load and lint one file. Findings get their line/col, and the ones disabled by
    `# amlint:` comments in the file are dropped. Returns (loaded, findings)."""
    loaded = _load_config(path, input_format, matcher_strategy, login, linted=True)
    # template files that ship inside the input replace the files next to it on disk
    basedir = _basedir(path) if loaded.templates is None else None
    findings = apply_locations(
        lint(loaded.cfg, basedir=basedir, template_files=loaded.templates,
             unreadable=loaded.unreadable, **kwargs), loaded,
    )
    where = escape(_display(path))
    for line, codes in loaded.comments:
        _warn_unknown_codes(codes, f"'# amlint:' comment at {where}:{line}")
    for line, problem in loaded.problems:
        err_console.print(f"[yellow]warning:[/yellow] {where}:{line}: {escape(problem)}",
                          soft_wrap=True)
    return loaded, findings


def _location(path, f) -> str:
    return position(_display(path), f.line, f.col)


def _print_findings(findings, path, label=None):
    if label:
        console.print(Rule(f"[bold]{escape(label)}[/bold]", style="dim"))

    if not findings:
        console.print("\n  [bold green]✓[/bold green]  No issues found.\n")
        return

    console.print()
    for f in findings:
        header = Text()
        header.append(f"  {ICON[f.level]}  ", style=STYLE[f.level])
        header.append(f.level.upper().ljust(5), style=STYLE[f.level])
        header.append(f"  [{f.code}]", style="dim")
        header.append(f"  ·  {_location(path, f)}")
        if f.where:
            header.append(f"  ·  {f.where}", style="dim")
        console.print(header, soft_wrap=True)  # keep file:line:col in one piece
        console.print(f"     {escape(f.msg)}")
        console.print()

    errs  = sum(1 for f in findings if f.level == ERROR)
    warns = sum(1 for f in findings if f.level == WARN)
    infos = sum(1 for f in findings if f.level == INFO)

    console.print(Rule(style="dim"))
    parts = []
    if errs:
        parts.append(f"[red]✖ {errs} error{'s' if errs != 1 else ''}[/red]")
    if warns:
        parts.append(f"[yellow]⚠ {warns} warning{'s' if warns != 1 else ''}[/yellow]")
    if infos:
        parts.append(f"[cyan]ℹ {infos} info[/cyan]")
    console.print("  " + "  ·  ".join(parts))
    console.print()


_SARIF_LEVEL = {ERROR: "error", WARN: "warning", INFO: "note"}


def _to_sarif(all_findings, version: str) -> dict:
    from .explains import EXPLAINS, docs_url

    def pascal(code: str) -> str:
        return "".join(w.capitalize() for w in code.split("-"))

    rules = [
        {
            "id": code,
            "name": pascal(code),
            "shortDescription": {"text": e["summary"]},
            "defaultConfiguration": {
                "level": _SARIF_LEVEL.get(e["level"].split()[0], "note")
            },
            "helpUri": docs_url(code),
        }
        for code, e in EXPLAINS.items()
    ]

    results = []
    for path, findings in all_findings:
        artifact = {"uri": _display(path)}
        if not is_url(path):
            artifact["uriBaseId"] = "%SRCROOT%"
        for f in findings:
            result: dict = {
                "ruleId": f.code,
                "level": _SARIF_LEVEL.get(f.level, "note"),
                "message": {"text": f.msg},
                "locations": [{
                    "physicalLocation": {
                        "artifactLocation": artifact,
                        "region": {"startLine": f.line, "startColumn": f.col},
                    },
                }],
            }
            if f.where:
                result["locations"][0]["logicalLocations"] = [
                    {"name": f.where, "kind": "member"}
                ]
            results.append(result)

    return {
        "$schema": (
            "https://raw.githubusercontent.com/oasis-tcs/sarif-spec"
            "/master/Schemata/sarif-schema-2.1.0.json"
        ),
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "amlint",
                    "version": version,
                    "informationUri": "https://github.com/danikdanik2013/amlint",
                    "rules": rules,
                }
            },
            "results": results,
        }],
    }


_GITHUB_LEVEL = {ERROR: "error", WARN: "warning", INFO: "notice"}


def _github_escape(value: str, prop: bool = False) -> str:
    """Escape a workflow-command message, or (prop=True) a property value."""
    value = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        value = value.replace(":", "%3A").replace(",", "%2C")
    return value


def _print_github(all_findings) -> None:
    """GitHub Actions workflow commands: each finding becomes a PR annotation."""
    workspace = os.environ.get("GITHUB_WORKSPACE")
    for path, findings in all_findings:
        for f in findings:
            props = []
            if path != "-" and not is_url(path):
                props += [f"file={_github_escape(repo_path(path, workspace), prop=True)}",
                          f"line={f.line}", f"col={f.col}"]
            props.append(f"title={_github_escape(f'amlint {f.code}', prop=True)}")
            msg = f"{f.msg} ({f.where})" if f.where else f.msg
            print(f"::{_GITHUB_LEVEL[f.level]} {','.join(props)}::{_github_escape(msg)}")


def _report_path(path) -> str:
    """The path as a CI server links to it: relative to the root of the repository, without ./"""
    if path == "-" or is_url(path):
        return _display(path)
    root = os.environ.get("CI_PROJECT_DIR") or os.environ.get("GITHUB_WORKSPACE")
    return repo_path(os.path.normpath(path), root).replace(os.sep, "/")


def _load_rules(patterns, proj):
    """Alerting rules from `rules:` in the project config and the --rules globs, or None
    when there are no globs or the files have no rules; exits 2 if a glob matches no file
    or a file can't be parsed."""
    try:
        files = rule_files(project_rule_patterns(proj), source=CONFIG_SOURCE)
        files += [f for f in rule_files(patterns or []) if f not in files]
        if not files:
            return None
        alerts, notes = load_rules(files)
    except RulesError as e:
        err_console.print(f"[red]Cannot load rules:[/red] {escape(str(e))}", soft_wrap=True)
        sys.exit(2)
    for note in notes:
        err_console.print(f"[yellow]warning:[/yellow] {escape(note)}", soft_wrap=True)
    if not alerts:
        err_console.print("[yellow]warning:[/yellow] no alerting rules in the rule files, "
                          "so the checks against them are skipped", soft_wrap=True)
        return None
    return alerts


def _warn_if_rule_file(path, loaded) -> None:
    """An unquoted --rules glob expands in the shell, and all but the first file end up
    as configs to check."""
    if "route" not in loaded.cfg and any(f.where == "groups" for f in loaded.unreadable):
        err_console.print(
            f"[yellow]warning:[/yellow] {escape(_display(path))} looks like a Prometheus rule "
            f"file, not an Alertmanager config. Quote the --rules glob so the shell doesn't "
            f"expand it: --rules 'rules/*.yml'", soft_wrap=True,
        )


def _cmd_check(args):
    proj, ignore, only, severity = _project_settings(args)
    strict = args.strict or proj.get("strict", False)
    rules = _load_rules(args.rules, proj)

    multi = len(args.files) > 1
    all_findings = []
    options, policies = _input_options(args, *args.files), _policies(proj)
    for path in args.files:
        with target.scope():  # a running Alertmanager's version is only for its own config
            loaded, findings = _lint_file(path, ignore=ignore, severity=severity,
                                          only=only or None, rules=rules, policies=policies,
                                          **options)
        if args.rules:
            _warn_if_rule_file(path, loaded)
        all_findings.append((path, findings))

    if args.format == "json":
        print(json.dumps(
            [{"file": path, "line": f.line, "column": f.col, "level": f.level,
              "code": f.code, "message": f.msg, "where": f.where}
             for path, findings in all_findings for f in findings],
            ensure_ascii=False, indent=2,
        ))
    elif args.format == "sarif":
        print(json.dumps(_to_sarif(all_findings, _VERSION), ensure_ascii=False, indent=2))
    elif args.format == "github":
        _print_github(all_findings)
    elif args.format == "gitlab":
        print(gitlab((_report_path(path), f) for path, findings in all_findings for f in findings))
    else:
        for path, findings in all_findings:
            _print_findings(findings, path, label=path if multi else None)

    if getattr(args, "exit_zero", False):
        return 0
    has_err  = any(f.level == ERROR for _, fs in all_findings for f in fs)
    has_warn = any(f.level == WARN  for _, fs in all_findings for f in fs)
    return 1 if has_err or (strict and has_warn) else 0


def _format_matchers(node: dict) -> list:
    parts = []
    for k, v in (node.get("match") or {}).items():
        parts.append(f"{k}={v}")
    for k, v in (node.get("match_re") or {}).items():
        parts.append(f"{k}=~{v}")
    for m in node.get("matchers") or []:
        parts.append(str(m))
    for m in node.get("object_matchers") or []:
        parts.append("".join(map(str, m)) if isinstance(m, list) else str(m))
    return parts


def _cmd_tree(args) -> int:
    proj, ignore, _, severity = _project_settings(args)

    loaded, findings = _lint_file(args.file, ignore=ignore, severity=severity,
                                  policies=_policies(proj), **_input_options(args, args.file))
    route = loaded.cfg.get("route")
    if not isinstance(route, dict):
        err_console.print("[red]No root 'route' defined.[/red]")
        return 2

    if args.format == "mermaid":
        print(mermaid.route_tree(route, findings), end="")
        return 0

    by_path: dict = {}
    for f in findings:
        by_path.setdefault(f.where, []).append(f)
    level_order = {ERROR: 0, WARN: 1, INFO: 2}
    shown: list = []

    def label_for(node: dict, path: str) -> str:
        parts = _format_matchers(node)
        piece = escape("{" + ", ".join(parts) + "}") if parts else (
            "(catch-all)" if path != "route" else "(root)"
        )
        rcv = node.get("receiver")
        if rcv:
            piece += f"  →  [bold]{escape(str(rcv))}[/bold]"
        else:
            piece += "  →  [dim italic](inherited)[/dim italic]"
        if node.get("continue"):
            piece += "  [dim]\\[continue][/dim]"

        fs = by_path.get(path, [])
        if fs:
            shown.extend(fs)
            worst = min(fs, key=lambda f: level_order[f.level])
            codes = ", ".join(sorted({f.code for f in fs}))
            style = STYLE[worst.level]
            return f"[{style}]{ICON[worst.level]}[/{style}]  {piece}  [{style}]({codes})[/{style}]"
        return f"   {piece}"

    tree = Tree(label_for(route, "route"), guide_style="dim")

    def add_children(node: dict, path: str, branch: Tree) -> None:
        for i, child in _dict_items(node.get("routes")):
            cpath = f"{path}.routes[{i}]"
            cbranch = branch.add(label_for(child, cpath))
            add_children(child, cpath, cbranch)

    add_children(route, "route", tree)

    console.print()
    console.print(tree)
    console.print()
    if shown:
        noun = "issue" if len(shown) == 1 else "issues"
        console.print(
            f"  [dim]{len(shown)} routing {noun} flagged above — run "
            f"'amlint check {escape(args.file)}' for full details.[/dim]\n"
        )
    other = sum(len(v) for p, v in by_path.items()) - len(shown)
    if other:
        noun = "issue" if other == 1 else "issues"
        console.print(
            f"  [dim]{other} more {noun} outside routing (receivers, global, timing) — "
            f"run 'amlint check {escape(args.file)}' for full details.[/dim]\n"
        )
    return 0


def _router(cfg: dict):
    """Router for the config's route tree, or None after printing why it can't be built."""
    try:
        return Router(cfg.get("route"))
    except RoutingError as e:
        err_console.print(f"[red]Cannot simulate routing:[/red] {escape(str(e))}")
        return None


def _inhibitor(cfg: dict):
    """Inhibitor for the config's inhibit_rules, or None after printing why it can't be built."""
    try:
        return Inhibitor(cfg.get("inhibit_rules"))
    except RoutingError as e:
        err_console.print(f"[red]Cannot simulate inhibition:[/red] {escape(str(e))}")
        return None


def _schedule(cfg: dict, path):
    """Schedule for the time intervals of the config's routes, or None after printing why it
    can't be built."""
    from .notifications import Schedule
    try:
        schedule = Schedule(cfg)
    except RoutingError as e:
        err_console.print(f"[red]Cannot simulate time intervals:[/red] {escape(str(e))}",
                          soft_wrap=True)
        return None
    if schedule.local_time:
        _note_local_time(path)
    return schedule


def _note_local_time(path) -> None:
    err_console.print(f"[yellow]note:[/yellow] {escape(_display(path))}: location: Local is read "
                      f"as this machine's time zone, which may not be Alertmanager's",
                      soft_wrap=True)


def _held_back(schedule, matches, when) -> list:
    """For each match, what holds its receiver back at `when`, as a Missed, or None."""
    from .notifications import Missed
    muting = [schedule.muting(m.opts, when.timestamp()) for m in matches]
    return [why and Missed(m.receiver, *why) for m, why in zip(matches, muting)]


def _inhibition_json(inhibition, smap):
    if inhibition is None:
        return None
    line, col = smap.locate(inhibition.rule)
    return {"rule": inhibition.rule, "line": line, "column": col, "source": inhibition.source}


def _parse_label_set(text: str):
    """`alertname=NodeDown,instance=a` (braces and quoted values allowed) as a dict, or
    None unless every part is label=value."""
    labels = {}
    for part in _split_matchers(text):
        name, sep, value = part.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name or name.endswith("!") or value.startswith("~"):
            return None
        labels[name] = _unquote(value)
    return labels or None


def _format_labels(labels: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in labels.items()) if labels else "(no labels)"


def _receivers_of(matches) -> list:
    return [m.receiver for m in matches if m.receiver]


_ROUTE_SETTINGS = (
    "receiver", "group_by", "group_wait", "group_interval", "repeat_interval",
    "mute_time_intervals", "active_time_intervals",
)


def _route_match_json(m) -> dict:
    out = {"path": list(m.path)}
    for key in _ROUTE_SETTINGS:
        value = getattr(m.opts, key)
        out[key] = list(value) if isinstance(value, tuple) else value
    out["set_by"] = dict(m.opts.origin)
    return out


def _label_arguments(items):
    """Arguments such as team=infra as a dict, or None after printing which one is wrong."""
    labels = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            err_console.print(
                f"[red]Invalid label[/red] '{escape(item)}': expected label=value"
            )
            return None
        labels[name.strip()] = value
    return labels


def _cmd_route(args) -> int:
    labels = _label_arguments(args.labels)
    if labels is None:
        return 2
    firing = []
    for item in args.firing or []:
        alert = _parse_label_set(item)
        if alert is None:
            err_console.print(
                f"[red]Invalid --firing[/red] '{escape(item)}': expected label=value,label=value"
            )
            return 2
        firing.append(alert)
    when = None
    if args.at is not None:
        from datetime import datetime, timezone

        from .timeintervals import describe, parse_when
        try:
            when = parse_when(args.at, datetime.now(timezone.utc))
        except ValueError as e:
            err_console.print(f"[red]Invalid --at[/red] '{escape(args.at)}': {escape(str(e))}",
                              soft_wrap=True)
            return 2

    loaded = _load_config(args.config, **_input_options(args, args.config))
    cfg = loaded.cfg
    router = _router(cfg)
    if router is None:
        return 2
    inhibition = None
    if firing:
        inhibitor = _inhibitor(cfg)
        if inhibitor is None:
            return 2
        inhibition = inhibitor.inhibited_by(labels, firing)
    smap = loaded if inhibition else None
    matches = router.match(labels)
    held = [None] * len(matches)
    if when:
        schedule = _schedule(cfg, args.config)
        if schedule is None:
            return 2
        held = _held_back(schedule, matches, when)
    receivers = _receivers_of(matches)
    notified = _receivers_of(m for m, why in zip(matches, held) if not why)

    if args.format == "json":
        print(json.dumps({
            "labels": labels,
            "at": when and when.isoformat(),
            "receivers": receivers,
            "notified": ([] if inhibition else notified) if when else None,
            "routes": [{**_route_match_json(m), "held": why and {
                "reason": why.reason, "time_intervals": list(why.intervals),
            }} for m, why in zip(matches, held)],
            "firing": firing,
            "inhibited": inhibition is not None,
            "inhibited_by": _inhibition_json(inhibition, smap),
        }, ensure_ascii=False, indent=2))
        return 0

    console.print()
    console.print(f"  [bold]Labels[/bold]  {escape(_format_labels(labels))}")
    for alert in firing:
        console.print(f"  [bold]Firing[/bold]  {escape(_format_labels(alert))}")
    if when:
        # also where the intervals are, if the clocks show another time there
        moments = [when]
        for place in (z for m in matches for z in schedule.zones(m.opts)):
            there = when.astimezone(place)
            if there.utcoffset() not in [t.utcoffset() for t in moments]:
                moments.append(there)
        console.print(f"  [bold]At[/bold]      {escape('  ·  '.join(map(describe, moments)))}",
                      soft_wrap=True)
    for n, m in enumerate(matches, 1):
        here = m.path[-1]
        console.print()
        prefix = f"[dim]{n}.[/dim] " if len(matches) > 1 else ""
        console.print("  " + prefix + "[dim] → [/dim]".join(escape(p) for p in m.path))
        grid = Table.grid(padding=(0, 3))
        grid.add_column(style="dim", no_wrap=True)
        grid.add_column()
        grid.add_column(style="dim")
        for key in _ROUTE_SETTINGS:
            value = getattr(m.opts, key)
            if key.endswith("_time_intervals") and not value:
                continue
            if key == "group_by" and value == (GROUP_BY_ALL,):
                shown = "... (every label)"
            elif key == "group_by":
                shown = ", ".join(value) if value else "(none — one group for all alerts)"
            elif isinstance(value, tuple):
                shown = ", ".join(value)
            else:
                shown = value or "(none)"
            origin = m.opts.origin.get(key)
            if origin is None:
                source = "Alertmanager default"
            elif origin == here:
                source = "set here"
            else:
                source = f"inherited from {origin}"
            style = "bold" if key == "receiver" else ""
            grid.add_row(key, Text(shown, style=style), source)
        console.print(Padding(grid, (0, 0, 0, 4), expand=False))
    console.print()
    console.print(Rule(style="dim"))
    if inhibition:
        line, col = smap.locate(inhibition.rule)
        console.print(
            f"  [bold yellow]Inhibited[/bold yellow] by {escape(inhibition.rule)}"
            f"  ·  {escape(position(_display(args.config), line, col))}", soft_wrap=True,
        )
        console.print(f"     while firing: {escape(_format_labels(inhibition.source))}")
        if receivers:
            console.print(f"  Routed to: [bold]{escape(', '.join(receivers))}[/bold], but no "
                          f"notification is sent while it is inhibited.\n")
        else:
            console.print("  [yellow]No receiver, and inhibited: the alert would not be "
                          "delivered.[/yellow]\n")
        return 0
    for why in filter(None, held):
        console.print(f"  [yellow]Held back:[/yellow] {escape(why.receiver)}, "
                      f"{_missed_text(why, loaded, args.config, escape)}", soft_wrap=True)
    if notified:
        console.print(f"  Delivered to: [bold]{escape(', '.join(notified))}[/bold]")
    elif receivers:
        console.print("  [bold yellow]Nobody is notified at this time.[/bold yellow]")
    else:
        console.print("  [yellow]No receiver: the alert would not be delivered.[/yellow]")
    if any(held):
        console.print("  [dim]A receiver held back gets the alert once its time intervals allow "
                      "it, if it still fires then.[/dim]", soft_wrap=True)
    elif not when and any(m.opts.mute_time_intervals or m.opts.active_time_intervals
                          for m in matches):
        console.print("  [dim]Its time intervals can hold the alert back. To see when, add a "
                      "time: --at 'sunday 03:00'[/dim]", soft_wrap=True)
    if firing:
        noun = "alert" if len(firing) == 1 else "alerts"
        console.print(f"  [dim]Not inhibited by the {len(firing)} firing {noun}.[/dim]")
    console.print()
    return 0


_MAX_ANSWERS = 10  # of `amlint why`, in text


def _cmd_why(args) -> int:
    from datetime import datetime, timezone

    from . import live, why
    wanted = _label_arguments(args.labels)
    if wanted is None:
        return 2
    if not is_url(args.url):
        err_console.print(f"[red]Cannot ask {escape(args.url)}:[/red] amlint why needs the address "
                          f"of a running Alertmanager, such as http://alertmanager:9093. For a "
                          f"file, amlint route shows who gets an alert", soft_wrap=True)
        return 2
    login = _login(args)
    if login is None:
        return 2
    loaded = _load_config(args.url, login=login)
    router, inhibitor = _router(loaded.cfg), _inhibitor(loaded.cfg)
    schedule = _schedule(loaded.cfg, args.url)
    if router is None or inhibitor is None or schedule is None:
        return 2
    if args.receiver:
        names = [_scalar(r.get("name")) for r in _receivers(loaded.cfg)]
        if args.receiver not in names:
            close = difflib.get_close_matches(args.receiver, names, n=1)
            hint = f". Did you mean '{escape(close[0])}'?" if close else ""
            err_console.print(f"[red]No receiver '{escape(args.receiver)}'[/red] in the running "
                              f"config{hint}", soft_wrap=True)
            return 2
    alerts = _ask("the alerts", live.alerts, args.url, login)
    now = datetime.now(timezone.utc)
    answers = why.explain([a for a in alerts if not why.differences(wanted, a.labels)],
                          loaded.cfg, router, inhibitor, schedule, now, args.receiver)
    nodes = {path: node for node, path in _walk_routes(loaded.cfg["route"])}

    def failed(detour) -> list:
        """(route, matcher, its label) for each matcher that the alert doesn't match."""
        matchers = [(path, _matchers(nodes[path])[i]) for path, i in detour.failed]
        return [(path, f'{name}{op}"{value}"', name) for path, (name, op, value) in matchers]

    if args.format == "json":
        def at(where) -> dict:
            line, col = loaded.locate(where)
            return {"line": line, "column": col}
        doc = {"alerts": [{
            "labels": a.alert.labels,
            "starts_at": a.alert.starts_at.isoformat(),
            "similar": a.similar,
            "silenced_by": [{"id": s.id, "created_by": s.created_by, "comment": s.comment,
                             "ends_at": s.ends_at and s.ends_at.isoformat()}
                            for s in a.alert.silenced_by],
            "inhibited_by": [_inhibition_json(i, loaded) if i.rule else
                             {"rule": None, "line": None, "column": None, "source": i.source}
                             for i in a.inhibited_by],
            "routes": [{"path": list(w.match.path), "receiver": w.match.receiver,
                        "held": w.held and {"reason": w.held.reason,
                                            "time_intervals": list(w.held.intervals)},
                        "new": w.new} for w in a.ways],
            "notified": a.notified,
            **({"not_routed": [{
                "route": d.route, **at(d.route), "taken_by": d.taken_by,
                "failed": [{"route": path, "matcher": text, "value": a.alert.labels.get(name)}
                           for path, text, name in failed(d)],
            } for d in a.detours]} if args.receiver else {}),
        } for a in answers]}
        if not answers:
            doc["closest"] = [{"labels": a.labels, "differs": names}
                              for a, names in why.closest(alerts, wanted)]
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0 if answers else 1

    console.print()
    if not answers:
        _print_no_such_alert(alerts, wanted, args.url)
        return 1
    for n, answer in enumerate(answers[:_MAX_ANSWERS]):
        if n:
            console.print(Rule(style="dim"))
        _print_answer(answer, loaded, now, args, failed)
    left = sum(1 + a.similar for a in answers[_MAX_ANSWERS:])
    if left:
        console.print(f"  [dim]…and {left} more alert{'s' if left != 1 else ''}. Add labels to "
                      f"choose one.[/dim]\n")
    return 0


def _preview_templates(args, loaded):
    """The templates to run: the files --templates names, or those of the config. PreviewError if
    Alertmanager can't load them."""
    from .preview import PreviewError, Templates
    from .templates import Source, template_sources
    if not args.templates:
        sources = template_sources(loaded.cfg, _basedir(args.config), loaded.templates)
        entries = loaded.cfg.get("templates")
        return Templates(sources, entries if isinstance(entries, list) else ())
    sources = []
    for pattern in args.templates:
        files = sorted(glob.glob(os.path.expanduser(pattern)))
        if not files:
            raise PreviewError(f"--templates {pattern} matches no file")
        sources += [Source("", _display(path), _read(path), None, os.path.basename(path))
                    for path in files]
    return Templates(sources)


def _preview_alerts(args, labels: dict) -> list:
    """The alerts to preview: the ones in the --alerts file that have the labels, or one alert
    with the labels. PreviewError if there are none."""
    from .preview import Firing, PreviewError, _now, read_alerts
    annotations = {}
    for text in args.annotation or ():
        name, equals, value = text.partition("=")
        if not equals or not name.strip():
            raise PreviewError(f"--annotation {text} isn't NAME=VALUE, such as "
                               f"summary='Disk is 95% full'")
        annotations[name.strip()] = value
    ended = _now() if args.resolved else None
    if not args.alerts:
        if not labels:
            raise PreviewError("give the labels of an alert, such as alertname=DiskFull "
                               "severity=critical, or a file of alerts with --alerts")
        return [Firing(labels, annotations, ends_at=ended)]
    try:
        alerts = read_alerts(_read(args.alerts))
    except PreviewError as e:
        raise PreviewError(f"{_display(args.alerts)}: {e}") from None
    alerts = [a._replace(annotations={**a.annotations, **annotations}, ends_at=ended or a.ends_at)
              for a in alerts if all(a.labels.get(k) == v for k, v in labels.items())]
    if not alerts:
        raise PreviewError(f"no alert in {_display(args.alerts)}"
                           + (f" has {_format_labels(labels)}" if labels else ""))
    return alerts


def _cmd_preview(args) -> int:
    from .preview import PreviewError, preview
    if args.config == "-" == args.alerts:
        err_console.print("[red]Cannot read both the config and the alerts from stdin[/red]")
        return 2
    labels = _label_arguments(args.labels)
    if labels is None:
        return 2
    try:
        alerts = _preview_alerts(args, labels)
        loaded = _load_config(args.config, **_input_options(args, args.config))
        if loaded.format == "grafana":
            raise PreviewError("these are Grafana's contact points, and amlint previews the "
                               "messages of an Alertmanager config")
        router = _router(loaded.cfg)
        if router is None:
            return 2
        names = [_scalar(r.get("name")) for r in _receivers(loaded.cfg)]
        if args.receiver and args.receiver not in names:
            close = difflib.get_close_matches(args.receiver, names, n=1)
            raise PreviewError(f"no receiver '{args.receiver}' in {_display(args.config)}"
                               + (f". Did you mean '{close[0]}'?" if close else ""))
        shown = preview(loaded.cfg, router, alerts, _preview_templates(args, loaded),
                        args.receiver, args.external_url)
    except PreviewError as e:
        err_console.print(f"[red]Cannot show a preview:[/red] {escape(str(e))}", soft_wrap=True)
        return 2
    if loaded.helm_tpl:
        err_console.print("[yellow]note:[/yellow] the chart renders this config as a template "
                          "first (tplConfig), which amlint doesn't", soft_wrap=True)
    if args.format == "json":
        print(json.dumps({
            "messages": [_message_json(m, loaded) for m in shown.messages],
            "others": [{"receiver": name, "integration": what} for name, what in shown.others],
        }, ensure_ascii=False, indent=2))
    else:
        console.print()
        for n, message in enumerate(shown.messages):
            if n:
                console.print(Rule(style="dim"))
            _print_message(message, args.config, loaded)
        _print_others(shown, alerts, args)
    return 1 if any(m.failed for m in shown.messages) else 0


def _message_json(m, loaded) -> dict:
    line, col = loaded.locate(m.where)
    return {
        "receiver": m.receiver, "integration": f"slack_configs[{m.index}]",
        "path": m.where, "line": line, "column": col, "routes": m.routes,
        "group_labels": m.group_labels,
        "alerts": [{"labels": a.labels, "annotations": a.annotations,
                    "status": "resolved" if a.ends_at else "firing"} for a in m.alerts],
        "sent": m.payload is not None, "payload": m.payload,
        "failed": m.failed and {"field": m.failed[0], "error": m.failed[1]},
        "cannot_run": m.cannot, "notes": m.notes,
    }


def _print_others(shown, alerts, args) -> None:
    """The notifications that have no preview, and what to do when there is none at all."""
    if not shown.messages and not shown.others:
        to = f"receiver '{escape(args.receiver)}'" if args.receiver else "a receiver that " \
            "notifies anyone"
        one = len(alerts) == 1
        console.print(f"  [bold yellow]Nothing to show:[/bold yellow] the alert{'' if one else 's'}"
                      f" {'does' if one else 'do'}n't reach {to}. See [bold]amlint route[/bold].\n",
                      soft_wrap=True)
    elif shown.others:
        also = "Also notified, without a preview" if shown.messages else \
            "No Slack message, and amlint previews only those. Notified"
        console.print(f"  [dim]{also}: " + ", ".join(
            f"{escape(name)} ({escape(what)})" for name, what in shown.others) + "[/dim]\n",
            soft_wrap=True)


_SPAN_STYLES = {"bold": "bold", "italic": "italic", "strike": "strike", "code": "red",
                "pre": "red", "mention": "bold blue"}


def _slack_text(text: str, formatted: bool = True, style: str = "") -> Text:
    """The text as Slack shows it; a link with another text is followed by its address."""
    from .preview import spans
    out = Text(style=style)
    for span in spans(text, formatted):
        out.append(_printable(span.text), " ".join(
            [_SPAN_STYLES[s] for s in span.style] + ["blue underline"] * bool(span.url)))
        if span.url and span.url != span.text:
            out.append(f" ({_printable(span.url)})", "dim")
    return out


def _printable(text: str) -> str:
    """The text without control characters and bytes that aren't UTF-8."""
    return "".join(c if c in "\n\t" or c >= " " and not "\x7f" <= c <= "\x9f" and not (
        "\ud800" <= c <= "\udfff") else "\ufffd" for c in text)


def _print_message(m, path, loaded) -> None:
    """One message, about the way Slack draws it."""
    from .preview import bar_color, missing_annotations
    line = loaded.locate(m.where)[0]
    console.print(f"  [bold]{escape(m.receiver)}[/bold]  [dim]slack_configs\\[{m.index}] at "
                  f"{escape(_display(path))}:{line}  ·  {escape(m.routes[-1])}[/dim]",
                  soft_wrap=True)
    if len(m.alerts) > 1:
        console.print(f"  [dim]{len(m.alerts)} alerts, grouped by "
                      f"{escape(_format_labels(m.group_labels))}[/dim]", soft_wrap=True)
    console.print()
    if m.payload is None:
        console.print("  [yellow]Not sent:[/yellow] resolved alerts are only sent with "
                      "[bold]send_resolved: true[/bold], which this receiver doesn't have.\n",
                      soft_wrap=True)
        return
    body = m.payload["attachments"][0]
    marked = body["mrkdwn_in"]

    def show(text: Text, bar: str = "") -> None:
        for row in text.wrap(console, max(console.width - 6, 20)):
            row.rstrip()
            console.print(Text("  ") + (Text("┃ ", bar) if bar else Text("")) + row,
                          soft_wrap=True)

    sender = Text(_printable(m.payload.get("username", "")), "bold")
    if m.payload.get("channel"):
        sender.append(f"  in {_printable(m.payload['channel'])}", "not bold dim")
    show(sender)
    for text, formatted in ((m.payload.get("text"), True), (body.get("pretext"),
                                                            "pretext" in marked)):
        if text:
            show(_slack_text(text, formatted))
    bar = bar_color(body.get("color", ""))
    if body.get("title"):
        show(_slack_text(body["title"], False, "bold"), bar)
        if body.get("title_link"):
            show(Text(_printable(body["title_link"]), "dim"), bar)
    if body["text"]:
        show(_slack_text(body["text"], "text" in marked), bar)
    for item in body.get("fields", ()):
        show(Text(_printable(item.get("title", "")), "bold"), bar)
        show(_slack_text(item.get("value", ""), "fields" in marked), bar)
    if body.get("actions"):
        show(Text("  ").join(Text(f"[ {_printable(a.get('text', ''))} ]", "bold")
                             for a in body["actions"]), bar)
        for item in body["actions"]:
            if item.get("url"):
                show(Text(f"{_printable(item.get('text', ''))}: {_printable(item['url'])}", "dim"),
                     bar)
    for key in ("image_url", "thumb_url"):
        if body.get(key):
            show(Text(f"{key}: {_printable(body[key])}", "dim"), bar)
    if body["footer"]:
        show(_slack_text(body["footer"], False, "dim"), bar)
    console.print()
    if m.failed:
        console.print(f"  [bold red]✖ {escape(m.failed[0])} fails:[/bold red] "
                      f"{escape(m.failed[1])}", soft_wrap=True)
        console.print("    Alertmanager still sends the message, with this field cut off there "
                      "and the ones after it empty.", soft_wrap=True)
    for name, why in m.cannot.items():
        console.print(f"  [yellow]⚠ {escape(name)} isn't shown:[/yellow] amlint can't run "
                      f"{escape(why)}", soft_wrap=True)
    if any(why.startswith("template ") for why in m.cannot.values()):
        console.print("    Give it the files with [bold]--templates[/bold]")
    missing = sorted(missing_annotations(m))
    for note in m.notes:
        if missing and note.startswith("annotations "):
            note += f". Set one with --annotation {missing[0]}='…'"
        console.print(f"  [dim]ℹ {escape(note)}[/dim]", soft_wrap=True)
    if m.failed or m.cannot or m.notes:
        console.print()


def _print_no_such_alert(alerts, wanted, url) -> None:
    from . import why
    console.print(f"  [bold yellow]No alert with these labels fires[/bold yellow] in "
                  f"{escape(_display(url))}.\n", soft_wrap=True)
    name = why.similar_name(alerts, wanted)
    close = why.closest(alerts, wanted)
    if not alerts:
        console.print("  No alert fires there at all.")
    elif close:
        console.print("  The closest ones:")
        for alert, names in close:
            differs = ", ".join(f"{n}={alert.labels[n]}" if alert.labels.get(n) else f"no {n}"
                                for n in names)
            console.print(f"    {escape(_format_labels(alert.labels))}  [dim]has "
                          f"{escape(differs)}[/dim]", soft_wrap=True)
    elif name:
        console.print(f"  Did you mean alertname={escape(name)}?")
    console.print("\n  [dim]Alertmanager only knows alerts that fire now. Prometheus sends one "
                  "once its for: has passed, with external_labels added and "
                  "alert_relabel_configs applied.\n  For alerts that are over, see amlint "
                  "replay.[/dim]\n", soft_wrap=True)


def _print_answer(a, loaded, now, args, failed) -> None:
    from .history import rough_duration
    from .timeintervals import describe

    def utc(when) -> str:
        return describe(when.astimezone(now.tzinfo))

    alert, age = a.alert, max(0, (now - a.alert.starts_at).total_seconds())
    console.print(f"  [bold]Alert[/bold]   {escape(_format_labels(alert.labels))}", soft_wrap=True)
    if a.similar:
        console.print(f"          [dim]and {a.similar} more alert{'s' if a.similar != 1 else ''} "
                      f"with the same answer[/dim]")
    console.print(f"  [bold]Firing[/bold]  since {utc(alert.starts_at)}, for "
                  f"{rough_duration(age) or '0s'}", soft_wrap=True)
    console.print()
    for s in alert.silenced_by:
        text = "by a silence that has just ended"
        if s.ends_at:
            left = rough_duration(max(0, (s.ends_at - now).total_seconds())) or "0s"
            text = f"until {utc(s.ends_at)}, for another {left}, by {s.created_by}" + (
                f": {' '.join(s.comment.split())}" if s.comment else "")
        console.print(f"  [bold yellow]Silenced[/bold yellow]   {escape(text)}", soft_wrap=True)
    for i in a.inhibited_by:
        text = "by an alert that has just ended"
        if i.source:
            text = f"while {_format_labels(i.source)} fires"
        if i.rule:
            where = position(_display(args.url), *loaded.locate(i.rule))
            text = f"by {i.rule} ({where}) {text}"
        console.print(f"  [bold yellow]Inhibited[/bold yellow]  {escape(text)}", soft_wrap=True)
    if alert.silenced_by or a.inhibited_by:
        console.print()

    notified = a.notified
    trails = [" → ".join(w.match.path) for w in a.ways]
    trail_w = max(map(len, trails))
    receiver_w = max(len(w.match.receiver or "") for w in a.ways)
    for trail, w in zip(trails, a.ways):
        opts, text = w.match.opts, ""
        if w.held:
            text = _missed_text(w.held, loaded, args.url)
        elif notified and w.new:
            text = (f"soon: within {opts.group_wait} (group_wait), or {opts.group_interval} "
                    f"(group_interval) if its group was already sent")
        elif notified:
            text = f"notified, again every {opts.repeat_interval}"
        receiver = w.match.receiver or ""
        gap = " " * (receiver_w - len(receiver) + 3) if text else ""
        style = "yellow" if w.held else "dim"
        console.print(f"  [dim]{escape(trail.ljust(trail_w))}[/dim]   [bold]{escape(receiver)}"
                      f"[/bold]{gap}[{style}]{escape(text)}[/{style}]", soft_wrap=True)
    console.print()

    if notified:
        if not any(w.held for w in a.ways):
            console.print("  [green]Nothing holds it back.[/green]")
        if not all(w.new for w in a.ways if not w.held):
            console.print("  [dim]If the first message never came, Alertmanager couldn't deliver "
                          "it. See its log, or its metric "
                          "alertmanager_notifications_failed_total.[/dim]", soft_wrap=True)
    else:
        while_ = " and ".join(
            word for word, on in (("silenced", alert.silenced_by), ("inhibited", a.inhibited_by))
            if on)
        console.print("  [bold yellow]Nobody is notified"
                      + (f" while it is {while_}" if while_ else "") + ".[/bold yellow]")
    console.print()
    if args.receiver:
        _print_detours(a, loaded, args, failed)


def _print_detours(a, loaded, args, failed) -> None:
    receiver = escape(args.receiver)
    if any(w.match.receiver == args.receiver for w in a.ways):
        return
    if not a.detours:
        console.print(f"  No route leads to {receiver}.\n")
        return
    console.print(f"  [bold]Why not {receiver}[/bold]")
    for d in a.detours[:3]:
        where = position(_display(args.url), *loaded.locate(d.route))
        console.print(f"    {escape(d.route)}  [dim]·  {escape(where)}[/dim]", soft_wrap=True)
        for path, matcher, name in failed(d):
            value = a.alert.labels.get(name)
            has = f"has {name}={value}" if value else f"has no {name}"
            subject = f"{path} " if path != d.route else ""
            console.print(f"      {escape(f'{subject}needs {matcher}, but the alert {has}')}",
                          soft_wrap=True)
        if d.taken_by and d.taken_by.startswith(d.route + "."):
            console.print(f"      {escape(d.taken_by)}, below it, takes the alert", soft_wrap=True)
        elif d.taken_by:
            console.print(f"      {escape(d.taken_by)} takes the alert first, and has no continue: "
                          f"true", soft_wrap=True)
    left = len(a.detours) - 3
    if left > 0:
        console.print(f"    [dim]…and {left} more route{'s' if left != 1 else ''}[/dim]")
    console.print()


_TEST_ASSERTIONS = ("expect", "receiver", "receivers", "drop")
_TEST_KEYS = ("name", "labels", "firing", "inhibited", "time") + _TEST_ASSERTIONS


class _Mapping(dict):
    """A YAML mapping with the node it was read from, which knows the lines of its keys."""
    node = None


class _TestsLoader(yaml.SafeLoader):
    def construct_yaml_map(self, node):
        data = _Mapping()
        data.node = node
        yield data
        data.update(self.construct_mapping(node))  # adds what the node merges with << to it


_TestsLoader.add_constructor("tag:yaml.org,2002:map", _TestsLoader.construct_yaml_map)
# a date or a time stays the text it is written as
_TestsLoader.add_constructor("tag:yaml.org,2002:timestamp", _TestsLoader.construct_scalar)


def _load_test_cases(path):
    """The cases of a tests file: a top-level list, or a mapping with a 'tests:' list. Each comes
    with what is wrong with its keys, or None."""
    doc = _read_yaml(path, loader=_TestsLoader)
    cases = doc.get("tests") if isinstance(doc, dict) else doc
    if not isinstance(cases, list):
        return None
    return [(case, _unknown_test_key(path, case)) for case in cases]


def _unknown_test_key(path, case):
    """The error for the first key of a test case that amlint doesn't know, or None."""
    if not isinstance(case, dict) or not set(case) - set(_TEST_KEYS):
        return None
    key = next(key for key, _ in case.node.value if key.value not in _TEST_KEYS)
    close = difflib.get_close_matches(key.value.lower(), _TEST_KEYS, n=1)
    hint = f", did you mean {close[0]}:?" if close else (
        ". A case can have name:, labels:, firing:, inhibited:, time: and one of "
        + ", ".join(f"{k}:" for k in _TEST_ASSERTIONS))
    return f"{_display(path)}:{key.start_mark.line + 1}: unknown key {key.value}:{hint}"


def _test_error(name: str, labels: dict, error: str):
    return {"name": name, "labels": labels, "passed": False, "error": error}, []


def _run_test_case(router, inhibitor, schedule, smap, i: int, case, error=None):
    """(result, matches) of one case; matches is empty when the case is malformed. `error` is
    what is wrong with its keys."""
    if not isinstance(case, dict):
        return _test_error(f"test #{i + 1}", {},
                           "test case must be a mapping with labels: and expect:")
    name = str(case.get("name") or f"test #{i + 1}")
    labels = case.get("labels") or {}
    if not isinstance(labels, dict):
        return _test_error(name, {}, "labels: must be a mapping of label names to values")
    labels = {str(k): _scalar(v) for k, v in labels.items()}
    if error:
        return _test_error(name, labels, error)
    asserted = [k for k in _TEST_ASSERTIONS if k in case]
    if len(asserted) > 1 or not asserted and "inhibited" not in case:
        return _test_error(name, labels, "test case must set exactly one of: expect, receiver, "
                                         "receivers, drop (or only inhibited:)")
    if "drop" in case and case["drop"] is not True:
        return _test_error(name, labels, "drop: only accepts true — use expect: to list receivers")
    firing = case.get("firing") or []
    if not isinstance(firing, list) or not all(isinstance(a, dict) for a in firing):
        return _test_error(name, labels, "firing: must be a list of label sets, "
                                         "e.g. [{alertname: NodeDown, instance: a}]")
    firing = [{str(k): _scalar(v) for k, v in a.items()} for a in firing]
    if "inhibited" in case and not isinstance(case["inhibited"], bool):
        return _test_error(name, labels, "inhibited: must be true or false")
    when = None
    if "time" in case:
        from .timeintervals import parse_when
        try:
            when = parse_when(case["time"] if isinstance(case["time"], str) else "")
        except ValueError as e:
            return _test_error(name, labels, f"time: {e}")
    # with firing: and no inhibited:, the case expects the alert to get through
    expect_inhibited = case.get("inhibited", False if "firing" in case else None)

    matches = router.match(labels)
    held = _held_back(schedule, matches, when) if when else [None] * len(matches)
    actual = _receivers_of(m for m, why in zip(matches, held) if not why)
    inhibition = inhibitor.inhibited_by(labels, firing) if firing else None
    expected, missing, unexpected, ordered, routed_ok = None, [], [], False, True
    if "expect" in case:
        raw = case["expect"]
        expected = [_scalar(r) for r in raw] if isinstance(raw, list) else (
            [] if raw is None else [_scalar(raw)]
        )
    elif "receivers" in case:
        expected = [_scalar(r) for r in case["receivers"] or []]
        ordered = True
    elif "receiver" in case:
        expected = [_scalar(case["receiver"])]
    elif "drop" in case:
        expected = []

    if expected is not None:
        missing = list((Counter(expected) - Counter(actual)).elements())
        unexpected = list((Counter(actual) - Counter(expected)).elements())
        routed_ok = actual == expected if ordered else not missing and not unexpected
    inhibited_ok = expect_inhibited is None or expect_inhibited == (inhibition is not None)
    return {
        "name": name, "labels": labels, "passed": routed_ok and inhibited_ok,
        "expected": None if expected is None else ", ".join(expected) or "(no receiver)",
        "actual": ", ".join(actual) or "(no receiver)",
        "missing": missing, "unexpected": unexpected,
        "routes": [m.path[-1] for m in matches],
        "order_only": ordered and not routed_ok and not missing and not unexpected,
        "firing": firing,
        "expected_inhibited": expect_inhibited,
        "inhibited": inhibition is not None,
        "inhibited_by": _inhibition_json(inhibition, smap),
        "time": case.get("time"),
        "held": [_missed_json(why, smap) for why in held if why],
    }, matches


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def _print_test_result(r: dict, config: str) -> None:
    if r["passed"]:
        console.print(f"  [bold green]✓[/bold green]  {escape(r['name'])}")
        return
    console.print(f"  [bold red]✗[/bold red]  {escape(r['name'])}")
    _print_test_failure(r, config, console)
    console.print()


def _print_test_failure(r: dict, config: str, console) -> None:
    if "error" in r:
        console.print(f"     [red]{escape(r['error'])}[/red]", soft_wrap=True)
    else:
        console.print(f"     [dim]labels:[/dim]    {escape(_format_labels(r['labels']))}")
        for alert in r["firing"]:
            console.print(f"     [dim]firing:[/dim]    {escape(_format_labels(alert))}")
        if r["time"]:
            from .timeintervals import describe, parse_when
            console.print(f"     [dim]time:[/dim]      {escape(describe(parse_when(r['time'])))}")
        if r["expected"] is not None:
            console.print(f"     [dim]expected:[/dim]  {escape(r['expected'])}")
            console.print(f"     [dim]actual:[/dim]    {escape(r['actual'])}")
        for rcv in r["missing"]:
            console.print(f"       [red]- {escape(rcv)}[/red]  [dim]expected, not delivered[/dim]")
        for rcv in r["unexpected"]:
            console.print(
                f"       [green]+ {escape(rcv)}[/green]  [dim]delivered, not expected[/dim]"
            )
        if r["order_only"]:
            console.print(
                "       [dim]same receivers, different order (receivers: is "
                "order-sensitive, expect: is not)[/dim]"
            )
        for h in r["held"]:
            from .notifications import Missed
            why = Missed(h["receiver"], h["reason"], tuple(h["time_intervals"]))
            console.print(f"     [dim]held back:[/dim] {escape(why.receiver)}, "
                          f"{_missed_text(why, None, config, escape)}", soft_wrap=True)
        if r["expected_inhibited"] is not None:
            console.print(f"     [dim]inhibited:[/dim] expected {_yes_no(r['expected_inhibited'])}"
                          f", actual {_yes_no(r['inhibited'])}")
        by = r["inhibited_by"]
        if by:
            console.print(
                f"       [dim]by[/dim] {escape(by['rule'])}  [dim]·[/dim]  "
                f"{escape(position(_display(config), by['line'], by['column']))}  "
                f"[dim]·  while firing:[/dim] {escape(_format_labels(by['source']))}",
                soft_wrap=True,
            )
        console.print(f"     [dim]routes:[/dim]    {escape(', '.join(r['routes']))}")


def _coverage_percent(cov) -> float:
    """Coverage as shown, to one decimal; 100.0 only when every route is covered."""
    percent = round(cov.percent, 1)
    return 99.9 if percent == 100 and cov.uncovered else percent


def _coverage_json(cov, smap, fail_under) -> dict:
    uncovered = []
    for path in cov.uncovered:
        line, col = smap.locate(path)
        uncovered.append({"path": path, "line": line, "column": col})
    return {
        "routes": len(cov.routes), "covered": len(cov.covered),
        "percent": _coverage_percent(cov), "fail_under": fail_under, "uncovered": uncovered,
    }


def _route_summary(node: dict, path: str) -> str:
    parts = _format_matchers(node)
    piece = "{" + ", ".join(parts) + "}" if parts else (
        "(root)" if path == "route" else "(catch-all)"
    )
    return f"{piece}  →  {node['receiver']}" if node.get("receiver") else piece


def _print_coverage(cov, cfg: dict, smap, config: str, fail_under, console=console) -> None:
    percent = _coverage_percent(cov)
    console.print(f"  [bold]Route coverage[/bold]  {len(cov.covered)} of {len(cov.routes)} "
                  f"routes  ·  {percent:.1f}%")
    if cov.uncovered:
        nodes = {path: node for node, path in _walk_routes(cfg["route"])}
        console.print("  [dim]Not matched by any test case:[/dim]")
        rows = [(path, position(_display(config), *smap.locate(path)))
                for path in cov.uncovered]
        path_w = max(len(path) for path, _ in rows)
        loc_w = max(len(loc) for _, loc in rows)
        for path, loc in rows:
            row = Text(f"    {path.ljust(path_w)}   {loc.ljust(loc_w)}   ")
            row.append(_route_summary(nodes[path], path), style="dim")
            console.print(row, soft_wrap=True)  # keep file:line:col in one piece
    if fail_under is not None and percent < fail_under:
        console.print(f"  [red]✖ {_below(percent, fail_under)}[/red]")
    console.print()


def _below(percent: float, fail_under: float) -> str:
    return f"Route coverage {percent:.1f}% is below --fail-under {fail_under:g}%"


def _plain(print_to) -> str:
    """What print_to(console) prints, as plain text."""
    out = io.StringIO()
    print_to(Console(file=out, color_system=None, highlight=False, width=10_000))
    return textwrap.dedent(out.getvalue()).strip("\n")


def _junit_case(r: dict, config: str, file: str, line) -> Case:
    if r["passed"]:
        return Case(r["name"], file, line)
    text = _plain(lambda out: _print_test_failure(r, config, out))
    if "error" in r:
        return Case(r["name"], file, line, "error", r["error"], text)
    said = []
    if r["missing"] or r["unexpected"] or r["order_only"]:
        said.append(f"expected {r['expected']}, got {r['actual']}")
    if r["expected_inhibited"] not in (None, r["inhibited"]):
        said.append("inhibited, but expected not to be" if r["inhibited"]
                    else "not inhibited, but expected to be")
    return Case(r["name"], file, line, "failure", "; ".join(said), text)


def _cmd_test(args) -> int:
    loaded = _load_config(args.config, **_input_options(args, args.config))
    cfg = loaded.cfg
    router = _router(cfg)
    if router is None:
        return 2

    if args.tests:
        files = [args.tests]
    else:
        try:
            files = tests_for_config(load_project_config(), args.config, os.getcwd())
        except ConfigError as e:
            err_console.print(f"[red]Cannot use the project config:[/red] {escape(str(e))}",
                              soft_wrap=True)
            return 2
        if not files:
            err_console.print(
                f"[red]No tests file:[/red] give one after {escape(args.config)}, or map the "
                f"config to its tests under tests: in .amlint.yml", soft_wrap=True)
            return 2
    cases, places = [], []
    for path in files:
        part = _load_test_cases(path)
        if part is None:
            err_console.print(
                f"[red]Invalid test file:[/red] {escape(path)} must be a list of test cases, "
                f"or have a top-level 'tests:' list."
            )
            return 2
        cases += part
        places += [(_report_path(path), case.node.start_mark.line + 1
                    if isinstance(case, _Mapping) else None) for case, _ in part]

    inhibitor = schedule = None
    if any(isinstance(case, dict) and "firing" in case for case, _ in cases):
        inhibitor = _inhibitor(cfg)
        if inhibitor is None:
            return 2
    if any(isinstance(case, dict) and "time" in case for case, _ in cases):
        schedule = _schedule(cfg, args.config)
        if schedule is None:
            return 2
    coverage = args.coverage or args.fail_under is not None
    smap = loaded if coverage or inhibitor is not None else None

    runs = [_run_test_case(router, inhibitor, schedule, smap, i, *case)
            for i, case in enumerate(cases)]
    results = [r for r, _ in runs]
    cov = route_coverage(router, (matches for _, matches in runs)) if coverage else None
    below = (cov is not None and args.fail_under is not None
             and _coverage_percent(cov) < args.fail_under)

    if args.format == "json":
        doc = results if cov is None else {
            "tests": results, "coverage": _coverage_json(cov, smap, args.fail_under),
        }
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    elif args.format == "junit":
        config = _report_path(args.config)
        report = [_junit_case(r, config, *at) for r, at in zip(results, places)]
        if cov is not None:
            text = _plain(lambda out: _print_coverage(cov, cfg, smap, config, args.fail_under, out))
            report.append(Case("route coverage", config, None, *(
                ("failure", _below(_coverage_percent(cov), args.fail_under)) if below else ("", "")
            ), text))
        print(junit(config, report))
    else:
        console.print()
        for r in results:
            _print_test_result(r, args.config)
        passed_n = sum(1 for r in results if r["passed"])
        failed_n = len(results) - passed_n
        console.print(Rule(style="dim"))
        if failed_n:
            console.print(f"  [red]{failed_n} failed[/red]  ·  [green]{passed_n} passed[/green]\n")
        else:
            console.print(f"  [green]{passed_n} passed[/green]\n")
        if cov is not None:
            _print_coverage(cov, cfg, smap, args.config, args.fail_under)

    return 1 if below or any(not r["passed"] for r in results) else 0


_INIT_TEMPLATE = """\
global:
  resolve_timeout: 5m

route:
  receiver: default
  group_by: [alertname, cluster]
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  routes: []

receivers:
  - name: default
    webhook_configs:
      - url: http://your-webhook-url/alert

inhibit_rules: []
"""


def _cmd_fix(args) -> int:
    """Rewrite what amlint can fix in each file: in place, or as a diff with --diff."""
    from .fixes import FIXABLE, fix_text
    if any(map(is_url, args.files)):
        err_console.print("[red]Cannot fix a running config:[/red] fix the file it is deployed "
                          "from, and reload Alertmanager", soft_wrap=True)
        return 2
    _, ignore, _, _ = _project_settings(args)
    # reports go to stderr when stdout carries the config or the diff
    out = err_console if args.diff or "-" in args.files else console
    changed = False
    for path in args.files:
        text = _read(path, newline="")
        crlf = "\r\n" in text
        text = text.replace("\r\n", "\n")
        loaded = _load_input(path, text, args.input_format, args.matcher_strategy)
        findings = apply_locations(lint(loaded.cfg, ignore=ignore, only=set(FIXABLE)), loaded)
        new, fixed, left = fix_text(text, loaded, findings)
        for f in fixed:
            out.print(f"  [green]✔ fixed[/green]  [dim]\\[{f.code}][/dim]  ·  "
                      f"{escape(_location(path, f))}  ·  {escape(f.where)}", soft_wrap=True)
        for f in left:
            out.print(f"  [yellow]✗ left[/yellow]   [dim]\\[{f.code}][/dim]  ·  "
                      f"{escape(_location(path, f))}  ·  {escape(f.where)}: amlint can't rewrite "
                      f"this one safely; change it by hand", soft_wrap=True)
        if new == text:
            if not left:
                out.print(f"[dim]{escape(_display(path))}: nothing to fix[/dim]")
            if path == "-" and not args.diff:
                sys.stdout.write(text)
            continue
        changed = True
        if crlf:
            text, new = text.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        if args.diff:
            name = _display(path)
            sys.stdout.writelines(difflib.unified_diff(
                text.splitlines(keepends=True), new.splitlines(keepends=True), name, name))
        elif path == "-":
            sys.stdout.write(new)
        else:
            with open(path, "w", newline="") as f:
                f.write(new)
            out.print(f"[bold]{escape(path)}[/bold]: fixed {len(fixed)} of "
                      f"{len(fixed) + len(left)}")
    return 1 if args.diff and changed else 0


def _cmd_init() -> int:
    print(_INIT_TEMPLATE, end="")
    return 0


def _routing_diff(old_cfg: dict, new_cfg: dict):
    """(RoutingDiff, the changes of its inhibit rules, None), or (None, [], why the configs can't
    be compared)."""
    from .inhibition import diff_inhibition
    from .notifications import integrations
    routers = []
    for side, cfg in (("old", old_cfg), ("new", new_cfg)):
        try:
            routers.append(Router(cfg.get("route")))
        except RoutingError as e:
            return None, [], f"{side} config: {e}"
    notified = {name for name, items in integrations(old_cfg).items() if items}
    # nothing was sent before the first config, so it can't inhibit more than that
    inhibition = (diff_inhibition(old_cfg, new_cfg, routers[1]) if old_cfg.get("route") else [])
    return diff_routing(*routers, notified=notified), inhibition, None


def _routing_diff_json(rdiff, inhibition, skipped) -> dict:
    if rdiff is None:
        return {"skipped": skipped}
    return {
        "checked": rdiff.checked,
        "truncated": rdiff.truncated,
        "losing": rdiff.losing,
        "changes": [{
            "labels": c.labels,
            "similar": c.similar,
            "lost": c.lost,
            "differences": c.differences(),
            "old": [_route_match_json(m) for m in c.old],
            "new": [_route_match_json(m) for m in c.new],
        } for c in rdiff.changes],
        "inhibition": [{
            "inhibited": "more" if c.more else "less",
            "target": c.target, "source": c.source, "equal": c.equal, "receivers": c.receivers,
            "rule": c.rule, "line": c.line, "column": c.col,
        } for c in inhibition],
    }


def _print_routing_diff(rdiff, inhibition, skipped, args) -> None:
    console.print(Rule("[bold]Routing[/bold]", style="dim"))
    if rdiff is None:
        console.print(f"\n  [yellow]Routing not compared:[/yellow] {escape(skipped)}\n")
        return
    checked = f"{rdiff.checked} label set{'s' if rdiff.checked != 1 else ''} checked"
    if rdiff.truncated:
        checked += " (limit reached, not every combination was tried)"
    if not rdiff.changes and not inhibition:
        console.print(
            f"\n  [bold green]✓[/bold green]  No routing changes  [dim]· {checked}[/dim]\n"
        )
        return
    console.print()
    for c in rdiff.changes:
        console.print(f"  [bold]{escape(_format_labels(c.labels))}[/bold]")
        grid = Table.grid(padding=(0, 3))
        grid.add_column(style="dim", no_wrap=True)
        grid.add_column()
        for d in c.differences():
            same = d["setting"] == d["subject"]
            what = d["subject"] if same else f"{d['subject']}  {d['setting']}"
            grid.add_row(Text(what), Text(f"{d['old']} → {d['new']}"))
        console.print(Padding(grid, (0, 0, 0, 4), expand=False))
        if c.similar:
            more = "label set" if c.similar == 1 else "label sets"
            console.print(f"    [dim]and {c.similar} more {more} with the same change[/dim]")
        console.print()
    for c in inhibition:
        console.print(f"  [bold]{escape(', '.join(c.target) or 'every alert')}[/bold]"
                      f"  inhibited in {'more' if c.more else 'fewer'} cases", soft_wrap=True)
        source = f"{', '.join(c.source) or 'any other alert'} fires"
        if c.equal:
            source += f" with the same {', '.join(c.equal)}"
        path = _display(args.new if c.more else args.old)
        for name, value in (("while", source), ("receivers", some(c.receivers)),
                            ("rule", f"{c.rule}  {position(path, c.line, c.col)}")):
            if value:
                console.print(f"    [dim]{name.ljust(9)}[/dim]   {escape(value)}", soft_wrap=True)
        console.print()

    def count(n, what) -> str:
        return f"{n} {what} change{'s' if n != 1 else ''}"
    n, losing = len(rdiff.changes), rdiff.losing
    line = f"[yellow]{count(n, 'routing')}[/yellow]" if n else "No routing changes"
    if losing:
        line += f"  · [red]{losing} lose{'s' if losing == 1 else ''} a receiver[/red]"
    if inhibition:
        line += f"  · [yellow]{count(len(inhibition), 'inhibition')}[/yellow]"
    console.print(f"  {line}  [dim]· {checked}[/dim]\n", soft_wrap=True)


def _skip_group_by_resets(path, loaded) -> None:
    from .live import forget_group_by_resets
    for where in forget_group_by_resets(loaded.cfg):
        line, _ = loaded.locate(where + ".group_by")
        err_console.print(f"[yellow]note:[/yellow] {escape(_display(path))}:{line}: group_by: "
                          f"\\[] isn't compared, because Alertmanager leaves it out of the config "
                          f"it returns", soft_wrap=True)


def _cmd_diff(args):
    if args.fail_on_lost and args.no_routing:
        err_console.print("[red]Cannot diff:[/red] --fail-on-lost compares the routing, so it "
                          "doesn't go with --no-routing", soft_wrap=True)
        return 2
    # Alertmanager rewrites its config, so what the checks say about the text isn't comparable
    running = is_url(args.old) or is_url(args.new)
    if running and args.no_routing:
        err_console.print("[red]Cannot diff:[/red] of a running Alertmanager only the routing and "
                          "the inhibit rules are compared, so --no-routing leaves nothing to "
                          "compare", soft_wrap=True)
        return 2
    options = _input_options(args, args.old, args.new)
    if running:
        old, new = _both(lambda path: _load_config(path, **options), args.old, args.new)
        old_findings, new_findings = [], []
        if is_url(args.old) != is_url(args.new):
            _skip_group_by_resets(*(args.new, new) if is_url(args.old) else (args.old, old))
    else:
        proj, ignore, only, severity = _project_settings(args)
        options.update(ignore=ignore, severity=severity, only=only or None,
                       policies=_policies(proj))
        old, old_findings = _lint_file(args.old, **options)
        new, new_findings = _lint_file(args.new, **options)
    old_cfg, new_cfg = old.cfg, new.cfg
    if not old_cfg:
        # An empty old file (e.g. the config is new): nothing to fix, and nothing was routed.
        old_cfg, old_findings = {"route": {}}, []
    rdiff, inhibition, skipped = ((None, [], None) if args.no_routing else
                                  _routing_diff(old_cfg, new_cfg))
    for c in inhibition:
        c.line, c.col = (new if c.more else old).locate(c.rule)

    def key(f):
        return (f.code, f.where)

    old_counts = Counter(key(f) for f in old_findings)
    new_counts = Counter(key(f) for f in new_findings)
    added_keys = new_counts - old_counts
    fixed_keys = old_counts - new_counts

    added, remaining = [], dict(added_keys)
    for f in new_findings:
        k = key(f)
        if remaining.get(k, 0) > 0:
            added.append(f)
            remaining[k] -= 1

    fixed, remaining = [], dict(fixed_keys)
    for f in old_findings:
        k = key(f)
        if remaining.get(k, 0) > 0:
            fixed.append(f)
            remaining[k] -= 1

    unchanged = len(old_findings) - len(fixed)
    code = 1 if added else 0
    if args.fail_on_lost:
        if rdiff is None:
            err_console.print("[red]Cannot tell if an alert loses a receiver:[/red] the routing "
                              f"was not compared: {escape(skipped)}", soft_wrap=True)
            code = 2
        elif rdiff.losing:
            code = 1

    if args.format == "json":
        def entry(f):
            return {"code": f.code, "level": f.level, "message": f.msg, "where": f.where,
                    "line": f.line, "column": f.col}
        doc = {
            "added":  [entry(f) for f in added],
            "fixed":  [entry(f) for f in fixed],
            "unchanged": unchanged,
        }
        if running:
            doc["findings_skipped"] = ("a running Alertmanager returns its config without comments "
                                       "and secrets, and with every default filled in")
        if not args.no_routing:
            doc["routing"] = _routing_diff_json(rdiff, inhibition, skipped)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return code

    if args.format == "markdown":
        tree = None if args.no_routing else mermaid.changed_routes(old_cfg.get("route"),
                                                                   new_cfg.get("route"))
        print(diff_report(_display(args.old), _display(args.new), added, fixed, unchanged,
                          rdiff, inhibition, skipped, routing=not args.no_routing, tree=tree,
                          findings=not running),
              end="")
        return code

    if running:
        console.print("\n  [dim]Compares what happens to alerts: routes, timings and inhibit "
                      "rules. Not findings, and not the settings inside receivers and time "
                      "intervals.[/dim]\n", soft_wrap=True)
        _print_routing_diff(rdiff, inhibition, skipped, args)
        return code

    if not added and not fixed:
        console.print("\n  [bold green]✓[/bold green]  No changes in findings.\n")
        if not args.no_routing:
            _print_routing_diff(rdiff, inhibition, skipped, args)
        return code

    console.print()
    for f in fixed:
        console.print(f"  [bold green]FIXED[/bold green]  {escape(f'[{f.code}]')}"
                      f"  ·  {escape(_location(args.old, f))}"
                      + (f"  ·  [dim]{escape(f.where)}[/dim]" if f.where else ""),
                      soft_wrap=True)
        console.print(f"     {escape(f.msg)}")
        console.print()
    for f in added:
        console.print(f"  [bold red]NEW  [/bold red]  {escape(f'[{f.code}]')}"
                      f"  ·  {escape(_location(args.new, f))}"
                      + (f"  ·  [dim]{escape(f.where)}[/dim]" if f.where else ""),
                      soft_wrap=True)
        console.print(f"     {escape(f.msg)}")
        console.print()

    console.print(Rule(style="dim"))
    console.print(
        f"  [green]{len(fixed)} fixed[/green]"
        f"  ·  [red]{len(added)} new[/red]"
        f"  ·  {unchanged} unchanged\n"
    )
    if not args.no_routing:
        _print_routing_diff(rdiff, inhibition, skipped, args)
    return code


def _replay_side(cfg: dict, which: str, path: str):
    """The config, ready to replay alerts through, or None after printing why it can't be."""
    from .replay import Side
    try:
        side = Side(cfg)
    except RoutingError as e:
        err_console.print(f"[red]Cannot replay the {which} config[/red] "
                          f"({escape(_display(path))}): {escape(str(e))}", soft_wrap=True)
        return None
    if side.local_time:
        _note_local_time(path)
    return side


def _replay_login(args, path):
    """The login for a config that is the address of a running Alertmanager: the one for
    Prometheus if it is on the same server, as in Mimir. Exits 2 if it can't be used."""
    if not is_url(path):
        return None
    from .httpconfig import Login, same_server
    if args.prometheus and same_server(args.prometheus, path):
        login = _login(args)
        if login is None:
            sys.exit(2)
        return login
    return Login(hint="save its config to a file and replay that, since the login of replay is "
                      "for Prometheus")


def _login(args):
    """The login for the server from --http-config and --header; None after printing why not."""
    from .httpconfig import HTTPConfigError, Login, load
    login = Login()
    if args.http_config:
        try:
            login = load(args.http_config)
        except HTTPConfigError as e:
            err_console.print(f"[red]Cannot use the login[/red] ({escape(args.http_config)}): "
                              f"{escape(str(e))}", soft_wrap=True)
            return None
    login.headers.update((name.lower(), value) for name, value in args.header or ())
    return login


def _read_history(args):
    """The alerts that fired, from Prometheus or a file; None after printing why not."""
    from .history import HistoryError, fetch, parse
    if args.history:
        try:
            with open(args.history, encoding="utf-8") as f:
                return parse(f.read())
        except (OSError, UnicodeDecodeError, HistoryError) as e:
            why = e.strerror if isinstance(e, OSError) else str(e)
            err_console.print(f"[red]Cannot read the alert history[/red] "
                              f"({escape(args.history)}): {escape(str(why))}", soft_wrap=True)
            return None
    login = _login(args)
    if login is None:
        return None
    days = args.days or _REPLAY_DAYS
    try:
        with err_console.status("Reading the alert history from Prometheus") as status:
            history, warnings = fetch(
                args.prometheus, days, args.step or _REPLAY_STEP, login=login,
                progress=lambda done, total: status.update(
                    f"Reading the alert history from Prometheus: {done} of {total} queries done"))
    except HistoryError as e:
        err_console.print(f"[red]No alert history:[/red] {escape(str(e))}", soft_wrap=True)
        return None
    for warning in warnings:
        err_console.print(f"[yellow]warning:[/yellow] from Prometheus: {escape(warning)}",
                          soft_wrap=True)
    return history


def _missed_json(missed, loaded) -> dict:
    out = {"receiver": missed.receiver, "reason": missed.reason}
    if missed.intervals:
        out["time_intervals"] = list(missed.intervals)
    if missed.rule:
        line, col = loaded.locate(missed.rule)
        out["inhibited_by"] = {"rule": missed.rule, "line": line, "column": col,
                               "source": missed.source}
    return out


def _replay_json(result, history, old, new) -> dict:
    from .history import format_time
    from .replay import KINDS

    def outcome(o, loaded):
        return {"receivers": o.receivers, "missed": [_missed_json(m, loaded) for m in o.missed]}

    def shifts(items, loaded):
        return [{**_missed_json(s.held, loaded), "seconds": round(s.seconds)} for s in items]

    return {
        "history": {"start": format_time(history.start), "end": format_time(history.end),
                    "step": history.step, "first_alert": format_time(history.alerts[0].start)},
        "alerts": result.alerts,
        **{kind: result.count(kind) for kind in KINDS},
        "unchanged": result.unchanged,
        "changes": [{
            "alertname": c.alertname,
            "labels": c.labels,
            "count": c.count,
            "lost": [_missed_json(m, new) for m in c.lost],
            "gained": [_missed_json(m, old) for m in c.gained],
            "later": shifts(c.later, new),
            "sooner": shifts(c.sooner, old),
            "undelivered": c.undelivered,
            "example": {"labels": c.example.labels, "start": format_time(c.example.start),
                        "end": format_time(c.example.end)},
            "old": outcome(c.old, old),
            "new": outcome(c.new, new),
        } for c in result.changes],
        "notifications": [{"receiver": n.receiver, "integration": n.integration,
                           "old": n.old, "new": n.new} for n in result.notifications],
    }


def _missed_text(missed, loaded, path, quote=str) -> str:
    """Why a receiver doesn't get an alert, in a few words; empty when no route leads there.
    What comes from the config or an alert goes through `quote`."""
    from . import notifications
    names = quote(", ".join(missed.intervals))
    if missed.reason == notifications.INHIBITED:
        line, col = loaded.locate(missed.rule)
        return (f"inhibited by {quote(missed.rule)} ({quote(position(_display(path), line, col))}) "
                f"while {quote(_format_labels(missed.source))} fires")
    return {
        notifications.MUTED: f"muted by {names}",
        notifications.INACTIVE: f"outside {names}",
        notifications.RESOLVED: "resolved before its group was sent",
        notifications.NOT_NEW: "not new, the last notification still said it fires",
        notifications.NO_INTEGRATION: "no integration",
    }.get(missed.reason, "")


def _print_replay(result, history, old, new, args) -> None:
    from .history import minute, rough_duration
    from .replay import SECTIONS

    def alerts(n) -> str:
        return f"{n} alert{'s' if n != 1 else ''}"

    console.print(f"\n  {alerts(result.alerts)} fired from {minute(history.start)} to "
                  f"{minute(history.end)} UTC, the first at {minute(history.alerts[0].start)}\n",
                  soft_wrap=True)
    if not result.changes:
        console.print("  [bold green]✓[/bold green]  Every alert reaches the same receivers.\n")
    for title, kinds in SECTIONS:
        changes = [c for c in result.changes if c.kind in kinds]
        if not changes:
            continue
        console.print(Rule(f"[bold]{title}[/bold]", style="dim"))
        console.print()
        for c in changes:
            name = c.alertname or "(no alertname)"
            shared = f"  {_format_labels(c.labels)}" if c.labels else ""
            console.print(f"  [bold]{escape(name)}[/bold]{escape(shared)}"
                          f"  [dim]·[/dim]  {alerts(c.count)}", soft_wrap=True)
            for m in c.lost:
                why = _missed_text(m, new, args.new)
                console.print(f"    [red]- {escape(m.receiver)}[/red]"
                              + (f"  [dim]{escape(why)}[/dim]" if why else ""), soft_wrap=True)
            for m in c.gained:
                why = _missed_text(m, old, args.old)
                console.print(f"    [green]+ {escape(m.receiver)}[/green]"
                              + (f"  [dim]before: {escape(why)}[/dim]" if why else ""),
                              soft_wrap=True)
            for shifts, how, loaded, path in ((c.later, "later:", new, args.new),
                                              (c.sooner, "sooner, before:", old, args.old)):
                for s in shifts:
                    text = (f"{'up to ' if c.count > 1 else ''}{rough_duration(s.seconds)} {how} "
                            f"{_missed_text(s.held, loaded, path)}")
                    console.print(f"    [yellow]~ {escape(s.held.receiver)}[/yellow]"
                                  f"  [dim]{escape(text)}[/dim]", soft_wrap=True)
            if c.undelivered:
                lost = {m.receiver for m in c.lost}
                routed = "; ".join(f"{m.receiver}: {_missed_text(m, new, args.new)}"
                                   for m in c.new.missed if m.receiver not in lost)
                console.print("    [bold red]nobody gets it[/bold red]"
                              + (f"  [dim]{escape(routed)}[/dim]" if routed else ""),
                              soft_wrap=True)
            other = {k: v for k, v in c.example.labels.items()
                     if k != "alertname" and k not in c.labels}
            example = minute(c.example.start) + " UTC" + (f", {_format_labels(other)}"
                                                        if other else "")
            console.print(f"    [dim]{'at' if c.count == 1 else 'latest at'} "
                          f"{escape(example)}[/dim]", soft_wrap=True)
            console.print()
    _print_notifications(result.notifications)
    if result.changes:
        console.print(Rule(style="dim"))
        later, sooner = result.count("later"), result.count("sooner")
        console.print(f"  [red]{result.count('losing')} lose a receiver[/red]"
                      + (f"  ·  [yellow]{later} come{'s' if later == 1 else ''} later[/yellow]"
                         if later else "")
                      + f"  ·  [green]{result.count('gaining')} only gain one[/green]"
                      + (f"  ·  {sooner} come{'s' if sooner == 1 else ''} sooner" if sooner else "")
                      + f"  ·  {result.unchanged} unchanged\n")


def _print_notifications(counts) -> None:
    """How many notifications each receiver gets, for those the new config changes."""
    changed = [n for n in counts if n.old != n.new]
    if not changed:
        console.print("  [bold green]✓[/bold green]  Every receiver gets as many notifications "
                      "as before.\n")
        return
    console.print(Rule("[bold]Notifications each receiver gets[/bold]", style="dim"))
    console.print()
    rows = [("receiver", "integration", "old", "new", "")]
    rows += [(n.receiver, n.integration, str(n.old), str(n.new), f"{n.new - n.old:+d}")
             for n in changed]
    if len(counts) > 1:
        old, new = sum(n.old for n in counts), sum(n.new for n in counts)
        rows.append(("all receivers", "", str(old), str(new), f"{new - old:+d}"))
    widths = [max(map(len, column)) for column in zip(*rows)]
    for i, row in enumerate(rows):
        cells = [cell.ljust(w) if j < 2 else cell.rjust(w)
                 for j, (cell, w) in enumerate(zip(row, widths))]
        text = escape("  " + "    ".join(cells).rstrip())
        style = "dim" if i == 0 else "bold" if i > len(changed) else ""
        console.print(f"[{style}]{text}[/{style}]" if style else text, soft_wrap=True)
    same = len(counts) - len(changed)
    if same:
        console.print(f"  [dim]{same} other{'s' if same != 1 else ''} get{'s' if same == 1 else ''}"
                      f" as many as before[/dim]")
    console.print()


def _cmd_replay(args) -> int:
    problem = None
    if args.history and args.export:
        problem = "--export writes what --prometheus returns, so it doesn't go with --history"
    elif args.history and (args.days or args.step):
        problem = "--days and --step go with --prometheus: a file has its own period and step"
    elif args.history and (args.header or args.http_config):
        problem = "--header and --http-config go with --prometheus: a file needs no login"
    elif args.old and not args.new:
        problem = "give two configs, the old one first"
    elif not args.old and not args.export:
        problem = "give the old and the new config, or --export to only save the history"
    if problem:
        err_console.print(f"[red]Cannot replay:[/red] {escape(problem)}", soft_wrap=True)
        return 2

    old = new = None
    if args.old:
        old, new = _both(lambda path: _load_config(
            path, args.input_format, args.matcher_strategy, _replay_login(args, path)),
            args.old, args.new)
        # as in diff, an empty old file means nothing was routed before
        old_side = _replay_side(old.cfg or {"route": {}}, "old", args.old)
        new_side = _replay_side(new.cfg, "new", args.new)
        if old_side is None or new_side is None:
            return 2

    history = _read_history(args)
    if history is None:
        return 2
    if args.export:
        from .history import dump
        try:
            with open(args.export, "w", encoding="utf-8") as f:
                dump(history, f)
        except OSError as e:
            err_console.print(f"[red]Cannot write the alert history[/red] "
                              f"({escape(args.export)}): {escape(str(e.strerror))}", soft_wrap=True)
            return 2
        count = len(history.alerts)
        err_console.print(f"Wrote {count} alert{'s' if count != 1 else ''} to "
                          f"{escape(args.export)}", soft_wrap=True)
    if old is None:
        return 0

    from .replay import replay
    result = replay(history, old_side, new_side)
    if args.format == "json":
        print(json.dumps(_replay_json(result, history, old, new), ensure_ascii=False, indent=2))
    elif args.format == "markdown":
        from .markdown import code
        from .replay_markdown import replay_report
        print(replay_report(result, history, lambda m: _missed_text(m, old, args.old, code),
                            lambda m: _missed_text(m, new, args.new, code)), end="")
    else:
        _print_replay(result, history, old, new, args)
    return 1 if result.count("losing") and not args.exit_zero else 0


def _cmd_list():
    from .explains import ALSO_CAUGHT_BY_AMTOOL, EXPLAINS
    level_order = {ERROR: 0, WARN: 1, INFO: 2}
    sorted_items = sorted(
        EXPLAINS.items(),
        key=lambda kv: (level_order.get(kv[1]["level"].split()[0], 3), kv[0]),
    )
    table = Table(show_header=True, header_style="bold dim", box=None, padding=(0, 2))
    table.add_column("code", no_wrap=True)
    table.add_column("level", no_wrap=True)
    table.add_column("amtool", no_wrap=True, justify="center")
    table.add_column("description")
    for code, e in sorted_items:
        level = e["level"].split()[0]
        mark = Text("✓", style="dim") if code in ALSO_CAUGHT_BY_AMTOOL else Text("")
        table.add_row(
            Text(code, style="dim"),
            Text(level, style=STYLE[level]),
            mark,
            Text(e["summary"]),
        )
    console.print()
    console.print(table)
    console.print()
    n = len(ALSO_CAUGHT_BY_AMTOOL)
    console.print(
        f"  [dim]✓ in the amtool column = also caught by `amtool check-config` "
        f"({n} of {len(EXPLAINS)} checks) — Alertmanager refuses to start on these, "
        f"it doesn't silently misbehave. The rest are configs amtool accepts and "
        f"Alertmanager runs fine, just not as intended.[/dim]"
    )
    console.print()
    return 0


def _cmd_explain(args):
    from .explains import ALSO_CAUGHT_BY_AMTOOL, EXPLAINS
    code = args.code
    if code not in EXPLAINS:
        err_console.print(f"[red]Unknown check code:[/red] {escape(code)}\n")
        err_console.print("Available codes:")
        for c in sorted(EXPLAINS):
            err_console.print(f"  {c}")
        return 2
    e = EXPLAINS[code]
    level_style = STYLE.get(e["level"].split()[0], "bold")
    console.print()
    console.print(Rule(f"[bold]{code}[/bold]", style="dim"))
    console.print()
    console.print(f"  Level:  [{level_style}]{e['level'].upper()}[/{level_style}]")
    if e.get("amtool"):
        console.print(f"  [dim]{escape(e['amtool'])}[/dim]")
    elif code in ALSO_CAUGHT_BY_AMTOOL:
        console.print(
            "  [dim]Also caught by `amtool check-config` — Alertmanager refuses to "
            "start over this. Included here for unified JSON/SARIF/diff output "
            "without needing the Go binary, not because amtool misses it.[/dim]"
        )
    else:
        console.print(
            "  [dim]Not caught by `amtool check-config` — this config loads and "
            "Alertmanager runs fine with the bug in place. This is the gap amlint "
            "exists for.[/dim]"
        )
    console.print()
    console.print(f"  {escape(e['summary'])}")
    console.print()
    if e.get("why"):
        console.print("  [bold]Why this matters:[/bold]")
        console.print(f"  {escape(e['why'])}")
        console.print()
    console.print("  [bold dim]Bad:[/bold dim]")
    console.print(Syntax(e["bad"], "yaml", theme="ansi_dark", background_color="default",
                         indent_guides=False, padding=(0, 4)))
    console.print()
    console.print("  [bold dim]Fixed:[/bold dim]")
    console.print(Syntax(e["good"], "yaml", theme="ansi_dark", background_color="default",
                         indent_guides=False, padding=(0, 4)))
    console.print()
    return 0


def _percentage(value: str) -> float:
    try:
        percent = float(value)
    except ValueError:
        percent = -1.0
    if not 0 <= percent <= 100:
        raise argparse.ArgumentTypeError(f"expected a percentage from 0 to 100, got {value!r}")
    return percent


_REPLAY_DAYS = 30
_REPLAY_STEP = 60


def _days(value: str) -> int:
    if not value.isdecimal() or not 0 < int(value) <= 3650:
        raise argparse.ArgumentTypeError(f"expected a number of days, got {value!r}")
    return int(value)


def _step(value: str) -> int:
    seconds = _parse_duration(value)
    if not seconds or seconds != int(seconds):
        raise argparse.ArgumentTypeError(
            f"expected a duration of whole seconds, such as 30s or 5m, got {value!r}")
    return int(seconds)


def _header(value: str):
    from .httpconfig import HTTPConfigError, parse_header
    try:
        return parse_header(value)
    except HTTPConfigError as e:
        raise argparse.ArgumentTypeError(str(e)) from None  # which doesn't show the value


def _alertmanager_version(text: str) -> tuple:
    try:
        return target.parse_version(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="amlint",
        description="Semantic linter for Alertmanager configs. Catches what amtool misses.",
    )
    p.add_argument("--version", action="version", version=f"amlint {_VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    inputs = argparse.ArgumentParser(add_help=False)
    inputs.add_argument(
        "--input-format", choices=("auto",) + FORMATS, default="auto", dest="input_format",
        help="what the config file is: a plain alertmanager.yml, a Kubernetes Secret or "
             "ConfigMap, the values of a Helm chart, a Mimir/Cortex config, or "
             "prometheus-operator AlertmanagerConfig resources (default: auto, detected)",
    )
    inputs.add_argument(
        "--matcher-strategy", choices=MATCHER_STRATEGIES, dest="matcher_strategy",
        help="alertmanagerConfigMatcherStrategy for AlertmanagerConfig resources (default: "
             "the Alertmanager resource's in the input, else OnNamespace)",
    )

    aim = argparse.ArgumentParser(add_help=False)
    aim.add_argument(
        "--alertmanager-version", type=_alertmanager_version, metavar="VERSION",
        help="the Alertmanager the config is for, such as 0.32 (default: alertmanager_version in "
             ".amlint.yml, else the version of the running Alertmanager in the command, else "
             f"{target.name(target.LATEST)})",
    )
    aim.add_argument(
        "--matcher-mode", choices=target.MODES, dest="matcher_mode",
        help="how it reads matchers: classic or utf8-strict if it runs with "
             "--enable-feature=classic-mode or utf8-strict-mode (default: matcher_mode in "
             ".amlint.yml, else fallback, as Alertmanager does)",
    )

    server = argparse.ArgumentParser(add_help=False)
    server.add_argument("--header", type=_header, action="append", metavar="'NAME: VALUE'",
                        help="for a config that is the address of a running Alertmanager: send it "
                             "this header, for a login or a tenant; can be repeated")
    server.add_argument("--http-config", dest="http_config", metavar="FILE",
                        help="log in to that Alertmanager as this file says: the HTTP client "
                             "config amtool reads with --http.config.file")

    pc = sub.add_parser("check", parents=[inputs, aim, server],
                        help="validate one or more config files")
    pc.add_argument("files", nargs="+", metavar="file",
                    help="path(s) to alertmanager.yml, - for stdin, or the address of a running "
                         "Alertmanager, such as http://alertmanager:9093")
    pc.add_argument("--format", choices=["text", "json", "sarif", "github", "gitlab"],
                    default="text",
                    help="github prints GitHub Actions annotations (::error file=...::), gitlab a "
                         "Code Quality report")
    pc.add_argument("--strict", action="store_true", help="exit non-zero on WARN as well")
    pc.add_argument("--ignore", action="append", metavar="CODE",
                    help="skip findings with these codes (comma-separated or repeat the flag); "
                         "also configurable via .amlint.yml")
    pc.add_argument("--only", action="append", metavar="CODE",
                    help="run only findings with these codes (comma-separated or repeat the flag)")
    pc.add_argument("--exit-zero", action="store_true", dest="exit_zero",
                    help="always exit 0 regardless of findings; useful for informational CI runs")
    pc.add_argument("--rules", action="append", metavar="GLOB",
                    help="Prometheus rule files (or PrometheusRule manifests) to check routes "
                         "and inhibit rules against; quote the glob, repeat the flag for more")

    pd = sub.add_parser("diff", parents=[inputs, aim, server],
                        help="show findings that changed between two configs")
    pd.add_argument("old", help="baseline config, or the address of the Alertmanager that runs it")
    pd.add_argument("new", help="updated config, or such an address")
    pd.add_argument("--format", choices=["text", "json", "markdown"], default="text",
                    help="markdown is a compact report for a pull-request comment")
    pd.add_argument("--ignore", action="append", metavar="CODE",
                    help="skip findings with these codes")
    pd.add_argument("--only", action="append", metavar="CODE",
                    help="consider only findings with these codes")
    pd.add_argument("--no-routing", action="store_true", dest="no_routing",
                    help="skip the routing comparison (label sets routed differently)")
    pd.add_argument("--fail-on-lost", action="store_true", dest="fail_on_lost",
                    help="exit 1 also if an alert is no longer routed to one of its receivers")

    prp = sub.add_parser("replay", parents=[inputs, aim],
                         help="show which alerts that really fired would reach other receivers",
                         description="Runs the alerts that fired, from Prometheus or a file, "
                                     "through two configs, and shows the ones that lose or gain "
                                     "a receiver. Exits 1 if an alert loses one.")
    prp.add_argument("old", nargs="?",
                     help="baseline config, or the address of the Alertmanager that runs it")
    prp.add_argument("new", nargs="?", help="updated config, or such an address")
    where = prp.add_mutually_exclusive_group(required=True)
    where.add_argument("--prometheus", metavar="URL",
                       help="read the alerts from this Prometheus, e.g. http://prometheus:9090")
    where.add_argument("--history", metavar="FILE",
                       help="read the alerts from a file written by --export")
    prp.add_argument("--days", type=_days, metavar="N",
                     help=f"how many days back to read (default: {_REPLAY_DAYS})")
    prp.add_argument("--step", type=_step, metavar="DURATION",
                     help="how often to look for firing alerts; shorter ones can be missed "
                          "(default: 1m)")
    prp.add_argument("--header", type=_header, action="append", metavar="'NAME: VALUE'",
                     help="send this header to Prometheus, for a login or a tenant; can be "
                          "repeated")
    prp.add_argument("--http-config", dest="http_config", metavar="FILE",
                     help="log in to Prometheus as this file says: the HTTP client config "
                          "amtool and promtool read with --http.config.file")
    prp.add_argument("--export", metavar="FILE",
                     help="also save the alerts to this file, for --history; without configs, "
                          "only save them")
    prp.add_argument("--format", choices=["text", "json", "markdown"], default="text",
                     help="markdown is a compact report for a pull-request comment")
    prp.add_argument("--exit-zero", action="store_true", dest="exit_zero",
                     help="exit 0 even if an alert loses a receiver")

    pt = sub.add_parser("tree", parents=[inputs, aim, server],
                        help="print route tree with matchers, receivers, and issues")
    pt.add_argument("file", help="path to alertmanager.yml, - for stdin, or the address of a "
                                 "running Alertmanager")
    pt.add_argument("--ignore", action="append", metavar="CODE",
                    help="skip findings with these codes when annotating the tree")
    pt.add_argument("--format", choices=["text", "mermaid"], default="text",
                    help="mermaid prints a Mermaid flowchart, which GitHub renders in Markdown")

    pr = sub.add_parser("route", parents=[inputs, aim, server],
                        help="show which route(s) and receiver(s) a label set reaches")
    pr.add_argument("config", help="path to alertmanager.yml, - for stdin, or the address of a "
                                   "running Alertmanager")
    pr.add_argument("labels", nargs="*", metavar="label=value",
                    help="alert labels, e.g. severity=critical team=infra")
    pr.add_argument("--firing", action="append", metavar="LABELS",
                    help="another alert firing at the same time, e.g. "
                         "'alertname=NodeDown,instance=a' (repeat the flag for more); shows "
                         "whether an inhibit rule mutes this alert")
    pr.add_argument("--at", metavar="TIME",
                    help="who is notified at this time, given the time intervals of the routes: "
                         "'2026-12-27 03:00', in UTC unless a time zone such as Europe/Kyiv "
                         "follows, 'sunday 03:00' for the next one, or now")
    pr.add_argument("--format", choices=["text", "json"], default="text")

    pw = sub.add_parser("why", parents=[aim, server],
                        help="show what holds a firing alert back in a running Alertmanager",
                        description="Finds an alert that fires in a running Alertmanager, and "
                                    "shows its route and what keeps it from each receiver: a "
                                    "silence, an inhibition or a time interval. Exits 1 if no "
                                    "such alert fires.")
    pw.add_argument("url", help="the address of Alertmanager, such as http://alertmanager:9093")
    pw.add_argument("labels", nargs="+", metavar="label=value",
                    help="labels of the alert, e.g. alertname=HighLatency team=db")
    pw.add_argument("--receiver", metavar="NAME",
                    help="also show why the alert isn't routed to this receiver")
    pw.add_argument("--format", choices=["text", "json"], default="text")

    pv = sub.add_parser("preview", parents=[inputs, aim, server],
                        help="show the Slack message an alert sends",
                        description="Routes an alert, runs the templates of the Slack receivers "
                                    "it reaches and shows their messages. Nothing is sent. "
                                    "Exits 1 if a template fails.")
    pv.add_argument("config", help="path to alertmanager.yml, - for stdin, or the address of a "
                                   "running Alertmanager")
    pv.add_argument("labels", nargs="*", metavar="label=value",
                    help="alert labels, e.g. alertname=DiskFull severity=critical; with --alerts, "
                         "only the alerts that have them")
    pv.add_argument("--annotation", action="append", metavar="NAME=VALUE",
                    help="an annotation of the alert, e.g. summary='Disk is 95%% full'; can be "
                         "repeated")
    pv.add_argument("--alerts", metavar="FILE",
                    help="read the alerts from this file, or - for stdin: JSON as Alertmanager's "
                         "/api/v2/alerts and amtool alert query -o json give it, or the body of a "
                         "webhook notification")
    pv.add_argument("--resolved", action="store_true", help="show what is sent when they resolve")
    pv.add_argument("--receiver", metavar="NAME", help="only the messages of this receiver")
    pv.add_argument("--templates", action="append", metavar="GLOB",
                    help="use these template files instead of the ones in the config, e.g. when "
                         "it has the paths of another machine; can be repeated")
    pv.add_argument("--external-url", dest="external_url", metavar="URL",
                    default="http://localhost:9093",
                    help="Alertmanager's --web.external-url, for the links (default: "
                         "%(default)s)")
    pv.add_argument("--format", choices=["text", "json"], default="text",
                    help="json has the request Alertmanager posts to Slack")

    ptst = sub.add_parser("test", parents=[inputs, aim, server],
                          help="run routing unit tests against a config")
    ptst.add_argument("config", help="path to alertmanager.yml, or the address of a running "
                                     "Alertmanager")
    ptst.add_argument("tests", nargs="?", help="path to a YAML file with a list of test cases "
                      "(default: the files tests: in .amlint.yml maps the config to)")
    ptst.add_argument("--format", choices=["text", "json", "junit"], default="text",
                      help="junit prints the XML report that GitLab, Jenkins and other CI servers "
                           "show")
    ptst.add_argument("--coverage", action="store_true",
                      help="list the routes no test case reaches, and the share that is reached")
    ptst.add_argument("--fail-under", type=_percentage, metavar="N", dest="fail_under",
                      help="exit 1 if route coverage is below N%% (implies --coverage)")

    pf = sub.add_parser("fix", parents=[inputs, aim],
                        help="rewrite deprecated syntax (match:, source_match:, ...) in place")
    pf.add_argument("files", nargs="+", metavar="file",
                    help="path(s) to alertmanager.yml or Helm values, or - for stdin")
    pf.add_argument("--diff", action="store_true",
                    help="print the changes as a unified diff and write nothing; exit 1 if "
                         "there are any")
    pf.add_argument("--ignore", action="append", metavar="CODE",
                    help="leave findings with these codes as they are")

    sub.add_parser("init", help="print a minimal valid alertmanager.yml to stdout")

    sub.add_parser("list", help="list all check codes with level and description")

    pe = sub.add_parser("explain", help="show description and examples for a check code")
    pe.add_argument("code", help="check code to explain, e.g. undefined-receiver")

    sub.add_parser("lsp", help="run a language server over stdio, for editors such as VS Code",
                   description="Language Server Protocol server over stdin/stdout. Your "
                               "editor starts it; it shows findings as you type and what a "
                               "route does on hover.")

    if _ARGCOMPLETE:
        argcomplete.autocomplete(p)

    args = p.parse_args(argv)
    with target.scope():
        if hasattr(args, "matcher_mode"):
            _aim(args)
        return _run(args)


def _run(args):
    if args.cmd == "check":
        return _cmd_check(args)
    if args.cmd == "diff":
        return _cmd_diff(args)
    if args.cmd == "replay":
        return _cmd_replay(args)
    if args.cmd == "tree":
        return _cmd_tree(args)
    if args.cmd == "route":
        return _cmd_route(args)
    if args.cmd == "preview":
        return _cmd_preview(args)
    if args.cmd == "why":
        return _cmd_why(args)
    if args.cmd == "test":
        return _cmd_test(args)
    if args.cmd == "fix":
        return _cmd_fix(args)
    if args.cmd == "init":
        return _cmd_init()
    if args.cmd == "list":
        return _cmd_list()
    if args.cmd == "explain":
        return _cmd_explain(args)
    if args.cmd == "lsp":
        from .lsp import main as lsp_main
        lsp_main()  # ends the process


if __name__ == "__main__":
    sys.exit(main())
