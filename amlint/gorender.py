"""Go templates, run the way Alertmanager runs them (text/template/exec.go and the functions in
Alertmanager's template/template.go).

gotemplate.py says whether a template parses; here a template that does is built into a tree
and executed on the notification data. A GoError is a failure Alertmanager has as well. What
amlint can't run raises CannotRun instead of giving another text.
"""

import base64
import re
import urllib.parse
from typing import Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from . import gotime
from .gotemplate import (
    ASSIGN,
    BOOL,
    CHAR,
    DECLARE,
    DOT,
    EOF,
    FIELD,
    IDENT,
    LEFT,
    LPAREN,
    NUMBER,
    PIPE,
    PUNCT,
    RAW,
    RIGHT,
    RPAREN,
    SPACE,
    STRING,
    TEXT,
    VAR,
    Token,
    _Lexer,
    _unquote_go,
    line_of,
    parse,
)
from .gotime import Duration, Time, parse_duration
from .govalues import (
    HTML,
    INVALID,
    KV,
    NIL,
    URL,
    Alerts,
    AlertSlice,
    AnySlice,
    CannotRun,
    Data,
    GoError,
    GoMap,
    Int64,
    Month,
    Pair,
    Pairs,
    Slice,
    Strings,
    StringSlice,
    Struct,
    Uint8,
    Weekday,
    from_bytes,
    is_print,
    quote,
    sprint,
    sprintf,
    sprintln,
    struct_fields,
    text_of,
    to_bytes,
    to_json,
    type_name,
)
from .target import current
from .templates import alertmanager

MAX_STEPS = 200_000  # enough for any message; a template that needs more doesn't end


# ── The tree ───────────────────────────────────────────────────────────

class Text(NamedTuple):
    """The text of a template file or a notification field, for messages."""
    name: str
    text: str


class Node(NamedTuple):
    kind: str
    value: object
    pos: int


class Pipe(NamedTuple):
    variables: List[str]
    assign: bool
    commands: List[List[Node]]
    pos: int


class Control(NamedTuple):
    kind: str  # if, with or range
    pipe: Pipe
    body: List[Node]
    otherwise: List[Node]


class Tree(NamedTuple):
    source: Text
    nodes: List[Node]


def _is_empty(nodes: List[Node]) -> bool:
    return all(n.kind == "text" and not n.value.strip() for n in nodes)


class _Builder:
    """The tree of a text that parses, from the same tokens."""

    def __init__(self, source: Text) -> None:
        self.source = source
        self.tokens = _Lexer(source.text).run()
        self.i = 0
        self.defines: Dict[str, Tree] = {}

    def next(self) -> Token:
        tok = self.tokens[self.i]
        self.i += tok.typ != EOF
        return tok

    def token(self) -> Token:
        """The next one that isn't space."""
        tok = self.next()
        while tok.typ == SPACE:
            tok = self.next()
        return tok

    def peek(self) -> Token:
        at = self.i
        tok = self.token()
        self.i = at
        return tok

    def build(self) -> List[Node]:
        return self.items()[0]

    def items(self) -> Tuple[List[Node], str]:
        """Nodes up to the {{end}} or {{else}} that closes them, and which one it was. After an
        {{else}} that has an if or with, that is still to be read."""
        nodes: List[Node] = []
        while True:
            tok = self.next()
            if tok.typ == EOF:
                return nodes, "end"
            if tok.typ == TEXT:
                nodes.append(Node("text", tok.val, tok.pos))
            elif tok.typ == LEFT:
                action = self.token()
                if action.typ == "end":
                    self.token()
                    return nodes, "end"
                if action.typ == "else":
                    if self.peek().typ == RIGHT:
                        self.token()
                    return nodes, "else"
                node = self.action(action)
                if node is not None:
                    nodes.append(node)

    def action(self, tok: Token) -> Optional[Node]:
        if tok.typ in ("define", "block"):
            name = self.name()
            pipe = self.pipeline(RIGHT) if tok.typ == "block" else None
            if pipe is None:
                self.token()
            nodes, _ = self.items()
            old = self.defines.get(name)
            if old is None or _is_empty(old.nodes):
                self.defines[name] = Tree(self.source, nodes)
            return Node("template", (name, pipe), tok.pos) if pipe else None
        if tok.typ in ("break", "continue"):
            self.token()
            return Node(tok.typ, None, tok.pos)
        if tok.typ in ("if", "with", "range"):
            return self.control(tok)
        if tok.typ == "template":
            name = self.name()
            if self.peek().typ == RIGHT:
                self.token()
                return Node("template", (name, None), tok.pos)
            return Node("template", (name, self.pipeline(RIGHT)), tok.pos)
        self.i -= 1
        return Node("action", self.pipeline(RIGHT), tok.pos)

    def name(self) -> str:
        return _text(self.token())

    def control(self, tok: Token) -> Node:
        pipe = self.pipeline(RIGHT)
        body, closed = self.items()
        otherwise: List[Node] = []
        if closed == "else":
            if self.peek().typ in ("if", "with"):
                otherwise = [self.control(self.token())]
            else:
                otherwise, _ = self.items()
        return Node("control", Control(tok.typ, pipe, body, otherwise), tok.pos)

    def pipeline(self, end: str) -> Pipe:
        variables, assign = [], False
        first = self.peek()
        while self.peek().typ == VAR:
            at = self.i
            variable, then = self.token(), self.token()
            if then.typ in (ASSIGN, DECLARE):
                variables.append(variable.val)
                assign = then.typ == ASSIGN
                break
            if then.typ == PUNCT and then.val == ",":
                variables.append(variable.val)
                continue
            self.i = at
            break
        commands: List[List[Node]] = [[]]
        while True:
            tok = self.token()
            if tok.typ == end or tok.typ == EOF:
                if not commands[-1]:
                    commands.pop()  # Go takes a | with nothing after it
                return Pipe(variables, assign, commands, first.pos)
            if tok.typ == PIPE:
                commands.append([])
            else:
                commands[-1].append(self.operand(tok))

    def operand(self, tok: Token) -> Node:
        if tok.typ == LPAREN:
            node = Node("pipe", self.pipeline(RPAREN), tok.pos)
        elif tok.typ in (STRING, RAW):
            node = Node("string", _text(tok), tok.pos)
        elif tok.typ in (NUMBER, CHAR):
            node = Node("number", tok.val, tok.pos)
        elif tok.typ == BOOL:
            node = Node("bool", tok.val == "true", tok.pos)
        elif tok.typ == FIELD:
            node = Node("field", [tok.val[1:]], tok.pos)
        elif tok.typ == VAR:
            node = Node("variable", [tok.val], tok.pos)
        elif tok.typ == IDENT:
            node = Node("function", tok.val, tok.pos)
        elif tok.typ == DOT:
            node = Node("dot", None, tok.pos)
        else:
            node = Node("nil", None, tok.pos)
        fields = []
        while self.tokens[self.i].typ == FIELD:
            fields.append(self.next().val[1:])
        if not fields:
            return node
        if node.kind in ("field", "variable"):
            return node._replace(value=node.value + fields)
        return Node("chain", (node, fields), tok.pos)


def _text(tok: Token) -> str:
    return tok.val[1:-1] if tok.typ == RAW else _unquote_go(tok.val) or ""


class Library:
    """The templates a config loads, and those Alertmanager defines itself."""

    def __init__(self, funcs) -> None:
        self.funcs = frozenset(funcs)
        self.trees: Dict[str, Tree] = {}

    def add(self, source: Text, file: str = "") -> None:
        """Load a template file. GoError if it doesn't parse."""
        nodes, defines = _build(source, self.funcs)
        self._merge(self.trees, defines)
        if file:
            self._merge(self.trees, {file: Tree(source, nodes)})

    @staticmethod
    def _merge(trees: Dict[str, Tree], new: Dict[str, Tree]) -> None:
        for name, tree in new.items():
            if name not in trees or not _is_empty(tree.nodes):
                trees[name] = tree

    def run(self, source: Text, data, now: Time, route_label: Optional[Callable] = None,
            ) -> "Result":
        """ExecuteTextString: `source` on `data`."""
        if not source.text:
            return Result("", None)
        try:
            nodes, defines = _build(source, self.funcs)
        except GoError as e:
            return Result("", e)
        trees = dict(self.trees)
        self._merge(trees, defines)
        run = _Run(trees, now, route_label or (lambda name: ""))
        try:
            run.walk_all(nodes, data, source, [["$", data]])
        except GoError as e:
            return Result("".join(run.out), e)
        except RecursionError:
            return Result("".join(run.out),
                          GoError("exceeded maximum template depth (100000)"))
        return Result("".join(run.out), None)


class Result(NamedTuple):
    text: str  # up to where it failed, if it did
    error: Optional[GoError]


def _build(source: Text, funcs) -> Tuple[List[Node], Dict[str, Tree]]:
    error = parse(source.text, funcs).error
    if error:
        raise GoError(f"{_place(source, error.pos)}{error.message}")
    builder = _Builder(source)
    return builder.build(), builder.defines


def _place(source: Text, pos: int) -> str:
    line = line_of(source.text, pos) if "\n" in source.text.strip("\n") else 0
    if source.name:
        return f"{source.name}, line {line or 1}: "
    return f"line {line}: " if line else ""


# ── Running it ─────────────────────────────────────────────────────────

class _Break(Exception):
    pass


class _Continue(Exception):
    pass


_MISSING = object()  # no value from the command before


def is_true(value) -> bool:
    if value is INVALID or value is NIL:
        return False
    if isinstance(value, (Struct, Time)):
        return True
    return len(value) > 0 if isinstance(value, (str, dict, list)) else value != 0


class _Run:
    def __init__(self, trees: Dict[str, Tree], now: Time, route_label: Callable) -> None:
        self.trees = trees
        self.now = now
        self.out: List[str] = []
        self.steps = 0
        self.source = Text("", "")
        self.pos = 0
        self.vars: List[list] = []
        self.funcs = dict(
            _FUNCS_BEFORE_35 if current().lacks(35) else _FUNCS,
            routeLabels=(("string",), None, route_label), now=((), None, lambda: now),
            since=(("time",), None, lambda t: Duration(now.unix_nanos() - t.unix_nanos())))

    def fail(self, message: str) -> GoError:
        return GoError(_place(self.source, self.pos) + message)

    # statements

    def walk_all(self, nodes: List[Node], dot, source: Text, variables: List[list]) -> None:
        before = self.source, self.vars
        self.source, self.vars = source, variables
        self.walk(nodes, dot)
        self.source, self.vars = before

    def walk(self, nodes: List[Node], dot) -> None:
        for node in nodes:
            self.steps += 1
            if self.steps > MAX_STEPS:
                raise CannotRun("a template that takes this long")
            self.pos = node.pos
            if node.kind == "text":
                self.out.append(node.value)
            elif node.kind == "action":
                value = self.pipeline(node.value, dot)
                if not node.value.variables:
                    self.out.append(printed(value))
            elif node.kind == "template":
                self.template(node, dot)
            elif node.kind == "control":
                depth = len(self.vars)
                if node.value.kind == "range":
                    self.range(node.value, dot)
                else:
                    self.condition(node.value, dot)
                del self.vars[depth:]
            else:
                raise _Break if node.kind == "break" else _Continue

    def condition(self, node: Control, dot) -> None:
        value = self.pipeline(node.pipe, dot)
        if is_true(value):
            self.walk(node.body, value if node.kind == "with" else dot)
        else:
            self.walk(node.otherwise, dot)

    def template(self, node: Node, dot) -> None:
        name, pipe = node.value
        tree, builtin = self.trees.get(name), BUILTIN.get(name)
        if tree is None and builtin is None:
            raise UndefinedTemplate(_place(self.source, self.pos), name)
        value = self.pipeline(pipe, dot) if pipe else INVALID
        if tree is not None:
            self.walk_all(tree.nodes, value, tree.source, [["$", value]])
        else:
            self.out.append(self.builtin(name, builtin, value))

    def builtin(self, name: str, builtin, value) -> str:
        kind, body = builtin
        if not isinstance(value, kind):
            raise CannotRun(f'Alertmanager\'s own template "{name}" ' + (
                "called without the dot" if value is INVALID else f"on a {type_name(value)}"))
        return body(self, value)

    def called(self, name: str, value) -> str:
        """The text of template `name`: one of Alertmanager's own, unless a file replaces it."""
        out, self.out = self.out, []
        try:
            self.template(Node("template", (name, None), self.pos)._replace(
                value=(name, Pipe([], False, [[Node("value", value, self.pos)]], self.pos))), value)
            return "".join(self.out)
        finally:
            self.out = out

    def range(self, node: Control, dot) -> None:
        value = self.pipeline(node.pipe, dot)
        names = node.pipe.variables
        mark = len(self.vars)
        if isinstance(value, (bool, str, float, Struct, Time)):
            raise self.fail(f"range can't iterate over {sprint(value)}")
        if isinstance(value, int):
            if len(names) > 1:
                raise self.fail(f"can't use {sprint(value)} to iterate over more than one variable")
            items = ((INVALID, type(value)(i)) for i in range(value))
            empty = value <= 0
        else:
            empty = not value
            items = () if empty else (((key, value[key]) for key in sorted(value))
                                      if isinstance(value, dict) else enumerate(value))
        for index, item in items:
            if names:
                if node.pipe.assign:
                    self.set(names[0], index if len(names) > 1 else item)
                else:
                    self.vars[mark - 1][1] = item
            if len(names) > 1:
                if node.pipe.assign:
                    self.set(names[1], item)
                else:
                    self.vars[mark - 2][1] = index
            try:
                self.walk(node.body, item)
            except _Break:
                break
            except _Continue:
                pass
            finally:
                del self.vars[mark:]
        if empty:
            self.walk(node.otherwise, dot)

    # values

    def set(self, name: str, value) -> None:
        for variable in reversed(self.vars):
            if variable[0] == name:
                variable[1] = value
                return
        raise self.fail(f"undefined variable: {name}")

    def variable(self, name: str):
        for variable in reversed(self.vars):
            if variable[0] == name:
                return variable[1]
        raise self.fail(f"undefined variable: {name}")

    def pipeline(self, pipe: Pipe, dot):
        value = _MISSING
        for command in pipe.commands:
            value = self.command(command, dot, value)
            if value is NIL:
                value = INVALID
        for name in pipe.variables:
            if pipe.assign:
                self.set(name, value)
            else:
                self.vars.append([name, value])
        return value

    def command(self, args: List[Node], dot, final):
        first = args[0]
        self.pos = first.pos
        if first.kind in ("field", "chain", "function", "variable"):
            return self.reference(first, args[1:], dot, final)
        if len(args) > 1 or final is not _MISSING:
            raise self.fail(f"can't give argument to non-function {_shown(first)}")
        if first.kind == "nil":
            raise self.fail("nil is not a command")
        return self.literal(first, dot)

    def reference(self, node: Node, args: List[Node], dot, final=_MISSING):
        """A field, method, variable or function, with its arguments."""
        self.pos = node.pos
        if node.kind == "function":
            return self.function(node.value, args, dot, final)
        if node.kind == "variable":
            value, fields = self.variable(node.value[0]), node.value[1:]
            if not fields:
                if args or final is not _MISSING:
                    raise self.fail(f"can't give argument to non-function {_shown(node)}")
                return value
        elif node.kind == "field":
            value, fields = dot, node.value
        else:
            start, fields = node.value
            if start.kind == "nil":
                raise self.fail(f"indirection through explicit nil in {_shown(node)}")
            value = self.operand(start, dot)
        for name in fields[:-1]:
            value = self.field(value, name, [], dot, _MISSING)
        return self.field(value, fields[-1], args, dot, final)

    def literal(self, node: Node, dot):
        if node.kind == "dot":
            return dot
        if node.kind == "pipe":
            return self.pipeline(node.value, dot)
        if node.kind == "number":
            return self.number(node.value)
        return node.value  # a string, a bool, or a value of amlint's own

    def number(self, text: str):
        """idealConstant."""
        whole, real = _number(text)
        if real is not None and re.search("[.eEpP]", text) and text[0] != "'" and not (
                re.match("0[xX]", text) and not re.search("[pP]", text)):
            return real
        if whole is None or not -2 ** 63 <= whole < 2 ** 63:
            raise self.fail(f"{text} overflows int")
        return whole

    def operand(self, node: Node, dot):
        """The value of an argument that may be of any type."""
        if node.kind == "nil":
            return NIL
        if node.kind in ("field", "chain", "function", "variable"):
            return self.reference(node, [], dot)
        return self.literal(node, dot)

    def argument(self, node: Node, typ: str, dot):
        """evalArg."""
        self.pos = node.pos
        if node.kind == "nil":
            if typ not in _NILLABLE:
                raise self.fail(f"cannot assign nil to {_GO_NAMES[typ]}")
            return _NILLABLE[typ]()
        if node.kind in ("string", "bool", "number") and typ not in ("any", "value"):
            if node.kind == "number" and typ in ("int", "duration"):
                whole = _number(node.value)[0]
                if whole is not None:
                    return Duration(whole) if typ == "duration" else whole
            elif node.kind == "string" == typ:
                return node.value
            wanted = {"string": "string", "int": "integer", "duration": "integer"}.get(typ)
            raise self.fail(f"expected {wanted}; found {_shown(node)}" if wanted else
                            f"can't handle {_shown(node)} for arg of type {_GO_NAMES[typ]}")
        return self.checked(self.operand(node, dot), typ)

    def checked(self, value, typ: str):
        """validateType."""
        if typ in ("any", "value"):
            return NIL if value is INVALID and typ == "any" else value
        if value is INVALID:
            if typ in _NILLABLE:
                return _NILLABLE[typ]()
            raise self.fail(f"invalid value; expected {_GO_NAMES[typ]}")
        if value is not NIL and isinstance(value, _ACCEPTS[typ]) and (typ not in ("string", "int")
                                                   or type(value) in (str, int)):
            return value
        raise self.fail(f"wrong type for value; expected {_GO_NAMES[typ]}; got {type_name(value)}")

    def function(self, name: str, args: List[Node], dot, final):
        if name in ("and", "or"):
            if not args and final is _MISSING:
                raise self.fail(f"wrong number of args for {name}: want at least 1 got 0")
            value = INVALID
            for arg in args:
                value = self.argument(arg, "value", dot)
                if is_true(value) == (name == "or"):
                    return value
            return value if final is _MISSING else final
        entry = self.funcs.get(name)
        if entry is None:
            raise CannotRun(f"the function {name}")
        return self.call(name, entry, args, dot, final)

    def call(self, name: str, entry, args: List[Node], dot, final):
        """evalCall: `entry` is the types of its parameters, of the variadic one if any, and
        the function."""
        types, variadic, body = entry
        given = len(args) + (final is not _MISSING)
        if variadic is None and given != len(types):
            raise self.fail(f"wrong number of args for {name}: want {len(types)} got {given}")
        if given < len(types):
            raise self.fail(
                f"wrong number of args for {name}: want at least {len(types)} got {len(args)}")
        types = types + (variadic,) * (given - len(types))
        pos = self.pos
        values = [self.argument(arg, typ, dot) for arg, typ in zip(args, types)]
        if final is not _MISSING:
            values.append(self.checked(final, types[-1]))
        self.pos = pos
        try:
            return body(*values)
        except GoError as e:
            raise self.fail(f"error calling {name}: {e}") from None
        except OverflowError:
            raise CannotRun(f"{name} with such a large number") from None

    def field(self, value, name: str, args: List[Node], dot, final):
        """evalField: a method, a field, or the key of a map."""
        if value is INVALID:
            return INVALID
        if value is NIL:
            raise self.fail(f"nil pointer evaluating interface {{}}.{name}")
        method = _METHODS.get(type(value), {}).get(name)
        if method is not None:
            types, variadic, body = method
            return self.call(name, (types, variadic, lambda *a: body(value, *a)), args, dot, final)
        plain = not args and final is _MISSING
        if isinstance(value, Struct):
            fields = struct_fields(value)
            if name in fields and f"Data.{name}" not in alertmanager().since:
                if not plain:
                    raise self.fail(f"{name} has arguments but cannot be invoked as function")
                return fields[name]
        elif isinstance(value, dict):
            if not plain:
                raise self.fail(f"{name} is not a method but has arguments")
            if name in value:
                return value[name]
            return _absent(value, name)
        elif isinstance(value, (Time, Duration, Month, Weekday)) and name in _OTHER_METHODS:
            raise CannotRun(f"the method {name} of a {type_name(value)}")
        raise self.fail(f"can't evaluate field {name} in type {type_name(value)}")


class UndefinedTemplate(GoError):
    def __init__(self, place: str, name: str) -> None:
        super().__init__(f'{place}template "{name}" not defined')
        self.name = name


def _absent(value: dict, name):
    """The zero value of a key that isn't there."""
    if isinstance(value, KV):
        if value.missed is not None:
            value.missed.add(name)
        return ""
    return NIL


def printed(value) -> str:
    """What {{ value }} writes."""
    return "<no value>" if value is INVALID or value is NIL else sprint(value)


def _shown(node: Node) -> str:
    if node.kind == "string":
        return f'"{node.value}"'
    if node.kind == "bool":
        return "true" if node.value else "false"
    if node.kind == "field":
        return "." + ".".join(node.value)
    if node.kind == "variable":
        return ".".join(node.value)
    return {"dot": ".", "nil": "nil", "number": str(node.value)}.get(node.kind, "(...)")


def _number(text: str) -> Tuple[Optional[int], Optional[float]]:
    """A number as Go parses it: (integer or None, float or None)."""
    if text[0] == "'":
        body = text[1:-1]
        char = _unquote_go(f'"{body}"') if body not in ("\\'", '"') else body[-1]
        if not char or len(char) != 1:
            raise CannotRun(f"the character {text}")
        return ord(char), float(ord(char))
    if text[-1] == "i":
        raise CannotRun("complex numbers")
    digits = text.replace("_", "")
    try:
        sign = -1 if digits[0] == "-" else 1
        body = digits.lstrip("+-")
        if re.fullmatch("0[0-7]+", body):
            whole = sign * int(body, 8)
        else:
            whole = sign * int(body, 0)
        return whole, float(whole)
    except ValueError:
        pass
    real = float.fromhex(digits) if re.match("[+-]?0[xX]", digits) else float(digits)
    return int(real) if real == real // 1 and abs(real) < 2 ** 63 else None, real


# ── Functions ──────────────────────────────────────────────────────────

_GO_NAMES = {"string": "string", "int": "int", "duration": "time.Duration", "time": "time.Time",
             "anys": "[]interface {}", "strings": "[]string"}
_ACCEPTS = {"string": str, "int": int, "duration": Duration, "time": Time, "anys": AnySlice,
            "strings": (Strings, StringSlice)}
_NILLABLE = {"any": lambda: NIL, "value": lambda: INVALID, "anys": AnySlice,
             "strings": StringSlice}
_SPACES = "\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000" + "".join(
    map(chr, range(0x2000, 0x200b)))


def _valid(text: str) -> str:
    """The text with U+FFFD for each byte that isn't UTF-8."""
    return re.sub("[\udc80-\udcff]", "\ufffd", text)


def _upper(text: str) -> str:
    return "".join(c.upper() if len(c.upper()) == 1 else c for c in _valid(text))


def _lower(text: str) -> str:
    return "".join(c.lower() if len(c.lower()) == 1 else "i" if c == "\u0130" else c
                   for c in _valid(text))


_IN_WORD = "'.:\u00b7\u2019\u2018\u2024\u2027\ufe13\ufe52\ufe55\uff07\uff0e\uff1a\u0387\u055f\u05f4"


def _title(text: str) -> str:
    """cases.Title(language.AmericanEnglish): the first letter of each word in upper case, the
    others in lower case."""
    out: List[str] = []
    inside = after_mark = False
    for i, char in enumerate(text):
        mark = char in _IN_WORD
        if after_mark and mark:
            inside = False
        if char.lower() != char.upper():
            if inside:
                out.append(_final_sigma(text, i) if char == "\u03a3" else _lower(char))
            else:
                out.append(char.title())
                inside = True
        else:
            out.append(char)
            if not mark and not char.isalnum() and char != "_" and not _extends(char):
                inside = False
        after_mark = mark
    return "".join(out)


def _extends(char: str) -> bool:
    import unicodedata
    return unicodedata.category(char) in ("Mn", "Me", "Mc", "Cf", "Pc")


def _final_sigma(text: str, at: int) -> str:
    return text[:at + 1].lower()[-1] if text[at + 1:at + 2].lower() == \
        text[at + 1:at + 2].upper() else "\u03c3"


def _regex(pattern: str):
    from .routing import RoutingError, _regex_problem, compile_regex
    problem = _regex_problem(pattern)
    if problem:
        raise GoError(f"error parsing regexp: {pattern!r} {problem}")
    try:
        return compile_regex(pattern)
    except RoutingError as e:
        raise CannotRun(str(e).split(", which amlint")[0]) from None


def _match(pattern: str, text: str) -> bool:
    return _regex(pattern).search(text) is not None


_GROUP = re.compile(r"\$(?:(\$)|\{(\w+)\}|(\w+))", re.ASCII)


def _replace_all(pattern: str, by: str, text: str) -> str:
    """Regexp.ReplaceAllString, which unlike re.sub replaces no empty match right after
    another one."""
    regex = _regex(pattern)

    def group(ref, hit) -> str:
        if ref[1]:
            return "$"
        name = ref[2] or ref[3]
        if name.isdigit():
            return hit[int(name)] or "" if int(name) <= regex.groups else ""
        return hit[name] or "" if name in regex.groupindex else ""

    out, last, at = [], 0, 0
    while at <= len(text):
        hit = regex.search(text, at)
        if hit is None:
            break
        start, end = hit.span()
        out.append(text[last:start])
        if end > last or start == 0:
            out.append(_GROUP.sub(lambda ref: group(ref, hit), by))
        last = end
        at = max(at + 1, end)
    return "".join(out) + text[last:]


def _join(separator: str, value) -> str:
    if value is NIL:
        return ""
    if not isinstance(value, list):
        raise GoError(f"join expects a slice or array, got {type_name(value)}")
    return separator.join(sprint(item) for item in value)


def _zone(name: str):
    if name in ("", "UTC"):
        return gotime.UTC
    if name == "Local":
        return LOCAL
    from .timeintervals import IntervalError, location_problem, zone
    problem = location_problem(name)
    if problem:
        raise GoError(problem)
    try:
        return zone(name)
    except IntervalError as e:
        raise CannotRun(f"tz: {e}") from None


# Where Alertmanager runs, which amlint can't know. Its Docker image has UTC.
LOCAL = gotime.UTC


def _humanize_duration(value) -> str:
    if isinstance(value, Duration):
        seconds = int(value) / 1e9
    elif type(value) is str:
        try:
            seconds = float(value)
        except ValueError:
            raise GoError(
                f"strconv.ParseFloat: parsing {quote(value)}: invalid syntax") from None
    elif type(value) in (int, float, Int64):
        seconds = float(value)
    else:
        raise GoError(f"can't convert {type_name(value)} to float"
                      if value is not NIL else "can't convert <nil> to float")
    return gotime.humanize_duration(seconds)


def _add_duration(text: str, when: Time) -> Int64:
    duration = parse_duration(text)
    if duration is None:
        raise GoError(f'time: invalid duration "{text}"')
    return Int64(when.add(duration).unix_nanos() // 10 ** 6)


def _unescape(text: str) -> str:
    bad = re.search("%(?![0-9a-fA-F]{2}).{0,2}", text, re.DOTALL)
    if bad:
        raise GoError(f'invalid URL escape "{bad[0]}"')
    return from_bytes(urllib.parse.unquote_to_bytes(to_bytes(text.replace("+", " "))))


def _decode64(text: str) -> str:
    data = text.replace("\r", "").replace("\n", "")
    if not re.fullmatch("(?:[A-Za-z0-9_-]{4})*(?:[A-Za-z0-9_-]{2}==|[A-Za-z0-9_-]{3}=)?", data):
        raise GoError("illegal base64 data")
    return from_bytes(base64.urlsafe_b64decode(data))


def _dict(*values) -> GoMap:
    if len(values) % 2:
        raise GoError("dict requires an even number of arguments")
    out = GoMap()
    for key, value in zip(values[::2], values[1::2]):
        if type(key) is not str:
            raise GoError("dict keys must be strings")
        out[key] = value
    return out


def _append(items: AnySlice, *more) -> AnySlice:
    out = AnySlice(items + list(more))
    out.exact = not more and items.exact
    return out


def _length(value) -> int:
    if isinstance(value, str):
        return len(to_bytes(value))
    if isinstance(value, (list, dict)):
        return len(value)
    raise GoError("len of nil pointer" if value is INVALID or value is NIL
                  else f"len of type {type_name(value)}")


def _position(index, size: int, exact: bool = True) -> int:
    """indexArg."""
    if index is INVALID or index is NIL:
        raise GoError("cannot index slice/array with nil")
    if isinstance(index, bool) or not isinstance(index, int):
        raise GoError(f"cannot index slice/array with type {type_name(index)}")
    if not exact and size < index <= 2 * size + 8:
        raise CannotRun(f"slice up to {int(index)} of a list that has {size}, which depends on "
                        f"how much room Go keeps")
    if index < 0 or index > size:
        raise GoError(f"index out of range: {int(index)}")
    return int(index)


def _index(value, *keys):
    if value is INVALID or value is NIL:
        raise GoError("index of untyped nil")
    for key in keys:
        if value is INVALID or value is NIL:
            raise GoError("index of nil pointer")
        if isinstance(value, (list, str)):
            items = to_bytes(value) if isinstance(value, str) else value
            at = _position(key, len(items))
            if at == len(items):
                raise GoError("reflect: slice index out of range" if isinstance(value, list)
                              else "reflect: string index out of range")
            value = Uint8(items[at]) if isinstance(value, str) else items[at]
        elif isinstance(value, dict):
            if key is INVALID or key is NIL:
                raise GoError("value is nil; should be of type string")
            if type(key) is not str:
                raise GoError(f"value has type {type_name(key)}; should be string")
            value = value[key] if key in value else _absent(value, key)
        else:
            raise GoError(f"can't index item of type {type_name(value)}")
    return value


def _slice(value, *indexes):
    if value is INVALID or value is NIL:
        raise GoError("slice of untyped nil")
    if len(indexes) > 3:
        raise GoError(f"too many slice indexes: {len(indexes)}")
    if not isinstance(value, (list, str)):
        raise GoError(f"can't slice item of type {type_name(value)}")
    if isinstance(value, str) and len(indexes) == 3:
        raise GoError("cannot 3-index slice a string")
    items = to_bytes(value) if isinstance(value, str) else value
    bounds = [0, len(items)]
    bounds[:len(indexes)] = [_position(i, len(items), getattr(value, "exact", True))
                             for i in indexes]
    for low, high in zip(bounds, bounds[1:]):
        if low > high:
            raise GoError(f"invalid slice index: {low} > {high}")
    if isinstance(value, str):
        return type(value)(from_bytes(items[bounds[0]:bounds[1]]))
    out = type(value)(items[bounds[0]:bounds[1]])
    out.exact = bounds[1] == len(items) and value.exact
    return out


def _kind(value) -> Optional[str]:
    """basicKind."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, Uint8):
        return "uint"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "string" if isinstance(value, str) else None


def _incompatible(a, b) -> GoError:
    return GoError(f"incompatible types for comparison: {type_name(a)} and {type_name(b)}")


def _equal(a, b) -> bool:
    kinds = {_kind(a), _kind(b)}
    nothing = [v is INVALID or v is NIL for v in (a, b)]
    if len(kinds) == 2:
        if kinds == {"int", "uint"}:
            return int(a) == int(b)
        if not any(nothing):
            raise _incompatible(a, b)
        return False
    if kinds != {None}:
        return a == b
    if any(nothing):
        return all(nothing)
    if isinstance(a, Pair) and isinstance(b, Pair):
        return (a.name, a.value) == (b.name, b.value)
    if isinstance(a, Time) and isinstance(b, Time):
        return a == b
    if isinstance(a, (Struct, Time)) != isinstance(b, (Struct, Time)) or \
            isinstance(a, dict) != isinstance(b, dict):
        raise GoError(f"non-comparable types {sprint(a)}: {type_name(a)}, {type_name(b)}: "
                      f"{sprint(b)}")
    raise GoError(f"non-comparable type {sprint(b)}: {type_name(b)}")


def _eq(first, *others) -> bool:
    if not others:
        raise GoError("missing argument for comparison")
    return any(_equal(first, other) for other in others)


def _less(a, b) -> bool:
    kinds = _kind(a), _kind(b)
    if None in kinds or kinds == ("bool", "bool"):
        raise GoError("invalid type for comparison")
    if kinds[0] != kinds[1] and set(kinds) != {"int", "uint"}:
        raise _incompatible(a, b)
    if kinds[0] == "string":
        return to_bytes(a) < to_bytes(b)
    return a < b


def _less_equal(a, b) -> bool:
    return _less(a, b) or _equal(a, b)


def _as_text(values: tuple) -> str:
    """evalArgs."""
    if len(values) == 1 and isinstance(values[0], str):
        return values[0]
    return sprint(*("<no value>" if v is NIL else v for v in values))


_HTML_ESCAPES = str.maketrans({"\0": "\ufffd", '"': "&#34;", "'": "&#39;", "&": "&amp;",
                               "<": "&lt;", ">": "&gt;"})
_JS_ESCAPES = {"\\": "\\\\", "'": "\\'", '"': '\\"', "<": "\\u003C", ">": "\\u003E",
               "&": "\\u0026", "=": "\\u003D"}


def _js(*values) -> str:
    return "".join(
        _JS_ESCAPES.get(c) or (c if " " <= c < "\x80" or is_print(c) or "\udc80" <= c <= "\udcff"
                               else f"\\u{ord(c):04X}")
        for c in _as_text(values))


_V = "value"
# name -> (types of the parameters, type of the variadic one, the function)
_FUNCS: Dict[str, Tuple[tuple, Optional[str], Callable]] = {
    # Go's own; and, or are in _Run.function
    "not": ((_V,), None, lambda v: not is_true(v)),
    "len": ((_V,), None, _length),
    "index": ((_V,), _V, _index),
    "slice": ((_V,), _V, _slice),
    "print": ((), "any", sprint),
    "printf": (("string",), "any", sprintf),
    "println": ((), "any", sprintln),
    "html": ((), "any", lambda *v: _as_text(v).translate(_HTML_ESCAPES)),
    "js": ((), "any", _js),
    "urlquery": ((), "any", lambda *v: urllib.parse.quote_plus(to_bytes(_as_text(v)))),
    "eq": ((_V,), _V, _eq),
    "ne": ((_V, _V), None, lambda a, b: not _equal(a, b)),
    "lt": ((_V, _V), None, _less),
    "le": ((_V, _V), None, _less_equal),
    "gt": ((_V, _V), None, lambda a, b: not _less_equal(a, b)),
    "ge": ((_V, _V), None, lambda a, b: not _less(a, b)),
    # Alertmanager's
    "toUpper": (("string",), None, _upper),
    "toLower": (("string",), None, _lower),
    "title": (("string",), None, _title),
    "trimSpace": (("string",), None, lambda s: s.strip(_SPACES)),
    "join": (("string", "any"), None, _join),
    "match": (("string", "string"), None, _match),
    "safeHtml": (("string",), None, HTML),
    "safeUrl": (("string",), None, URL),
    "urlUnescape": (("string",), None, _unescape),
    "reReplaceAll": (("string", "string", "string"), None, _replace_all),
    "stringSlice": ((), "string", lambda *s: StringSlice(s)),
    "date": (("string", "time"), None, lambda layout, t: t.format(layout)),
    "tz": (("string", "time"), None, lambda name, t: t.within(_zone(name))),
    "humanizeDuration": (("any",), None, _humanize_duration),
    "addDuration": (("string", "time"), None, _add_duration),
    "toJson": (("any",), None, to_json),
    "base64encode": (("string",), None,
                     lambda s: base64.urlsafe_b64encode(to_bytes(s)).decode("ascii")),
    "base64decode": (("string",), None, _decode64),
    "list": ((), "any", lambda *v: AnySlice(v)),
    "append": (("anys",), "any", _append),
    "dict": ((), "any", _dict),
}


# join takes any list since 0.35
_FUNCS_BEFORE_35 = dict(_FUNCS, join=(("string", "strings"), None, _join))


def _strings(values) -> Slice:
    return StringSlice(values) if current().lacks(34) else Strings(values)


def _with_status(alerts: Alerts, status: str) -> AlertSlice:
    out = AlertSlice(a for a in alerts if a.status == status)
    out.exact = len(out) < 2  # append makes room for more
    return out


def _removed(labels: KV, names) -> KV:
    out = KV((k, v) for k, v in labels.items() if k not in set(names))
    out.missed = labels.missed
    return out


def _truncate(value: int, unit: int) -> int:
    return value if unit <= 0 else (abs(value) // unit * unit) * (-1 if value < 0 else 1)


def _round(value: int, unit: int) -> int:
    if unit <= 0:
        return value
    size = (abs(value) // unit + (abs(value) % unit * 2 >= unit)) * unit
    if size >= 2 ** 63:  # Go stops at the longest duration there is
        return -2 ** 63 if value < 0 else 2 ** 63 - 1
    return -size if value < 0 else size


def _getter(body: Callable) -> tuple:
    return (), None, body


_PAIRS = {"Names": _getter(lambda p: _strings(i.name for i in p)),
          "Values": _getter(lambda p: _strings(i.value for i in p)),
          "String": _getter(text_of)}
_METHODS: Dict[type, Dict[str, tuple]] = {
    KV: {"SortedPairs": _getter(KV.sorted_pairs),
         "Remove": (("strings",), None, _removed),
         "Names": _getter(lambda kv: _strings(i.name for i in kv.sorted_pairs())),
         "Values": _getter(lambda kv: _strings(i.value for i in kv.sorted_pairs())),
         "String": _getter(text_of)},
    Pairs: _PAIRS,
    Strings: {"Join": (("string",), None, lambda items, sep: sep.join(items))},
    Alerts: {"Firing": _getter(lambda a: _with_status(a, "firing")),
             "Resolved": _getter(lambda a: _with_status(a, "resolved"))},
    Time: {
        "Format": (("string",), None, Time.format),
        "String": _getter(str),
        "UTC": _getter(lambda t: t.within(gotime.UTC)),
        "Local": _getter(lambda t: t.within(LOCAL)),
        "Unix": _getter(lambda t: Int64(t.seconds)),
        "UnixMilli": _getter(lambda t: Int64(t.unix_nanos() // 10 ** 6)),
        "UnixMicro": _getter(lambda t: Int64(t.unix_nanos() // 1000)),
        "UnixNano": _getter(lambda t: Int64((t.unix_nanos() + 2 ** 63) % 2 ** 64 - 2 ** 63)),
        "Year": _getter(lambda t: t.date()[0]),
        "Month": _getter(lambda t: Month(t.date()[1])),
        "Day": _getter(lambda t: t.date()[2]),
        "Hour": _getter(lambda t: t.clock()[0]),
        "Minute": _getter(lambda t: t.clock()[1]),
        "Second": _getter(lambda t: t.clock()[2]),
        "Nanosecond": _getter(lambda t: t.nanos),
        "Weekday": _getter(lambda t: Weekday(t.weekday())),
        "YearDay": _getter(Time.year_day),
        "IsZero": _getter(Time.is_zero),
        "Add": (("duration",), None, Time.add),
        "AddDate": (("int", "int", "int"), None, Time.add_date),
        "Sub": (("time",), None, lambda t, u: Duration(
            min(max(t.unix_nanos() - u.unix_nanos(), -2 ** 63), 2 ** 63 - 1))),
        "Before": (("time",), None, lambda t, u: t.unix_nanos() < u.unix_nanos()),
        "After": (("time",), None, lambda t, u: t.unix_nanos() > u.unix_nanos()),
        "Equal": (("time",), None, lambda t, u: t.unix_nanos() == u.unix_nanos()),
    },
    Duration: {
        "String": _getter(str),
        "Hours": _getter(lambda d: int(d) / gotime.HOUR),
        "Minutes": _getter(lambda d: int(d) / gotime.MINUTE),
        "Seconds": _getter(lambda d: int(d) / gotime.SECOND),
        "Milliseconds": _getter(lambda d: Int64(_truncate(d, 10 ** 6) // 10 ** 6)),
        "Microseconds": _getter(lambda d: Int64(_truncate(d, 1000) // 1000)),
        "Nanoseconds": _getter(lambda d: Int64(d)),
        "Abs": _getter(lambda d: Duration(abs(d))),
        "Truncate": (("duration",), None, lambda d, unit: Duration(_truncate(d, unit))),
        "Round": (("duration",), None, lambda d, unit: Duration(_round(d, unit))),
    },
    Month: {"String": _getter(str)},
    Weekday: {"String": _getter(str)},
}
# The rest of time.Time, so that they aren't called fields that don't exist.
_OTHER_METHODS: Set[str] = {
    "Clock", "Compare", "Date", "GoString", "ISOWeek", "In", "IsDST", "Location", "MarshalJSON",
    "MarshalText", "MarshalBinary", "AppendFormat", "AppendText", "AppendBinary", "GobEncode",
    "Round", "Truncate", "Zone", "ZoneBounds",
}


# ── Alertmanager's own templates ───────────────────────────────────────

def _subject(run: _Run, data: Data) -> str:
    firing = _with_status(data.alerts, "firing")
    count = f":{len(firing)}" if data.status == "firing" else ""
    named = " ".join(p.value for p in data.group_labels.sorted_pairs())
    text = f"[{_upper(data.status)}{count}] {named} "
    if len(data.common_labels) > len(data.group_labels):
        rest = _removed(data.common_labels, data.group_labels)
        text += "(" + " ".join(p.value for p in rest.sorted_pairs()) + ")"
    return text


def _list_of_alerts(run: _Run, alerts: list) -> str:
    out = []
    for alert in alerts:
        for title, pairs in (("Labels", alert.labels), ("Annotations", alert.annotations)):
            out.append(f"{title}:\n")
            out += [f" - {p.name} = {p.value}\n" for p in pairs.sorted_pairs()]
        out.append(f"Source: {alert.generator_url}\n")
    return "".join(out)


def _same_as(name: str) -> Tuple[type, Callable]:
    return Data, lambda run, data: run.called(name, data)


def _fixed(text: str) -> Tuple[tuple, Callable]:
    return (object,), lambda run, value: text


# What a Slack message uses by default, and what templates for Slack call. Each looks up the
# ones it calls, because a template file can replace them.
BUILTIN: Dict[str, Tuple[object, Callable]] = {
    "__alertmanager": _fixed("Alertmanager"),
    "__alertmanagerURL": (Data, lambda run, data: (
        f"{data.external_url}/#/alerts?receiver="
        f"{urllib.parse.quote_plus(to_bytes(data.receiver))}")),
    "__subject": (Data, _subject),
    "__description": _fixed(""),
    "__text_alert_list": ((Alerts, AlertSlice), _list_of_alerts),
    "slack.default.title": _same_as("__subject"),
    "slack.default.username": _same_as("__alertmanager"),
    "slack.default.fallback": (Data, lambda run, data: (
        run.called("slack.default.title", data) + " | "
        + run.called("slack.default.titlelink", data))),
    "slack.default.titlelink": _same_as("__alertmanagerURL"),
    "slack.default.color": (Data, lambda run, data: (
        "danger" if data.status == "firing" else "good")),
    **{f"slack.default.{name}": _fixed("") for name in (
        "callbackid", "pretext", "iconemoji", "iconurl", "text", "footer")},
    "pagerduty.default.description": _same_as("__subject"),
    "pagerduty.default.client": _same_as("__alertmanager"),
    "pagerduty.default.clientURL": _same_as("__alertmanagerURL"),
    "email.default.subject": _same_as("__subject"),
    "opsgenie.default.message": _same_as("__subject"),
    "pushover.default.title": _same_as("__subject"),
    "pushover.default.url": _same_as("__alertmanagerURL"),
    "sns.default.subject": _same_as("__subject"),
    "discord.default.title": _same_as("__subject"),
    "msteams.default.summary": _same_as("__subject"),
    "msteams.default.title": _same_as("__subject"),
    "msteamsv2.default.title": _same_as("__subject"),
}
