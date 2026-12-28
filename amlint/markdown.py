"""
Markdown report for `amlint diff --format markdown`, sized for a pull-request comment. The one of
`amlint replay` is in replay_markdown.py.

Everything that comes from a config (label values, receiver names, messages quoting them) is
escaped, so it renders as the literal text: no Markdown, no HTML, no @mentions.
"""

import re
from typing import List, Optional

from .linter import ERROR, INFO, WARN

MAX_ROWS = 50  # per table, so a large config can't produce a giant comment

_LEVEL = {ERROR: "✖ error", WARN: "⚠ warning", INFO: "ℹ info"}
_SPECIAL = re.compile(r"([\\`*_\[\]<>|~&])")
_NEWLINES = re.compile(r"[\r\n]+")


def code(value) -> str:
    """`value` as an inline code span that is safe inside a table cell."""
    text = _NEWLINES.sub(" ", str(value))
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    if text.startswith(("`", " ")) or text.endswith(("`", " ")):
        text = f" {text} "  # CommonMark strips one space from each side
    return fence + text.replace("|", "\\|") + fence


def text(value) -> str:
    """`value` as plain Markdown text that renders literally."""
    escaped = _SPECIAL.sub(r"\\\1", _NEWLINES.sub(" ", str(value)))
    return escaped.replace("@", "@&#8203;")  # a zero-width space stops @mentions


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def some(names: List[str], quote=str, limit: int = 5) -> str:
    """Names for one line of a report, without the ones that don't fit."""
    left = len(names) - limit
    return quote(", ".join(names[:limit])) + (f" and {left} more" if left > 0 else "")


def position(path: str, line: int, col: int) -> str:
    """A position in a config, for editors to open. The one of a running Alertmanager, which
    `path` is the address of, has no file, but its Status page shows the lines."""
    return f"{path}, line {line}" if is_url(path) else f"{path}:{line}:{col}"


def is_url(path: str) -> bool:
    return path.lower().startswith(("http://", "https://"))


def _labels(labels: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in labels.items()) if labels else "(no labels)"


def _table(header: List[str], rows: List[List[str]], more: str) -> List[str]:
    out = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    out += ["| " + " | ".join(row) + " |" for row in rows[:MAX_ROWS]]
    if len(rows) > MAX_ROWS:
        out += ["", f"…and {len(rows) - MAX_ROWS} more {more}"]
    return out + [""]


def _routing_rows(rdiff):
    receivers, settings = [], []
    for c in rdiff.changes:
        labels = code(_labels(c.labels))
        if c.similar:
            labels += f" (+{c.similar} similar)"
        for d in c.differences():
            if d["setting"] == "receivers":
                receivers.append([labels, code(d["old"]), code(d["new"])])
            else:
                receiver = "—" if d["subject"] == "routes" else code(d["subject"])
                settings.append([labels, receiver, code(d["setting"]),
                                 code(d["old"]), code(d["new"])])
    return receivers, settings


def _inhibition_rows(old: str, new: str, inhibition) -> List[List[str]]:
    rows = []
    for c in inhibition:
        source = f"{code(', '.join(c.source)) if c.source else 'any other alert'} fires"
        if c.equal:
            source += f" with the same {code(', '.join(c.equal))}"
        rows.append([
            code(", ".join(c.target)) if c.target else "every alert",
            f"in {'more' if c.more else 'fewer'} cases", source,
            some(c.receivers, code) if c.receivers else "—",
            f"{code(c.rule)} ({code(position(new if c.more else old, c.line, c.col))})"])
    return rows


def _finding_rows(path: str, findings) -> List[List[str]]:
    rows = []
    for f in findings:
        location = code(position(path, f.line, f.col))
        if f.where:
            location += f" ({code(f.where)})"
        rows.append([_LEVEL[f.level], code(f.code), location, text(f.msg)])
    return rows


def diff_report(old: str, new: str, added, fixed, unchanged: int,
                rdiff=None, inhibition=(), skipped: Optional[str] = None, routing: bool = True,
                tree: Optional[str] = None, findings: bool = True) -> str:
    """The report: a summary line, routing changes, the diagram of changed routes, then new
    and fixed findings. `old` / `new` are the file names shown in finding locations, and
    `tree` is the Mermaid source from `mermaid.changed_routes` (already escaped). `findings` is
    False if they weren't compared."""
    summary = []
    if routing and rdiff is not None:
        n = len(rdiff.changes)
        summary.append(f"**{_plural(n, 'routing change')}**" if n else "no routing changes")
        if rdiff.losing:
            summary.append(f"**{rdiff.losing} lose{'s' if rdiff.losing == 1 else ''} a receiver**")
        if inhibition:
            summary.append(f"**{_plural(len(inhibition), 'inhibition change')}**")
    elif routing:
        summary.append("routing not compared")
    if findings:
        summary.append(f"**{_plural(len(added), 'new finding')}**" if added else "no new findings")
        summary += [f"{len(fixed)} fixed", f"{unchanged} unchanged"]
    else:
        summary.append("findings not compared")
    if routing and rdiff is not None:
        checked = _plural(rdiff.checked, "label set") + " checked"
        if rdiff.truncated:
            checked += " (limit reached, not every combination was tried)"
        summary.append(checked)
    line = " · ".join(summary)

    out = ["### amlint diff", "", line[0].upper() + line[1:], ""]
    if routing and rdiff is None:
        out += [f"Routing not compared: {text(skipped)}", ""]
    elif routing:
        receivers, settings = _routing_rows(rdiff)
        if receivers:
            out += ["#### Receivers", ""]
            out += _table(["labels", "before", "after"], receivers, "label sets")
        if settings:
            out += ["#### Grouping and timings", ""]
            out += _table(["labels", "receiver", "setting", "before", "after"], settings,
                          "changed settings")
        if inhibition:
            out += ["#### Inhibition", ""]
            out += _table(["alerts", "inhibited", "while", "receivers", "rule"],
                          _inhibition_rows(old, new, inhibition), "inhibit rules")
    if routing and tree:
        out += ["#### Changed routes", "",
                "Green: added · yellow: changed · red, dashed: removed · grey: unchanged "
                "routes, folded.", "",
                "```mermaid", tree.rstrip("\n"), "```", ""]
    header = ["level", "check", "location", "message"]
    if added:
        out += ["#### New findings", ""]
        out += _table(header, _finding_rows(new, added), "new findings")
    if fixed:
        out += ["#### Fixed findings", ""]
        out += _table(header, _finding_rows(old, fixed), "fixed findings")
    return "\n".join(out).rstrip("\n") + "\n"
