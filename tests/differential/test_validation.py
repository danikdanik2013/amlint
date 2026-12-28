"""`amtool check-config` rejects a config exactly when amlint reports an error that
ALSO_CAUGHT_BY_AMTOOL says amtool catches too."""

import re

import pytest
from conftest import EXAMPLES, PHASES, SEED
from harness import dump, version_tuple, write_config
from hypothesis import event, given, seed, settings
from reduce import reduce
from strategies import WRAPPED_WEEKDAYS, validation_configs

from amlint import values
from amlint.explains import ALSO_CAUGHT_BY_AMTOOL
from amlint.formats import load_input
from amlint.keys import CONFIG, Lenient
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


def places(spec, path=(), seen=None):
    """(path, spec) of each mapping whose keys amlint knows (amlint/keys.py). A path has "[]" for
    a list entry, and a spec that several places share comes once."""
    seen = set() if seen is None else seen
    if isinstance(spec, Lenient):
        yield from places(spec.spec, path, seen)
    elif isinstance(spec, (list, tuple)):
        yield from places(spec[0], (*path, "[]"), seen)
    elif isinstance(spec, dict) and id(spec) not in seen:
        seen.add(id(spec))
        if "*" not in spec:
            yield path, spec
        # event_recorder last: what it shares, such as http_config, comes from a place where
        # Alertmanager names the keys it doesn't know (see refused_keys)
        for key, inner in sorted(spec.items(), key=lambda item: item[0] == "event_recorder"):
            yield from places(inner, (*path, "X" if key == "*" else key), seen)


def with_keys(path, value) -> dict:
    """A config with `value` at a path of `places`."""
    for key in reversed(path):
        value = [value] if key == "[]" else {key: value}
    cfg = {"route": {"receiver": "a"}, "receivers": [{"name": "a"}]}
    return {**cfg, **value}


def yaml_keys(binary: str) -> set:
    """Every name in the binary's yaml: struct tags, to see keys amlint has never heard of."""
    with open(binary, "rb") as f:
        return {m.decode() for m in re.findall(rb'yaml:"([A-Za-z_][A-Za-z0-9_]*)', f.read())}


# keys that amlint knows from a newer Alertmanager, by the first release that has them
NEWER = {
    (0, 35, 0): {
        "event_recorder.file_outputs.[].name", "event_recorder.kafka_outputs.[].name",
        "event_recorder.stdout_outputs.[].name", "event_recorder.webhook_outputs.[].name",
        "receivers.[].incidentio_configs.[].metadata",
        "receivers.[].rocketchat_configs.[].message_text",
        "receivers.[].slack_configs.[].post_updates_to_thread",
        "receivers.[].sns_configs.[].sigv4.session_name",
        "receivers.[].sns_configs.[].sigv4.tags", "receivers.[].telegram_configs.[].timeout",
    },
}


def refused_keys(amtool, workdir, path, names, output) -> set:
    """The keys at a path that Alertmanager doesn't know, from what it says about a config with all
    of them. In the outputs of event_recorder, 0.35 only says that something is wrong. There each
    key gets a config of its own."""
    vague = "invalid event_recorder"
    if vague not in output:
        return set(re.findall(r"field (\S+) not found in type", output))
    files = [write_config(with_keys(path, {name: None}), workdir, f"key-{i}.yml")
             for i, name in enumerate(names)]
    return {name for name, said in zip(names, amtool.check_configs(files)) if vague in said}


@pytest.mark.parametrize("path, spec", [
    pytest.param(path, spec, id=".".join(path) or "top level") for path, spec in places(CONFIG)])
def test_keys(amtool, workdir, monkeypatch, path, spec):
    """amlint knows exactly the keys that Alertmanager has at each place."""
    monkeypatch.setattr(values, "_MANY", 10_000)  # name each of them
    names = sorted(yaml_keys(amtool.path) | set(spec) | {"nonsense"})
    file = write_config(with_keys(path, dict.fromkeys(names)), workdir, "keys.yml")
    accepted, output = amtool.check_config(file)
    theirs = refused_keys(amtool, workdir, path, names, output)
    if "nonsense" not in theirs and theirs & set(path):
        pytest.skip(f"Alertmanager {amtool.version} has no {', '.join(theirs & set(path))}")
    assert not accepted and "nonsense" in theirs, output
    with open(file, encoding="utf-8") as f:
        ours = {f.where.rsplit(".", 1)[-1] for f in load_input(f.read()).unreadable
                if f.code == "unknown-key"}
    assert ours <= theirs, f"amlint doesn't know {sorted(ours - theirs)}"
    version = version_tuple(amtool.version)
    if version >= (0, 34, 0):  # the older ones lack more
        newer = {key for since, keys in NEWER.items() if version < since for key in keys}
        assert {".".join((*path, key)) for key in theirs - ours} <= newer


def test_values_of_nested_keys(amtool, workdir):
    """Where amlint expects a mapping or a list of them, Alertmanager refuses text."""
    for path, _ in places(CONFIG):
        while path and path[-1] == "[]":
            path = path[:-1]
        # other checks report the route and what is in a time interval
        if not path or path[-1] in ("route", "X") or "time_intervals" in path[1:]:
            continue
        file = write_config(with_keys(path, "x"), workdir, "nested.yml")
        accepted, output = amtool.check_config(file)
        if "not found in type" in output:  # an older version
            continue
        with open(file, encoding="utf-8") as f:
            ours = [f.where for f in load_input(f.read()).unreadable if f.code == "bad-value"]
        text_is_fine = path[-1] in ("summary", "description")
        assert bool(ours) == ("cannot unmarshal" in output) == (not text_is_fine), (path, output)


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
        accepted, why, errors = outcome(amtool, workdir, cfg, "value.yml")
        found = [f"{f.code} at {f.where}: {f.msg}" for f in errors]
        assert accepted == (not errors), f"{place}: {kind}\namtool: {why}\namlint: {found}"
