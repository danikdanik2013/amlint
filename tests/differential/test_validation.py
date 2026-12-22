"""`amtool check-config` rejects a config exactly when amlint reports an error that
ALSO_CAUGHT_BY_AMTOOL says amtool catches too."""

import re

import pytest
from conftest import EXAMPLES, PHASES, SEED
from harness import amlint_config, dump, version_tuple, write_config
from hypothesis import event, given, seed, settings
from reduce import reduce
from strategies import WRAPPED_WEEKDAYS, validation_configs

from amlint.explains import ALSO_CAUGHT_BY_AMTOOL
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
    errors = [f for f in lint(amlint_config(path))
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
