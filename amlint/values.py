"""What Alertmanager can't read: values of the wrong type (`bad-value`), such as a list where it
reads a name or a duration without a unit, and keys it doesn't have (`unknown-key`).

Alertmanager refuses to load such a config. `readable` names each of these and gives the rest of
amlint a copy of the config without them, so no check has to expect a list for a name. Where it's
clear what was meant (`receiver: [a]`, `reciever: a`), the copy has that instead.
"""

import copy
import difflib
import re
from typing import Callable, List, Optional, Tuple

from .keys import (
    CONFIG,
    FLAG,
    GLOBAL,
    INHIBIT_RULE,
    LABEL,
    MATCHER,
    RECEIVER,
    ROUTE,
    TIME,
    Keys,
    Lenient,
)
from .linter import ERROR, Finding, _parse_duration, _scalar
from .target import LATEST, came_with, current
from .target import name as version_name

# ${VAR}, $(VAR), {{ .Values.x }}, <duration>: something fills it in before Alertmanager reads it
_FILLED_IN = re.compile(r"\$\{|\$\(|\{\{|\$__\w+\{|^\$[A-Za-z_]\w*$|^<[^>]*>$")
_PLAIN = re.compile(r"[A-Za-z0-9_./*][\w./*-]*")  # needs no quotes in YAML
_GONE = object()
_MANY = 3  # unknown keys in one place that are named

# where a key goes that isn't one of the place it's in
_PLACES = [("global", GLOBAL), ("a route", ROUTE), ("a receiver", RECEIVER),
           ("an inhibit rule", INHIBIT_RULE), ("the top level of the config", CONFIG)]

Report = Callable[..., None]


def readable(cfg: dict, foreign: Optional[Callable[[str], bool]] = None
             ) -> Tuple[dict, List[Finding]]:
    """The config without what Alertmanager can't read, and a finding for each. It is `cfg` itself
    when there is nothing, and list entries keep their index. Keys are not checked at the paths
    that are `foreign`: those that amlint read from another format, such as all of Grafana's."""
    out: List[Finding] = []

    def report(where: str, problem: str, code: str = "bad-value") -> None:
        out.append(Finding(ERROR, code,
                           f"{problem} Alertmanager will refuse to load this config.", where))

    if not isinstance(cfg, dict):
        return cfg, out
    spec = CONFIG
    if not isinstance(cfg.get("route"), (dict, type(None))):
        spec = {**CONFIG, "route": None}  # no-root-route reports it
    if foreign is None:
        from . import grafana
        everything = grafana.is_config(cfg)
        return _Reader(lambda where: everything).mapping(cfg, spec, "", report), out
    return _Reader(foreign).mapping(cfg, spec, "", report), out


def _quiet(where: str, problem: str, code: str = "") -> None:
    """For what is inside a value that is reported already."""


def _meant(key: str, spec: dict) -> Tuple[Optional[str], str]:
    """The key of `spec` that `key` is a misspelling of, if that's clear, and a hint, if any."""
    def bare(name: str) -> str:
        return re.sub(r"[-_ ]", "", name).lower()

    same = [k for k in spec if bare(k) == bare(key)]  # groupBy, group-by
    close = same or difflib.get_close_matches(key.lower(), list(spec), n=2, cutoff=0.8)
    if len(close) == 2:
        first, second = (difflib.SequenceMatcher(None, k, key.lower()).ratio() for k in close)
        if first - second < 0.08:  # time_intervals in a route
            return None, f"Did you mean {close[0]} or {close[1]}?"
    if close:
        return close[0], f"Did you mean {close[0]}?"
    if spec is INHIBIT_RULE and f"source_{key}" in spec:
        return None, f"Write source_{key} and target_{key}."
    if spec is RECEIVER:
        homes = [k for k, v in RECEIVER.items() if isinstance(v, tuple) and key in v[0]]
        if homes:
            home = "webhook_configs" if "webhook_configs" in homes else homes[0]
            return None, f"It goes in an entry of the receiver, such as {home}."
    places = [place for place, keys in _PLACES if key in keys and keys is not spec]
    if len(places) == 1:
        return None, f"It goes in {places[0]}."
    return None, ""


class _Reader:
    def __init__(self, foreign: Callable[[str], bool]) -> None:
        self.foreign = foreign

    def read(self, value, spec, where: str, name: str, report: Report):
        """`value` as Alertmanager reads it there, or _GONE if it can't. `name` is what messages
        call it."""
        if spec is LABEL and (value is None or value == ""):
            report(where, f"{name} is empty, not a label name.")
            return _GONE
        if value is None or spec is None or isinstance(value, str) and _FILLED_IN.search(value):
            return value
        if isinstance(spec, Lenient):
            if not isinstance(value, dict if isinstance(spec.spec, dict) else list):
                return value
            spec = spec.spec
        if isinstance(spec, dict):
            if not isinstance(value, dict):
                meant = value[0] if isinstance(value, list) and len(value) == 1 else None
                only = isinstance(meant, dict)
                report(where, f"{name} must be a mapping, not {_kind(value)}."
                              + (" Remove the dash." if only else ""))
                return self.mapping(meant, spec, where, _quiet) if only else _GONE
            return self.mapping(value, spec, where, report)
        if isinstance(spec, (list, tuple)):
            if not isinstance(value, list):
                report(where, f"{name} must be a list, not {_kind(value)}." + (
                    " Start each entry with a dash." if isinstance(value, dict) else
                    f" Write {name}: [{_scalar(value)}]." if _is_plain(value) else ""))
                return self.entries([value] if value != {} else [], spec, where, name, _quiet)
            return self.entries(value, spec, where, name, report)
        if spec is MATCHER:  # bad-matcher reports the rest
            if value == {}:
                report(where, f"{name} must be a matcher such as team=\"db\", not a mapping.")
                return _GONE
            return value
        if isinstance(value, (list, dict)):
            meant = value[0] if isinstance(value, list) and len(value) == 1 else None
            only = meant is not None and not isinstance(meant, (list, dict))
            report(where, f"{name} must be a single value, not {_kind(value)}."
                          + (f" Write {'' if name.endswith(']') else name + ': '}{_scalar(meant)}."
                             if _is_plain(meant) else ""))
            return self.read(meant, spec, where, name, _quiet) if only else _GONE
        if spec is FLAG and not isinstance(value, bool):
            quoted = {"true": True, "false": False}.get(value) if isinstance(value, str) else None
            said = f"{_kind(value)}." if quoted is None else "text. Remove the quotes."
            report(where, f"{name} must be true or false, not {said}")
            return _GONE if quoted is None else quoted
        if spec is TIME and _parse_duration(value) is None:
            number = isinstance(value, (int, float)) or str(value).isdigit()
            report(where, f"{name} must be a duration, not {_scalar(value)}. It needs a unit, such "
                          f"as 30s or 5m." if number and not isinstance(value, bool) else
                   f"{name} must be a duration such as 30s or 5m, not {_kind(value)}.")
        return value

    def mapping(self, value: dict, spec: dict, where: str, report: Report) -> dict:
        new, strange = value, []
        for key, item in value.items():
            at = f"{where}.{key}" if where else str(key)
            if key not in spec and "*" not in spec:
                if _FILLED_IN.search(str(key)) or self.foreign(at):
                    continue
                meant, hint = _meant(str(key), spec)
                if hint:
                    report(at, f"Unknown key '{key}'. {hint}", "unknown-key")
                else:
                    strange.append((at, f"'{key}'"))
                if new is value:
                    new = copy.copy(value)
                del new[key]
                if meant and meant not in value and meant not in new:
                    got = self.read(item, spec[meant], at, meant, report)
                    if got is not _GONE:
                        new[meant] = got
                continue
            inside = report
            since = spec.since.get(key) if isinstance(spec, Keys) else None
            if current().lacks(since) and not self.foreign(at):
                report(at, f"'{key}' {came_with(since)}.", "unknown-key")
                inside = _quiet  # what is in it is as new
            got = self.read(item, spec.get(key, spec.get("*")), at, _scalar(key), inside)
            if got is not item:
                if new is value:
                    new = copy.copy(value)  # keeps what amlint notes on its own kinds of dict
                if got is _GONE:
                    del new[key]
                else:
                    new[key] = got
        nowhere = f"No Alertmanager up to {version_name(LATEST)} has"
        if len(strange) > _MANY:  # some other file: say it once
            named = ", ".join(key for _, key in strange[:_MANY])
            more = len(strange) - _MANY
            report(strange[0][0], f"Unknown keys {named} and {more} more. {nowhere} them here.",
                   "unknown-key")
        else:
            for at, key in strange:
                report(at, f"Unknown key {key}. {nowhere} it here.", "unknown-key")
        return new

    def entries(self, value: list, spec, where: str, name: str, report: Report) -> list:
        inner, new, changed = spec[0], [], False
        for i, item in enumerate(value):
            at = f"{where}[{i}]"
            if where == "receivers" and isinstance(item, dict):  # as the receiver checks name them
                called = item.get("name")
                if called and not isinstance(called, (list, dict)):
                    at = f"receivers[{called}]"
            if item is None and isinstance(spec, tuple):
                report(at, f"{name}[{i}] is empty.")
            if name.endswith("_configs") and isinstance(item, dict) and self.foreign(at):
                new.append(item)  # what it holds has another shape there
                continue
            got = self.read(item, inner, at, f"{name}[{i}]", report)
            changed = changed or got is not item
            if got is not _GONE:
                new.append(got)
            elif isinstance(inner, dict):
                new.append(None)  # the entries after it keep their index
        return new if changed else value


def _kind(value) -> str:
    if isinstance(value, (list, dict)):
        return "a list" if isinstance(value, list) else "a mapping"
    return f"'{value}'" if isinstance(value, str) else _scalar(value)


def _is_plain(value) -> bool:
    return value is not None and not isinstance(value, (list, dict)) \
        and bool(_PLAIN.fullmatch(_scalar(value)))
