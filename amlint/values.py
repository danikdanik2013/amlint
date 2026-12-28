"""Values of the wrong type, for the check `bad-value`: a list where Alertmanager reads a name, text
where it reads a list, a duration without a unit.

Alertmanager refuses to load such a config. `readable` names each of these values and gives the rest
of amlint a copy of the config without them, so no check has to expect a list for a name. Where
it's clear what was meant (`receiver: [a]`), the copy has that instead.
"""

import copy
import re
from typing import Callable, Dict, List, Tuple

from .linter import _INTEGRATION_KEYS, ERROR, Finding, _parse_duration, _scalar

# What Alertmanager reads at a place: one of these, a mapping ("*" is any other key; keys that
# aren't here aren't checked), [x] for a list of x, or (x,) for one without empty entries.
_TEXT, _LABEL, _MATCHER, _FLAG, _TIME = "text", "label", "matcher", "flag", "time"

_LABELS = {"*": _TEXT}
_ROUTE: Dict[str, object] = {
    "receiver": _TEXT, "group_by": [_LABEL], "group_wait": _TIME, "group_interval": _TIME,
    "repeat_interval": _TIME, "matchers": [_MATCHER], "match": _LABELS, "match_re": _LABELS,
    "mute_time_intervals": [_TEXT], "active_time_intervals": [_TEXT], "continue": _FLAG,
}
_ROUTE["routes"] = (_ROUTE,)
_INTERVALS = [{"name": _TEXT}]  # bad-time-interval reads the rest
_CONFIG = {
    "global": {"resolve_timeout": _TIME, "http_config": {}},
    "route": _ROUTE,
    "receivers": [{"name": _TEXT, **{key: ({"send_resolved": _FLAG, "http_config": {}},)
                                     for key in _INTEGRATION_KEYS}}],
    "inhibit_rules": [{
        "source_matchers": [_MATCHER], "target_matchers": [_MATCHER], "equal": [_LABEL],
        **{f"{side}_{key}": _LABELS for side in ("source", "target")
           for key in ("match", "match_re")}}],
    "time_intervals": _INTERVALS,
    "mute_time_intervals": _INTERVALS,
    "templates": [_TEXT],
}

# ${VAR}, $(VAR), {{ .Values.x }}, <duration>: something fills it in before Alertmanager reads it
_FILLED_IN = re.compile(r"\$\{|\$\(|\{\{|\$__\w+\{|^\$[A-Za-z_]\w*$|^<[^>]*>$")
_PLAIN = re.compile(r"[A-Za-z0-9_./*][\w./*-]*")  # needs no quotes in YAML
_GONE = object()

Report = Callable[[str, str], None]


def readable(cfg: dict) -> Tuple[dict, List[Finding]]:
    """The config without the values Alertmanager can't read, and a finding for each. It is `cfg`
    itself when there are none, and list entries keep their index."""
    out: List[Finding] = []

    def report(where: str, problem: str) -> None:
        out.append(Finding(ERROR, "bad-value",
                           f"{problem} Alertmanager will refuse to load this config.", where))

    if not isinstance(cfg, dict) or not isinstance(cfg.get("route"), (dict, type(None))):
        # no-root-route reports a route that isn't a mapping
        spec: dict = {k: v for k, v in _CONFIG.items() if k != "route"}
    else:
        spec = _CONFIG
    fixed = _mapping(cfg, spec, "", report) if isinstance(cfg, dict) else cfg
    return fixed, out


def _quiet(where: str, problem: str) -> None:
    """For what is inside a value that is reported already."""


def _read(value, spec, where: str, name: str, report: Report):
    """`value` as Alertmanager reads it there, or _GONE if it can't. `name` is what messages call
    it."""
    if spec is _LABEL and (value is None or value == ""):
        report(where, f"{name} is empty, not a label name.")
        return _GONE
    if value is None or isinstance(value, str) and _FILLED_IN.search(value):
        return value
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            meant = value[0] if isinstance(value, list) and len(value) == 1 else None
            only = isinstance(meant, dict)
            report(where, f"{name} must be a mapping, not {_kind(value)}."
                          + (" Remove the dash." if only else ""))
            return _mapping(meant, spec, where, _quiet) if only else _GONE
        return _mapping(value, spec, where, report)
    if isinstance(spec, (list, tuple)):
        if not isinstance(value, list):
            report(where, f"{name} must be a list, not {_kind(value)}." + (
                " Start each entry with a dash." if isinstance(value, dict) else
                f" Write {name}: [{_scalar(value)}]." if _is_plain(value) else ""))
            return _entries([value] if value != {} else [], spec, where, name, _quiet)
        return _entries(value, spec, where, name, report)
    if spec is _MATCHER:  # bad-matcher reports the rest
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
        return _read(meant, spec, where, name, _quiet) if only else _GONE
    if spec is _FLAG and not isinstance(value, bool):
        quoted = {"true": True, "false": False}.get(value) if isinstance(value, str) else None
        report(where, f"{name} must be true or false, not "
                      + ("text. Remove the quotes." if quoted is not None else f"{_kind(value)}."))
        return _GONE if quoted is None else quoted
    if spec is _TIME and _parse_duration(value) is None:
        number = isinstance(value, (int, float)) or str(value).isdigit()
        report(where, f"{name} must be a duration, not {_scalar(value)}. It needs a unit, such as "
                      f"30s or 5m." if number and not isinstance(value, bool) else
               f"{name} must be a duration such as 30s or 5m, not {_kind(value)}.")
    return value


def _mapping(value: dict, spec: dict, where: str, report: Report) -> dict:
    new = value
    for key, item in value.items():
        inner = spec.get(key, spec.get("*"))
        if inner is None:
            continue
        got = _read(item, inner, f"{where}.{key}" if where else str(key), _scalar(key), report)
        if got is not item:
            if new is value:
                new = copy.copy(value)  # keeps what amlint notes on its own kinds of dict
            if got is _GONE:
                del new[key]
            else:
                new[key] = got
    return new


def _entries(value: list, spec, where: str, name: str, report: Report) -> list:
    inner, new, changed = spec[0], [], False
    for i, item in enumerate(value):
        at = f"{where}[{i}]"
        if where == "receivers" and isinstance(item, dict):  # as the receiver checks name them
            called = item.get("name")
            if called and not isinstance(called, (list, dict)):
                at = f"receivers[{called}]"
        if item is None and isinstance(spec, tuple):
            report(at, f"{name}[{i}] is empty.")
        got = _read(item, inner, at, f"{name}[{i}]", report)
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
