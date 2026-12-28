"""`amtool check-config` rejects a config exactly when amlint reports an error that
ALSO_CAUGHT_BY_AMTOOL says amtool catches too."""

import re

import pytest
from conftest import EXAMPLES, PHASES, SEED
from harness import dump, version_tuple, write_config
from hypothesis import event, given, seed, settings
from reduce import reduce
from strategies import WRAPPED_WEEKDAYS, validation_configs

from amlint.explains import ALSO_CAUGHT_BY_AMTOOL
from amlint.formats import load_input
from amlint.linter import ERROR, lint

# A known gap (docs/fidelity.md): amlint doesn't check Unicode class names in \p{...}.
# Which ones Go accepts depends on the Go version Alertmanager is built with (Go 1.25 added
# aliases such as \p{Letter} and case-insensitive lookup).
UNKNOWN_UNICODE_CLASS = re.compile(r"invalid character class range: `\\[pP]")


def older_time_intervals(version: str, accepted: bool, why: str, errors) -> str:
    """Alertmanager before 0.35 reads time intervals differently, and amlint follows 0.35
    (docs/fidelity.md): it rejects weekday ranges that wrap around the end of the week
    (#5579) and accepts month numbers outside 1 to 12 (#5626). The difference that explains
    a disagreement with such a version, or ""."""
    if not version_tuple(version) or version_tuple(version) >= (0, 35, 0):
        return ""
    if not accepted and not errors and "start day cannot be before end day" in why:
        return "rejects a wrapped weekday range"
    if accepted and all(f.code == "bad-time-interval"
                        and "is not a valid month: out of range" in f.msg for f in errors):
        return "accepts a month outside 1 to 12"
    return ""


def outcome(amtool, workdir: str, cfg: dict, name: str = "validation.yml"):
    """(amtool accepts, its message, amlint's errors that amtool also catches)."""
    path = write_config(cfg, workdir, name)
    accepted, output = amtool.check_config(path)
    # "Checking '<path>'  FAILED: <why>" -> "<why>"
    why = re.sub(r"(?s)^Checking '[^']*'\s*", "", output).split("\n")[0]
    with open(path, encoding="utf-8") as f:
        loaded = load_input(f.read())
    errors = [f for f in lint(loaded.cfg, unreadable=loaded.unreadable)
              if f.level == ERROR and f.code in ALSO_CAUGHT_BY_AMTOOL]
    return accepted, why, errors


@seed(SEED)
@settings(settings.get_profile("differential"), max_examples=EXAMPLES, phases=PHASES)
@given(cfg=validation_configs())
def test_check_config_parity(amtool, workdir, cfg):
    accepted, why, errors = outcome(amtool, workdir, cfg)
    for f in errors:
        event(f.code)
    if accepted == (not errors):
        return
    if not accepted and not errors and UNKNOWN_UNICODE_CLASS.search(why):
        event("known gap: amlint does not check Unicode class names")
        return
    older = older_time_intervals(amtool.version, accepted, why, errors)
    if older:
        event(f"Alertmanager < 0.35 {older}")
        return

    def fails(candidate) -> bool:  # still disagrees, the same way and for the same reason
        if not isinstance(candidate, dict):
            return False
        a, w, e = outcome(amtool, workdir, candidate, "reduce.yml")
        return a == accepted and w == why and bool(e) == bool(errors) and (
            {f.code for f in e} == {f.code for f in errors})

    cfg = reduce(cfg, fails)
    accepted, why, errors = outcome(amtool, workdir, cfg, "reduced.yml")
    found = "\n".join(f"  {f.code} at {f.where}: {f.msg}" for f in errors) or "  (none)"
    raise AssertionError(
        f"amtool check-config {'accepts' if accepted else 'rejects'} the config, but amlint "
        f"reports {'errors' if errors else 'no error'} that amtool catches too "
        f"(Alertmanager {amtool.version})\n\namtool:  {why}\namlint:\n{found}\n\n"
        f"config.yml (reduced):\n{dump(cfg)}"
    )


@pytest.mark.parametrize("field,value,valid", [
    *(("weekdays", days, True) for days in WRAPPED_WEEKDAYS),
    *(("months", months, False) for months in ("13", "0", "1:13", "-1:2")),
])
def test_time_intervals_changed_in_0_35(amtool, workdir, field, value, valid):
    """amlint reads these as Alertmanager 0.35 does, and older versions the other way round."""
    cfg = {"route": {"receiver": "a"}, "receivers": [{"name": "a"}],
           "time_intervals": [{"name": "x", "time_intervals": [{field: [value]}]}]}
    accepted, why, errors = outcome(amtool, workdir, cfg, "interval.yml")
    assert (not errors) == valid
    if version_tuple(amtool.version) >= (0, 35, 0):
        assert accepted == valid, why
    else:
        assert accepted != valid and older_time_intervals(amtool.version, accepted, why, errors)


VALUES = {"text": "a", "number": 5, "bool": True, "null": None, "list": ["a"], "empty-list": [],
          "mapping": {"a": "b"}, "empty-mapping": {}}
# where amlint knows what Alertmanager reads (amlint/values.py)
PLACES = [
    "global", "global.resolve_timeout", "templates", "templates.0", "route.receiver",
    "route.group_by", "route.group_by.0", "route.group_wait", "route.routes", "route.routes.0",
    "route.routes.0.receiver", "route.routes.0.matchers", "route.routes.0.matchers.0",
    "route.routes.0.mute_time_intervals", "route.routes.0.mute_time_intervals.0",
    "route.routes.0.continue", "route.routes.1.match", "route.routes.1.match.a",
    "route.routes.1.match_re", "route.routes.1.match_re.b", "receivers", "receivers.0",
    "receivers.0.name", "receivers.0.webhook_configs", "receivers.0.webhook_configs.0",
    "receivers.0.webhook_configs.0.send_resolved", "inhibit_rules", "inhibit_rules.0",
    "inhibit_rules.0.equal", "inhibit_rules.0.equal.0", "inhibit_rules.0.source_matchers",
    "inhibit_rules.0.source_match", "inhibit_rules.0.source_match.c",
    "inhibit_rules.0.target_match_re", "time_intervals", "time_intervals.0",
    "time_intervals.0.name", "time_intervals.0.time_intervals",
]


@pytest.mark.parametrize("place", PLACES)
def test_value_of_any_type(amtool, workdir, place):
    """amlint names a value of the wrong type exactly when Alertmanager can't read it."""
    for kind, value in VALUES.items():
        cfg = {
            "global": {"resolve_timeout": "5m"},
            "templates": ["*.none"],
            "route": {"receiver": "a", "group_by": ["x"], "group_wait": "30s", "routes": [
                {"receiver": "a", "matchers": ['a="1"'], "mute_time_intervals": ["t"],
                 "continue": False},
                {"receiver": "a", "match": {"a": "2"}, "match_re": {"b": "2"}}]},
            "receivers": [{"name": "a", "webhook_configs": [
                {"url": "http://x", "send_resolved": True}]}],
            "inhibit_rules": [{
                "source_matchers": ['a="1"'], "target_matchers": ['a="2"'], "equal": ["x"],
                "source_match": {"c": "1"}, "target_match_re": {"d": "1"}}],
            "time_intervals": [{"name": "t", "time_intervals": [{"weekdays": ["monday"]}]}],
        }
        node, keys = cfg, [int(k) if k.isdigit() else k for k in place.split(".")]
        for key in keys[:-1]:
            node = node[key]
        node[keys[-1]] = value
        if isinstance(value, dict) and value and place in (
                "global", "route.routes.0", "receivers.0", "receivers.0.webhook_configs.0",
                "inhibit_rules.0", "time_intervals.0"):
            continue  # a mapping with a key that Alertmanager doesn't know
        accepted, why, errors = outcome(amtool, workdir, cfg, "value.yml")
        found = [f"{f.code} at {f.where}: {f.msg}" for f in errors]
        assert accepted == (not errors), f"{place}: {kind}\namtool: {why}\namlint: {found}"
