"""
Drive the real Alertmanager for the differential tests: amtool for routing and config
validation, and an alertmanager process for inhibition and notifications. Plus the YAML both
sides read.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from amlint import target

Labels = Mapping[str, str]


def find_binary(name: str) -> Optional[str]:
    """$AMTOOL / $ALERTMANAGER if set, else the binary on PATH."""
    return os.environ.get(name.upper()) or shutil.which(name)


# Seconds to wait before starting a binary again that a signal killed. macOS now and then
# kills the release binaries as they start, for some seconds ("Taskgated Invalid
# Signature"), which says nothing about a config.
RESTARTS = (0.25, 0.5, 1, 2, 4)


def _run(args: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    for wait in (*RESTARTS, None):
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode >= 0:
            return proc
        if wait:
            time.sleep(wait)
    raise RuntimeError(f"signal {-proc.returncode} keeps killing {args[0]}")


@lru_cache(maxsize=None)
def binary_version(path: str) -> str:
    out = _run([path, "--version"]).stdout
    # "amtool, version 0.34.1 (branch: HEAD, revision: ...)"
    return out.split("version", 1)[1].split()[0] if "version" in out else "unknown"


def version_tuple(version: str) -> Tuple[int, ...]:
    """(0, 34, 1) for "0.34.1"; () if it doesn't parse."""
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", version)
    return tuple(int(n) for n in match.groups()) if match else ()


# ── YAML ─────────────────────────────────────────────────────────────

class Plain(str):
    """A string written as a plain (unquoted) YAML scalar even when YAML 1.1 types it,
    e.g. `yes` or `0x1F`. PyYAML then reads a bool or an int where Go's yaml.v2, decoding
    into a string field, keeps the text."""


class _Dumper(yaml.SafeDumper):
    pass


def _represent_plain(dumper, value):
    tag = dumper.resolve(yaml.ScalarNode, str(value), (True, False))
    return dumper.represent_scalar(tag, str(value))


_Dumper.add_representer(Plain, _represent_plain)


def dump(cfg: dict) -> str:
    return yaml.dump(cfg, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1000)


def amlint_config(path: str) -> dict:
    """The config as `amlint check` / `route` / `test` read the file."""
    from amlint.formats import load_input

    with open(path, encoding="utf-8") as f:
        return load_input(f.read()).cfg


def write_config(cfg: dict, directory: str, name: str = "alertmanager.yml") -> str:
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(dump(cfg))
    return path


def quote(value: str) -> str:
    """A label value as a double-quoted matcher value that the classic and the UTF-8
    matchers parser read the same way."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def format_labels(labels: Labels) -> str:
    return "{" + ", ".join(f"{k}={quote(v)}" for k, v in sorted(labels.items())) + "}"


# ── amtool ───────────────────────────────────────────────────────────

class AmtoolError(RuntimeError):
    pass


_LOG_LINE = re.compile(r"^time=\S+ level=")


class Amtool:
    def __init__(self, path: str) -> None:
        self.path = path
        self.version = binary_version(path)
        self.mode = "fallback"  # how it reads matchers
        self._pool = ThreadPoolExecutor(max_workers=max(4, (os.cpu_count() or 2) * 2))

    def aim(self, mode: str = "fallback") -> None:
        """Read matchers in this mode from now on, and have amlint do so too, for this version."""
        self.mode = mode
        target.use(target.Target(version_tuple(self.version)[:2] or target.LATEST, mode))

    def _flags(self) -> List[str]:
        return [] if self.mode == "fallback" else [f"--enable-feature={self.mode}-mode"]

    def check_config(self, config_path: str) -> Tuple[bool, str]:
        """(accepted, output) of `amtool check-config`."""
        proc = _run([self.path, *self._flags(), "check-config", config_path])
        # it logs the mode, and matchers it reads differently than before, into its output
        output = re.sub(r"time=\S+ level=.*\n?", "", proc.stdout + proc.stderr)
        return proc.returncode == 0, output.strip()

    def check_configs(self, config_paths: Sequence[str]) -> List[str]:
        """The output of one `amtool check-config` for each of these files."""
        proc = _run([self.path, *self._flags(), "check-config", *config_paths])
        outputs = re.split(r"^Checking '.*?'  ", proc.stdout, flags=re.M)[1:]
        assert len(outputs) == len(config_paths), proc.stdout + proc.stderr
        return outputs

    def routes_test_args(self, config_path: str, labels: Labels) -> List[str]:
        return [self.path, *self._flags(), "config", "routes", "test",
                f"--config.file={config_path}",
                *(f"{k}={quote(v)}" for k, v in sorted(labels.items()))]

    def receivers(self, config_path: str, labels: Labels) -> List[str]:
        """Receivers `amtool config routes test` prints for an alert, in order."""
        proc = _run(self.routes_test_args(config_path, labels))
        if proc.returncode != 0:
            raise AmtoolError(proc.stderr.strip() or proc.stdout.strip())
        # amtool logs matcher parser warnings ("time=... level=WARN ...") to stdout too
        lines = [ln for ln in proc.stdout.splitlines() if ln and not _LOG_LINE.match(ln)]
        return lines[-1].split(",") if lines else []

    def receivers_many(self, config_path: str,
                       label_sets: Sequence[Labels]) -> List[List[str]]:
        return list(self._pool.map(lambda ls: self.receivers(config_path, ls), label_sets))


# ── alertmanager ─────────────────────────────────────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Alertmanager:
    """A throwaway alertmanager process: no clustering, storage in a temp directory."""

    def __init__(self, path: str, config_path: str, *flags: str) -> None:
        self._dir = tempfile.mkdtemp(prefix="amlint-am-")
        self.url = f"http://127.0.0.1:{_free_port()}"
        self._log = open(os.path.join(self._dir, "log"), "w+")
        args = [path, f"--config.file={config_path}", f"--storage.path={self._dir}",
                f"--web.listen-address={self.url[len('http://'):]}",
                "--cluster.listen-address=", "--log.level=warn", *flags]
        self._proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT)
        restarts, deadline = list(RESTARTS), time.monotonic() + 15
        while True:
            try:
                if self._request("GET", "/-/ready") is not None:
                    return
            except (urllib.error.URLError, ConnectionError):
                pass
            if (self._proc.poll() or 0) < 0 and restarts:
                time.sleep(restarts.pop(0))
                self._proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT)
                deadline = time.monotonic() + 15
            elif self._proc.poll() is not None or time.monotonic() > deadline:
                code, log = self._proc.poll(), self.log()  # close() closes the log
                self.close()
                raise RuntimeError(f"alertmanager did not start (exit code {code}):\n{log}")
            time.sleep(0.05)

    def _request(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            text = resp.read().decode()
        return json.loads(text) if text.strip().startswith(("[", "{")) else text

    def post_alerts(self, alerts: Sequence[Labels]) -> None:
        self._request("POST", "/api/v2/alerts", [{"labels": dict(a)} for a in alerts])

    def post(self, alerts: Sequence[dict]) -> None:
        """Alerts as Prometheus sends them, with startsAt and endsAt."""
        self._request("POST", "/api/v2/alerts", list(alerts))

    def reload(self) -> None:
        """Load the config file again. HTTPError if Alertmanager rejects it."""
        self._request("POST", "/-/reload")

    def running_config(self) -> str:
        """The config as Alertmanager writes it out, with every default filled in."""
        return self._request("GET", "/api/v2/status")["config"]["original"]

    def loaded_config(self) -> dict:
        return yaml.safe_load(self.running_config())

    def alerts(self) -> List[dict]:
        return self._request("GET", "/api/v2/alerts")

    def groups(self) -> List[dict]:
        return self._request("GET", "/api/v2/alerts/groups")

    def silence(self, matchers: List[dict], start, end, by: str, comment: str) -> None:
        self._request("POST", "/api/v2/silences", {
            "matchers": matchers, "startsAt": start.isoformat(), "endsAt": end.isoformat(),
            "createdBy": by, "comment": comment})

    def settled_alerts(self, expected: int, timeout: float = 10.0) -> List[dict]:
        """GET /api/v2/alerts once all alerts are in and two reads 0.3s apart agree on
        each alert's inhibition, so the inhibitor has seen every firing alert."""
        deadline = time.monotonic() + timeout
        previous: Optional[Dict[str, tuple]] = None
        time.sleep(0.3)
        while True:
            alerts = self.alerts()
            # whether, not by whom: with several valid sources Alertmanager names any one
            state = {a["fingerprint"]: bool(a["status"]["inhibitedBy"]) for a in alerts}
            if len(alerts) == expected and state == previous:
                return alerts
            if time.monotonic() > deadline:
                raise RuntimeError(f"alertmanager did not settle: {alerts}")
            previous = state
            time.sleep(0.3)

    def log(self) -> str:
        self._log.seek(0)
        return self._log.read()

    def close(self) -> None:
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        self._log.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def __enter__(self) -> "Alertmanager":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ── webhook receiver ─────────────────────────────────────────────────

class Webhooks:
    """A server on localhost that keeps the notifications Alertmanager sends to it, as (time,
    URL path, payload). It answers after `delay` seconds, like a real receiver."""

    def __init__(self, delay: float) -> None:
        received = self.received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                at = time.time()
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((at, self.path, json.loads(body)))
                time.sleep(delay)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")  # what Slack answers

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 256  # many groups are flushed at the same moment

            def handle_error(self, *args):  # Alertmanager hung up, as it does when it stops
                pass

        self._server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def __enter__(self) -> "Webhooks":
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
