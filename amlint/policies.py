"""A team's own rules for its configs: `policies:` in .amlint.yml, for the check `policy`.

A policy is about the alerts that its `matchers` match. It is checked by sending such alerts through
the routes, with the simulation of `amlint route`, so each finding has an alert that shows it.
"""

import difflib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .config import ConfigError
from .linter import (
    _INTEGRATION_KEYS,
    ERROR,
    Finding,
    _defined_receivers,
    _parse_duration,
    _scalar,
)
from .notifications import integrations
from .routing import (
    GROUP_BY_ALL,
    RouteMatch,
    Router,
    RoutingError,
    _compile_matchers,
    probe_label_sets,
)

_TIMINGS = ("group_wait", "group_interval", "repeat_interval")
_REQUIREMENTS = ("reach", "never_reach", "group_by") + _TIMINGS
_KEYS = ("name", "matchers") + _REQUIREMENTS
# Alertmanager's integrations, and the types of Grafana's contact points
_INTEGRATIONS = {key[:-len("_configs")] for key in _INTEGRATION_KEYS
                 if key != "grafana_managed_receiver_configs"} | {
    "dingding", "googlechat", "kafka", "LINE", "mqtt", "oncall", "prometheus-alertmanager",
    "sensugo", "teams", "threema", "wecom"}


@dataclass
class Target:
    """Where alerts have to go, or must not: any of these is enough."""
    integrations: Tuple[str, ...]
    receivers: Tuple[str, ...]


@dataclass
class Policy:
    name: str
    matchers: list  # compiled
    reach: Optional[Target] = None
    never_reach: Optional[Target] = None
    group_by: Tuple[str, ...] = ()
    # setting -> (min, max), as they are written
    timings: Dict[str, Tuple[Optional[str], Optional[str]]] = field(default_factory=dict)


# ── Reading them ─────────────────────────────────────────────────────

def parse_policies(proj: dict) -> List[Policy]:
    """The policies in the project config. ConfigError if one can't be used: a policy that is
    silently skipped would pass."""
    items = proj.get("policies") if isinstance(proj, dict) else None
    if items is None:
        return []
    if not isinstance(items, list):
        raise ConfigError("policies: in .amlint.yml must be a list")
    return [_policy(item, f"policies[{i}] in .amlint.yml") for i, item in enumerate(items)]


def _policy(item, where: str) -> Policy:
    if not isinstance(item, dict):
        raise ConfigError(f"{where} must have a name and what it asks for")
    name = _scalar(item.get("name")) if item.get("name") else ""
    if not name:
        raise ConfigError(f"{where} needs a name")
    where = f"policy '{name}' in .amlint.yml"
    for key in item:
        if key not in _KEYS:
            raise ConfigError(f"{where} has an unknown key '{key}'{_hint(key, _KEYS)}")
    if not any(item.get(key) is not None for key in _REQUIREMENTS):
        raise ConfigError(f"{where} asks for nothing. Add {', '.join(_REQUIREMENTS[:-1])} or "
                          f"{_REQUIREMENTS[-1]}")
    policy = Policy(name, _matchers(item.get("matchers"), where))
    for key in ("reach", "never_reach"):
        if item.get(key) is not None:
            setattr(policy, key, _target(item[key], key, where))
    if item.get("group_by") is not None:
        policy.group_by = _names(item["group_by"], "group_by", where)
    for key in _TIMINGS:
        if item.get(key) is not None:
            policy.timings[key] = _bounds(item[key], key, where)
    return policy


def _hint(name, known) -> str:
    close = difflib.get_close_matches(str(name), sorted(known), n=1)
    return f". Did you mean '{close[0]}'?" if close else ""


def _names(value, key: str, where: str) -> Tuple[str, ...]:
    names = value if isinstance(value, list) else [value]
    if not names or any(isinstance(n, (dict, list)) or n in (None, "") for n in names):
        raise ConfigError(f"{where}: {key}: needs a name or a list of names")
    return tuple(_scalar(n) for n in names)


def _matchers(value, where: str) -> list:
    if value is None:
        return []
    entries = _names(value, "matchers", where)
    try:
        matchers = _compile_matchers({"matchers": list(entries)}, "")
    except RoutingError as e:
        raise ConfigError(f"{where}: {str(e).lstrip(': ')}") from None
    if not probe_label_sets([], target=matchers)[0]:
        raise ConfigError(f"{where}: amlint found no alert that its matchers match")
    return matchers


def _target(value, key: str, where: str) -> Target:
    if not isinstance(value, dict) or not value or set(value) - {"integration", "receiver"}:
        raise ConfigError(f"{where}: {key}: needs integration: or receiver:, as in "
                          f"{key}: {{integration: pagerduty}}")
    found = {k: _names(v, f"{key}: {k}", where) for k, v in value.items()}
    for name in found.get("integration", ()):
        if name not in _INTEGRATIONS:
            raise ConfigError(f"{where}: there is no integration '{name}'"
                              f"{_hint(name, _INTEGRATIONS)}")
    return Target(found.get("integration", ()), found.get("receiver", ()))


def _bounds(value, key: str, where: str) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(value, dict) or not value or set(value) - {"min", "max"}:
        raise ConfigError(f"{where}: {key}: needs min: or max:, as in {key}: {{max: 12h}}")
    for text in value.values():
        if _parse_duration(text) is None:
            raise ConfigError(f"{where}: {key}: '{text}' is not a duration such as 12h")
    low, high = (_scalar(value[k]) if k in value else None for k in ("min", "max"))
    if low and high and _parse_duration(low) > _parse_duration(high):
        raise ConfigError(f"{where}: {key}: min: {low} is more than max: {high}")
    return low, high


# ── Checking them ────────────────────────────────────────────────────

def check_policies(cfg: dict, policies: Sequence[Policy]) -> List[Finding]:
    """A finding for each route where an alert breaks a policy, with the shortest such alert.
    A setting that routes inherit is reported once, at the route that has it."""
    if not policies or not isinstance(cfg.get("route"), dict):
        return []
    try:
        router = Router(cfg["route"])
    except RoutingError as e:
        return [Finding(ERROR, "policy", f"Your policies aren't checked: {e}", "route")]
    out: List[Finding] = []
    kinds = {name: {i.kind for i in found} for name, found in integrations(cfg).items()}
    defined = _defined_receivers(cfg)
    for policy in policies:
        found: Dict[Tuple[str, str], str] = {}  # (requirement, path) -> message
        alerts, _ = probe_label_sets([router], target=policy.matchers)
        for labels in sorted(alerts, key=lambda a: (len(a), sorted(a.items()))):
            for key, path, text in _violations(policy, labels, router.match(labels), kinds,
                                               defined):
                found.setdefault((key, path), text)
        out += [Finding(ERROR, "policy", f"Policy '{policy.name}': {text}", path)
                for (_, path), text in found.items()]
    return out


def _violations(policy: Policy, labels: Dict[str, str], matches: List[RouteMatch],
                kinds: Dict[str, set], defined: set):
    """(requirement, route, message) for everything about the policy that this alert breaks."""
    shown = ", ".join(f"{k}={v}" for k, v in sorted(labels.items()))
    one = f"an alert with {shown or 'none of the labels in your routes'}"
    such = f"alerts such as {shown}" if shown else "alerts with none of the labels in your routes"

    def hits(target: Target, match: RouteMatch) -> bool:
        return match.receiver in target.receivers \
            or not kinds.get(match.receiver, set()).isdisjoint(target.integrations)

    if policy.reach and not any(hits(policy.reach, m) for m in matches):
        got = list(dict.fromkeys(m.receiver or "(no receiver)" for m in matches))
        yield "reach", matches[-1].path[-1], (
            f"{one} reaches only {' and '.join(got)}, "
            f"{_missing(policy.reach, len(got) > 1, defined)}")
    if policy.never_reach:
        for m in matches:
            if hits(policy.never_reach, m):
                has = sorted(kinds.get(m.receiver, set()) & set(policy.never_reach.integrations))
                why = "" if m.receiver in policy.never_reach.receivers else \
                    f", which has {_an(has[0])} integration"
                yield "never_reach", m.path[-1], f"{one} reaches {m.receiver}{why}."
    for m in matches:
        have = m.opts.group_by
        missing = [] if GROUP_BY_ALL in have else [n for n in policy.group_by if n not in have]
        if missing:
            origin = m.opts.origin.get("group_by")
            yield "group_by", origin or "route", (
                f"{such} aren't grouped by {_or(missing, 'and')}: "
                + (f"group_by is [{', '.join(have)}]." if origin else "no group_by is set."))
        for key, (low, high) in policy.timings.items():
            value, origin = getattr(m.opts, key), m.opts.origin.get(key)
            seconds = _parse_duration(value)
            limit = f"over the maximum of {high}" if high and seconds > _parse_duration(high) else \
                f"under the minimum of {low}" if low and seconds < _parse_duration(low) else ""
            if limit:
                default = "" if origin else " (Alertmanager's default)"
                yield key, origin or "route", f"{key} is {value}{default} for {such}, {limit}."


def _missing(target: Target, several: bool, defined: set) -> str:
    """What the receivers of an alert lack."""
    parts = []
    if target.integrations:
        parts.append(f"{'none of which has' if several else 'which has no'} "
                     f"{_or(target.integrations)} integration")
    if target.receivers:
        parts.append(f"not {_or(target.receivers)}")
    text = ", and ".join(parts) + "."
    unknown = [r for r in target.receivers if r not in defined]
    if unknown:
        text += f" This config has no receiver '{unknown[0]}'."
    return text


def _or(names: Sequence[str], word: str = "or") -> str:
    return f" {word} ".join(filter(None, (", ".join(names[:-1]), names[-1])))


def _an(name: str) -> str:
    return f"{'an' if name[0].lower() in 'aeio' else 'a'} {name}"
