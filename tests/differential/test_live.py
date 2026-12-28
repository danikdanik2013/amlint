"""amlint on the address of a running Alertmanager, which returns its config written out again, with
every default filled in. That must not look like a change or a mistake: `amlint diff` against the
file it loaded shows nothing, and `amlint check` finds nothing that it doesn't find in the file."""

import contextlib
import io
import json
import urllib.error

from conftest import EXAMPLES, PHASES, SEED
from harness import Alertmanager, binary_version, dump, write_config
from hypothesis import event, given, seed, settings
from hypothesis import strategies as st
from strategies import (
    LABEL_NAMES,
    _walk,
    inhibition_scenarios,
    one_in,
    pick,
    route_configs,
    validation_configs,
)

from amlint.cli import main

DURATIONS = ("30s", "90s", "300s", "5m", "90m", "1h30m", "24h", "1d", "7d", "1w", "1500ms")


@st.composite
def configs(draw) -> dict:
    """The configs of the other tests, with the settings that Alertmanager writes in another way
    than people do: durations (90m as 1h30m), group_by, and a regex that is empty (as null)."""
    cfg = draw(st.one_of(route_configs(), validation_configs(),
                         inhibition_scenarios().map(lambda scenario: scenario[0])))
    for depth, node in enumerate(_walk(cfg["route"]) if "route" in cfg else ()):
        if draw(one_in(6)):
            node["group_wait"] = "0s"
        for key in ("group_wait", "group_interval", "repeat_interval"):
            if draw(one_in(3)):
                node[key] = draw(pick(DURATIONS))
        if draw(one_in(3)):
            node["group_by"] = draw(pick(([], ["..."], ["job", "alertname"], ["alertname"])))
        if depth and draw(one_in(4)):
            node.setdefault("match_re", {})[draw(pick(LABEL_NAMES[:4]))] = ""
    return cfg


def amlint(*argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main(list(argv))
    return out.getvalue()


def test_running_config_reads_like_its_file(alertmanager_binary, workdir):
    path = write_config({"route": {"receiver": "a"}, "receivers": [{"name": "a"}]}, workdir)
    version = binary_version(alertmanager_binary)
    with Alertmanager(alertmanager_binary, path) as am:

        @seed(SEED)
        @settings(settings.get_profile("differential"), max_examples=EXAMPLES, phases=PHASES)
        @given(configs())
        def check(cfg):
            write_config(cfg, workdir)
            try:
                am.reload()
            except urllib.error.HTTPError:  # test_validation.py compares what is rejected
                event("rejected by Alertmanager")
                return

            findings = json.loads(amlint("check", am.url, path, "--format", "json",
                                         "--alertmanager-version", version))
            of = {file: {(f["code"], f["where"]) for f in findings if f["file"] == file}
                  for file in (am.url, path)}
            only_running = sorted(of[am.url] - of[path])
            routing = json.loads(amlint("diff", am.url, path, "--format", "json"))["routing"]
            diagram = "Changed routes" in amlint("diff", am.url, path, "--format", "markdown")
            if "skipped" in routing:
                event("routing not compared: a regex amlint can't evaluate")
            else:
                event("compared")
            assert not (only_running or routing.get("changes") or routing.get("inhibition")
                        or diagram), (
                f"findings only in the running config: {only_running}\n"
                f"diagram of changed routes: {diagram}\n"
                f"routing: {json.dumps(routing, indent=2)}\n"
                f"file:\n{dump(cfg)}\nrunning:\n{am.running_config()}")

        check()
