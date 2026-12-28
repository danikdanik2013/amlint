"""`amlint preview`: the Slack messages Alertmanager sends for some alerts.

The alerts are routed and grouped by the simulation, and each slack_configs entry of the
receivers they reach is rendered as Alertmanager's notifier does it (notify/slack/slack.go):
the same fields in the same order, with its defaults. A template that fails leaves its field cut
off there and every field after it empty, and Alertmanager sends that message.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from . import gotime
from .gorender import CannotRun, GoError, Library, Text, UndefinedTemplate
from .gotime import Time, parse_rfc3339
from .govalues import KV, Alert, Alerts, Data
from .linter import _receivers, _scalar
from .routing import GROUP_BY_ALL, Router
from .target import current
from .templates import Source, alertmanager

EXTERNAL_URL = "http://localhost:9093"
_GENERATOR_URL = "http://localhost:9090/graph"
_TITLE_LIMIT = 1024

# Config.DefaultSlackConfig
_DEFAULTS = {name: f'{{{{ template "slack.default.{name.replace("_", "")}" . }}}}' for name in (
    "color", "username", "title", "title_link", "icon_emoji", "icon_url", "pretext", "text",
    "fallback", "callback_id", "footer")}


class PreviewError(ValueError):
    """Why there is nothing to show."""


class Firing(NamedTuple):
    """An alert to show the messages of."""
    labels: Dict[str, str]
    annotations: Dict[str, str] = {}
    starts_at: Optional[Time] = None  # 5 minutes ago
    ends_at: Optional[Time] = None    # it still fires
    generator_url: str = _GENERATOR_URL


@dataclass
class Empty:
    """What the templates of a message looked up in vain."""
    group_labels: Set[str] = field(default_factory=set)
    common_labels: Set[str] = field(default_factory=set)
    common_annotations: Set[str] = field(default_factory=set)
    labels: Set[str] = field(default_factory=set)
    annotations: Set[str] = field(default_factory=set)


@dataclass
class Message:
    """What one slack_configs entry sends for a group of alerts."""
    receiver: str
    index: int
    routes: List[str]              # the path of the route from the root
    group_labels: Dict[str, str]
    alerts: List[Firing]
    payload: Optional[dict] = None  # None: it sends nothing, as all alerts are resolved
    failed: Optional[Tuple[str, str]] = None  # (field, why): it and the ones after are cut
    cannot: Dict[str, str] = field(default_factory=dict)  # field -> what amlint can't run
    truncated: bool = False
    empty: Empty = field(default_factory=Empty)
    notes: List[str] = field(default_factory=list)

    @property
    def where(self) -> str:
        return f"receivers[{self.receiver}].slack_configs[{self.index}]"


@dataclass
class Preview:
    messages: List[Message]
    # the other notifications of the same alerts: (receiver, "email_configs[0]")
    others: List[Tuple[str, str]]


# ── Alerts ─────────────────────────────────────────────────────────────

def read_alerts(text: str) -> List[Firing]:
    """The alerts in a file: what Alertmanager's API or `amtool alert query -o json` prints, or
    the body of a webhook notification. PreviewError if it is anything else."""
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise PreviewError(f"not JSON: {e}") from None
    if isinstance(doc, dict) and "labels" not in doc:
        doc = doc.get("alerts", doc.get("data"))
    entries = [doc] if isinstance(doc, dict) else doc
    if not isinstance(entries, list) or not all(isinstance(a, dict) for a in entries):
        raise PreviewError("no list of alerts in it, such as Alertmanager's /api/v2/alerts gives")
    out = []
    for i, entry in enumerate(entries):
        try:
            labels, annotations = _strings(entry.get("labels")), _strings(entry.get("annotations"))
            if not labels:
                raise ValueError("it has no labels")
            starts, ends = (parse_rfc3339(entry[key]) if entry.get(key) else None
                            for key in ("startsAt", "endsAt"))
        except (TypeError, ValueError, AttributeError) as e:
            raise PreviewError(f"alert {i + 1}: {e}") from None
        now = _now()
        # the API gives an alert that fires an end in the future, a webhook the zero time
        if entry.get("status") == "firing" or ends and (
                ends.is_zero() or ends.unix_nanos() > now.unix_nanos()):
            ends = None
        elif entry.get("status") == "resolved" and ends is None:
            ends = now
        out.append(Firing(labels, annotations, starts, ends,
                          str(entry.get("generatorURL") or "")))
    return out


def _strings(value) -> Dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise ValueError("its labels and annotations must be a map of strings")
    return dict(value)


def _now() -> Time:
    import time
    return Time(int(time.time()))


def fingerprint(labels: Dict[str, str]) -> str:
    """model.LabelSet.Fingerprint: FNV-1a of the sorted labels."""
    value = 14695981039346656037
    for name in sorted(labels):
        for byte in name.encode() + b"\xff" + labels[name].encode() + b"\xff":
            value = (value ^ byte) * 1099511628211 % 2 ** 64
    return f"{value:016x}"


def _order(alert: Firing) -> tuple:
    """AlertSlice.Less: by job, by instance (an alert without the label is last), then by how
    many labels there are and what they are."""
    labels = alert.labels
    return (*((name not in labels, labels.get(name, "")) for name in ("job", "instance")),
            len(labels), sorted(labels.items()))


def _shared(sets: List[Dict[str, str]]) -> Dict[str, str]:
    return {k: v for k, v in sets[0].items() if all(s.get(k) == v for s in sets[1:])}


def _data(receiver: str, group: Dict[str, str], alerts: List[Firing], external_url: str,
          now: Time, empty: Empty) -> Data:
    """Template.Data."""
    def kv(values: Dict[str, str], missed: Set[str]) -> KV:
        out = KV(values)
        out.missed = missed
        return out

    shown = Alerts(Alert(
        "firing" if a.ends_at is None else "resolved",
        kv(a.labels, empty.labels), kv(a.annotations, empty.annotations),
        a.starts_at or now.add(-5 * gotime.MINUTE), a.ends_at or Time(gotime.ZERO_TIME),
        a.generator_url, fingerprint(a.labels)) for a in alerts)
    firing = any(a.ends_at is None for a in alerts)
    return Data(re.sub(r"([\\.+*?()|\[\]{}^$])", r"\\\1", receiver),
                "firing" if firing else "resolved", shown,
                "first notification" if firing else "all alerts resolved",
                kv(group, empty.group_labels),
                kv(_shared([a.labels for a in alerts]), empty.common_labels),
                kv(_shared([a.annotations for a in alerts]), empty.common_annotations),
                KV(), external_url)


# ── The message ────────────────────────────────────────────────────────

_BROKEN_BYTE = re.compile("[\udc80-\udcff]")  # one that isn't UTF-8, see govalues.from_bytes


class _Fields:
    """notify.TmplText: after a field that fails, every other one is empty."""

    def __init__(self, library: "Templates", data: Data, now: Time, message: Message) -> None:
        self.library, self.data, self.now, self.message = library, data, now, message

    def __call__(self, name: str, text: str) -> str:
        if self.message.failed:
            return ""
        try:
            result = self.library.render(text, self.data, self.now)
        except CannotRun as e:
            self.message.cannot[name] = str(e)
            return ""
        if result.error:
            self.message.failed = name, str(result.error)
        return _BROKEN_BYTE.sub("\ufffd", result.text)  # as the JSON for Slack has it


def _slack(entry: dict, text: _Fields) -> dict:
    """The request the notifier posts for a slack_configs entry, without the empty fields it
    leaves out."""
    def value(key: str, name: Optional[str] = None) -> str:
        return text(name or key, _scalar(entry.get(key, _DEFAULTS.get(key))))

    title = value("title")
    if len(title) > _TITLE_LIMIT:
        title, text.message.truncated = title[:_TITLE_LIMIT - 1] + "…", True
    message: Dict[str, object] = {"title": title}
    for key in ("title_link", "pretext", "text", "fallback", "callback_id", "image_url",
                "thumb_url", "footer", "color"):
        message[key] = value(key)
    for i, item in enumerate(_items(entry, "fields")):
        short = item.get("short")
        message.setdefault("fields", []).append({
            **_nonempty({key: text(f"fields[{i}].{key}", _scalar(item.get(key)))
                         for key in ("title", "value")}),
            "short": entry.get("short_fields") is True if short is None else short is True})
    for i, item in enumerate(_items(entry, "actions")):
        message.setdefault("actions", []).append(_action(item, f"actions[{i}]", text))
    marked = entry.get("mrkdwn_in")
    message["mrkdwn_in"] = [_scalar(m) for m in marked] if marked and isinstance(
        marked, list) else ["fallback", "pretext", "text"]

    old = current().lacks(35)
    channel = value("channel") if old else ""
    request: Dict[str, object] = {key: value(key) for key in ("username", "icon_emoji", "icon_url")}
    request["link_names"] = entry.get("link_names") is True
    request["text"] = value("message_text")  # which is in `text` of the request
    request["channel"] = channel if old else value("channel")
    return {**_nonempty(request), "attachments": [
        {key: item for key, item in message.items()
         if item or key in ("text", "fallback", "callback_id", "footer")}]}


def _action(item: dict, name: str, text: _Fields) -> dict:
    keys = ["type", "text", "url", "style"] + ([] if item.get("url") else ["name", "value"])
    out = _nonempty({key: text(f"{name}.{key}", _scalar(item.get(key))) for key in keys})
    confirm = item.get("confirm")
    if isinstance(confirm, dict) and not item.get("url"):
        out["confirm"] = _nonempty({
            key: text(f"{name}.confirm.{key}", _scalar(confirm.get(key)))
            for key in ("title", "text", "ok_text", "dismiss_text")})
    return out


def _items(entry: dict, key: str) -> List[dict]:
    items = entry.get(key)
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _nonempty(values: dict) -> dict:
    return {key: value for key, value in values.items() if value}


class Templates:
    """The templates of a config. PreviewError if Alertmanager can't load them."""

    def __init__(self, sources: Optional[List[Source]], unread: Iterable[str] = ()) -> None:
        self.library = Library(alertmanager().funcs)
        # the `templates:` entries amlint can't read, when it can't read all of them
        self.unread = None if sources is not None else ", ".join(map(str, unread))
        for source in sources or ():
            try:
                self.library.add(Text(source.name, source.text), source.file)
            except GoError as e:
                raise PreviewError(f"Alertmanager refuses to load this config, because of its "
                                   f"template file {e}") from None

    def render(self, text: str, data: Data, now: Time, route_label=None):
        """CannotRun if amlint can't, or doesn't have the template it calls."""
        if route_label is None:
            def route_label(name: str) -> str:
                return data.route_labels.get(name, "")
        result = self.library.run(Text("", text), data, now, route_label)
        if isinstance(result.error, UndefinedTemplate) and self.unread is not None:
            raise CannotRun(f'template "{result.error.name}", which no file that amlint read '
                            f"defines" + (f" ({self.unread})" if self.unread else ""))
        return result

    def route_labels(self, raw: Dict[str, str], data: Data, now: Time) -> Dict[str, str]:
        """The labels of a route, which can be templates that use each other. One that fails is
        left out."""
        data.route_labels, reason, data.reason = KV(raw), data.reason, "unknown"
        busy: List[str] = []

        def resolve(name: str) -> str:
            if name not in raw:
                return ""
            if name in busy:
                raise GoError("route label cycle detected: " + " -> ".join(busy + [name]))
            busy.append(name)
            try:
                result = self.render(raw[name], data, now, resolve)
            finally:
                busy.pop()
            if result.error:
                raise result.error
            return result.text

        out = {}
        for name in raw:
            try:
                out[name] = resolve(name)
            except (CannotRun, GoError):
                pass
        data.reason = reason
        return out


def _node(cfg: dict, path: str) -> dict:
    node = cfg["route"]
    for index in re.findall(r"\.routes\[(\d+)\]", path):
        node = node["routes"][int(index)]
    return node


def _route_labels(cfg: dict, paths: Iterable[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not current().lacks(34):
        for path in paths:
            labels = _node(cfg, path).get("labels")
            out.update((str(k), _scalar(v)) for k, v in (
                labels.items() if isinstance(labels, dict) else ()))
    return out


def _group_labels(match, labels: Dict[str, str]) -> Dict[str, str]:
    by = match.opts.group_by
    return {k: v for k, v in labels.items() if by == (GROUP_BY_ALL,) or k in by}


def _groups(router: Router, alerts: List[Firing], receiver: Optional[str]):
    """(route, group labels, alerts) of each notification, in the order of the routes."""
    groups: Dict[tuple, tuple] = {}
    for alert in alerts:
        for match in router.match(alert.labels):
            if not match.receiver or receiver not in (None, match.receiver):
                continue
            labels = _group_labels(match, alert.labels)
            key = match.path, tuple(sorted(labels.items()))
            groups.setdefault(key, (match, labels, []))[2].append(alert)
    return groups.values()


def message(cfg: dict, entry: dict, receiver: str, index: int, routes: Iterable[str],
            group: Dict[str, str], alerts: List[Firing], templates: Templates,
            external_url: str = EXTERNAL_URL, now: Optional[Time] = None) -> Message:
    """What a slack_configs entry sends for a group of alerts."""
    routes, now = list(routes), now or _now()
    alerts = sorted(alerts, key=_order)
    out = Message(receiver, index, routes, group, alerts)
    if entry.get("send_resolved") is not True:
        out.alerts = [a for a in alerts if a.ends_at is None]
        if not out.alerts:
            out.alerts = alerts
            return out
    empty = out.empty
    data = _data(receiver, group, out.alerts, external_url.rstrip("/"), now, empty)
    raw = _route_labels(cfg, routes)
    if raw:
        data.route_labels = KV(templates.route_labels(raw, data, now))
    for seen in vars(empty).values():
        seen.clear()
    out.payload = _slack(entry, _Fields(templates, data, now, out))
    out.notes = _notes(out)
    return out


def sample(cfg: dict, entry: dict, receiver: str, index: int, match, labels: Dict[str, str],
           templates: Templates) -> Message:
    """What a slack_configs entry sends for one alert with the labels, which `match` routes to
    it (None: no route does). `\u2039name\u203a` stands for a label or annotation that the templates
    use and the alert doesn't have."""
    now = _now()
    more: Dict[str, str] = {}
    annotations: Dict[str, str] = {}
    while True:
        alert = Firing({**more, **labels}, dict(annotations))
        out = message(cfg, entry, receiver, index, match.path if match else (),
                      _group_labels(match, alert.labels) if match else {}, [alert], templates,
                      now=now)
        new = (out.empty.labels | out.empty.common_labels) - set(alert.labels)
        missing = missing_annotations(out)
        if not new | missing or len(more) + len(annotations) > 100:
            return out
        # with these a template can take another way, and look for others there
        more.update((name, f"\u2039{name}\u203a") for name in new)
        annotations.update((name, f"\u2039{name}\u203a") for name in missing)


def preview(cfg: dict, router: Router, alerts: List[Firing], templates: Templates,
            receiver: Optional[str] = None, external_url: str = EXTERNAL_URL) -> Preview:
    """The Slack messages for the alerts, of one receiver or of all."""
    now = _now()
    receivers: Dict[str, dict] = {}
    for r in _receivers(cfg):
        receivers.setdefault(_scalar(r.get("name")), r)
    out = Preview([], [])
    for match, labels, group in _groups(router, alerts, receiver):
        for key, entries in receivers.get(match.receiver, {}).items():
            if not str(key).endswith("_configs"):
                continue
            for i, entry in enumerate(entries if isinstance(entries, list) else ()):
                if not isinstance(entry, dict):
                    continue
                if key == "slack_configs":
                    out.messages.append(message(cfg, entry, match.receiver, i, match.path, labels,
                                                group, templates, external_url, now))
                elif (match.receiver, f"{key}[{i}]") not in out.others:
                    out.others.append((match.receiver, f"{key}[{i}]"))
    return out


# ── What is worth a second look ────────────────────────────────────────

def _notes(msg: Message) -> List[str]:
    """Why some of the message is empty, and what Slack doesn't format."""
    empty = msg.empty

    def names(found: Iterable[str]) -> str:
        return ", ".join(sorted(found))

    notes = []
    labels = {name for a in msg.alerts for name in a.labels}
    annotations = {name for a in msg.alerts for name in a.annotations}
    missing = missing_annotations(msg)
    whose = "the alert doesn't have" if len(msg.alerts) == 1 else "no alert here has"
    if missing:
        notes.append(f"annotations {whose} are empty: {names(missing)}")
    missing = (empty.labels | empty.common_labels | empty.group_labels) - labels
    if missing:
        notes.append(f"labels {whose} are empty: {names(missing)}")
    ungrouped = empty.group_labels & labels
    if ungrouped:
        notes.append(f"empty in .GroupLabels, as the route doesn't group by it: "
                     f"{names(ungrouped)}")
    differ = [f".CommonLabels.{n}" for n in empty.common_labels & labels] + [
        f".CommonAnnotations.{n}" for n in empty.common_annotations & annotations]
    if differ:
        notes.append(f"empty, as it isn't the same in all {len(msg.alerts)} alerts: "
                     f"{names(differ)}")
    if msg.truncated:
        notes.append(f"Alertmanager cuts the title at {_TITLE_LIMIT} characters")
    attachment = msg.payload["attachments"][0]
    texts = [msg.payload.get("text", ""), attachment.get("pretext", ""), attachment["text"],
             *(f.get("value", "") for f in attachment.get("fields", ()))]
    if any(_BOLD_MARKDOWN.search(t) for t in texts):
        notes.append("**bold** is Markdown, which Slack shows as it is: it wants *bold*")
    if any(_LINK_MARKDOWN.search(t) for t in texts):
        notes.append("[text](url) is Markdown, which Slack shows as it is: it wants <url|text>")
    return notes


_BOLD_MARKDOWN = re.compile(r"(?<![*\w])\*\*(?=[^\s*])[^*\n]*[^\s*]\*\*(?![*\w])")
_LINK_MARKDOWN = re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]*\)")


def missing_annotations(msg: Message) -> Set[str]:
    """The annotations the templates look for and no alert has."""
    return (msg.empty.annotations | msg.empty.common_annotations) - {
        name for a in msg.alerts for name in a.annotations}


# ── Slack's formatting ─────────────────────────────────────────────────

_COLORS = {"good": "#2eb886", "warning": "#daa038", "danger": "#a30200"}


def bar_color(color: str) -> str:
    """The color of the bar next to the message, as #rrggbb; gray if Slack doesn't know it."""
    return _COLORS.get(color, color if re.fullmatch("#[0-9a-fA-F]{6}", color) else "#aaaaaa")


class Span(NamedTuple):
    """A piece of text as Slack shows it: `style` has bold, italic, strike, code or pre."""
    text: str
    style: Tuple[str, ...] = ()
    url: str = ""


_MARKS = {"*": "bold", "_": "italic", "~": "strike"}
_TOKEN = re.compile(r"```(?P<pre>.+?)```|`(?P<code>[^`\n]+)`|<(?P<link>[^<>\n]+)>|"
                    r"(?P<bare>https?://[^\s<>|]+)|(?P<mark>[*_~])", re.DOTALL)


def _unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def spans(text: str, formatted: bool = True) -> List[Span]:
    """The text as Slack shows it. Links work everywhere, the other marks only where `formatted`
    is set (the fields in mrkdwn_in)."""
    out: List[Span] = []

    def add(piece: str, style: Tuple[str, ...], url: str = "") -> None:
        if piece:
            out.append(Span(_unescape(piece), style, url))

    def walk(part: str, style: Tuple[str, ...]) -> None:
        at = search = 0
        while True:
            hit = _TOKEN.search(part, search)
            if hit is None:
                break
            search = hit.end()
            if hit["link"] is not None or hit["bare"] is not None:
                add(part[at:hit.start()], style)
                if hit["bare"]:
                    add(hit["bare"], style, _unescape(hit["bare"]))
                else:
                    add(*_link(hit["link"], style))
            elif not formatted:
                continue
            elif hit["mark"]:
                end = _closing(part, hit.start())
                if end is None or _MARKS[hit["mark"]] in style:
                    continue
                add(part[at:hit.start()], style)
                walk(part[hit.end():end], style + (_MARKS[hit["mark"]],))
                search = end + 1
            else:
                add(part[at:hit.start()], style)
                kind = "pre" if hit["pre"] is not None else "code"
                add((hit["pre"] or hit["code"]).strip("\n"), style + (kind,))
            at = search
        add(part[at:], style)

    walk(text, ())
    return out


def _link(body: str, style: Tuple[str, ...]) -> Tuple[str, Tuple[str, ...], str]:
    target, _, label = body.partition("|")
    if not target:
        return f"<{body}>", style, ""
    if target[:1] in "@#!":  # a person, a channel, or @here
        kind = target[:1]
        if kind == "!":
            name = target[1:].split("^")[0]
            return label or f"@{name}", style + ("mention",), ""
        return label if label[:1] == kind else kind + (label or target[1:]), \
            style + ("mention",), ""
    return label or target, style, _unescape(target)


def _closing(text: str, start: int) -> Optional[int]:
    """Where the *, _ or ~ at `start` ends, if it begins formatted text."""
    mark = text[start]
    if start and (text[start - 1].isalnum() or text[start - 1] == mark):
        return None
    after = text[start + 1:start + 2]
    if not after or after.isspace() or after == mark:
        return None
    end = text.find(mark, start + 1)
    while end > 0 and "\n" not in text[start:end]:
        following = text[end + 1:end + 2]
        if not text[end - 1].isspace() and not following.isalnum() and following != mark:
            return end
        end = text.find(mark, end + 1)
    return None
