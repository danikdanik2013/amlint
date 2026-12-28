"""Tests for `amlint lsp`: a real server process, driven over stdio with LSP messages the
way an editor drives it. Run: python3 -m pytest test_lsp.py -v"""

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from amlint.cli import main

ROOT = os.path.dirname(os.path.abspath(__file__))
TIMEOUT = 30

CONFIG = """\
global:
  resolve_timeout: 5m
route:
  receiver: default
  group_by: [alertname]
  routes:
    - matchers: [team="db"]
      receiver: db-pager
      group_wait: 10s
      routes:
        - matchers: [severity="critical"]
          receiver: db-oncall
    - matchers: [team="web"]
      receiver: ghost
receivers:
  - name: default
    webhook_configs: [{url: http://example.org/default}]
  - name: db-pager
    webhook_configs: [{url: http://example.org/db}]
  - name: db-oncall
    webhook_configs: [{url: http://example.org/oncall}]
"""
GHOST_LINE = 12  # 0-based line of `- matchers: [team="web"]`, the route with receiver: ghost


class Client:
    """The editor's side: starts `amlint lsp` and speaks the base protocol to it."""

    def __init__(self, cwd) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(p for p in (ROOT, env.get("PYTHONPATH")) if p)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "amlint.cli", "lsp"], cwd=str(cwd), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.inbox: queue.Queue = queue.Queue()
        self.ids = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while True:
            headers = {}
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    self.inbox.put(None)
                    return
                if line == b"\r\n":
                    break
                name, _, value = line.decode("ascii").partition(":")
                headers[name.lower()] = value.strip()
            body = self.proc.stdout.read(int(headers["content-length"]))
            self.inbox.put(json.loads(body.decode("utf-8")))

    def send(self, message: dict) -> None:
        body = json.dumps(dict(message, jsonrpc="2.0")).encode("utf-8")
        self.proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.proc.stdin.flush()

    def receive(self) -> dict:
        message = self.inbox.get(timeout=TIMEOUT)
        assert message is not None, self.proc.stderr.read().decode()
        assert message["jsonrpc"] == "2.0"
        return message

    def notify(self, method: str, params: dict) -> None:
        self.send({"method": method, "params": params})

    def request(self, method: str, params=None) -> dict:
        """The response to a request; notifications that come first are dropped."""
        self.ids += 1
        self.send({"id": self.ids, "method": method, "params": params})
        while True:
            message = self.receive()
            if message.get("id") == self.ids:
                return message

    def initialize(self, root=None, encodings=None, related=False, folders=()) -> dict:
        capabilities = {"general": {"positionEncodings": encodings}} if encodings else {}
        if related:
            capabilities["textDocument"] = {"publishDiagnostics": {"relatedInformation": True}}
        result = self.request("initialize", {
            "processId": None, "capabilities": capabilities,
            "rootUri": root.as_uri() if root else None,
            "workspaceFolders": [{"uri": f.as_uri(), "name": f.name} for f in folders] or None,
        })["result"]
        self.notify("initialized", {})
        return result

    def diagnostics(self, uri: str, version=None) -> list:
        """The diagnostics published for this version of the document."""
        while True:
            message = self.receive()
            if message.get("method") != "textDocument/publishDiagnostics":
                continue
            params = message["params"]
            if params["uri"] == uri and params.get("version") == version:
                return params["diagnostics"]

    def open(self, uri: str, text: str) -> list:
        self.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": "yaml", "version": 1, "text": text}})
        return self.diagnostics(uri, 1)

    def change(self, uri: str, text: str, version: int) -> list:
        self.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": version},
            "contentChanges": [{"text": text}]})
        return self.diagnostics(uri, version)

    def hover(self, uri: str, line: int, character: int = 4):
        result = self.request("textDocument/hover", {
            "textDocument": {"uri": uri}, "position": {"line": line, "character": character},
        })["result"]
        if result is None:
            return None
        assert result["contents"]["kind"] == "markdown"
        return result["contents"]["value"]

    def stop(self) -> int:
        assert self.request("shutdown")["result"] is None
        self.notify("exit", {})
        return self.proc.wait(timeout=TIMEOUT)


@pytest.fixture
def lsp(tmp_path):
    clients = []

    def start(**kwargs) -> Client:
        client = Client(tmp_path)
        clients.append(client)
        client.initialize(**kwargs)
        return client

    yield start
    for client in clients:
        if client.proc.poll() is None:
            client.proc.kill()
        client.proc.wait(timeout=TIMEOUT)
        for stream in (client.proc.stdin, client.proc.stdout, client.proc.stderr):
            stream.close()


def _uri(path: Path) -> str:
    return path.resolve().as_uri()


def _apply(text: str, edit: dict) -> str:
    """Apply a TextEdit (ASCII text, so UTF-16 offsets are character offsets)."""
    lines = text.splitlines(keepends=True)

    def offset(pos):
        return sum(len(line) for line in lines[:pos["line"]]) + pos["character"]

    return (text[:offset(edit["range"]["start"])] + edit["newText"]
            + text[offset(edit["range"]["end"]):])


def _by_code(diagnostics) -> dict:
    return {d.get("code"): d for d in diagnostics}


# ── Lifecycle and protocol ────────────────────────────────────────────

def test_initialize_announces_capabilities(tmp_path):
    client = Client(tmp_path)
    result = client.initialize()
    caps = result["capabilities"]
    assert caps["positionEncoding"] == "utf-16"
    assert caps["textDocumentSync"] == {"openClose": True, "change": 1}
    assert caps["hoverProvider"] is True
    assert caps["codeActionProvider"] == {"codeActionKinds": ["quickfix"]}
    assert result["serverInfo"]["name"] == "amlint"
    assert client.stop() == 0


def test_exit_without_shutdown_exits_1(tmp_path):
    client = Client(tmp_path)
    client.initialize()
    client.notify("exit", {})
    assert client.proc.wait(timeout=TIMEOUT) == 1


def test_protocol_errors(tmp_path):
    client = Client(tmp_path)
    early = client.request("textDocument/hover", {
        "textDocument": {"uri": "file:///x.yml"}, "position": {"line": 0, "character": 0}})
    assert early["error"]["code"] == -32002  # not initialized yet
    client.initialize()
    assert client.request("workspace/symbol", {"query": ""})["error"]["code"] == -32601
    client.notify("workspace/somethingNew", {})  # unknown notifications are ignored
    assert client.request("textDocument/hover", {
        "textDocument": {"uri": "file:///not-open.yml"},
        "position": {"line": 0, "character": 0}})["result"] is None
    assert client.stop() == 0


def test_amlint_lsp_help(capsys):
    with pytest.raises(SystemExit) as e:
        main(["lsp", "--help"])
    assert e.value.code == 0
    assert "Language Server Protocol" in capsys.readouterr().out


# ── Diagnostics ───────────────────────────────────────────────────────

def test_diagnostics_have_the_check_codes_and_positions(lsp, tmp_path, capsys):
    path = tmp_path / "alertmanager.yml"
    path.write_text(CONFIG)
    diagnostics = lsp().open(_uri(path), CONFIG)

    ghost = _by_code(diagnostics)["undefined-receiver"]
    line = CONFIG.splitlines()[GHOST_LINE]
    assert ghost["range"] == {
        "start": {"line": GHOST_LINE, "character": line.index("matchers")},
        "end": {"line": GHOST_LINE, "character": len(line)},
    }
    assert ghost["severity"] == 1
    assert ghost["source"] == "amlint"
    assert "ghost" in ghost["message"]
    assert ghost["codeDescription"]["href"] == \
        "https://danikdanik2013.github.io/amlint/checks/routing/#undefined-receiver"

    # the same findings, at the same line and column, as `amlint check` prints
    main(["check", "--format", "json", str(path)])
    expected = {(f["code"], f["line"] - 1, f["column"] - 1)
                for f in json.loads(capsys.readouterr().out)}
    assert {(d["code"], d["range"]["start"]["line"], d["range"]["start"]["character"])
            for d in diagnostics} == expected


def test_severity_maps_to_lsp(lsp, tmp_path):
    text = CONFIG.replace("global:\n  resolve_timeout: 5m\n", "") + "  - name: spare\n"
    found = _by_code(lsp().open(_uri(tmp_path / "am.yml"), text))
    assert found["undefined-receiver"]["severity"] == 1          # error
    assert found["empty-receiver"]["severity"] == 2              # warn
    assert found["global-resolve-timeout-missing"]["severity"] == 3  # info


def test_lints_the_buffer_not_the_file(lsp, tmp_path):
    path = tmp_path / "alertmanager.yml"
    path.write_text(CONFIG.replace("ghost", "default"))  # clean on disk
    client = lsp()
    uri = _uri(path)
    assert "undefined-receiver" in _by_code(client.open(uri, CONFIG))
    assert client.change(uri, CONFIG.replace("ghost", "default"), 2) == []
    assert "undefined-receiver" in _by_code(client.change(uri, CONFIG, 3))
    client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
    assert client.diagnostics(uri) == []  # closing clears them


def test_untitled_buffer(lsp):
    assert "undefined-receiver" in _by_code(lsp().open("untitled:Untitled-1", CONFIG))


@pytest.mark.parametrize("text", [
    "services:\n  web:\n    image: nginx\n    ports: ['80:80']\n",
    "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: web}\nspec: {replicas: 2}\n",
    "groups:\n  - name: node\n    rules:\n      - alert: NodeDown\n        expr: up == 0\n",
    "services:\n  web: [\n",       # broken, but not an Alertmanager config
    "- just\n- a list\n",
    "",
], ids=["compose", "deployment", "prometheus-rules", "broken-other", "list", "empty"])
def test_silent_on_other_yaml(lsp, tmp_path, text):
    assert lsp().open(_uri(tmp_path / "other.yaml"), text) == []


def test_yaml_error_in_a_config(lsp, tmp_path):
    text = CONFIG.replace('      receiver: ghost\n', '      receiver: ghost\n     bad: [\n')
    [diagnostic] = lsp().open(_uri(tmp_path / "alertmanager.yml"), text)
    assert diagnostic["severity"] == 1
    assert diagnostic["message"].startswith("Failed to parse YAML: ")
    assert diagnostic["range"]["start"]["line"] == GHOST_LINE + 2


def test_reads_the_formats_check_reads(lsp, tmp_path, capsys):
    """A Kubernetes Secret with the config in a literal block: positions are in the file."""
    path = Path(ROOT, "testdata", "formats", "secret.yaml")
    text = path.read_text().replace('receiver: oncall', 'receiver: nobody')
    diagnostics = lsp().open(_uri(tmp_path / "secret.yaml"), text)
    nobody = _by_code(diagnostics)["undefined-receiver"]
    (tmp_path / "secret.yaml").write_text(text)
    main(["check", "--format", "json", str(tmp_path / "secret.yaml")])
    [expected] = [f for f in json.loads(capsys.readouterr().out)
                  if f["code"] == "undefined-receiver"]
    assert nobody["range"]["start"] == {"line": expected["line"] - 1,
                                        "character": expected["column"] - 1}


EMOJI = """\
global: {resolve_timeout: 5m}
route: {receiver: "🚨"}
receivers:
  - {name: "🚨", webhook_configs: [{send_resolved: true}]}
"""


@pytest.mark.parametrize("encodings,emoji_width", [(None, 2), (["utf-32", "utf-16"], 1)])
def test_columns_count_in_the_negotiated_encoding(lsp, tmp_path, encodings, emoji_width):
    client = lsp(encodings=encodings)
    no_url = _by_code(client.open(_uri(tmp_path / "am.yml"), EMOJI))["webhook-no-url"]
    line = EMOJI.splitlines()[3]
    column = line.index("{send_resolved")  # in characters; the emoji comes before it
    assert no_url["range"]["start"] == {"line": 3, "character": column - 1 + emoji_width}


def test_project_config_from_the_workspace_folder(lsp, tmp_path):
    (tmp_path / ".amlint.yml").write_text(
        "ignore: [global-resolve-timeout-missing]\nseverity:\n  undefined-receiver: warn\n")
    sub = tmp_path / "deploy"
    sub.mkdir()
    text = CONFIG.replace("global:\n  resolve_timeout: 5m\n", "")
    found = _by_code(lsp(root=tmp_path).open(_uri(sub / "alertmanager.yml"), text))
    assert "global-resolve-timeout-missing" not in found
    assert found["undefined-receiver"]["severity"] == 2


def test_comment_problems(lsp, tmp_path):
    text = CONFIG.replace("receiver: ghost",
                          "receiver: ghost  # amlint: disable=undefined-reciever")
    found = lsp().open(_uri(tmp_path / "am.yml"), text)
    typo = [d for d in found if "undefined-reciever" in d["message"]]
    assert len(typo) == 1 and typo[0]["severity"] == 2
    assert "Did you mean 'undefined-receiver'?" in typo[0]["message"]
    assert typo[0]["range"]["start"]["line"] == GHOST_LINE + 1
    assert "undefined-receiver" in _by_code(found)


# ── Quick fixes ───────────────────────────────────────────────────────

def _actions(client, uri, diagnostic, only=None):
    context = {"diagnostics": [diagnostic]}
    if only:
        context["only"] = only
    return client.request("textDocument/codeAction", {
        "textDocument": {"uri": uri}, "range": diagnostic["range"], "context": context,
    })["result"]


@pytest.mark.parametrize("title", ["on this line", "in this file"])
def test_quick_fix_disables_the_finding(lsp, tmp_path, title):
    path = tmp_path / "alertmanager.yml"
    client = lsp()
    uri = _uri(path)
    ghost = _by_code(client.open(uri, CONFIG))["undefined-receiver"]
    actions = {a["title"]: a for a in _actions(client, uri, ghost)}
    assert set(actions) == {"Disable undefined-receiver on this line",
                            "Disable undefined-receiver in this file"}
    action = actions[f"Disable undefined-receiver {title}"]
    assert action["kind"] == "quickfix" and action["diagnostics"] == [ghost]
    [edit] = action["edit"]["changes"][uri]
    fixed = _apply(CONFIG, edit)
    if title == "on this line":
        assert fixed.splitlines()[GHOST_LINE].endswith("  # amlint: disable=undefined-receiver")
    else:
        assert fixed.startswith("# amlint: disable-file=undefined-receiver\n")
    assert "undefined-receiver" not in _by_code(client.change(uri, fixed, 2))
    path.write_text(fixed)
    assert main(["check", str(path)]) == 0


def test_quick_fix_extends_an_existing_comment(lsp, tmp_path):
    text = CONFIG.replace('[team="web"]', '[team="web"]  # amlint: disable=deep-nesting')
    client = lsp()
    uri = _uri(tmp_path / "am.yml")
    ghost = _by_code(client.open(uri, text))["undefined-receiver"]
    [on_line] = [a for a in _actions(client, uri, ghost) if a["title"].endswith("line")]
    fixed = _apply(text, on_line["edit"]["changes"][uri][0])
    assert fixed.splitlines()[GHOST_LINE].endswith(
        "# amlint: disable=deep-nesting,undefined-receiver")
    assert _by_code(client.change(uri, fixed, 2)).keys() <= {None}


def test_no_quick_fix_for_other_kinds(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "am.yml")
    ghost = _by_code(client.open(uri, CONFIG))["undefined-receiver"]
    assert _actions(client, uri, ghost, only=["refactor"]) == []
    assert _actions(client, uri, dict(ghost, source="yaml")) == []


# ── Hover ─────────────────────────────────────────────────────────────

def test_hover_on_a_route(lsp, tmp_path, capsys):
    path = tmp_path / "alertmanager.yml"
    path.write_text(CONFIG)
    client = lsp()
    uri = _uri(path)
    client.open(uri, CONFIG)
    text = client.hover(uri, 11)  # receiver: db-oncall
    assert "**Route `route.routes[0].routes[0]`**" in text
    assert "Matchers: `severity=\"critical\"`" in text
    assert "| receiver | `db-oncall` | set here |" in text
    assert "| group_by | `alertname` | inherited from `route` |" in text
    assert "| group_wait | `10s` | inherited from `route.routes[0]` |" in text
    assert "| group_interval | `5m` | Alertmanager default |" in text
    assert "- `route.routes[0]`: `team=\"db\"`" in text
    assert ("For example, an alert with `team=db, severity=critical` ends here and goes to "
            "`db-oncall`.") in text

    # the example is what `amlint route` says about it
    main(["route", "--format", "json", str(path), "team=db", "severity=critical"])
    routed = json.loads(capsys.readouterr().out)
    assert routed["receivers"] == ["db-oncall"]
    assert routed["routes"][0]["path"][-1] == "route.routes[0].routes[0]"


def test_hover_finds_the_innermost_route(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "am.yml")
    client.open(uri, CONFIG)
    assert "The root route: every alert starts here." in client.hover(uri, 2)    # route:
    assert "**Route `route`**" in client.hover(uri, 4)                         # group_by
    assert "**Route `route.routes[0]`**" in client.hover(uri, 9)               # its routes:
    assert "**Route `route.routes[1]`**" in client.hover(uri, GHOST_LINE + 1)
    assert client.hover(uri, 15) is None                                       # receivers
    assert client.hover(uri, 0) is None                                        # global


def test_hover_on_a_route_nothing_reaches(lsp, tmp_path):
    text = CONFIG.replace('[team="web"]', '[team="db"]').replace("receiver: ghost",
                                                                 "receiver: default")
    client = lsp()
    uri = _uri(tmp_path / "am.yml")
    assert "route-match-collision" in _by_code(client.open(uri, text))
    hover = client.hover(uri, GHOST_LINE)
    assert "reaches this route, so it may never get any" in hover


def test_hover_inside_a_secret(lsp, tmp_path):
    text = Path(ROOT, "testdata", "formats", "secret.yaml").read_text()
    client = lsp()
    uri = _uri(tmp_path / "secret.yaml")
    client.open(uri, text)
    lines = text.splitlines()
    line = lines.index("          receiver: oncall")
    hover = client.hover(uri, line)
    assert "**Route `route.routes[1]`**" in hover
    assert "| receiver | `oncall` | set here |" in hover
    assert "| repeat_interval | `12h` | inherited from `route` |" in hover
    assert client.hover(uri, lines.index("kind: Secret")) is None


SLACK = """\
templates: ['*.tmpl']
route:
  receiver: other
  routes:
    - matchers: [team="db"]
      receiver: db
receivers:
  - name: other
    slack_configs: [{channel: '#other', text: 'a{{ .Nope }}'}]
  - name: db
    slack_configs:
      - channel: '#db'
        title: '{{ template "t" . }}'
        text: "*{{ .CommonAnnotations.summary }}* <https://wiki/x|run_book>"
"""


def test_hover_on_a_slack_message(lsp, tmp_path):
    template = tmp_path / "a.tmpl"
    template.write_text('{{ define "t" }}old{{ end }}')
    client = lsp()
    uri = _uri(tmp_path / "am.yml")
    client.open(uri, SLACK)
    text = client.hover(uri, 13)
    assert text.startswith("**Slack message** to `#db` · amlint\n\nFor an alert with "
                           "`alertname=ExampleAlert, team=db`.")
    assert "[**old**](<http://localhost:9093/#/alerts?receiver=db>)" in text
    assert "**\u2039summary\u203a** [run\\_book](<https://wiki/x>)" in text
    assert client.hover(uri, 9) is None  # - name: db

    # the template as in the editor, before it is saved
    client.open(_uri(template), '{{ define "t" }}{{ .Labels.a }}new{{ end }}')
    assert "**`title` fails:**" in client.hover(uri, 12)
    client.change(_uri(template), '{{ define "t" }}{{ .CommonLabels.owner }}{{ end }}', 2)
    assert "[**\u2039owner\u203a**]" in client.hover(uri, 12)
    client.change(_uri(template), '{{ define "t" }}', 3)
    assert "Alertmanager refuses to load this config" in client.hover(uri, 12)


def test_hover_on_a_slack_message_that_fails(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "am.yml")
    client.open(uri, SLACK)
    text = client.hover(uri, 8)  # [{channel: '#other', ...}] on one line
    assert "**`text` fails:** can't evaluate field Nope" in text
    assert "to `#other`" not in text  # the channel is empty then


def test_hover_when_routing_cannot_be_simulated(lsp, tmp_path):
    text = CONFIG.replace('[team="web"]', '[\'team=~"web(?=x)"\']')  # lookahead: not RE2
    client = lsp()
    uri = _uri(tmp_path / "am.yml")
    client.open(uri, text)
    assert "amlint can't simulate this route tree" in client.hover(uri, GHOST_LINE)


# ── rules: in .amlint.yml ────────────────────────────────────────────

RULES_CONFIG = """\
global:
  resolve_timeout: 5m
route:
  receiver: default
  routes:
    - matchers: [alertname="DiskFull"]
      receiver: default
receivers:
  - name: default
    webhook_configs: [{url: http://example.org/default}]
"""


def _rule_file(path: Path, *alerts: str) -> None:
    rules = "".join(f"      - alert: {a}\n        expr: x > 0\n" for a in alerts)
    path.write_text(f"groups:\n  - name: g\n    rules:\n{rules}")


def test_rules_from_project_config_in_the_editor(lsp, tmp_path):
    (tmp_path / "rules").mkdir()
    _rule_file(tmp_path / "rules" / "node.yml", "DiskFul")
    (tmp_path / ".amlint.yml").write_text("rules: ['rules/*.yml']\n")
    config = tmp_path / "alertmanager.yml"
    client = lsp(root=tmp_path)
    diags = _by_code(client.open(_uri(config), RULES_CONFIG))
    assert "did you mean 'DiskFul'?" in diags["route-unknown-alertname"]["message"]

    # the rule file changes: the next lint reads it again
    _rule_file(tmp_path / "rules" / "node.yml", "DiskFull")
    os.utime(tmp_path / "rules" / "node.yml", ns=(1, 2 * 10 ** 18))
    assert "route-unknown-alertname" not in _by_code(
        client.change(_uri(config), RULES_CONFIG + "\n", 2))


def test_project_rules_that_cant_be_read_are_reported(lsp, tmp_path):
    (tmp_path / ".amlint.yml").write_text("rules: ['missing/*.yml']\n")
    client = lsp(root=tmp_path)
    diags = client.open(_uri(tmp_path / "alertmanager.yml"), RULES_CONFIG)
    [warning] = [d for d in diags if "Prometheus rules" in d["message"]]
    assert warning["severity"] == 2 and warning["range"]["start"]["line"] == 0
    assert "'missing/*.yml' matches no files" in warning["message"]


def test_policies_from_project_config_in_the_editor(lsp, tmp_path):
    policy = "policies: [{name: Reminders, repeat_interval: {max: 1h}}]\n"
    (tmp_path / ".amlint.yml").write_text(policy)
    config, text = _uri(tmp_path / "alertmanager.yml"), """\
route:
  receiver: default
  repeat_interval: 4h
receivers: [{name: default}]
"""
    client = lsp(root=tmp_path)
    diag = _by_code(client.open(config, text))["policy"]
    assert diag["message"].startswith("Policy 'Reminders': repeat_interval is 4h for alerts")
    assert diag["severity"] == 1 and diag["codeDescription"]["href"].endswith("/routing/#policy")

    (tmp_path / ".amlint.yml").write_text(policy.replace("max", "most"))
    diags = client.change(config, text + "\n", 2)
    assert "policy" not in _by_code(diags)
    [warning] = [d for d in diags if "policies" in d["message"]]
    assert warning["severity"] == 2 and "repeat_interval: needs min: or max:" in warning["message"]


def test_values_of_the_wrong_type_in_the_editor(lsp, tmp_path):
    uri = _uri(tmp_path / "alertmanager.yml")
    client = lsp(root=tmp_path)
    diags = _by_code(client.open(uri, """\
global: [1]
route:
  receiver: [default]
  routes: {receiver: default, matchers: 5}
receivers: [{name: default, slack_configs: 5}]
"""))
    assert diags["bad-value"]["codeDescription"]["href"].endswith("/routing/#bad-value")
    assert _symbols(client, uri)
    client.request("textDocument/hover", {"textDocument": {"uri": uri},
                                          "position": {"line": 2, "character": 4}})


def test_target_from_the_project_config(lsp, tmp_path):
    """The editor reads alertmanager_version and matcher_mode, for findings and for hovers."""
    text = """\
route:
  receiver: a
  routes:
    - {receiver: a, matchers: ['x="caf\\u00e9"']}
receivers: [{name: a, mattermost_configs: []}]
"""
    uri = _uri(tmp_path / "alertmanager.yml")
    client = lsp(root=tmp_path)
    assert not {"unknown-key", "bad-matcher"} & set(_by_code(client.open(uri, text)))
    (tmp_path / ".amlint.yml").write_text(
        "alertmanager_version: '0.28'\nmatcher_mode: utf8-strict\n")
    client = lsp(root=tmp_path)
    assert {"unknown-key", "bad-matcher"} <= set(_by_code(client.open(uri, text)))
    hover = client.request("textDocument/hover", {"textDocument": {"uri": uri},
                                                  "position": {"line": 3, "character": 8}})
    assert "café" in json.dumps(hover, ensure_ascii=False)
    (tmp_path / ".amlint.yml").write_text("matcher_mode: strict\n")
    client = lsp(root=tmp_path)
    messages = [d["message"] for d in client.open(uri, text)]
    assert any("Can't use the project config: matcher_mode is 'strict'" in m for m in messages)


# ── Outline ───────────────────────────────────────────────────────────

def _symbols(client, uri):
    return client.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})["result"]


def _contains(outer: dict, inner: dict) -> bool:
    def key(pos):
        return (pos["line"], pos["character"])
    return key(outer["start"]) <= key(inner["start"]) and key(inner["end"]) <= key(outer["end"])


def _check_nesting(symbols):
    for s in symbols:
        assert s["name"]
        assert _contains(s["range"], s["selectionRange"]), s
        for child in s.get("children", []):
            assert _contains(s["range"], child["range"]), (s["name"], child["name"])
        _check_nesting(s.get("children", []))


def test_outline_shows_routes_and_receivers(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, CONFIG + "inhibit_rules:\n  - source_matchers: [severity=critical]\n"
                "    target_matchers: [severity=warning]\n    equal: [alertname]\n")
    symbols = _symbols(client, uri)
    _check_nesting(symbols)
    route, receivers, inhibit = symbols
    assert (route["name"], route["detail"], route["kind"]) == ("route", "→ default", 3)
    db, web = route["children"]
    assert (db["name"], db["detail"]) == ('team="db"', "→ db-pager")
    assert db["range"]["start"]["line"] == 6
    [critical] = db["children"]
    assert (critical["name"], critical["detail"]) == ('severity="critical"', "→ db-oncall")
    assert (web["name"], web["detail"]) == ('team="web"', "→ ghost")
    assert web["range"]["start"]["line"] == GHOST_LINE
    assert (receivers["name"], receivers["detail"]) == ("receivers", "3")
    assert [(r["name"], r["detail"]) for r in receivers["children"]] == [
        ("default", "webhook"), ("db-pager", "webhook"), ("db-oncall", "webhook")]
    [rule] = inhibit["children"]
    assert (rule["name"], rule["detail"]) == ("severity=critical → severity=warning",
                                              "equal: alertname")


_FORMAT_FILES = sorted(
    os.path.relpath(os.path.join(d, f), os.path.join(ROOT, "testdata", "formats"))
    for d, _, files in os.walk(os.path.join(ROOT, "testdata", "formats")) for f in files)


@pytest.mark.parametrize("name", _FORMAT_FILES)
def test_outline_for_every_input_format(lsp, tmp_path, name):
    path = Path(ROOT, "testdata", "formats", name)
    client = lsp()
    client.open(path.as_uri(), path.read_text())
    symbols = _symbols(client, path.as_uri())
    _check_nesting(symbols)
    lines = path.read_text().splitlines()
    for s in symbols:  # every symbol starts at something written in the file
        assert lines[s["range"]["start"]["line"]].strip()


def test_outline_of_other_yaml_is_empty(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "docker-compose.yml")
    client.open(uri, "services:\n  web:\n    image: nginx\n")
    assert _symbols(client, uri) == []


# ── Go to definition, find references, rename ─────────────────────────

NAMES = """\
route:
  receiver: default
  routes:
    - matchers: [team="db"]
      receiver: db-pager
      mute_time_intervals: [nights, 'weekends']
    - matchers: [team="web"]
      receiver: "db-pager"
      active_time_intervals:
        - nights
receivers:
  - name: default
    webhook_configs: [{url: http://example.org/default}]
  - {name: db-pager, webhook_configs: [{url: http://example.org/db}]}
time_intervals:
  - name: nights
    time_intervals: [{times: [{start_time: "00:00", end_time: "06:00"}]}]
  - name: weekends
    time_intervals: [{weekdays: [saturday, sunday]}]
"""


def _at(client, method, uri, line, character, **extra):
    params = {"textDocument": {"uri": uri}, "position": {"line": line, "character": character},
              **extra}
    return client.request(method, params)


def _spots(locations):
    return [(loc["range"]["start"]["line"], loc["range"]["start"]["character"],
             loc["range"]["end"]["character"]) for loc in locations]


def test_definition_of_a_receiver_and_a_time_interval(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    result = _at(client, "textDocument/definition", uri, 4, 16)["result"]  # receiver: db-pager
    assert _spots(result) == [(13, 11, 19)]                                # {name: db-pager
    result = _at(client, "textDocument/definition", uri, 9, 11)["result"]  # - nights
    assert _spots(result) == [(15, 10, 16)]
    result = _at(client, "textDocument/definition", uri, 5, 40)["result"]  # 'weekends'
    assert _spots(result) == [(17, 10, 18)]
    assert _at(client, "textDocument/definition", uri, 3, 20)["result"] is None  # a matcher


def test_definition_of_an_undefined_receiver_is_empty(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, CONFIG)
    assert _at(client, "textDocument/definition", uri, GHOST_LINE + 1, 16)["result"] is None


def test_references_of_a_receiver(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    every = _at(client, "textDocument/references", uri, 13, 12,
                context={"includeDeclaration": True})["result"]
    assert _spots(every) == [(4, 16, 24), (7, 17, 25), (13, 11, 19)]
    uses = _at(client, "textDocument/references", uri, 13, 12,
               context={"includeDeclaration": False})["result"]
    assert _spots(uses) == [(4, 16, 24), (7, 17, 25)]


def test_rename_a_receiver_everywhere(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    prepared = _at(client, "textDocument/prepareRename", uri, 4, 18)["result"]
    assert prepared["placeholder"] == "db-pager"
    edit = _at(client, "textDocument/rename", uri, 4, 18, newName="db-oncall")["result"]
    text = NAMES
    for change in sorted(edit["changes"][uri], key=lambda e: (e["range"]["start"]["line"],
                                                             e["range"]["start"]["character"]),
                         reverse=True):
        text = _apply(text, change)
    assert "db-pager" not in text
    assert 'receiver: "db-oncall"' in text and "{name: db-oncall," in text  # quotes kept
    assert "undefined-receiver" not in _by_code(client.change(uri, text, 2))


def test_rename_quotes_a_name_that_needs_it(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    # every `nights` is plain: "yes" would read as a boolean, so it gets quotes
    edits = _at(client, "textDocument/rename", uri, 15, 12, newName="yes")["result"]
    assert [e["newText"] for e in edits["changes"][uri]] == ['"yes"'] * 3
    # 'weekends' keeps its single quotes; the plain definition gets double ones
    edits = _at(client, "textDocument/rename", uri, 17, 12, newName="it's")["result"]
    assert sorted(e["newText"] for e in edits["changes"][uri]) == ['"it\'s"', "it''s"]


def test_rename_to_an_existing_name_fails(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    error = _at(client, "textDocument/rename", uri, 4, 18, newName="default")["error"]
    assert error["code"] == -32803
    assert "already a receiver called 'default'" in error["message"]
    assert _at(client, "textDocument/prepareRename", uri, 3, 20)["result"] is None


# ── Completion ────────────────────────────────────────────────────────

def _complete(client, uri, line, character):
    result = client.request("textDocument/completion", {
        "textDocument": {"uri": uri}, "position": {"line": line, "character": character},
    })["result"]
    return {item["label"]: item for item in result}


def test_complete_receiver_names(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    text = NAMES.replace("      receiver: db-pager\n", "      receiver: db\n", 1)
    client.change(uri, text, 2)
    items = _complete(client, uri, 4, 18)  # after "receiver: db"
    assert set(items) == {"default", "db-pager"}
    edit = items["db-pager"]["textEdit"]
    assert edit["range"] == {"start": {"line": 4, "character": 16},
                             "end": {"line": 4, "character": 18}}
    assert items["db-pager"]["detail"] == "receiver"


def test_complete_while_the_yaml_is_broken(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    # half-typed: the document doesn't parse, so names come from the last version that did
    broken = NAMES.replace("      receiver: db-pager\n", "      receiver: \n  - [\n", 1)
    client.change(uri, broken, 2)
    assert set(_complete(client, uri, 4, 16)) == {"default", "db-pager"}


def test_complete_time_intervals_in_flow_and_block_lists(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    assert set(_complete(client, uri, 5, 29)) == {"nights", "weekends"}  # [n|ights
    assert set(_complete(client, uri, 9, 12)) == {"nights", "weekends"}  # - n|ights


def test_complete_labels_and_values_in_matchers(lsp, tmp_path):
    (tmp_path / "rules").mkdir()
    _rule_file(tmp_path / "rules" / "node.yml", "NodeDown")
    (tmp_path / ".amlint.yml").write_text("rules: ['rules/*.yml']\n")
    client = lsp(root=tmp_path)
    uri = _uri(tmp_path / "alertmanager.yml")
    text = NAMES.replace('[team="web"]', '[team="web", te]', 1)
    client.open(uri, text)
    labels = _complete(client, uri, 6, 31)  # [team="web", te|
    assert {"team", "alertname"} <= set(labels)
    assert labels["alertname"]["detail"] == "label · from rules"
    values = _complete(client, uri, 3, 22)  # [team="d|b"]
    assert values["db"]["detail"] == "team · in the config" and "web" in values
    text = NAMES.replace('[team="db"]', '[team="db", alertname="N"]', 1)
    client.change(uri, text, 2)
    assert set(_complete(client, uri, 3, 40)) == {"NodeDown"}  # alertname="N|
    assert {"team", "alertname"} <= set(_complete(client, uri, 3, 37))  # alertname|=


def test_no_completion_outside_known_places(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, NAMES)
    assert _complete(client, uri, 1, 5) == {}   # in the key "receiver"
    other = _uri(tmp_path / "docker-compose.yml")
    client.open(other, "services:\n  web:\n    receiver: \n")
    assert _complete(client, other, 2, 14) == {}


# ── Test coverage above each route ────────────────────────────────────

def _lenses(client, uri):
    result = client.request("textDocument/codeLens", {"textDocument": {"uri": uri}})["result"]
    return {lens["range"]["start"]["line"]: lens["command"]["title"] for lens in result}


def test_code_lens_counts_the_tests_that_reach_each_route(lsp, tmp_path):
    (tmp_path / "routing-tests.yml").write_text(
        "- {labels: {team: db, severity: critical}, expect: [db-oncall]}\n"
        "- {labels: {team: db}, expect: [db-pager]}\n"
        "- {labels: {team: other}, expect: [default]}\n")
    (tmp_path / ".amlint.yml").write_text("tests:\n  alertmanager.yml: routing-tests.yml\n")
    client = lsp(root=tmp_path)
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, CONFIG)
    assert _lenses(client, uri) == {
        6: "2 of 3 tests reach this route",
        10: "1 of 3 tests reach this route",
        GHOST_LINE: "no test reaches this route",
    }
    # the tests file changes: the next request reads it again
    (tmp_path / "routing-tests.yml").write_text("- {labels: {team: web}, expect: [ghost]}\n")
    os.utime(tmp_path / "routing-tests.yml", ns=(1, 2 * 10 ** 18))
    assert _lenses(client, uri)[GHOST_LINE] == "1 of 1 tests reach this route"


def test_no_code_lens_without_tests_for_the_file(lsp, tmp_path):
    (tmp_path / ".amlint.yml").write_text("tests:\n  other.yml: missing.yml\n")
    client = lsp(root=tmp_path)
    uri = _uri(tmp_path / "alertmanager.yml")
    client.open(uri, CONFIG)
    assert _lenses(client, uri) == {}


# ── Quick fixes that change the config ────────────────────────────────

def _fix_actions(client, uri, diags):
    return client.request("textDocument/codeAction", {
        "textDocument": {"uri": uri},
        "range": diags[0]["range"],
        "context": {"diagnostics": diags},
    })["result"]


def _fix(client, uri, text, code):
    """Apply the preferred quick fix for `code` and return the new text."""
    diags = [d for d in client.open(uri, text) if d.get("code") == code]
    assert diags, code
    [preferred] = [a for a in _fix_actions(client, uri, diags) if a.get("isPreferred")]
    # the edits' positions are all in the original text: apply the last one first
    edits = sorted(preferred["edit"]["changes"][uri], reverse=True,
                   key=lambda e: (e["range"]["start"]["line"], e["range"]["start"]["character"]))
    for edit in edits:
        text = _apply(text, edit)
    return preferred["title"], text


def test_quick_fix_misspelled_receiver(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    text = CONFIG.replace("receiver: db-pager", "receiver: db-pagr", 1)
    title, fixed = _fix(client, uri, text, "undefined-receiver")
    assert title == "Change 'db-pagr' to 'db-pager'"
    assert fixed == CONFIG


def test_quick_fix_misspelled_time_interval(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    text = NAMES.replace("[nights, 'weekends']", "[nights, 'wekends']", 1)
    title, fixed = _fix(client, uri, text, "undefined-time-interval")
    assert title == "Change 'wekends' to 'weekends'"
    assert fixed == NAMES


def test_quick_fix_removes_a_useless_continue(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    text = CONFIG.replace("      receiver: ghost\n",
                          "      receiver: ghost\n      continue: true\n")
    title, fixed = _fix(client, uri, text, "useless-continue")
    assert title.startswith("Remove continue: true")
    assert fixed == CONFIG


def test_no_continue_fix_when_it_starts_the_route(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    text = CONFIG.replace('    - matchers: [team="web"]\n      receiver: ghost\n',
                          '    - continue: true\n      matchers: [team="web"]\n'
                          '      receiver: ghost\n')
    diags = [d for d in client.open(uri, text) if d.get("code") == "useless-continue"]
    titles = [a["title"] for a in _fix_actions(client, uri, diags)]
    assert titles and not any(t.startswith("Remove") for t in titles)


def test_quick_fix_rewrites_deprecated_match(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    text = CONFIG.replace('    - matchers: [team="db"]\n',
                          '    - match:\n        team: db   # the db team\n')
    title, fixed = _fix(client, uri, text, "deprecated-match")
    assert title == "Rewrite as matchers:"
    assert fixed == CONFIG.replace('    - matchers: [team="db"]\n',
                                   '    - matchers:\n        - team="db"  # the db team\n')


def test_quick_fix_rewrites_an_inhibit_rule_and_the_interval_list(lsp, tmp_path):
    client = lsp()
    uri = _uri(tmp_path / "alertmanager.yml")
    text = CONFIG + (
        "inhibit_rules:\n"
        "  - source_match: {severity: critical}\n"
        "    target_matchers: [severity=\"warning\"]\n"
        "    equal: [team]\n"
        "mute_time_intervals:\n"
        "  - name: nights\n"
    )
    title, fixed = _fix(client, uri, text, "deprecated-match")
    assert title == "Rewrite as source_matchers:"
    assert '  - source_matchers: [severity="critical"]\n' in fixed
    title, fixed = _fix(client, uri, fixed, "deprecated-mute-time-intervals")
    assert title == "Rename to time_intervals:"
    assert fixed.endswith("time_intervals:\n  - name: nights\n")


# ── Template files ────────────────────────────────────────────────────

TEMPLATE_CONFIG = """\
route:
  receiver: slack
receivers:
  - name: slack
    slack_configs:
      - api_url_file: /etc/alertmanager/slack-url
        channel: '#alerts'
        title: '{{ template "slack.myorg.title" . }}'
        text: '{{ template "slack.myorg.text" . }}'
templates:
  - templates/*.tmpl
"""
TEMPLATES_LINE = 10  # 0-based line of `  - templates/*.tmpl`
TITLE = '{{ define "slack.myorg.title" }}{{ .Status | toUpper }}{{ end }}\n'


def _template_project(tmp_path, template: str, config: str = TEMPLATE_CONFIG):
    """alertmanager.yml and templates/slack.tmpl on disk; their URIs."""
    (tmp_path / "templates").mkdir()
    (tmp_path / "alertmanager.yml").write_text(config)
    (tmp_path / "templates" / "slack.tmpl").write_text(template)
    return _uri(tmp_path / "alertmanager.yml"), _uri(tmp_path / "templates" / "slack.tmpl")


def _spot(text: str, line: int, token: str) -> dict:
    """The LSP range of `token` on a line (0-based) of `text`."""
    start = text.splitlines()[line].index(token)
    return {"start": {"line": line, "character": start},
            "end": {"line": line, "character": start + len(token)}}


def test_template_syntax_error_in_the_file(lsp, tmp_path):
    template = TITLE + '{{ define "slack.myorg.text" }}\n  {{ .Status | toUpperCase }}\n{{ end }}\n'
    config_uri, uri = _template_project(tmp_path, template)
    client = lsp(root=tmp_path, related=True)
    [diag] = client.open(uri, template)
    assert diag["code"] == "bad-template-file"
    assert diag["range"] == _spot(template, 2, "toUpperCase")
    assert diag["severity"] == 1 and diag["source"] == "amlint"
    assert diag["message"] == (
        'Template file templates/slack.tmpl, line 3: function "toUpperCase" not defined. '
        "Alertmanager refuses to load this config.")
    assert diag["codeDescription"]["href"].endswith("#bad-template-file")
    [related] = diag["relatedInformation"]
    assert related["location"]["uri"] == config_uri
    assert related["location"]["range"]["start"]["line"] == TEMPLATES_LINE

    # the config still has it on its templates: line, with the same message and link
    config = _by_code(client.open(config_uri, TEMPLATE_CONFIG))["bad-template-file"]
    assert config["range"]["start"]["line"] == TEMPLATES_LINE
    assert (config["message"], config["codeDescription"]) == \
        (diag["message"], diag["codeDescription"])
    # no quick fix writes an `# amlint:` comment into the template
    assert _actions(client, uri, diag) == []


def test_undefined_template_called_from_a_template_file(lsp, tmp_path):
    template = (TITLE + '{{ define "slack.myorg.text" }}\n'
                '{{ range .Alerts }}{{ template "slack.myorg.rows" . }}{{ end }}\n'
                '{{ end }}\n'
                '{{ define "slack.myorg.row" }}{{ .Labels.alertname }}{{ end }}\n')
    _, uri = _template_project(tmp_path, template)
    [diag] = lsp().open(uri, template)  # no workspace folder: the config is one level up
    assert diag["code"] == "undefined-template"
    assert diag["range"] == _spot(template, 2, '"slack.myorg.rows"')
    assert diag["message"].startswith(
        'Template file templates/slack.tmpl, line 3, calls template "slack.myorg.rows", '
        'which no template file defines (did you mean "slack.myorg.row"?).')
    assert "relatedInformation" not in diag  # the client didn't ask for it


def test_unknown_field_in_a_define_a_config_field_calls(lsp, tmp_path):
    template = (TITLE + '{{ define "slack.myorg.text" }}\n'
                '{{ .Status }}: {{ .Labels.severity }}\n'
                '{{ end }}\n')
    config_uri, uri = _template_project(tmp_path, template)
    client = lsp(root=tmp_path)
    [diag] = client.open(uri, template)
    assert diag["code"] == "template-unknown-field"
    assert diag["range"] == _spot(template, 2, ".Labels")
    assert diag["message"].startswith(
        'Template file templates/slack.tmpl, line 3, in "slack.myorg.text": .Labels on the '
        "notification data, which has no field Labels.")

    # the type of the data comes from the config: called on one alert, .Labels is fine
    client.open(config_uri, TEMPLATE_CONFIG)
    assert client.diagnostics(uri, 1) != []  # opening the config lints the template again
    per_alert = TEMPLATE_CONFIG.replace(
        "text: '{{ template \"slack.myorg.text\" . }}'",
        "text: '{{ range .Alerts }}{{ template \"slack.myorg.text\" . }}{{ end }}'")
    client.change(config_uri, per_alert, 2)
    assert client.diagnostics(uri, 1) == []


def test_template_file_reads_the_open_buffers(lsp, tmp_path):
    template = TITLE + '{{ define "slack.myorg.text" }}{{ .Status }}{{ end }}\n'
    config_uri, uri = _template_project(tmp_path, template)  # clean on disk
    client = lsp(root=tmp_path)
    assert "bad-template-file" not in _by_code(client.open(config_uri, TEMPLATE_CONFIG))
    broken = template.replace("{{ .Status }}", "{{ .Status | nope }}")
    assert [d["code"] for d in client.open(uri, broken)] == ["bad-template-file"]
    assert "bad-template-file" in _by_code(client.diagnostics(config_uri, 1))
    assert client.change(uri, template, 2) == []
    assert "bad-template-file" not in _by_code(client.diagnostics(config_uri, 1))
    client.change(uri, broken, 3)
    assert "bad-template-file" in _by_code(client.diagnostics(config_uri, 1))
    client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
    assert client.diagnostics(uri) == []
    assert "bad-template-file" not in _by_code(client.diagnostics(config_uri, 1))  # disk again


def test_template_file_no_config_loads(lsp, tmp_path):
    template = ('{{ define "x" }}{{ template "nowhere" . }}{{ .CommonLabels.team }}{{ .Foo }}'
                '{{ end }}\n{{ if }}\n')
    path = tmp_path / "orphan.tmpl"
    path.write_text(template)
    (tmp_path / "other.yml").write_text("services:\n  web:\n    image: nginx\n")
    client = lsp(root=tmp_path)
    [diag] = client.open(_uri(path), template)
    assert diag["code"] == "bad-template-file"
    assert diag["range"] == _spot(template, 1, "}")
    assert diag["message"] == ("Template file orphan.tmpl, line 2: missing value for if. "
                               "Alertmanager refuses to load a config that loads this file.")
    # undefined templates and fields need a config: nothing to say without one
    assert client.change(_uri(path), template.replace("{{ if }}", ""), 2) == []


@pytest.mark.parametrize("name, template", [
    ("dot_gitconfig.tmpl", '[user]\n  email = {{ .email | quote }}\n'
                           '{{ if eq .chezmoi.os "darwin" }}{{ include "mac" }}{{ end }}\n'),
    ("alertmanager.yml.tmpl", 'route:\n  receiver: slack\nreceivers:\n  - name: slack\n'
                              '    slack_configs:\n      - api_url: {{ getenv "SLACK_URL" }}\n'),
    ("page.tmpl", '<h1>{{ .Title }}</h1>\n{{ markdown .Body }}\n'),
], ids=["chezmoi", "gomplate-config", "go-program"])
def test_silent_on_other_template_files(lsp, tmp_path, name, template):
    """No config loads them and they don't use Alertmanager's data: not amlint's business,
    though their functions aren't Alertmanager's."""
    (tmp_path / name).write_text(template)
    assert lsp(root=tmp_path).open(_uri(tmp_path / name), template) == []


def test_template_file_updates_when_a_template_it_calls_changes(lsp, tmp_path):
    text = '{{ define "slack.myorg.text" }}{{ template "slack.myorg.row" . }}{{ end }}\n'
    row = '{{ define "slack.myorg.row" }}{{ .Status }}{{ end }}\n'
    _, uri = _template_project(tmp_path, TITLE + text)
    row_path = tmp_path / "templates" / "row.tmpl"
    row_path.write_text(row)
    client = lsp(root=tmp_path)
    assert client.open(uri, TITLE + text) == []
    assert client.open(_uri(row_path), row) == []
    client.change(_uri(row_path), row.replace("slack.myorg.row", "slack.myorg.rows"), 2)
    [diag] = client.diagnostics(uri, 1)  # linted again with the other file's buffer
    assert diag["code"] == "undefined-template"
    assert diag["range"] == _spot(TITLE + text, 1, '"slack.myorg.row"')


def test_template_file_follows_the_config_buffer(lsp, tmp_path):
    template = TITLE + '{{ define "slack.myorg.text" }}{{ template "nope" . }}{{ end }}\n'
    config_uri, uri = _template_project(tmp_path, template)
    client = lsp(root=tmp_path)
    assert [d["code"] for d in client.open(uri, template)] == ["undefined-template"]
    client.open(config_uri, TEMPLATE_CONFIG)
    client.diagnostics(uri, 1)
    # without templates: in the editor, no config loads the file, though the saved one does
    client.change(config_uri, TEMPLATE_CONFIG.replace("templates:\n  - templates/*.tmpl\n", ""), 2)
    assert client.diagnostics(uri, 1) == []


def test_two_configs_that_load_a_template_file_give_one_finding(lsp, tmp_path):
    template = TITLE + '{{ define "slack.myorg.text" }}{{ template "nope" . }}{{ end }}\n'
    config_uri, uri = _template_project(tmp_path, template)
    (tmp_path / "staging").mkdir()
    staging = tmp_path / "staging" / "alertmanager.yml"
    staging.write_text(TEMPLATE_CONFIG.replace("- templates/", "- ../templates/"))
    [diag] = lsp(root=tmp_path, related=True).open(uri, template)
    assert diag["code"] == "undefined-template"
    assert [r["location"]["uri"] for r in diag["relatedInformation"]] == \
        [config_uri, _uri(staging)]


def test_template_file_with_the_config_in_an_outer_workspace_folder(lsp, tmp_path):
    template = TITLE + '{{ define "slack.myorg.text" }}{{ template "nope" . }}{{ end }}\n'
    _, uri = _template_project(tmp_path, template)
    client = lsp(folders=[tmp_path, tmp_path / "templates"])
    assert [d["code"] for d in client.open(uri, template)] == ["undefined-template"]


def test_template_file_survives_yaml_amlint_cannot_read(lsp, tmp_path):
    template = TITLE + '{{ define "slack.myorg.text" }}{{ if }}{{ end }}\n'
    _, uri = _template_project(tmp_path, template)
    deep = "templates: []\nroute: " + "[" * 5000 + "]" * 5000 + "\n"  # RecursionError
    (tmp_path / "deep.yml").write_text(deep)
    assert [d["code"] for d in lsp(root=tmp_path).open(uri, template)] == ["bad-template-file"]
