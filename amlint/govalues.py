"""The values of a Go template: Alertmanager's notification data and what its functions return,
and how Go's fmt and encoding/json write them.

Go's string, int, float64 and bool are Python's own. A Go string is bytes, so a str here can
hold bytes that aren't UTF-8 as surrogate escapes.
"""

import json
import math
import re
from decimal import Decimal
from typing import Dict, Iterator, List, Optional, Tuple

from .gotime import MONTHS, WEEKDAYS, Duration, Time
from .target import current


class CannotRun(Exception):
    """Something amlint can't run, although Alertmanager may."""


class GoError(Exception):
    """What makes Alertmanager fail too."""


class _Nothing:
    def __init__(self, what: str) -> None:
        self.what = what

    def __repr__(self) -> str:
        return self.what

    def __bool__(self) -> bool:
        return False


INVALID = _Nothing("no value")  # reflect's zero Value: nothing at all
NIL = _Nothing("nil")           # an interface{} that holds nil


class Int64(int):
    pass


class Uint8(int):
    pass


class Month(int):
    def __str__(self) -> str:
        return MONTHS[self - 1] if 1 <= self <= 12 else f"%!Month({int(self)})"


class Weekday(int):
    def __str__(self) -> str:
        return WEEKDAYS[self] if 0 <= self <= 6 else f"%!Weekday({int(self)})"


class HTML(str):
    pass


class URL(str):
    pass


class KV(dict):
    """Labels or annotations. `missed` collects the names looked up in vain."""
    missed: Optional[set] = None

    def sorted_pairs(self) -> "Pairs":
        names = sorted(self)
        if "alertname" in self:
            names.remove("alertname")
            names.insert(0, "alertname")
        return Pairs(Pair(name, self[name]) for name in names)


class GoMap(dict):
    """map[string]any, from `dict`."""


class Slice(list):
    """`exact` is False when Go may have room for more elements than there are."""
    exact = True


class Strings(Slice):
    pass


class StringSlice(Slice):
    pass


class AnySlice(Slice):
    pass


class Pairs(Slice):
    pass


class AlertSlice(Slice):
    """[]template.Alert: what .Alerts.Firing and .Alerts.Resolved return."""


class Alerts(Slice):
    pass


class Struct:
    # (Go's name, attribute, JSON name) of each field, in order
    FIELDS: Tuple[Tuple[str, str, str], ...] = ()

    def values(self) -> Iterator[Tuple[str, str, object]]:
        for name, attribute, key in self.FIELDS:
            yield name, key, getattr(self, attribute)


class Pair(Struct):
    FIELDS = (("Name", "name", "Name"), ("Value", "value", "Value"))

    def __init__(self, name: str, value: str) -> None:
        self.name, self.value = name, value


class Alert(Struct):
    FIELDS = (("Status", "status", "status"), ("Labels", "labels", "labels"),
              ("Annotations", "annotations", "annotations"), ("StartsAt", "starts_at", "startsAt"),
              ("EndsAt", "ends_at", "endsAt"), ("GeneratorURL", "generator_url", "generatorURL"),
              ("Fingerprint", "fingerprint", "fingerprint"))

    def __init__(self, status: str, labels: KV, annotations: KV, starts_at: Time, ends_at: Time,
                 generator_url: str = "", fingerprint: str = "") -> None:
        self.status, self.labels, self.annotations = status, labels, annotations
        self.starts_at, self.ends_at = starts_at, ends_at
        self.generator_url, self.fingerprint = generator_url, fingerprint


class Data(Struct):
    FIELDS = (("Receiver", "receiver", "receiver"), ("Status", "status", "status"),
              ("Alerts", "alerts", "alerts"),
              ("NotificationReason", "reason", "notification_reason"),
              ("GroupLabels", "group_labels", "groupLabels"),
              ("CommonLabels", "common_labels", "commonLabels"),
              ("CommonAnnotations", "common_annotations", "commonAnnotations"),
              ("RouteLabels", "route_labels", "routeLabels"),
              ("ExternalURL", "external_url", "externalURL"))

    def __init__(self, receiver: str, status: str, alerts: Alerts, reason: str = "",
                 group_labels: Optional[KV] = None, common_labels: Optional[KV] = None,
                 common_annotations: Optional[KV] = None, route_labels: Optional[KV] = None,
                 external_url: str = "") -> None:
        self.receiver, self.status, self.alerts, self.reason = receiver, status, alerts, reason
        self.group_labels = KV() if group_labels is None else group_labels
        self.common_labels = KV() if common_labels is None else common_labels
        self.common_annotations = KV() if common_annotations is None else common_annotations
        self.route_labels = KV() if route_labels is None else route_labels
        self.external_url = external_url


_TYPES = {
    bool: "bool", int: "int", float: "float64", str: "string", Int64: "int64", Uint8: "uint8",
    Month: "time.Month", Weekday: "time.Weekday", Duration: "time.Duration", Time: "time.Time",
    HTML: "template.HTML", URL: "template.URL", KV: "template.KV",
    GoMap: "map[string]interface {}", Strings: "template.Strings", StringSlice: "[]string",
    AnySlice: "[]interface {}", Pairs: "template.Pairs", AlertSlice: "[]template.Alert",
    Alerts: "template.Alerts", Pair: "template.Pair", Alert: "template.Alert",
    Data: "*template.Data",
}


def type_name(value) -> str:
    return "interface {}" if value is NIL or value is INVALID else _TYPES[type(value)]


def to_bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def from_bytes(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


# ── fmt ────────────────────────────────────────────────────────────────

def text_of(value) -> Optional[str]:
    """What the String method of the value returns, or None when its type has none."""
    if isinstance(value, (KV, Pairs)) and current().lacks(26):
        return None
    if isinstance(value, KV):
        value = value.sorted_pairs()
    if isinstance(value, Pairs):
        return ", ".join(f"{p.name}={p.value}" for p in value)
    if isinstance(value, (Time, Duration, Month, Weekday)):
        return str(value)
    return None


def _shortest(value: float) -> Tuple[str, int]:
    """The shortest digits that read back as `value` (positive), and how many of them are
    before the decimal point."""
    _, digits, exponent = Decimal(repr(value)).as_tuple()
    text = "".join(map(str, digits)).lstrip("0") or "0"
    point = len(text) + exponent
    return text.rstrip("0") or "0", 1 if value == 0 else point


def format_float(value: float, verb: str = "g", precision: Optional[int] = None) -> str:
    """strconv.FormatFloat for the verbs e, f and g; a None precision is the shortest text."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "-Inf" if value < 0 else "+Inf"
    if precision is not None:
        # the same as C, but %g drops the trailing zeros there and here
        return f"%.{precision or (1 if verb == 'g' else 0)}{verb}" % value
    sign = "-" if math.copysign(1, value) < 0 else ""
    digits, point = _shortest(abs(value))
    exponent = point - 1
    if verb == "e" or verb == "g" and (exponent < -4 or exponent >= 6):
        text = digits[0] + ("." + digits[1:] if digits[1:] else "")
        return f"{sign}{text}e{'-' if exponent < 0 else '+'}{abs(exponent):02d}"
    if point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    whole = digits[:point].ljust(point, "0")
    return sign + whole + ("." + digits[point:] if digits[point:] else "")


def is_print(char: str) -> bool:
    """unicode.IsPrint."""
    return char == " " or char.isprintable() and not 0xDC80 <= ord(char) <= 0xDCFF


_ESCAPES = {"\a": "\\a", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t",
            "\v": "\\v", "\\": "\\\\"}


def quote(text: str, mark: str = '"', ascii_only: bool = False) -> str:
    """strconv.Quote."""
    out = []
    for char in text:
        code = ord(char)
        if char == mark:
            out.append("\\" + mark)
        elif char in _ESCAPES:
            out.append(_ESCAPES[char])
        elif is_print(char) and (code < 128 or not ascii_only):
            out.append(char)
        elif 0xDC80 <= code <= 0xDCFF:
            out.append(f"\\x{code - 0xDC00:02x}")
        elif code < 128:
            out.append(f"\\x{code:02x}")
        else:
            out.append(f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}")
    return mark + "".join(out) + mark


class _Printer:
    """The flags of one verb, and the values written with them."""

    def __init__(self, flags: str = "", width: Optional[int] = None,
                 precision: Optional[int] = None) -> None:
        self.plus, self.minus = "+" in flags, "-" in flags
        self.space, self.zero = " " in flags, "0" in flags
        self.width, self.precision = width, precision
        self.names = False   # %+v: with the names of the fields
        self.erroring = False

    def pad(self, text: str, zero: Optional[bool] = None) -> str:
        if not self.width:
            return text
        if self.minus:
            return text.ljust(self.width)
        return text.rjust(self.width, "0" if (self.zero if zero is None else zero) else " ")

    def arg(self, value, verb: str) -> str:
        """printArg."""
        if value is NIL or value is INVALID:
            return self.pad("<nil>") if verb in "Tv" else self.bad(value, verb)
        if verb == "T":
            return self.string(type_name(value), "s")
        return self.value(value, verb)

    def value(self, value, verb: str) -> str:
        """printValue, of a value or of one inside another."""
        if value is NIL:
            return "<nil>"
        if verb in "vsxXq" and not self.erroring:
            text = text_of(value)
            if text is not None:
                return self.string(text, verb)
        if isinstance(value, bool):
            return self.pad("true" if value else "false") if verb in "tv" else (
                self.bad(value, verb))
        if isinstance(value, int):
            return self.integer(value, verb)
        if isinstance(value, float):
            return self.float(value, verb)
        if isinstance(value, str):
            return self.string(value, verb)
        if isinstance(value, dict):
            return "map[" + " ".join(f"{self.value(k, verb)}:{self.value(value[k], verb)}"
                                     for k in sorted(value)) + "]"
        if isinstance(value, list):
            return "[" + " ".join(self.value(v, verb) for v in value) + "]"
        if isinstance(value, Data):
            raise CannotRun("printing the whole notification data")
        if isinstance(value, Struct):
            return "{" + " ".join((f"{name}:" if self.names else "") + self.value(v, verb)
                                  for name, _, v in value.values()) + "}"
        raise CannotRun(f"printing a {type_name(value)} with %{verb}")

    def bad(self, value, verb: str) -> str:
        if value is NIL or value is INVALID:
            return f"%!{verb}(<nil>)"
        before, self.erroring = self.erroring, True
        try:
            return f"%!{verb}({type_name(value)}={self.value(value, 'v')})"
        finally:
            self.erroring = before

    def string(self, text: str, verb: str) -> str:
        if verb in "xX":
            data = to_bytes(text)[:self.precision]
            digits = data.hex(" ") if self.space and data else data.hex()
            return self.pad(digits.upper() if verb == "X" else digits)
        if verb not in "vsq":
            return self.bad(text, verb)
        text = text[:self.precision]
        return self.pad(quote(text, ascii_only=self.plus) if verb == "q" else text)

    def integer(self, value: int, verb: str) -> str:
        number = int(value)
        if verb == "c":
            return self.pad(_rune(number))
        if verb == "q":
            return self.pad(quote(_rune(number), "'", self.plus))
        if verb == "U":
            size = max(self.precision or 0, 4)
            return self.pad(f"U+{number % 2 ** 64:0{size}X}", zero=False)
        base = {"v": "d", "d": "d", "b": "b", "o": "o", "O": "o", "x": "x", "X": "X"}.get(verb)
        if base is None:
            return self.bad(value, verb)
        if self.precision == 0 and number == 0:
            return " " * (self.width or 0)
        digits = format(abs(number), base)
        sign = "-" if number < 0 else "+" if self.plus else " " if self.space else ""
        if self.precision is not None:
            digits = digits.rjust(self.precision, "0")
        elif self.zero and not self.minus and self.width:
            digits = digits.rjust(self.width - len(sign), "0")
        return self.pad(sign + ("0o" if verb == "O" else "") + digits, zero=False)

    def float(self, value: float, verb: str) -> str:
        if verb not in "vgGeEfF":
            if verb in "bxX":
                raise CannotRun(f"%{verb} of a floating-point number")
            return self.bad(value, verb)
        kind = "g" if verb == "v" else verb.lower()
        precision = self.precision
        if precision is None and kind != "g":
            precision = 6
        text = format_float(value, kind, precision)
        if verb in "GE":
            text = text.upper()
        special = math.isnan(value) or math.isinf(value)
        if text[0] not in "+-":
            text = "+" + text
        if self.space and text[0] == "+" and not self.plus:
            text = " " + text[1:]
        if special:
            if math.isnan(value) and not self.space and not self.plus:
                text = text[1:]
            return self.pad(text, zero=False)
        if self.plus or text[0] != "+":
            if self.zero and not self.minus and self.width and self.width > len(text):
                return text[0] + text[1:].rjust(self.width - 1, "0")
            return self.pad(text)
        return self.pad(text[1:])


def _rune(code: int) -> str:
    return chr(code) if 0 <= code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else "\ufffd"


def sprint(*values) -> str:
    """fmt.Sprint: a space between two values when neither is a string."""
    out: List[str] = []
    for i, value in enumerate(values):
        if i and not isinstance(value, str) and not isinstance(values[i - 1], str):
            out.append(" ")
        out.append(_Printer().arg(value, "v"))
    return "".join(out)


def sprintln(*values) -> str:
    return " ".join(_Printer().arg(value, "v") for value in values) + "\n"


_VERB = re.compile(r"%([-+ 0#]*)(\*|\d+)?(?:(\.)(\*|\d+)?)?(\[)?", re.ASCII)


def sprintf(text: str, *values) -> str:
    """fmt.Sprintf. CannotRun for the forms templates don't use: %#v and %[1]d."""
    out: List[str] = []
    at, used = 0, 0
    while True:
        start = text.find("%", at)
        if start < 0:
            out.append(text[at:])
            break
        out.append(text[at:start])
        hit = _VERB.match(text, start)
        flags, width, dot, precision, index = hit.groups()
        if index or "#" in flags:
            raise CannotRun(f"printf with {text[start:hit.end() + 1]}")

        def star(what: str) -> Optional[int]:
            nonlocal used
            value = values[used] if used < len(values) else None
            used += used < len(values)
            if type(value) not in (int, Int64, Uint8) or abs(value) > 10 ** 6:
                out.append(f"%!(BAD{what})")
                return None
            return int(value)

        wide = star("WIDTH") if width == "*" else int(width) if width else None
        if wide is not None and wide < 0:
            wide, flags = -wide, flags.replace("0", "") + "-"
        exact = None
        if dot:
            exact = star("PREC") if precision == "*" else int(precision or 0)
            if exact is not None and exact < 0:
                exact = None
        at = hit.end()
        if at >= len(text):
            out.append("%!(NOVERB)")
            break
        verb, at = text[at], at + 1
        if verb == "%":
            out.append("%")
        elif used >= len(values):
            out.append(f"%!{verb}(MISSING)")
        elif verb == "p":
            raise CannotRun("printf with %p")
        else:
            printer = _Printer(flags, wide, exact)
            if verb == "v" and printer.plus:
                printer.plus, printer.names = False, True
            out.append(printer.arg(values[used], verb))
            used += 1
    if used < len(values):
        out.append("%!(EXTRA " + ", ".join(
            "<nil>" if v is NIL or v is INVALID else f"{type_name(v)}={_Printer().arg(v, 'v')}"
            for v in values[used:]) + ")")
    return "".join(out)


# ── encoding/json ──────────────────────────────────────────────────────

_JSON_ESCAPE = re.compile("[<>&\u2028\u2029\udc80-\udcff]")


def json_string(text: str) -> str:
    """A string as json.Marshal writes it: <, > and & escaped as well."""
    # a byte that isn't UTF-8: Alertmanager 0.35 is built with Go 1.27, which doesn't escape it
    broken = "\\ufffd" if current().lacks(35) else "\ufffd"
    return _JSON_ESCAPE.sub(
        lambda hit: broken if hit[0] >= "\udc80" else f"\\u{ord(hit[0]):04x}",
        json.dumps(text, ensure_ascii=False))


def _json_float(value: float) -> str:
    if math.isnan(value) or math.isinf(value):
        raise GoError(f"json: unsupported value: {format_float(value)}")
    if value and not 1e-6 <= abs(value) < 1e21:
        return re.sub("e-0([1-9])$", r"e-\1", format_float(value, "e"))
    return format_float(value, "f")


def to_json(value) -> str:
    """json.Marshal."""
    if value is NIL or value is INVALID:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(int(value))
    if isinstance(value, float):
        return _json_float(value)
    if isinstance(value, str):
        return json_string(value)
    if isinstance(value, Time):
        return json_string(value.rfc3339())
    if isinstance(value, dict):
        return "{" + ",".join(f"{json_string(k)}:{to_json(value[k])}" for k in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(to_json, value)) + "]"
    if isinstance(value, Struct):
        return "{" + ",".join(f"{json_string(key)}:{to_json(v)}"
                              for _, key, v in value.values()) + "}"
    raise CannotRun(f"toJson of a {type_name(value)}")


def struct_fields(value: Struct) -> Dict[str, object]:
    return {name: v for name, _, v in value.values()}
