#!/usr/bin/env python3
"""
amlint - semantic linter for Prometheus Alertmanager configs.

amtool check-config validates syntax. amlint validates SEMANTICS:
whether alerts will actually be delivered, whether inhibition rules
fire correctly, whether routing branches are reachable.

Usage:
    amlint check alertmanager.yml
    amlint check alertmanager.yml --format json
"""

import fnmatch
import glob as _glob
import json
import os
import posixpath
import re
import warnings
from functools import lru_cache
from typing import Dict, FrozenSet, Generator, Iterable, List, Optional, Set, Tuple

from .target import current
from .target import name as version_name

ERROR = "error"      # config is broken: alerts will be lost
WARN = "warn"        # almost certainly not what you intended
INFO = "info"        # suspicious, worth a look

# (label, operator, value), operator is one of = != =~ !~
Matcher = Tuple[str, str, str]


class Finding:
    __slots__ = ("level", "code", "msg", "where", "line", "col", "template_at")

    def __init__(self, level: str, code: str, msg: str, where: str = "") -> None:
        self.level = level
        self.code = code
        self.msg = msg
        self.where = where
        # 1-based position of `where` in the source file, filled in by the CLI
        self.line: Optional[int] = None
        self.col: Optional[int] = None
        # a problem inside a template file on disk: (its absolute path, normcase'd, and the
        # character offset in it), so editors can show it in that file too
        self.template_at: Optional[Tuple[str, int]] = None


def _dict_items(value) -> List[Tuple[int, dict]]:
    """(index, item) for the mapping entries of a YAML list; anything else is skipped."""
    if not isinstance(value, list):
        return []
    return [(i, v) for i, v in enumerate(value) if isinstance(v, dict)]


def _root_route(cfg: dict) -> Optional[dict]:
    route = cfg.get("route")
    return route if isinstance(route, dict) else None


def _receivers(cfg: dict) -> List[dict]:
    return [r for _, r in _dict_items(cfg.get("receivers"))]


def _defined_receivers(cfg: dict) -> Set[str]:
    return {r.get("name") for r in _receivers(cfg) if r.get("name")}


def _walk_routes(node: dict, path: str = "route") -> Generator[Tuple[dict, str], None, None]:
    """Yields (route_node, path) for the root and all nested routes."""
    yield node, path
    for i, child in _dict_items(node.get("routes")):
        yield from _walk_routes(child, f"{path}.routes[{i}]")


def route_cycle(route, path: str = "route") -> Optional[Tuple[str, str]]:
    """(path, ancestor) when the route at `path` is the route at `ancestor` again, which
    contains it: a YAML alias of a route used inside that route. yaml.safe_load builds a
    recursive dict for it, and every walk over the tree would recurse forever, so the CLI
    rejects it when it reads the config (Alertmanager can't load it either). A route
    reused in several places without nesting in itself is fine, and is walked once here.
    `path` names `route` in the paths returned."""
    if not isinstance(route, dict):
        return None
    walking: Dict[int, str] = {}  # id -> path of the routes from the root down to here
    done: Set[int] = set()

    def visit(node: dict, path: str) -> Optional[Tuple[str, str]]:
        walking[id(node)] = path
        for i, child in _dict_items(node.get("routes")):
            cpath = f"{path}.routes[{i}]"
            if id(child) in walking:
                return cpath, walking[id(child)]
            if id(child) not in done:
                found = visit(child, cpath)
                if found:
                    return found
        del walking[id(node)]
        done.add(id(node))
        return None

    return visit(route, path)


# Matchers: match / match_re maps and matchers: lists all normalized to Matcher tuples,
# so checks compare `match: {sev: crit}` and `matchers: [sev="crit"]` as the same thing.
#
# Alertmanager reads each `matchers:` entry with two parsers ("fallback" mode, the
# default; target.py has the others): the classic one (labels.ParseMatchers) whenever it can
# parse the whole entry,
# even where the UTF-8 one would read it differently, and the UTF-8 one (matcher/parse)
# only when the classic one fails, e.g. on a quoted label name such as "service.name".
# Both are mirrored below, quirks included: the classic parser strips one leading "{" and
# one trailing "}" separately, so a bare `code=~[0-9]{3}` loses its closing brace, and the
# UTF-8 one unescapes quoted strings like Go string literals (\t, \u00e9; \. is an error).

# labels.ParseMatcher's pattern; [\t\n\f\r ] is Go's \s
_CLASSIC_MATCHER_RE = re.compile(
    r"[\t\n\f\r ]*([a-zA-Z_:][a-zA-Z0-9_:]*)[\t\n\f\r ]*(=~|=|!=|!~)[\t\n\f\r ]*(.*?)"
    r"[\t\n\f\r ]*\Z", re.S)
_UTF8_RESERVED = "{}!=~,\\\"'`"
_GO_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}


def _scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def _classic_value(raw: str) -> Optional[str]:
    """A value as labels.ParseMatcher unquotes it: optional double quotes around it, \\n,
    \\" and \\\\ as escapes, any other backslash kept (so regex escapes like \\. survive),
    in quoted and bare values alike. None where it fails: a stray double quote."""
    quoted = raw.startswith('"')
    body = raw[1:] if quoted else raw
    out, escaped = [], False
    for i, ch in enumerate(body):
        if escaped:
            out.append({"n": "\n", '"': '"', "\\": "\\"}.get(ch, "\\" + ch))
            escaped = False
        elif ch == "\\":
            if i < len(body) - 1:
                escaped = True
            else:
                out.append(ch)  # a backslash at the very end is literal
        elif ch == '"':
            if not quoted or i < len(body) - 1:
                return None
            quoted = False  # the closing quote
        else:
            out.append(ch)
    return None if quoted else "".join(out)


def _unquote(raw: str) -> str:
    """A matcher value as Alertmanager's classic parser reads it, or `raw` if it can't."""
    value = _classic_value(raw)
    return raw if value is None else value


def _split_matchers(line: str) -> List[str]:
    """One matchers: entry may hold several comma-separated matchers, optionally in {}."""
    line = line.strip()
    if line.startswith("{") and line.endswith("}"):
        line = line[1:-1]
    parts, buf, in_quotes, escaped = [], [], False, False
    for ch in line:
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _classic_matchers(entry: str) -> Optional[List[Matcher]]:
    """labels.ParseMatchers, or None where it fails."""
    if entry.startswith("{"):
        entry = entry[1:]
    if entry.endswith("}"):
        entry = entry[:-1]
    tokens, buf, in_quotes, escaped = [], [], False, False
    for ch in entry:  # Go's tokenizer, which keeps `escaped` set across a comma
        if ch == ",":
            if not in_quotes:
                tokens.append("".join(buf))
                buf = []
                continue
        elif ch == '"':
            if escaped:
                escaped = False
            else:
                in_quotes = not in_quotes
        elif ch == "\\":
            escaped = not escaped
        else:
            escaped = False
        buf.append(ch)
    if "".join(buf).strip():
        tokens.append("".join(buf).strip())
    out: List[Matcher] = []
    for token in tokens:
        hit = _CLASSIC_MATCHER_RE.match(token)
        value = _classic_value(hit.group(3)) if hit else None
        if value is None:
            return None
        out.append((hit.group(1), hit.group(2), value))
    return out


def _go_unquote(text: str) -> Optional[str]:
    """strconv.Unquote of a double-quoted Go string literal, or None if it is invalid."""
    body, out, i = text[1:-1], bytearray(), 0
    if "\n" in body:
        return None
    while i < len(body):
        ch, nxt = body[i], body[i + 1:i + 2]
        if ch != "\\":
            out += ch.encode()
            i += 1
        elif nxt and nxt in _GO_ESCAPES:
            out.append(_GO_ESCAPES[nxt])
            i += 2
        elif nxt and nxt in "xuU":
            size = {"x": 2, "u": 4, "U": 8}[nxt]
            digits = body[i + 2:i + 2 + size]
            if not re.fullmatch("[0-9a-fA-F]{%d}" % size, digits):
                return None
            code = int(digits, 16)
            if nxt == "x":
                out.append(code)
            elif code > 0x10FFFF or 0xD800 <= code < 0xE000:
                return None
            else:
                out += chr(code).encode()
            i += 2 + size
        elif re.fullmatch("[0-7]{3}", body[i + 1:i + 4]) and int(body[i + 1:i + 4], 8) < 256:
            out.append(int(body[i + 1:i + 4], 8))
            i += 4
        else:
            return None
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _utf8_tokens(entry: str) -> Optional[List[Tuple[str, str]]]:
    """matcher/parse's lexer: (kind, text) for braces, commas, operators and strings."""
    out: List[Tuple[str, str]] = []
    i = 0
    while i < len(entry):
        ch = entry[i]
        if ch in "{},":
            out.append((ch, ch))
            i += 1
        elif entry[i:i + 2] in ("=~", "!=", "!~") or ch == "=":
            op = entry[i:i + 2] if entry[i:i + 2] in ("=~", "!=", "!~") else "="
            out.append(("op", op))
            i += len(op)
        elif ch == '"':
            j, escaped = i + 1, False
            while j < len(entry) and (escaped or entry[j] != '"'):
                escaped = not escaped and entry[j] == "\\"
                j += 1
            text = _go_unquote(entry[i:j + 1]) if j < len(entry) else None
            if text is None:
                return None
            out.append(("str", text))
            i = j + 1
        elif ch.isspace():
            i += 1
        elif ch not in _UTF8_RESERVED:
            j = i
            while j < len(entry) and not entry[j].isspace() and entry[j] not in _UTF8_RESERVED:
                j += 1
            out.append(("str", entry[i:j]))
            i = j
        else:
            return None
    return out


def _utf8_matchers(entry: str) -> Optional[List[Matcher]]:
    """matcher/parse.Matchers: `{a="b", c=~d}`, braces optional, a trailing comma allowed."""
    tokens = _utf8_tokens(entry)
    if tokens is None:
        return None
    if tokens and tokens[0][0] == "{":
        if tokens[-1][0] != "}":
            return None
        tokens = tokens[1:-1]
    out: List[Matcher] = []
    i = 0
    while i < len(tokens):
        kinds = tuple(kind for kind, _ in tokens[i:i + 3])
        if kinds != ("str", "op", "str"):
            return None
        out.append((tokens[i][1], tokens[i + 1][1], tokens[i + 2][1]))
        i += 3
        if i < len(tokens):
            if tokens[i][0] != ",":
                return None
            i += 1
    return out


def _parse_matcher_entry(entry: str) -> Optional[Tuple[Matcher, ...]]:
    """One `matchers:` entry as Alertmanager reads it; None if it rejects the entry. An
    invalid regex makes a parser fail too, so where neither reading works the classic one
    is kept, and check_bad_regex reports it."""
    return _read_entry(entry, current().matchers)


@lru_cache(maxsize=4096)
def _read_entry(entry: str, mode: str) -> Optional[Tuple[Matcher, ...]]:
    def ok(matchers):
        return not any(op in ("=~", "!~") and _regex_problem(v) for _, op, v in matchers)

    classic = _classic_matchers(entry) if mode != "utf8-strict" else None
    if classic is not None and ok(classic):
        return tuple(classic)
    utf8 = _utf8_matchers(entry) if mode != "classic" else None
    if utf8 is not None and ok(utf8):
        return tuple(utf8)
    found = classic if classic is not None else utf8
    return None if found is None else tuple(found)


def _parse_matchers(items) -> List[Matcher]:
    out: List[Matcher] = []
    if not isinstance(items, list):
        return out
    for item in items:
        entry = _scalar(item)
        parsed = _parse_matcher_entry(entry)
        if parsed is None:
            # Unparseable, but still a matcher: keep it so the route isn't a catch-all.
            out.append((entry.strip(), "?", ""))
        else:
            out.extend(parsed)
    return out


def _object_matchers(items) -> List[Matcher]:
    """Grafana's object_matchers: [label, op, value] triples. Grafana strips one double quote
    from each end of the value; it doesn't check label names."""
    out: List[Matcher] = []
    for item in items if isinstance(items, list) else ():
        if isinstance(item, list) and len(item) == 3 and _scalar(item[1]) in ("=", "!=", "=~",
                                                                              "!~"):
            label, op, value = (_scalar(part) for part in item)
            value = value[1:] if value.startswith('"') else value
            value = value[:-1] if value.endswith('"') else value
            out.append((label, op, value))
        else:
            out.append((str(item), "?", ""))  # unreadable, but still a matcher
    return out


def _matchers(node: dict, prefix: str = "") -> List[Matcher]:
    """All matchers of a route (prefix "") or of one side of an inhibit rule
    (prefix "source_" / "target_"), from match, match_re and matchers alike, and on a route
    Grafana's object_matchers."""
    out: List[Matcher] = []
    for key, op in (("match", "="), ("match_re", "=~")):
        value = node.get(prefix + key)
        if isinstance(value, dict):
            out.extend((str(k), op, _scalar(v)) for k, v in value.items())
    out.extend(_parse_matchers(node.get(prefix + "matchers")))
    if not prefix:
        out.extend(_object_matchers(node.get("object_matchers")))
    return out


# Keys of match / match_re maps: Alertmanager checks them against the classic label name
# syntax (a quoted "service.name" works in matchers: only).
_LEGACY_LABEL_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


def _bad_match_labels(node: dict, prefix: str = "") -> List[Tuple[str, str, str]]:
    """(key, label name, value) for each match / match_re key of a route, or of one side of
    an inhibit rule, that isn't a classic label name. Alertmanager rejects all of them."""
    out = []
    for key in (prefix + "match", prefix + "match_re"):
        names = node.get(key)
        for name, value in names.items() if isinstance(names, dict) else ():
            name = _scalar(name)  # a null key is "" to Alertmanager
            if not _LEGACY_LABEL_NAME.fullmatch(name):
                out.append((key, name, _scalar(value)))
    return out


def _equality(matchers: List[Matcher]) -> Dict[str, str]:
    return {label: value for label, op, value in matchers if op == "="}


def _is_catch_all(matchers: Iterable[Matcher]) -> bool:
    """True if a route matches every alert: no matchers, or only label=~".*" ones.
    (RE2's `.` skips newlines, but label values practically never contain one.)"""
    return all(op == "=~" and value == ".*" for _, op, value in matchers)


# CHECK 1: route references a receiver that doesn't exist
def check_undefined_receivers(cfg):
    out = []
    defined = _defined_receivers(cfg)
    route = _root_route(cfg)
    if not route:
        out.append(Finding(ERROR, "no-root-route", "No root 'route' defined.", "route"))
        return out
    for node, path in _walk_routes(route):
        rcv = node.get("receiver")
        if rcv and rcv not in defined:
            out.append(Finding(
                ERROR, "undefined-receiver",
                f"Route references receiver '{rcv}' which is not defined in receivers. "
                f"Alertmanager refuses to load this config.",
                path,
            ))
    return out


# CHECK 2: receiver is defined but never used in any route
def check_unused_receivers(cfg):
    out = []
    defined = _defined_receivers(cfg)
    used = set()
    route = _root_route(cfg)
    if route:
        for node, _ in _walk_routes(route):
            if node.get("receiver"):
                used.add(node["receiver"])
    for name in sorted(defined - used, key=str):
        out.append(Finding(
            INFO, "unused-receiver",
            f"Receiver '{name}' is defined but not referenced by any route.",
            f"receivers[{name}]",
        ))
    return out


# CHECK 3: inhibition rule that can never fire
def check_dead_inhibitions(cfg):
    """
    An inhibition rule silences target alerts when a source alert fires,
    but only when labels in 'equal' match. Missing 'equal' means the rule
    will silence across unrelated alerts — almost never intentional.

    A rule with target matchers but no source matchers is the exception: every
    alert counts as its source, so it mutes its targets whenever anything else
    fires. That is a deliberate "always mute" idiom (kube-prometheus uses it for
    InfoInhibitor), not a forgotten 'equal'.
    """
    out = []
    for i, rule in _dict_items(cfg.get("inhibit_rules")):
        where = f"inhibit_rules[{i}]"
        src = _matchers(rule, "source_")
        tgt = _matchers(rule, "target_")
        equal = rule.get("equal", []) or []

        if not equal and src:
            out.append(Finding(
                WARN, "inhibit-no-equal",
                "Inhibition rule has no 'equal' field: it will silence alerts across "
                "unrelated firing sources (no shared label binding them). Almost always a mistake.",
                where,
            ))

        src_eq, tgt_eq = _equality(src), _equality(tgt)
        for key in sorted(set(src_eq) & set(tgt_eq)):
            if src_eq[key] == tgt_eq[key]:
                out.append(Finding(
                    INFO, "inhibit-same-match",
                    f"Source and target matchers both have '{key}={src_eq[key]}'. An alert that "
                    f"matches both sides never mutes another alert that matches both, so "
                    f"unless other matchers tell the two sides apart, this rule mutes nothing.",
                    where,
                ))
    return out


# CHECK 4: regex matchers that Alertmanager (Go RE2) will reject
_GO_FLAGS_RE = re.compile(r"\(\?([a-zA-Z-]*)([:)])")
_REPEAT_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")
_MAX_REPEAT = 1000  # RE2 rejects larger repeat counts

# Exact equivalents of RE2's ASCII-only Perl classes and POSIX classes, for matching.
_PERL_CLASSES = {"d": "0-9", "w": "0-9A-Za-z_", "s": "\\t\\n\\f\\r "}
_POSIX_CLASSES = {
    "alnum": "0-9A-Za-z", "alpha": "A-Za-z", "ascii": "\\x00-\\x7f", "blank": "\\t ",
    "cntrl": "\\x00-\\x1f\\x7f", "digit": "0-9", "graph": "!-~", "lower": "a-z",
    "print": " -~", "punct": "!-/:-@\\[-`{-~", "space": "\\t\\n\\v\\f\\r ", "upper": "A-Z",
    "word": "0-9A-Za-z_", "xdigit": "0-9A-Fa-f",
}
# RE2's \b and \B look at ASCII word characters only, case folding aside, and \B
# matches in an empty string (Python's does not before 3.14): spelled out as lookarounds.
_GO_WORD_BOUNDARY = {
    "b": "(?-i:(?<=[0-9A-Za-z_])(?![0-9A-Za-z_])|(?<![0-9A-Za-z_])(?=[0-9A-Za-z_]))",
    "B": "(?-i:(?<=[0-9A-Za-z_])(?=[0-9A-Za-z_])|(?<![0-9A-Za-z_])(?![0-9A-Za-z_]))",
}


def _python_flags(go_flags: str) -> str:
    """Go inline flags (imsU, optionally with -) as Python ones. U only swaps greedy
    and lazy, which never changes whether a full-string match exists, so it is dropped."""
    on, _, off = go_flags.replace("U", "").partition("-")
    return on + ("-" + off if off else "")


def _go_regex_to_python(pattern: str, exact: bool = False) -> Tuple[str, str]:
    """
    Translate a Go RE2 pattern into Python `re` syntax.

    Returns (python_pattern, unsupported). `unsupported` names the first construct
    Python accepts but RE2 rejects (lookarounds, backreferences, ...), or "" if none.

    By default the result is only meant to be compiled: Go-only syntax (\\pL, \\z, \\x{..},
    \\Q..\\E, [:alpha:], (?<name>), (?U)) is swapped for a Python stand-in and flags are
    dropped. With exact=True the result matches what Go matches: flags are kept as scoped
    groups, \\d \\w \\s \\b and POSIX classes stay ASCII-only as in RE2, `$` outside (?m)
    matches only at the very end, and constructs with no exact Python equivalent (\\pL,
    [:^alpha:]) are reported in `unsupported`. Zero-width assertions (^ $ \\A \\z \\b \\B)
    are grouped either way, since Go lets a quantifier follow them and Python does not.
    """
    out: List[str] = []
    i, n = 0, len(pattern)
    in_class = False
    after_quantifier = False
    # Python only allows flags at the very start, Go anywhere: a mid-pattern (?i) becomes
    # (?i: ... ) closed at the end of its group, one entry per open scope per group level.
    flag_scopes: List[List[str]] = [[]]
    multiline = [False]  # whether (?m) is in effect, per group level like flag_scopes
    while i < n:
        ch = pattern[i]
        nxt = pattern[i + 1:i + 2]
        quantifier = False

        if ch == "\\" and nxt:
            if nxt in "pP":
                if exact:
                    return "", "Unicode character classes (\\p{...})"
                end = pattern.find("}", i) + 1 if pattern[i + 2:i + 3] == "{" else i + 3
                out.append("\\w")
                i = end if end > 0 else n
            elif nxt == "Q":
                end = pattern.find("\\E", i + 2)
                stop = end if end >= 0 else n
                out.append(re.escape(pattern[i + 2:stop]))
                i = stop + 2 if end >= 0 else n
            elif nxt == "x" and pattern[i + 2:i + 3] == "{":
                end = pattern.find("}", i)
                digits = pattern[i + 3:end] if end > 0 else ""
                if not re.fullmatch(r"[0-9a-fA-F]{1,6}", digits) or int(digits, 16) > 0x10FFFF:
                    return "", "an invalid \\x{...} escape"
                out.append("\\U%08x" % int(digits, 16))
                i = end + 1
            elif nxt in "123456789":
                octal = re.match(r"[0-7]{1,3}", pattern[i + 1:])
                if nxt in "89" or not octal or len(octal.group(0)) < 2:
                    return "", "backreferences (\\%s)" % nxt
                out.append("\\x%02x" % (int(octal.group(0), 8) & 0xFF))
                i += 1 + len(octal.group(0))
            elif nxt in "ZuUN":
                return "", "the \\%s escape" % nxt
            elif nxt in "bBAz" and in_class:
                return "", "\\%s inside [...]" % nxt
            elif exact and nxt in "bB":
                out.append(_GO_WORD_BOUNDARY[nxt])
                i += 2
            elif nxt in "bBAz":
                out.append("(?:\\%s)" % ("Z" if nxt == "z" else nxt))
                i += 2
            elif exact and nxt.lower() in _PERL_CLASSES:
                chars = _PERL_CLASSES[nxt.lower()]
                if not in_class:
                    out.append(("[^%s]" if nxt.isupper() else "[%s]") % chars)
                elif nxt.islower():
                    out.append(chars)
                else:
                    return "", "negated classes (\\%s) inside [...]" % nxt
                i += 2
            else:
                out.append("\\" + nxt)
                i += 2
            after_quantifier = False
            continue

        if in_class:
            if ch == "[" and nxt == ":":
                end = pattern.find(":]", i + 2)
                if end >= 0:
                    if exact:
                        name = pattern[i + 2:end]
                        if name not in _POSIX_CLASSES:
                            return "", "the [:%s:] class" % name
                        out.append(_POSIX_CLASSES[name])
                    else:
                        out.append("\\w")
                    i = end + 2
                    continue
            if ch == "]":
                in_class = False
            out.append(ch)
            i += 1
            continue

        if ch == "[":
            j = i + 1
            if pattern[j:j + 1] == "^":
                j += 1
            if pattern[j:j + 1] == "]":
                j += 1
            in_class = True
            out.append(pattern[i:j])
            i = j
            after_quantifier = False
            continue

        if ch == "(" and nxt == "?":
            ext = pattern[i + 2:i + 4]
            if ext[:1] in ("=", "!") or ext in ("<=", "<!"):
                return "", "lookahead/lookbehind assertions"
            if ext[:1] == ">":
                return "", "atomic groups (?>...)"
            if ext[:1] == "(":
                return "", "conditional groups (?(...)...)"
            if ext[:1] == "#":
                return "", "inline comments (?#...)"
            if ext in ("P=", "P>"):
                return "", "named backreferences (?P=name)"
            if ext[:1] == "<" or ext == "P<":
                # named group: Go accepts (?<name>) and (?P<name>), Python only the latter
                out.append("(?P<")
                flag_scopes.append([])
                multiline.append(multiline[-1])
                i += 3 if ext[:1] == "<" else 4
                continue
            flags = _GO_FLAGS_RE.match(pattern, i)
            if flags:
                bad = sorted(set(flags.group(1)) - set("imsU-"))
                if bad:
                    return "", "the (?%s) flag" % "".join(bad)
                py_flags = _python_flags(flags.group(1)) if exact else ""
                on, _, off = flags.group(1).partition("-")
                m = False if "m" in off else True if "m" in on else multiline[-1]
                if flags.group(2) == ":":
                    out.append("(?%s:" % py_flags)
                    flag_scopes.append([])
                    multiline.append(m)
                else:
                    if py_flags:
                        out.append("(?%s:" % py_flags)
                        flag_scopes[-1].append("(?%s:" % py_flags)
                    multiline[-1] = m
                # Without exact, flags are dropped: they never change whether a pattern
                # compiles (Python lacks U and rejects global flags mid-pattern, Go allows both).
                i = flags.end()
                continue

        if ch == "(":
            flag_scopes.append([])
            multiline.append(multiline[-1])
        elif ch == ")" and len(flag_scopes) > 1:
            out.append(")" * len(flag_scopes.pop()))
            multiline.pop()
        elif ch in "^$":
            # Go's `$` outside (?m) is \z; Python's also matches before a final newline
            exact_end = ch == "$" and exact and not multiline[-1]
            out.append("(?:\\Z)" if exact_end else "(?:%s)" % ch)
            i += 1
            after_quantifier = False
            continue
        elif ch == "|":
            # a flag scope must not swallow the alternation: a(?i)b|c is a(?i:b)|(?i:c)
            out.append(")" * len(flag_scopes[-1]) + "|" + "".join(flag_scopes[-1]))
            i += 1
            after_quantifier = False
            continue
        elif ch in "*+?":
            if ch == "+" and after_quantifier:
                return "", "possessive quantifiers (*+, ++, ?+)"
            # `?` right after a quantifier makes it lazy, which ends the quantifier
            quantifier = not (ch == "?" and after_quantifier)
        elif ch == "{":
            rep = _REPEAT_RE.match(pattern, i)
            if rep:
                if any(int(g) > _MAX_REPEAT for g in rep.groups() if g):
                    return "", f"a repeat count above {_MAX_REPEAT}"
                out.append(rep.group(0))
                i = rep.end()
                after_quantifier = True
                continue
            if exact:
                # Go reads a { that starts no valid repeat as a literal; Python may not ({,3})
                out.append("\\{")
                i += 1
                continue

        out.append(ch)
        after_quantifier = quantifier
        i += 1

    out.append(")" * len(flag_scopes[0]))
    return "".join(out), ""


def _regex_problem(pattern: str) -> Optional[str]:
    py_pattern, unsupported = _go_regex_to_python(pattern)
    if unsupported:
        return f"uses {unsupported}, which Go RE2 (Alertmanager's regex engine) does not support"
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            re.compile(py_pattern)
    except re.error as e:
        return f"does not compile: {e.msg}"
    return None


def _regex_patterns(node: dict, prefix: str = ""):
    """Yield (label, pattern) for all regex matchers (=~ and !~) of a route or rule side."""
    for label, op, value in _matchers(node, prefix):
        if op in ("=~", "!~"):
            yield label, value


def _matcher_nodes(cfg: dict) -> Generator[Tuple[dict, str, str], None, None]:
    """(node, where, prefix) for each route (prefix "") and for each side of an inhibit
    rule (prefix "source_" / "target_"), the nodes `_matchers` reads."""
    route = _root_route(cfg)
    if route:
        for node, path in _walk_routes(route):
            yield node, path, ""
    for i, rule in _dict_items(cfg.get("inhibit_rules")):
        for prefix in ("source_", "target_"):
            yield rule, f"inhibit_rules[{i}]", prefix


def check_bad_regex(cfg):
    out = []
    for node, path, prefix in _matcher_nodes(cfg):
        regexes = node.get(prefix + "match_re")
        for label, value in regexes.items() if isinstance(regexes, dict) else ():
            if value is None:  # Go leaves the Regexp nil: "invalid regexp value"
                out.append(Finding(
                    ERROR, "bad-regex",
                    f"{prefix}match_re value for '{_scalar(label)}' is empty (null). "
                    f"Alertmanager will reject this config (invalid regexp value). Write the "
                    f"regex, or '' to match a missing or empty label.",
                    path,
                ))
        for label, pattern in _regex_patterns(node, prefix):
            problem = _regex_problem(pattern)
            if problem:
                out.append(Finding(
                    ERROR, "bad-regex",
                    f"Regex for '{label}' {problem}. Alertmanager will reject this config.",
                    path,
                ))
    return out


def _go_quote(text: str) -> str:
    """`text` as a double-quoted Go string literal, as the UTF-8 matcher parser reads it:
    json.dumps only writes escapes that Go has too (\\", \\\\, \\n, \\u0001, ...)."""
    return json.dumps(text, ensure_ascii=False)


# CHECK 33: a match: / match_re: label name that isn't a classic one
def check_bad_match_label(cfg: dict) -> List[Finding]:
    """match: and match_re: (and the source_ / target_ ones of inhibit rules) take classic
    label names only, so Alertmanager refuses `match: {k8s.ns: x}` ("invalid label name").
    In a matchers: entry a quoted label name can be any UTF-8 text."""
    out: List[Finding] = []
    for node, where, prefix in _matcher_nodes(cfg):
        for key, name, value in _bad_match_labels(node, prefix):
            msg = (
                f"{key} label name '{name}' is not a classic label name "
                f"([a-zA-Z_][a-zA-Z0-9_]*), the only kind {key}: takes, so Alertmanager "
                f"will reject this config."
            )
            # the root route takes no matchers at all, and in classic mode no name is quoted
            if where != "route" and current().matchers != "classic":
                op = "=~" if key.endswith("_re") else "="
                entry = _go_quote(name) + op + _go_quote(value)
                entry = entry.replace("'", "''")  # in a single-quoted YAML scalar
                msg += (
                    f" Use {prefix}matchers: ['{entry}'] instead, where a quoted label name "
                    f"can be any UTF-8 text."
                )
            out.append(Finding(ERROR, "bad-match-label", msg, where))
    out.extend(_bad_label_names(cfg))
    return out


def _bad_label_names(cfg: dict) -> Generator[Finding, None, None]:
    """The names in group_by:, in the labels: of a route and in equal: that Alertmanager refuses.
    By default any text is a label name there. In classic mode, and in an older Alertmanager,
    only a classic one is."""
    target = current()
    classic = target.matchers == "classic"
    places = []
    route = cfg.get("route")
    for node, path in _walk_routes(route) if isinstance(route, dict) else ():
        labels = node.get("labels")
        places += [(node.get("group_by"), f"{path}.group_by", "group_by", classic),
                   (list(labels) if isinstance(labels, dict) else (), f"{path}.labels", "labels",
                    classic)]
    for i, rule in _dict_items(cfg.get("inhibit_rules")):
        places.append((rule.get("equal"), f"inhibit_rules[{i}].equal", "equal",
                       classic or target.lacks(28)))
    for names, where, key, strict in places:
        for name in map(_scalar, names if isinstance(names, (list, tuple)) else ()):
            if not name and key == "labels":
                yield Finding(ERROR, "bad-match-label", "labels has an empty label name, so "
                              "Alertmanager will reject this config.", where)
            elif strict and name and not (name == "..." and key == "group_by"
                                          or _LEGACY_LABEL_NAME.fullmatch(name)):
                who = ("In classic mode Alertmanager" if target.mode == "classic" else
                       f"Alertmanager {version_name(target.version)}")
                yield Finding(ERROR, "bad-match-label",
                              f"{key} has the label name '{name}'. {who} takes only classic label "
                              f"names ([a-zA-Z_][a-zA-Z0-9_]*), so it will reject this config.",
                              where)


def _matcher_entries(cfg: dict) -> Generator[Tuple[str, str, str], None, None]:
    """(where, key, entry) for each `matchers:` entry of a route and each
    `source_matchers:` / `target_matchers:` entry of an inhibit rule."""
    for node, where, prefix in _matcher_nodes(cfg):
        items = node.get(prefix + "matchers")
        for item in items if isinstance(items, list) else ():
            yield where, prefix + "matchers", _scalar(item)


def _as_by_default(entry: str) -> Optional[str]:
    """An entry that UTF-8 strict mode also reads the way Alertmanager reads `entry` by default,
    or None if it doesn't read that."""
    written = [written_matcher(*m) for m in _read_entry(entry, "fallback") or ()]
    return ", ".join(written) if written and all(written) else None


# CHECK 31: a matchers: entry neither of Alertmanager's matcher parsers can read
def check_bad_matcher(cfg: dict) -> List[Finding]:
    """And in UTF-8 strict mode, an entry that means something else than it does by default."""
    out: List[Finding] = []
    target = current()
    strict = target.matchers == "utf8-strict"
    mode = {"utf8-strict": " in UTF-8 strict mode", "classic": " in classic mode"}.get(
        target.mode, "")
    for where, key, entry in _matcher_entries(cfg):
        read = _parse_matcher_entry(entry)
        rewritten = _as_by_default(entry) if strict else None
        if read is not None:
            if rewritten and read != _read_entry(entry, "fallback"):
                out.append(Finding(
                    WARN, "bad-matcher",
                    f"{key} entry '{entry}' has escapes that UTF-8 strict mode reads like a Go "
                    f"string, so it matches something else than by default. Write {rewritten} "
                    f"to keep what it matches by default.",
                    where,
                ))
            continue
        if rewritten:
            if entry.endswith("}") and not entry.startswith("{"):  # see check_stripped_brace
                rewritten = _as_by_default("{" + entry + "}") or rewritten
            hint = f"Write {rewritten}."
        elif target.matchers == "classic" and _utf8_matchers(entry) is not None:
            hint = ("Quoted label names, and others than letters, digits and _, need Alertmanager "
                    "0.27." if target.mode != "classic" else
                    "There a label name has only letters, digits and _, and no quotes.")
        elif entry.lstrip("{ \t\n\f\r").startswith('"'):
            hint = (
                "With a quoted label name Alertmanager reads the entry with its UTF-8 "
                "parser, where values are Go strings: quote them and double each "
                'backslash ("x.y"=~"a\\\\.b").'
            )
        else:
            hint = (
                'Write each matcher as label="value" (or !=, =~, !~), with the value in '
                'double quotes and any " or \\ in it escaped, and one comma between matchers.'
            )
        out.append(Finding(
            ERROR, "bad-matcher",
            f"{key} entry '{entry}' is not a matcher Alertmanager can parse{mode}, so it will "
            f"reject this config. {hint}",
            where,
        ))
    return out


def _classic_quote(value: str) -> str:
    """`value` in double quotes as labels.ParseMatcher reads it back, escaping only what
    must be: a regex like \\d keeps its single backslash."""
    out = []
    for i, ch in enumerate(value):
        if ch in ('"', "\n"):
            out.append({'"': '\\"', "\n": "\\n"}[ch])
        elif ch == "\\" and value[i + 1:i + 2] in ('"', "\\", "n", ""):
            out.append("\\\\")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


# CHECK 32: a bare value at the end of a matchers: entry that loses its closing brace
def check_stripped_brace(cfg: dict) -> List[Finding]:
    """The classic parser drops one trailing "}" from an entry whether or not the entry
    opens with "{", so a bare `code=~[0-9]{3}` is the regex `[0-9]{3`. Reported where
    Alertmanager reads the entry that way and keeping the brace would change a value."""
    out: List[Finding] = []
    for where, key, entry in _matcher_entries(cfg):
        if entry.startswith("{") or not entry.endswith("}"):
            continue
        read = _classic_matchers(entry)
        if read is None or _parse_matcher_entry(entry) != tuple(read):
            continue  # the UTF-8 parser reads it (no brace stripped), or nothing does
        meant = _classic_matchers("{" + entry + "}")
        if meant is None or len(meant) != len(read) or meant == read:
            continue
        label, op, value = read[-1]
        intended = meant[-1][2]
        what = "regex" if op in ("=~", "!~") else "value"
        out.append(Finding(
            WARN, "stripped-brace",
            f"{key} entry '{entry}' does not start with '{{', but Alertmanager still strips "
            f"its trailing '}}': the {what} for '{label}' is '{value}', not '{intended}'. "
            f"Quote the value ({label}{op}{_classic_quote(intended)}) or wrap the entry "
            f"in braces.",
            where,
        ))
    return out


# CHECK 5: unreachable sibling routes behind a catch-all
def check_unreachable_routes(cfg):
    """
    Alertmanager evaluates sibling routes in order. If a route matches
    and continue is not true, subsequent siblings won't receive the alert.
    A catch-all route (no matchers, or only =~".*") with continue:false makes
    all following siblings unreachable.
    """
    out = []
    route = _root_route(cfg)
    if not route:
        return out

    def scan_siblings(node, parent_path):
        siblings = _dict_items(node.get("routes"))
        for pos, (i, child) in enumerate(siblings):
            path = f"{parent_path}.routes[{i}]"
            matchers = _matchers(child)
            cont = child.get("continue", False)
            remaining = len(siblings) - pos - 1
            if _is_catch_all(matchers) and not cont and remaining:
                kind = "no matchers" if not matchers else 'only =~".*" matchers'
                out.append(Finding(
                    WARN, "unreachable-route",
                    f"Catch-all route ({kind}) with continue:false will intercept all alerts "
                    f"— {remaining} subsequent sibling(s) are unreachable.",
                    path,
                ))
            scan_siblings(child, path)

    scan_siblings(route, "route")
    return out


# CHECK 6: group_by with '...' mixed with explicit labels, which Alertmanager rejects
def check_groupby(cfg):
    out = []
    route = _root_route(cfg)
    if not route:
        return out
    for node, path in _walk_routes(route):
        gb = node.get("group_by") or []
        if isinstance(gb, list) and "..." in gb and len(gb) > 1:
            out.append(Finding(
                ERROR, "groupby-ellipsis",
                "group_by contains '...' alongside other labels. Alertmanager refuses to load "
                "this config ('cannot have wildcard group_by and other labels at the same "
                "time'). Keep either '...' or the explicit labels.",
                path,
            ))
    return out


# Prometheus duration syntax (model.ParseDuration): units in descending order, each once.
_DURATION_RE = re.compile(
    r'^(?:(\d+)y)?(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?(?:(\d+)ms)?$'
)
_DURATION_UNITS = (365 * 86400, 604800, 86400, 3600, 60, 1, 0.001)


def _parse_duration(s):
    """Seconds for a Prometheus duration string, or None if unset or malformed."""
    if s is None:
        return None
    s = str(s).strip()
    if s == "0":
        return 0
    hit = _DURATION_RE.match(s)
    if not s or not hit:
        return None
    return sum(int(n) * unit for n, unit in zip(hit.groups(), _DURATION_UNITS) if n)


# Timing values a route inherits from its parent, and Alertmanager's defaults at the root.
_TIMING_DEFAULTS = {"group_wait": "30s", "group_interval": "5m", "repeat_interval": "4h"}


def _walk_timing(route: dict):
    """
    Yields (path, effective) for every route, where effective maps each timing key
    to (raw value, seconds, origin): origin is the path of the route that set it,
    or None for Alertmanager's default. Unset values are inherited from the parent.
    """
    def walk(node, path, inherited):
        effective = dict(inherited)
        for key in _TIMING_DEFAULTS:
            seconds = _parse_duration(node.get(key))
            if seconds is not None:
                effective[key] = (node[key], seconds, path)
        yield path, effective
        for i, child in _dict_items(node.get("routes")):
            yield from walk(child, f"{path}.routes[{i}]", effective)

    defaults = {k: (v, _parse_duration(v), None) for k, v in _TIMING_DEFAULTS.items()}
    yield from walk(route, "route", defaults)


def _describe_timing(value, path: str) -> str:
    raw, _, origin = value
    if origin == path:
        return f"{raw}"
    if origin is None:
        return f"{raw}, Alertmanager default"
    return f"{raw}, inherited from {origin}"


# CHECK 7: duplicate receiver names
def check_duplicate_receivers(cfg):
    out = []
    seen = set()
    for i, r in _dict_items(cfg.get("receivers")):
        name = r.get("name")
        if not name:
            continue
        if name in seen:
            out.append(Finding(
                ERROR, "duplicate-receiver",
                f"Receiver '{name}' is defined more than once. "
                f"Alertmanager refuses to load this config.",
                f"receivers[{i}]",  # by index: by name would point at the first definition
            ))
        seen.add(name)
    return out


# CHECK 8: receiver with no integration configured
_INTEGRATION_KEYS = {
    "email_configs", "pagerduty_configs", "slack_configs", "opsgenie_configs",
    "victorops_configs", "webhook_configs", "wechat_configs", "sns_configs",
    "msteams_configs", "msteamsv2_configs", "telegram_configs", "discord_configs",
    "pushover_configs", "webex_configs", "jira_configs", "rocketchat_configs",
    "incidentio_configs", "mattermost_configs",
    "grafana_managed_receiver_configs",  # Grafana's contact points
}

# Names that say "drop these on purpose" (kube-prometheus routes Watchdog/InfoInhibitor to "null")
_BLACKHOLE_NAMES = {"null", "blackhole", "devnull", "dev-null", "discard", "drop"}

def check_empty_receivers(cfg):
    out = []
    route = _root_route(cfg)
    default_rcv = route.get("receiver") if route else None
    for r in _receivers(cfg):
        name = r.get("name")
        if not name:
            continue
        # an empty list (`webhook_configs: []`) delivers nothing either
        if not any(r.get(k) for k in _INTEGRATION_KEYS):
            intentional = name == default_rcv or str(name).lower() in _BLACKHOLE_NAMES
            level = INFO if intentional else WARN
            out.append(Finding(
                level, "empty-receiver",
                f"Receiver '{name}' has no integration configured "
                f"(no slack_configs, pagerduty_configs, webhook_configs, etc.). "
                f"Alerts sent here will be silently dropped.",
                f"receivers[{name}]",
            ))
    return out


# CHECK 9: mute_time_intervals / active_time_intervals reference undefined interval
def check_undefined_time_intervals(cfg):
    out = []
    # top-level mute_time_intervals: is the pre-0.24 spelling of time_intervals: and still works
    defined = {
        t.get("name")
        for key in ("time_intervals", "mute_time_intervals")
        for _, t in _dict_items(cfg.get(key))
        if t.get("name")
    }
    route = _root_route(cfg)
    if not route:
        return out
    for node, path in _walk_routes(route):
        for key in ("mute_time_intervals", "active_time_intervals"):
            names = node.get(key)
            for name in names if isinstance(names, list) else []:
                if name not in defined:
                    out.append(Finding(
                        ERROR, "undefined-time-interval",
                        f"{key} references '{name}' which is not defined in time_intervals. "
                        f"Alertmanager refuses to load this config.",
                        path,
                    ))
    return out


# CHECK 10: repeat_interval shorter than group_interval
def check_timing(cfg):
    out = []
    route = _root_route(cfg)
    if not route:
        return out
    for path, eff in _walk_timing(route):
        gi, ri = eff["group_interval"], eff["repeat_interval"]
        # report only where one of the two values is set, not on every inheriting child
        if ri[1] < gi[1] and path in (gi[2], ri[2]):
            out.append(Finding(
                WARN, "repeat-before-group",
                f"repeat_interval ({_describe_timing(ri, path)}) is shorter than "
                f"group_interval ({_describe_timing(gi, path)}). "
                f"Alertmanager re-sends only when it flushes a group, once per group_interval, "
                f"so repeats come every group_interval, not every repeat_interval.",
                path,
            ))
    return out


# CHECK 11: two inhibition rules that silence each other
def _same_alert(a: Dict[str, str], b: Dict[str, str]) -> bool:
    """Whether two sides of inhibit rules can match the same alert: they share a label
    and agree on every shared one. A shared namespace=x doesn't make alertname=NodeDown
    and alertname=PodDown the same alert."""
    shared = set(a) & set(b)
    return bool(shared) and all(a[k] == b[k] for k in shared)


def _can_agree(equal: List[str], a: Dict[str, str], b: Dict[str, str]) -> bool:
    """Whether two alerts can have the same value for every label in a rule's 'equal':
    no label there is fixed to different values on the two sides."""
    return all(k not in a or k not in b or a[k] == b[k] for k in equal)


def check_circular_inhibition(cfg):
    out = []
    rules = [
        (i, _equality(_matchers(r, "source_")), _equality(_matchers(r, "target_")),
         [_scalar(k) for k in r["equal"]] if isinstance(r.get("equal"), list) else [])
        for i, r in _dict_items(cfg.get("inhibit_rules"))
    ]
    for pos, (i, src_a, tgt_a, equal_a) in enumerate(rules):
        for j, src_b, tgt_b, equal_b in rules[pos + 1:]:
            # each rule's source alert is the other rule's target
            if not (_same_alert(src_a, tgt_b) and _same_alert(src_b, tgt_a)):
                continue
            # x fires for A and is muted by B, y the other way round; each rule mutes only
            # when the two alerts agree on its 'equal' labels
            x, y = {**src_a, **tgt_b}, {**src_b, **tgt_a}
            if _can_agree(equal_a, x, y) and _can_agree(equal_b, x, y):
                out.append(Finding(
                    WARN, "circular-inhibition",
                    f"inhibit_rules[{i}] and inhibit_rules[{j}] may silence each other — "
                    f"when both conditions fire simultaneously, neither alert will be delivered.",
                    f"inhibit_rules[{i}]",
                ))
    return out


# CHECK 12: continue:true on the last sibling (no effect)
def check_useless_continue(cfg):
    out = []
    route = _root_route(cfg)
    if not route:
        return out

    def scan(node, parent_path):
        siblings = _dict_items(node.get("routes"))
        for pos, (i, child) in enumerate(siblings):
            path = f"{parent_path}.routes[{i}]"
            if child.get("continue") is True and pos == len(siblings) - 1:
                out.append(Finding(
                    INFO, "useless-continue",
                    "continue:true on the last sibling route has no effect — "
                    "there are no subsequent routes to continue to.",
                    path,
                ))
            scan(child, path)

    scan(route, "route")
    return out


# CHECK 13: group_wait longer than group_interval
def check_group_wait(cfg):
    out = []
    route = _root_route(cfg)
    if not route:
        return out
    for path, eff in _walk_timing(route):
        gw, gi = eff["group_wait"], eff["group_interval"]
        if gw[1] > gi[1] and path in (gw[2], gi[2]):
            out.append(Finding(
                WARN, "wait-exceeds-interval",
                f"group_wait ({_describe_timing(gw, path)}) is longer than "
                f"group_interval ({_describe_timing(gi, path)}). "
                f"The first notification for a new group then takes longer than any later "
                f"update to it; group_wait is usually the shorter of the two.",
                path,
            ))
    return out


# CHECK 14: route tree deeper than MAX_DEPTH levels
_MAX_ROUTE_DEPTH = 5

def check_deep_nesting(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    route = _root_route(cfg)
    if not route:
        return out

    def scan(node: dict, path: str, depth: int) -> None:
        if depth > _MAX_ROUTE_DEPTH:
            out.append(Finding(
                INFO, "deep-nesting",
                f"Route tree is {depth} levels deep (>{_MAX_ROUTE_DEPTH}). "
                f"Deeply nested routing is hard to reason about and maintain.",
                path,
            ))
            return
        for i, child in _dict_items(node.get("routes")):
            scan(child, f"{path}.routes[{i}]", depth + 1)

    scan(route, "route", 0)
    return out


# CHECK 15: email_configs without smtp_smarthost
def check_email_smarthost(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    global_smarthost = (cfg.get("global") or {}).get("smtp_smarthost")
    for r in _receivers(cfg):
        for i, ec in _dict_items(r.get("email_configs")):
            if not ec.get("smarthost") and not global_smarthost:
                out.append(Finding(
                    ERROR, "email-no-smarthost",
                    f"email_configs entry in receiver '{r.get('name')}' has no 'smarthost' "
                    f"and global.smtp_smarthost is not set. "
                    f"Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].email_configs[{i}]",
                ))
    return out


# CHECK 16: webhook_configs without url or url_file
def check_webhook_no_url(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    for r in _receivers(cfg):
        name = r.get("name")
        for i, wh in _dict_items(r.get("webhook_configs")):
            if not wh.get("url") and not wh.get("url_file"):
                out.append(Finding(
                    ERROR, "webhook-no-url",
                    f"webhook_configs[{i}] in receiver '{name}' has no 'url' or 'url_file'. "
                    f"Alertmanager refuses to load this config.",
                    f"receivers[{name}].webhook_configs[{i}]",
                ))
    return out


# CHECK 17: pagerduty_configs without routing_key / service_key (or file variants)
def check_pagerduty_no_routing_key(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    for r in _receivers(cfg):
        for i, pd in _dict_items(r.get("pagerduty_configs")):
            has_key = any(pd.get(k) for k in (
                "routing_key", "routing_key_file", "service_key", "service_key_file"
            ))
            if not has_key:
                out.append(Finding(
                    ERROR, "pagerduty-no-routing-key",
                    f"pagerduty_configs[{i}] in receiver '{r.get('name')}' has no 'routing_key', "
                    f"'routing_key_file', 'service_key' or 'service_key_file'. "
                    f"Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].pagerduty_configs[{i}]",
                ))
    return out


# CHECK 18: slack_configs without api_url (and no global.slack_api_url)
def check_slack_no_api_url(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    g = cfg.get("global") or {}
    global_url = g.get("slack_api_url") or g.get("slack_api_url_file")
    for r in _receivers(cfg):
        for i, sl in _dict_items(r.get("slack_configs")):
            where = f"receivers[{r.get('name')}].slack_configs[{i}]"
            if sl.get("api_url") == "":
                # an empty URL is not "unset": it overrides the global one and fails to load
                out.append(Finding(
                    ERROR, "slack-no-api-url",
                    f"slack_configs[{i}] in receiver '{r.get('name')}' has an empty 'api_url'. "
                    f"Alertmanager rejects it as a URL instead of using global.slack_api_url.",
                    where,
                ))
            elif not sl.get("api_url") and not sl.get("api_url_file") and not global_url:
                out.append(Finding(
                    ERROR, "slack-no-api-url",
                    f"slack_configs[{i}] in receiver '{r.get('name')}' has no 'api_url' or "
                    f"'api_url_file', and global.slack_api_url is not set. "
                    f"Alertmanager refuses to load this config.",
                    where,
                ))
    return out


# CHECK 19: opsgenie_configs without api_key (no global fallback either)
def check_opsgenie_no_api_key(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    g = cfg.get("global") or {}
    global_key = g.get("opsgenie_api_key") or g.get("opsgenie_api_key_file")
    for r in _receivers(cfg):
        for i, og in _dict_items(r.get("opsgenie_configs")):
            if not og.get("api_key") and not og.get("api_key_file") and not global_key:
                out.append(Finding(
                    ERROR, "opsgenie-no-api-key",
                    f"opsgenie_configs[{i}] in receiver '{r.get('name')}' has no 'api_key' or "
                    f"'api_key_file', and global.opsgenie_api_key is not set. "
                    f"Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].opsgenie_configs[{i}]",
                ))
    return out


# CHECK 20: msteams_configs without webhook_url or webhook_url_file
def check_msteams_no_webhook_url(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    for r in _receivers(cfg):
        for i, ms in _dict_items(r.get("msteams_configs")):
            if not ms.get("webhook_url") and not ms.get("webhook_url_file"):
                out.append(Finding(
                    ERROR, "msteams-no-webhook-url",
                    f"msteams_configs[{i}] in receiver '{r.get('name')}' has no 'webhook_url' or "
                    f"'webhook_url_file'. Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].msteams_configs[{i}]",
                ))
    return out


# CHECK 21: two sibling routes with identical matchers
def check_route_match_collision(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    route = _root_route(cfg)
    if not route:
        return out

    def scan(node, parent_path):
        seen: dict = {}
        for i, child in _dict_items(node.get("routes")):
            path = f"{parent_path}.routes[{i}]"
            # match:, match_re: and matchers: spellings of the same matcher compare equal
            key = frozenset(_matchers(child))
            if not _is_catch_all(key):  # catch-alls are reported by unreachable-route
                if key in seen:
                    prev = seen[key]
                    out.append(Finding(
                        WARN, "route-match-collision",
                        f"Matchers are identical to {prev} — this route will never "
                        f"receive alerts because the earlier sibling always matches first.",
                        path,
                    ))
                elif not child.get("continue"):
                    # with continue:true the alert still reaches later identical siblings
                    seen[key] = path
            scan(child, path)

    scan(route, "route")
    return out


# CHECK 22: templates: references files that do not exist on disk
def check_template_files(cfg: dict, basedir: str) -> List[Finding]:
    """
    Relative paths are resolved against the config file's directory, as Alertmanager
    does. Absolute paths (e.g. /etc/alertmanager/templates/*.tmpl) point into the
    Alertmanager host or container, not wherever amlint runs, so they aren't checked.
    Alertmanager itself starts fine when a path matches nothing; it just loads no
    templates from it, and notifications that use them fail to render.
    """
    out: List[Finding] = []
    templates = cfg.get("templates")
    for i, tpl in enumerate(templates if isinstance(templates, list) else []):
        if not isinstance(tpl, str) or os.path.isabs(tpl):
            continue
        if _glob.glob(os.path.join(basedir, tpl)):
            continue
        is_glob = any(c in tpl for c in "*?[")
        if is_glob:
            out.append(Finding(
                WARN, "template-file-missing",
                f"templates glob '{tpl}' matches no files (relative to the config file). "
                f"Alertmanager loads no templates from it, so notifications that use "
                f"templates defined there fail to render.",
                f"templates[{i}]",
            ))
        else:
            out.append(Finding(
                ERROR, "template-file-missing",
                f"Template file '{tpl}' does not exist (relative to the config file). "
                f"Alertmanager loads nothing from it, so notifications that use its "
                f"templates fail to render.",
                f"templates[{i}]",
            ))
    return out


def check_bundled_templates(cfg: dict, bundled) -> List[Finding]:
    """
    templates: entries checked against the template files that ship inside the input (the
    other keys of a Kubernetes Secret, Helm alertmanager.templateFiles) rather than files on
    disk. Only entries in the directory Alertmanager reads those files from are checked. A
    glob that matches nothing is only reported when some template files do ship: the
    kube-prometheus-stack default (`*.tmpl` and no templateFiles) loads nothing on purpose.
    """
    out: List[Finding] = []
    if bundled.directory is None:
        return out
    names = sorted(bundled.names)
    listing = ", ".join(names)
    templates = cfg.get("templates")
    for i, tpl in enumerate(templates if isinstance(templates, list) else []):
        if not isinstance(tpl, str) or posixpath.normpath(posixpath.dirname(tpl) or ".") \
                != bundled.directory:
            continue
        # Go's filepath.Match negates a class with ^, fnmatch with !
        pattern = posixpath.basename(tpl).replace("[^", "[!")
        if any(fnmatch.fnmatchcase(name, pattern) for name in names):
            continue
        if any(c in pattern for c in "*?["):
            if names:
                out.append(Finding(
                    WARN, "template-file-missing",
                    f"templates glob '{tpl}' matches none of the template files in "
                    f"{bundled.source} ({listing}). Alertmanager loads no templates from it, "
                    f"so notifications that use templates defined there fail to render.",
                    f"templates[{i}]",
                ))
        else:
            has = f" ({listing})" if names else " (it has none)"
            out.append(Finding(
                ERROR, "template-file-missing",
                f"Template file '{tpl}' is not one of the template files in "
                f"{bundled.source}{has}. Alertmanager loads nothing from it, so "
                f"notifications that use its templates fail to render.",
                f"templates[{i}]",
            ))
    return out


# CHECK 23: global.resolve_timeout not set — Alertmanager default (5m) may surprise
def check_global_resolve_timeout(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    if not (cfg.get("global") or {}).get("resolve_timeout"):
        out.append(Finding(
            INFO, "global-resolve-timeout-missing",
            "global.resolve_timeout is not set, so Alertmanager uses 5m. It only applies to "
            "alerts sent without an end time; Prometheus always sets one.",
            "global",
        ))
    return out


# CHECK 24: telegram_configs without bot_token / bot_token_file
def check_telegram_no_bot_token(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    for r in _receivers(cfg):
        for i, tg in _dict_items(r.get("telegram_configs")):
            if not tg.get("bot_token") and not tg.get("bot_token_file"):
                out.append(Finding(
                    ERROR, "telegram-no-bot-token",
                    f"telegram_configs[{i}] in receiver '{r.get('name')}' has no 'bot_token' or "
                    f"'bot_token_file'. Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].telegram_configs[{i}]",
                ))
    return out


# CHECK 25: discord_configs without webhook_url / webhook_url_file
def check_discord_no_webhook_url(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    for r in _receivers(cfg):
        for i, dc in _dict_items(r.get("discord_configs")):
            if not dc.get("webhook_url") and not dc.get("webhook_url_file"):
                out.append(Finding(
                    ERROR, "discord-no-webhook-url",
                    f"discord_configs[{i}] in receiver '{r.get('name')}' has no 'webhook_url' or "
                    f"'webhook_url_file'. Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].discord_configs[{i}]",
                ))
    return out


# CHECK 26: victorops_configs without api_key (no global fallback either)
def check_victorops_no_api_key(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    g = cfg.get("global") or {}
    global_key = g.get("victorops_api_key") or g.get("victorops_api_key_file")
    for r in _receivers(cfg):
        for i, vo in _dict_items(r.get("victorops_configs")):
            if not vo.get("api_key") and not vo.get("api_key_file") and not global_key:
                out.append(Finding(
                    ERROR, "victorops-no-api-key",
                    f"victorops_configs[{i}] in receiver '{r.get('name')}' has no 'api_key' or "
                    f"'api_key_file', and global.victorops_api_key is not set. "
                    f"Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].victorops_configs[{i}]",
                ))
    return out


# CHECK 27: wechat_configs without corp_id (no global fallback either)
def check_wechat_no_corp_id(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    global_corp_id = (cfg.get("global") or {}).get("wechat_api_corp_id")
    for r in _receivers(cfg):
        for i, wc in _dict_items(r.get("wechat_configs")):
            if not wc.get("corp_id") and not global_corp_id:
                out.append(Finding(
                    ERROR, "wechat-no-corp-id",
                    f"wechat_configs[{i}] in receiver '{r.get('name')}' has no 'corp_id', and "
                    f"global.wechat_api_corp_id is not set. "
                    f"Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].wechat_configs[{i}]",
                ))
    return out


# CHECK 28: sns_configs missing all of topic_arn / phone_number / target_arn
def check_sns_no_target(cfg: dict) -> List[Finding]:
    """
    SNS needs a destination: a topic ARN, a phone number (SMS) or a mobile platform
    endpoint ARN. Alertmanager refuses to load an sns_configs entry with none of them.
    """
    out: List[Finding] = []
    for r in _receivers(cfg):
        for i, sns in _dict_items(r.get("sns_configs")):
            if not any(sns.get(k) for k in ("topic_arn", "phone_number", "target_arn")):
                out.append(Finding(
                    ERROR, "sns-no-target",
                    f"sns_configs[{i}] in receiver '{r.get('name')}' has none of 'topic_arn', "
                    f"'phone_number', or 'target_arn' set. Set one of them; "
                    f"Alertmanager refuses to load this config.",
                    f"receivers[{r.get('name')}].sns_configs[{i}]",
                ))
    return out


# CHECK 29: root route breaks a rule Alertmanager enforces when loading the config
def check_root_route(cfg: dict) -> List[Finding]:
    out: List[Finding] = []
    route = _root_route(cfg)
    if not route:
        return out
    problems = []
    if not route.get("receiver"):
        problems.append("has no 'receiver' — the root route must name the default receiver")
    if _matchers(route):
        problems.append("has matchers — the root route must match every alert")
    if route.get("continue"):
        problems.append("sets 'continue' — the root route has no siblings to continue to")
    for key in ("mute_time_intervals", "active_time_intervals"):
        if route.get(key):
            problems.append(f"sets '{key}' — only child routes may use time intervals")
    for problem in problems:
        out.append(Finding(
            ERROR, "invalid-root-route",
            f"Root route {problem}. Alertmanager will refuse to load this config.",
            "route",
        ))
    return out


# CHECK 30: sibling route that an earlier, broader sibling always matches first
def check_shadowed_routes(cfg: dict) -> List[Finding]:
    """
    If every alert this route matches also matches an earlier sibling without
    continue:true, the alert stops there first. Regex and negative matchers count
    (severity="critical" implies severity=~"warning|critical"), and so do the parents'
    matchers, which every alert reaching these siblings matched; only implications
    amlint can prove are reported (see implication.py). Identical matchers are left to
    route-match-collision and catch-alls to unreachable-route, so each dead route is
    reported by one check.
    """
    from .implication import implies  # imported here: implication.py builds on this module

    out: List[Finding] = []
    route = _root_route(cfg)
    if not route:
        return out

    def scan(node, parent_path, above: List[Matcher]):
        # earlier siblings that stop evaluation when they match
        earlier: List[Tuple[str, FrozenSet[Matcher]]] = []
        for i, child in _dict_items(node.get("routes")):
            path = f"{parent_path}.routes[{i}]"
            key = frozenset(_matchers(child))
            reaching = above + list(key)
            covering = [(prev_path, prev) for prev_path, prev in earlier
                        if implies(reaching, prev)]
            if covering and all(prev != key for _, prev in covering):
                out.append(Finding(
                    WARN, "shadowed-route",
                    f"Earlier sibling {covering[0][0]} matches every alert this route "
                    f"matches and has no continue:true — this route will never receive "
                    f"alerts because the earlier sibling always matches first.",
                    path,
                ))
            if not child.get("continue") and not _is_catch_all(key):
                earlier.append((path, key))
            scan(child, path, reaching)

    scan(route, "route", _matchers(route))
    return out


def written_matcher(label: str, op: str, value: str) -> Optional[str]:
    """A matchers: entry for (label, op, value) that Alertmanager reads back as exactly that,
    with both of its parsers where possible, or None if there is no such entry."""
    if not _LEGACY_LABEL_NAME.fullmatch(label):
        return None
    want = [(label, op, value)]
    for quote in (_go_quote, _classic_quote):
        entry = f"{label}{op}{quote(value)}"
        if _classic_matchers(entry) == want and _utf8_matchers(entry) == want:
            return entry
    for quote in (_classic_quote, _go_quote):  # read the same way at least now
        entry = f"{label}{op}{quote(value)}"
        if _parse_matcher_entry(entry) == tuple(want):
            return entry
    return None


def legacy_matchers(node: dict, prefix: str = "") -> Optional[List[str]]:
    """The match: and match_re: maps of a route (or of one side of an inhibit rule) as
    matchers: entries, or None if one of them can't be written as an entry."""
    out = []
    for key, op in (("match", "="), ("match_re", "=~")):
        value = node.get(prefix + key)
        if value is None:
            continue
        if not isinstance(value, dict):
            return None
        for label, v in value.items():
            if v is None and key == "match_re":
                return None  # Alertmanager rejects it (bad-regex); "" would accept it
            entry = written_matcher(_scalar(label), op, _scalar(v))
            if entry is None:
                return None
            out.append(entry)
    return out


# CHECK 39: match: / match_re: and the inhibit rule spellings, deprecated since 0.22
def check_deprecated_match(cfg: dict) -> List[Finding]:
    """matchers: replaced match: and match_re: in Alertmanager 0.22. The old keys still work,
    and the root route takes neither (invalid-root-route reports that)."""
    out: List[Finding] = []
    for node, where, prefix in _matcher_nodes(cfg):
        keys = [prefix + k for k in ("match", "match_re") if prefix + k in node]
        if not keys or where == "route":
            continue
        new = prefix + "matchers"
        entries = legacy_matchers(node, prefix)
        said = " and ".join(f"{k}:" for k in keys)
        msg = (f"{said} {'is' if len(keys) == 1 else 'are'} deprecated: Alertmanager 0.22 "
               f"replaced {'it' if len(keys) == 1 else 'them'} with {new}:.")
        if entries:
            ours = ", ".join(entries)
            if node.get(new):
                msg += f" Add {ours} to its {new}: instead"
            else:
                msg += f" Write {new}: [{ours}] instead"
            msg += "; `amlint fix` can do it for you."
        out.append(Finding(INFO, "deprecated-match", msg, f"{where}.{keys[0]}"))
    return out


# CHECK 40: top-level mute_time_intervals:, deprecated since 0.24
def check_deprecated_mute_time_intervals(cfg: dict) -> List[Finding]:
    """time_intervals: replaced the top-level mute_time_intervals: in Alertmanager 0.24. A
    route's own mute_time_intervals: key is not deprecated."""
    if "mute_time_intervals" not in cfg:
        return []
    if "time_intervals" in cfg:
        how = ("Move its entries into the time_intervals: list; routes refer to them by name "
               "either way.")
    else:
        how = ("Rename the key to time_intervals:; routes refer to the intervals by name either "
               "way. `amlint fix` renames it for you.")
    return [Finding(
        INFO, "deprecated-mute-time-intervals",
        "The top-level mute_time_intervals: is deprecated: Alertmanager 0.24 replaced it with "
        f"time_intervals:, which both mute_time_intervals: and active_time_intervals: of a "
        f"route can use. {how}",
        "mute_time_intervals",
    )]


# Fields that hold a secret: (the field that reads it from a file instead, or None if there
# is none; the first Alertmanager version with that field, None for 0.25 and earlier). A
# webhook or incident.io url is a secret only when it carries credentials (_url_secret).
_SECRET_FIELDS = {
    "global": {
        "slack_api_url": ("slack_api_url_file", None),
        "slack_app_token": ("slack_app_token_file", "0.30"),
        "opsgenie_api_key": ("opsgenie_api_key_file", None),
        "victorops_api_key": ("victorops_api_key_file", None),
        "smtp_auth_password": ("smtp_auth_password_file", None),
        "smtp_auth_secret": ("smtp_auth_secret_file", "0.31"),
        "wechat_api_secret": ("wechat_api_secret_file", "0.31"),
        "telegram_bot_token": ("telegram_bot_token_file", "0.31"),
        "rocketchat_token": ("rocketchat_token_file", "0.28"),
        "rocketchat_token_id": ("rocketchat_token_id_file", "0.28"),
        "mattermost_webhook_url": ("mattermost_webhook_url_file", "0.32"),
    },
    "slack_configs": {"api_url": ("api_url_file", None), "app_token": ("app_token_file", "0.30")},
    "pagerduty_configs": {"routing_key": ("routing_key_file", None),
                          "service_key": ("service_key_file", None)},
    "opsgenie_configs": {"api_key": ("api_key_file", None)},
    "victorops_configs": {"api_key": ("api_key_file", None)},
    "pushover_configs": {"user_key": ("user_key_file", "0.26"), "token": ("token_file", "0.26")},
    "telegram_configs": {"bot_token": ("bot_token_file", "0.26")},
    "discord_configs": {"webhook_url": ("webhook_url_file", "0.27")},
    "msteams_configs": {"webhook_url": ("webhook_url_file", "0.27")},
    "msteamsv2_configs": {"webhook_url": ("webhook_url_file", "0.28")},
    "mattermost_configs": {"webhook_url": ("webhook_url_file", "0.30")},
    "email_configs": {"auth_password": ("auth_password_file", None),
                      "auth_secret": ("auth_secret_file", "0.31")},
    "wechat_configs": {"api_secret": ("api_secret_file", "0.31")},
    "rocketchat_configs": {"token": ("token_file", "0.28"), "token_id": ("token_id_file", "0.28")},
    "incidentio_configs": {"url": ("url_file", "0.29"),
                           "alert_source_token": ("alert_source_token_file", "0.29")},
    "webhook_configs": {"url": ("url_file", "0.26")},
    "sns_configs": {"sigv4.secret_key": (None, None)},
}
# The same in any http_config:, keyed by the path below it.
_HTTP_SECRET_FIELDS = {
    ("basic_auth", "password"): "password_file",
    ("authorization", "credentials"): "credentials_file",
    ("bearer_token",): "bearer_token_file",
    ("oauth2", "client_secret"): "client_secret_file",
}
# Words in a value that is only a stand-in for the secret, as in docs and examples.
_PLACEHOLDER = re.compile(
    r"<[^>]*>|\$\{|\$\(|\{\{|\.\.\.|x{4,}|example|change[-_ ]?me|replace|redacted|dummy|"
    r"placeholder|your[-_ ]|todo|fixme|secret_here|insert|\$__\w+\{|^\$[A-Za-z_]\w*$|"
    r"ABC-DEF1234ghIkl",  # the bot token in Telegram's docs
    re.IGNORECASE,
)
# Query parameters and hosts that make a webhook URL a credential.
_URL_SECRET_PARAM = re.compile(
    r"(^|_)(token|key|apikey|secret|sig|signature|password|passwd|pass|auth|code)$", re.IGNORECASE)
_URL_SECRET_HOSTS = ("hooks.slack.com", "discord.com", "discordapp.com", "webhook.office.com",
                     "outlook.office.com", "api.telegram.org", "logic.azure.com",
                     "alert.victorops.com")


# Words in a key or password that is only an example (mysecret, token123, test-password).
_EXAMPLE_WORD = re.compile(r"secret|passw|token|api_?key|api-key|sample|test|demo|fake|"
                           r"precious", re.IGNORECASE)


def _placeholder(value: str, url: bool = False) -> bool:
    """Whether a value only stands in for a secret. A key or password also does when it
    names itself (mysecret), is short, or is one plain word: real ones are random."""
    if not value.strip() or _PLACEHOLDER.search(value):
        return True
    if url:
        return False
    return bool(_EXAMPLE_WORD.search(value)) or len(value) < 8 or \
        (value.isalpha() and len(value) < 16)


def _token_like(text: str, size: int = 8) -> bool:
    """A random-looking token, not a word: TOKEN, x and services aren't."""
    return len(text) >= size and not text.isalpha() and not _placeholder(text)


def _url_secret(url: str) -> Optional[str]:
    """What makes a URL a credential, or None: a password, a token in the path of a
    webhook service (or after /hooks/ on any host, as Mattermost has it), or a parameter
    such as token=."""
    from urllib.parse import parse_qsl, unquote, urlsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.password and not _placeholder(unquote(parts.password), url=True):
        return "a password"
    segments = [unquote(seg) for seg in parts.path.split("/") if seg]
    if any(host == h or host.endswith("." + h) for h in _URL_SECRET_HOSTS) and \
            any(_token_like(seg) for seg in segments):
        return "a webhook token"
    if any(seg.lower() in ("hooks", "webhook", "webhooks") and _token_like(nxt, 20)
           for seg, nxt in zip(segments, segments[1:])):
        return "a webhook token"
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if value and _URL_SECRET_PARAM.search(name) and not _placeholder(value, url=True):
            return f"a '{name}' parameter"
    return None


def _secret_problem(section: str, field: str, value) -> Optional[str]:
    """Why the value of `field` is a secret in plain text, or None."""
    url = field in ("url", "slack_api_url", "api_url", "webhook_url", "mattermost_webhook_url")
    if not isinstance(value, str) or _placeholder(value, url):
        return None
    if url:
        what = _url_secret(value)
        return None if what is None else f"a URL with {what} in it"
    return "a secret"


# CHECK 41: an API key, token, password or webhook URL with a token, written into the config
# Grafana contact point types (grafana/alerting receivers/*/v1/config.go), by their type in
# lower case: the settings that hold a secret, and whether that setting is a URL.
_GRAFANA_SECRETS = {
    "slack": {"url": True, "token": False}, "pagerduty": {"integrationKey": False},
    "webhook": {"password": False, "authorization_credentials": False,
                "hmacConfig.secret": False, "tlsConfig.clientKey": False},
    "telegram": {"bottoken": False}, "discord": {"url": True}, "opsgenie": {"apiKey": False},
    "googlechat": {"url": True}, "victorops": {"url": True},
    "pushover": {"userKey": False, "apiToken": False},
    "prometheus-alertmanager": {"basicAuthPassword": False}, "sensugo": {"apikey": False},
    "threema": {"api_secret": False}, "kafka": {"password": False},
    "mqtt": {"password": False, "tlsConfig.clientKey": False},
    "oncall": {"password": False, "authorization_credentials": False},
    "sns": {"sigv4.secret_key": False}, "jira": {"api_token": False, "password": False},
    "wecom": {"url": True, "secret": False}, "dingding": {"url": True}, "line": {"token": False},
    "webex": {"bot_token": False},
}
# The settings each type needs: any one of the alternatives, all of whose settings are set.
_GRAFANA_REQUIRED = {
    "slack": [("url",), ("token", "recipient")], "email": [("addresses",)],
    "pagerduty": [("integrationKey",)], "webhook": [("url",)], "teams": [("url",)],
    "telegram": [("bottoken", "chatid")], "discord": [("url",)], "opsgenie": [("apiKey",)],
    "googlechat": [("url",)], "victorops": [("url",)], "pushover": [("userKey", "apiToken")],
    "prometheus-alertmanager": [("url",)], "sensugo": [("url", "apikey")],
    "kafka": [("kafkaRestProxy", "kafkaTopic")], "mqtt": [("brokerUrl", "topic")],
    "oncall": [("url",)], "sns": [("topic_arn",), ("target_arn",), ("phone_number",)],
    "jira": [("api_url", "project", "issue_type", "api_token"),
             ("api_url", "project", "issue_type", "user", "password")],
    "threema": [("gateway_id", "recipient_id", "api_secret")], "line": [("token",)],
    "dingding": [("url",)], "wecom": [("url",), ("secret", "agent_id", "corp_id")],
    "webex": [()], "wechat": [()],
}
_GRAFANA_ALIASES = {"msteams": "teams", "msteamsv2": "teams"}


def _grafana_type(value) -> str:
    typ = _scalar(value).strip().lower()
    return _GRAFANA_ALIASES.get(typ, typ)


def _setting(settings, path: str):
    for key in path.split("."):
        settings = settings.get(key) if isinstance(settings, dict) else None
    return settings


def _grafana_integrations(cfg: dict):
    """(where, contact point name, type, settings, secure field names) of each integration
    of a Grafana contact point."""
    for r in _receivers(cfg):
        for i, entry in _dict_items(r.get("grafana_managed_receiver_configs")):
            secure = entry.get("secureFields")
            yield (f"receivers[{r.get('name')}].grafana_managed_receiver_configs[{i}]",
                   r.get("name"), _grafana_type(entry.get("type")), entry.get("settings"),
                   {k for k, v in secure.items() if v} if isinstance(secure, dict) else set())


# CHECK 49: a Grafana contact point Grafana refuses
def check_grafana_contact_points(cfg: dict) -> List[Finding]:
    """A type Grafana doesn't have, or settings it requires that are missing. Grafana checks
    them when it provisions or saves the contact point."""
    out: List[Finding] = []
    for where, name, typ, settings, secure in _grafana_integrations(cfg):
        if typ not in _GRAFANA_REQUIRED:
            known = difflib_close(typ, sorted(_GRAFANA_REQUIRED) + sorted(_GRAFANA_ALIASES))
            out.append(Finding(
                ERROR, "grafana-contact-point",
                f"Contact point '{name}' has an integration of type '{typ}', which Grafana "
                f"doesn't have{known}. Grafana refuses to provision or save it.",
                where,
            ))
            continue
        settings = settings if isinstance(settings, dict) else {}

        def has(key: str) -> bool:
            value = _setting(settings, key)
            return key in secure or (value not in (None, "", [], {})
                                     and not (isinstance(value, str) and not value.strip()))

        options = _GRAFANA_REQUIRED[typ]
        if any(all(has(k) for k in option) for option in options):
            continue
        missing = [k for k in options[0] if not has(k)]
        need = " or ".join(" and ".join(option) for option in options)
        out.append(Finding(
            ERROR, "grafana-contact-point",
            f"Contact point '{name}': its {typ} integration has no {', '.join(missing)} "
            f"setting{'s' if len(missing) > 1 else ''} (it needs {need}). Grafana refuses "
            f"to provision or save it.",
            where + ".settings",
        ))
    return out


def difflib_close(word: str, words: List[str]) -> str:
    import difflib
    close = difflib.get_close_matches(word, words, n=1, cutoff=0.7)
    return f" (did you mean '{close[0]}'?)" if close else ""


def check_plaintext_secrets(cfg: dict) -> List[Finding]:
    """Anyone who can read the config, or the repository it's kept in, can use these. Values
    that only stand in for the secret (<secret>, ${VAR}, $(VAR), {{ ... }}, example values)
    are skipped, and so is a Slack api_url that isn't a webhook (chat.postMessage)."""
    out: List[Finding] = []

    def report(where: str, field: str, problem: str, file_field: Optional[str],
               since: Optional[str] = None) -> None:
        if file_field == "$__file":
            how = ("Grafana's provisioning can read it from the environment or a file instead: "
                   "$__env{VAR} or $__file{/path/to/secret}.")
        elif file_field and since and current().lacks(int(since.split(".")[1])):
            how = (f"Alertmanager {since} and later can read it from {file_field}. Until then keep "
                   f"this config where secrets belong, such as a Kubernetes Secret.")
        elif file_field:
            newer = f" (Alertmanager {since} and later)" if since else ""
            how = (f"Put it in a file Alertmanager can read and set {file_field}{newer} to "
                   f"that path instead.")
        else:
            how = ("It can't be read from a file, so keep this config where secrets belong, "
                   "such as a Kubernetes Secret, not in version control.")
        out.append(Finding(
            WARN, "plaintext-secret",
            f"{field} is {problem}, written into the config in plain text. Anyone who can "
            f"read the config, or the repository it's kept in, can use it. {how}",
            where,
        ))

    def http_config(node, where: str) -> None:
        if not isinstance(node, dict):
            return
        for path, file_field in _HTTP_SECRET_FIELDS.items():
            parent = node
            for key in path[:-1]:
                parent = parent.get(key) if isinstance(parent, dict) else None
            if not isinstance(parent, dict):
                continue
            value = parent.get(path[-1])
            if isinstance(value, str) and not _placeholder(value):
                field = ".".join(path)
                report(f"{where}.{field}", f"http_config.{field}", "a secret", file_field)

    g = cfg.get("global")
    if isinstance(g, dict):
        for field, (file_field, since) in _SECRET_FIELDS["global"].items():
            problem = _secret_problem("global", field, g.get(field))
            if problem:
                report(f"global.{field}", f"global.{field}", problem, file_field, since)
        http_config(g.get("http_config"), "global.http_config")
    for r in _receivers(cfg):
        for section, fields in _SECRET_FIELDS.items():
            if section == "global":
                continue
            for i, entry in _dict_items(r.get(section)):
                where = f"receivers[{r.get('name')}].{section}[{i}]"
                for field, (file_field, since) in fields.items():
                    value = entry
                    for key in field.split("."):
                        value = value.get(key) if isinstance(value, dict) else None
                    problem = _secret_problem(section, field, value)
                    if problem:
                        report(f"{where}.{field}", f"{section}[{i}].{field} in receiver "
                               f"'{r.get('name')}'", problem, file_field, since)
                http_config(entry.get("http_config"), f"{where}.http_config")
    for where, name, typ, settings, _ in _grafana_integrations(cfg):
        for field, is_url in _GRAFANA_SECRETS.get(typ, {}).items():
            value = _setting(settings, field)
            if not isinstance(value, str) or _placeholder(value, is_url):
                continue
            what = _url_secret(value) if is_url else "secret"
            if what is None:
                continue
            problem = f"a URL with {what} in it" if is_url else "a secret"
            report(f"{where}.settings.{field}", f"settings.{field} of the {typ} integration in "
                   f"contact point '{name}'", problem, "$__file")
    return out


def _time_intervals(cfg: dict) -> Dict[str, Tuple[str, Optional[list]]]:
    """name -> (path of the definition, its parsed entries or None if Alertmanager rejects
    them), for each uniquely named interval in either top-level list."""
    from .timeintervals import IntervalError, location_problem, parse_entry, reader_of
    out: Dict[str, Tuple[str, Optional[list]]] = {}
    seen: Set[str] = set()
    for key in ("mute_time_intervals", "time_intervals"):
        for i, ti in _dict_items(cfg.get(key)):
            name = _scalar(ti.get("name"))
            if not name or name in seen:
                out.pop(name, None)
                seen.add(name)
                continue
            seen.add(name)
            entries: Optional[list] = []
            items = ti.get("time_intervals")
            for item in items if isinstance(items, list) else []:
                try:
                    entry = parse_entry(item, reader_of(ti))
                except IntervalError:
                    entries = None
                    break
                if entry.location is not None and location_problem(entry.location):
                    entries = None
                    break
                entries.append(entry)
            if items is not None and not isinstance(items, list):
                entries = None
            out[name] = (f"{key}[{i}]", entries)
    return out


def _interval_users(cfg: dict) -> List[Tuple[str, List[str], List[str]]]:
    """(path, mute names, active names) of each route that uses time intervals."""
    out = []
    route = _root_route(cfg)
    for node, path in _walk_routes(route) if route else ():
        names = []
        for key in ("mute_time_intervals", "active_time_intervals"):
            value = node.get(key)
            names.append([_scalar(n) for n in value] if isinstance(value, list) else [])
        if any(names):
            out.append((path, names[0], names[1]))
    return out


# CHECK 42: a time interval Alertmanager refuses to load
def check_bad_time_intervals(cfg: dict) -> List[Finding]:
    """What timeinterval.go and config.go reject at load time: a missing or repeated name,
    times, weekdays, days of the month, months and years it can't read or that end before
    they start (weekdays may wrap around), and a location that isn't in the time zone
    database. Grafana and the Prometheus operator read their own a little differently."""
    from .timeintervals import (
        ALERTMANAGER,
        IntervalError,
        location_problem,
        parse_entry,
        reader_of,
    )
    out: List[Finding] = []
    seen: Set[str] = set()

    def report(ti: dict, where: str, what: str, since: Optional[str] = None) -> None:
        reader = reader_of(ti)
        refuses = (f"Alertmanager {since} and later refuse to load this config"
                   if since and reader is ALERTMANAGER else reader.refuses)
        out.append(Finding(ERROR, "bad-time-interval", f"{what}. {refuses}.", where))

    for key in ("mute_time_intervals", "time_intervals"):
        kind = "mute time interval" if key == "mute_time_intervals" else "time interval"
        for i, ti in _dict_items(cfg.get(key)):
            where = f"{key}[{i}]"
            name = _scalar(ti.get("name"))
            if not name:
                report(ti, where, f"A {kind} has no name")
                continue
            if name in seen:
                report(ti, where, f"{kind.capitalize()} '{name}' is not unique: another one in "
                                  f"time_intervals: or mute_time_intervals: has the same name")
            seen.add(name)
            items = ti.get("time_intervals")
            if items is not None and not isinstance(items, list):
                report(ti, f"{where}.time_intervals", f"Time interval '{name}': time_intervals "
                                                      f"must be a list")
                continue
            for j, item in enumerate(items or []):
                at = f"{where}.time_intervals[{j}]"
                try:
                    entry = parse_entry(item, reader_of(ti))
                except IntervalError as e:
                    report(ti, f"{at}.{e.where}" if e.where else at,
                           f"Time interval '{name}': {e}", e.since)
                    continue
                problem = location_problem(entry.location) if entry.location else None
                if problem:
                    import difflib

                    from .timeintervals import _ZONES
                    hint = difflib.get_close_matches(entry.location, sorted(_ZONES or ()), n=1)
                    did = f" (did you mean '{hint[0]}'?)" if hint else ""
                    report(ti, f"{at}.location",
                           f"Time interval '{name}': location '{entry.location}' is not in the "
                           f"time zone database{did}: {problem}")
    return out


def _never_reason(entries: list, today) -> str:
    """Why an interval that is never active from `today` on never is, for messages."""
    if not entries:
        return ("it has no time_intervals: entries, and an interval without entries matches "
                "no time")
    if len(entries) > 1:
        return "none of its entries matches any day from today on"
    e = entries[0]
    for field in ("times", "weekdays", "days_of_month", "months", "years"):
        if getattr(e, field) == []:
            return f"its {field}: is an empty list, which matches nothing"
    if e.years is not None and all(end < today.year for _, end in e.years):
        return "every year it lists is over"
    if e.months is not None and all(begin > 12 or end < 1 for begin, end in e.months):
        return "its months: are not between 1 and 12"
    if e.days_of_month and e.months and e.weekdays is None and e.years is None:
        return "the days_of_month it lists don't exist in its months"
    return "no day matches its weekdays, days_of_month, months and years together"


def _today():
    """Today's date; a function so tests can fix it."""
    import datetime
    return datetime.date.today()


# CHECK 43: a time interval a route uses that is never active
def check_never_active_time_intervals(cfg: dict) -> List[Finding]:
    """Only intervals a route uses: as mute_time_intervals they never mute, and as
    active_time_intervals they stop the route from ever sending."""
    from .timeintervals import ever_active
    out: List[Finding] = []
    today = _today()
    users = _interval_users(cfg)
    for name, (where, entries) in _time_intervals(cfg).items():
        muted = [p for p, mute, _ in users if name in mute]
        active = [p for p, _, act in users if name in act]
        if entries is None or not (muted or active) or ever_active(entries, today):
            continue
        msg = f"Time interval '{name}' is never active: {_never_reason(entries, today)}."
        if muted:
            msg += f" Routes that mute with it are never muted ({', '.join(muted)})."
        if active:
            msg += (f" Routes active only during it never send a notification "
                    f"({', '.join(active)}).")
        out.append(Finding(WARN, "time-interval-never-active", msg, where))
    return out


# CHECK 44: a route whose time intervals leave no time to send
def check_always_muted_routes(cfg: dict) -> List[Finding]:
    """A mute interval that covers every minute (an entry with no fields, or times from
    00:00 to 24:00 on every day), or mute and active intervals that together leave no time.
    Intervals in different locations are only compared when one of them is always active.
    A route whose active intervals are all never active is left to
    time-interval-never-active, which names the interval."""
    from .timeintervals import always_active, ever_active, never_sends, same_location
    out: List[Finding] = []
    today = _today()
    defined = _time_intervals(cfg)
    for path, mute, active in _interval_users(cfg):
        names = mute + active
        if path == "route" or any(defined.get(n, ("", None))[1] is None for n in names):
            continue
        entries = {n: defined[n][1] for n in names}
        if active and not any(ever_active(entries[n], today) for n in active):
            continue
        always = [n for n in mute if always_active(entries[n])]
        if always:
            why = f"its mute_time_intervals '{always[0]}' covers every minute of every day"
        elif same_location(entries) and never_sends([entries[n] for n in mute],
                                                    [entries[n] for n in active], today):
            why = ("its mute_time_intervals cover every time its active_time_intervals allow"
                   if active else "its mute_time_intervals together cover every minute")
        else:
            continue
        out.append(Finding(
            WARN, "route-always-muted",
            f"This route never sends a notification: {why}. Alerts that end here reach "
            f"nobody. To drop them on purpose, send them to a receiver with no "
            f"integrations instead.",
            path,
        ))
    return out


ALL_CHECKS = [
    check_undefined_receivers,
    check_unused_receivers,
    check_dead_inhibitions,
    check_bad_regex,
    check_bad_match_label,
    check_bad_matcher,
    check_stripped_brace,
    check_unreachable_routes,
    check_groupby,
    check_duplicate_receivers,
    check_empty_receivers,
    check_undefined_time_intervals,
    check_timing,
    check_circular_inhibition,
    check_useless_continue,
    check_group_wait,
    check_deep_nesting,
    check_email_smarthost,
    check_webhook_no_url,
    check_pagerduty_no_routing_key,
    check_slack_no_api_url,
    check_opsgenie_no_api_key,
    check_msteams_no_webhook_url,
    check_route_match_collision,
    check_global_resolve_timeout,
    check_telegram_no_bot_token,
    check_discord_no_webhook_url,
    check_victorops_no_api_key,
    check_wechat_no_corp_id,
    check_sns_no_target,
    check_root_route,
    check_shadowed_routes,
    check_deprecated_match,
    check_deprecated_mute_time_intervals,
    check_plaintext_secrets,
    check_bad_time_intervals,
    check_never_active_time_intervals,
    check_always_muted_routes,
    check_grafana_contact_points,
]

_VALID_LEVELS = {ERROR, WARN, INFO}


def lint(cfg: dict, ignore=None, severity=None, only=None, basedir=None,
         rules=None, template_files=None, template_texts=None, policies=None,
         unreadable=None) -> List[Finding]:
    """Run every check. `rules`, the alerting rules from amlint.rules.load_rules, adds the
    checks against Prometheus rules. `template_files` (amlint.formats.BundledTemplates) are
    the template files that ship with the config; templates: is then checked against them
    instead of files under `basedir`. `template_texts` ({absolute path, normcase'd: text})
    is read instead of those template files on disk: an editor's unsaved changes. `policies`
    are the team's own rules, from amlint.policies.parse_policies. `unreadable` are the bad-value
    findings of a config that amlint.formats.load_input read; without them, lint looks for them."""
    if unreadable is None:
        from .values import readable  # builds on this module too
        cfg, unreadable = readable(cfg)
    findings: List[Finding] = list(unreadable)
    for check in ALL_CHECKS:
        findings.extend(check(cfg))
    if template_files is not None:
        findings.extend(check_bundled_templates(cfg, template_files))
    elif basedir is not None:
        findings.extend(check_template_files(cfg, basedir))
    from .templates import check_templates, template_sources  # builds on this module
    sources = template_sources(cfg, None if template_files is not None else basedir,
                               template_files, template_texts)
    from .templates import GRAFANA, alertmanager
    grafana = template_files is not None and getattr(template_files, "grafana", False)
    findings.extend(check_templates(cfg, sources, GRAFANA if grafana else alertmanager()))
    if rules is not None:
        from .rules import check_rules  # imported here: rules.py builds on this module
        findings.extend(check_rules(cfg, rules))
    if policies:
        from .policies import check_policies  # builds on this module too
        findings.extend(check_policies(cfg, policies))
    if severity:
        for f in findings:
            if f.code in severity and severity[f.code] in _VALID_LEVELS:
                f.level = severity[f.code]
    order = {ERROR: 0, WARN: 1, INFO: 2}
    findings.sort(key=lambda f: order[f.level])
    if only:
        findings = [f for f in findings if f.code in only]
    if ignore:
        findings = [f for f in findings if f.code not in ignore]
    return findings
