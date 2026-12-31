"""Read statically identifiable initial window sizes without executing TJS."""

from collections import defaultdict
from typing import NamedTuple

from ..tjs.lexer import TjsLexError, tokenize
from .text import decode_text


SCRIPT_EXTENSIONS = (".tjs", ".ks")
_SCRIPT_BEGIN = {"[iscript]", "[iscript]\\", "@iscript"}
_SCRIPT_END = {"[endscript]", "[endscript]\\", "@endscript"}
_CLOSE = {"(": ")", "[": "]", "{": "}"}
_WRITES = {"=", "+=", "-=", "*=", "/=", "\\=", "%=", "&=", "|=", "^=",
           "<<=", ">>=", ">>>=", "&&=", "||=", "++", "--", "<->"}


class WindowSize(NamedTuple):
    width: int
    height: int
    source: str


def _code_blocks(path, text):
    if path.lower().endswith(".tjs"):
        yield text
        return
    block = None
    for line in text.splitlines():
        tag = line.strip().lower()
        if block is None:
            if tag in _SCRIPT_BEGIN:
                block = []
        elif tag in _SCRIPT_END:
            yield "\n".join(block)
            block = None
        else:
            block.append(line)


def _symbol(token):
    return token.value if token.kind == "T_SYMBOL" else None


def _syntax(token):
    return token.value if token.kind not in {"T_CONSTVAL", "T_INTERPOLATION", "T_REGEXP"} else None


def _scalar(tokens):
    while len(tokens) > 2 and _syntax(tokens[0]) == "(" and _syntax(tokens[-1]) == ")":
        tokens = tokens[1:-1]
    if len(tokens) == 1:
        token = tokens[0]
        return token.value if type(token.value) is int else _symbol(token)
    if len(tokens) == 3 and tokens[0].kind == "T_GLOBAL" and _syntax(tokens[1]) == ".":
        name = _symbol(tokens[2])
        if name is not None:
            return "global." + name
    return None


def _split(symbols, start, end, separators, pairs):
    while start < end:
        i = start
        while i < end and symbols[i] not in separators:
            i = pairs.get(i, i) + 1
        yield start, i
        if i == end or symbols[i] != ",":
            break
        start = i + 1


class _Scan:
    def __init__(self):
        self.bindings = defaultdict(dict)
        self.writes = []
        self.calls = []
        self.created = set()
        self.window_classes = set()
        self.serial = 0

    def add(self, path, source):
        tokens = tokenize(source, path)
        symbols = [_syntax(t) for t in tokens]
        pairs, stack = {}, []
        for i, symbol in enumerate(symbols):
            if symbol in _CLOSE:
                stack.append(i)
            elif symbol in _CLOSE.values():
                if not stack or _CLOSE[symbols[stack[-1]]] != symbol:
                    return
                pairs[stack.pop()] = i
        if stack:
            return

        self.serial += 1
        scopes = []
        classes, constructors = {}, {}
        declaration_writes = set()
        for i, token in enumerate(tokens):
            symbol = _symbol(token)
            kind = token.kind
            scope = tuple(scopes)
            if (kind == "T_CLASS" and not scope and symbols[i + 2:i + 5] == ["extends", "Window", "{"]):
                name = _symbol(tokens[i + 1])
                if name is not None:
                    classes[i + 4] = name
                    self.window_classes.add(name)
            elif kind == "T_FUNCTION" and scope and scope[-1][1] in classes:
                name = _symbol(tokens[i + 1])
                if name == classes[scope[-1][1]] and symbols[i + 2:i + 3] == ["("]:
                    body = pairs[i + 2] + 1
                    if symbols[body] == "{":
                        constructors[body] = name
            elif kind in {"T_VAR", "T_CONST"}:
                for first, last in _split(symbols, i + 1, len(tokens) - 1, {",", ";", "}", ")"}, pairs):
                    name = _symbol(tokens[first])
                    if name is None or (first + 1 < last and symbols[first + 1] != "="):
                        break
                    value = None
                    if first + 1 < last:
                        declaration_writes.add(first)
                        if not scope and tokens[first + 2].kind == "T_NEW":
                            cls = _symbol(tokens[first + 3]) if first + 3 < last else None
                            if (cls and first + 4 < last and symbols[first + 4] == "("
                                    and pairs[first + 4] == last - 1):
                                self.created.add(cls)
                                value = ("new", cls)
                        else:
                            value = _scalar(tokens[first + 2:last])
                    self.bindings[scope].setdefault(name, []).append((first, value))
            elif symbol == "setInnerSize" and symbols[i + 1:i + 2] == ["("]:
                owner, receiver, begin = None, None, i
                constructor = next((index for _, index in reversed(scope) if index in constructors), None)
                if i >= 2 and symbols[i - 1] == ".":
                    begin = i - 2
                    if not scope:
                        receiver = _symbol(tokens[i - 2])
                        if i > 2 and symbols[i - 3] == ".":
                            receiver = None
                    elif tokens[i - 2].kind == "T_THIS" and not (i > 2 and symbols[i - 3] == "."):
                        owner = constructors.get(constructor)
                elif scope and symbols[i - 1:i] not in (["function"], ["new"]):
                    owner = constructors.get(constructor)
                if owner or receiver:
                    end = pairs[i + 1]
                    # Conditional or embedded calls are not a confirmed initial size.
                    standalone = (begin == 0 or symbols[begin - 1] in (";", "{", "}"))
                    standalone &= not scope or scope[-1][1] == constructor
                    arguments = []
                    if standalone and symbols[end + 1] == ";" and symbols[end - 1] != ",":
                        arguments = [_scalar(tokens[a:b])
                                     for a, b in _split(symbols, i + 2, end, {","}, pairs)]
                    self.calls.append((owner, receiver, scope, i, path, arguments))

            if symbol and i not in declaration_writes:
                after = symbols[i + 1] if i + 1 < len(tokens) else None
                before = symbols[i - 1] if i else None
                global_access = before == "." and i >= 2 and tokens[i - 2].kind == "T_GLOBAL"
                if (before != "." or global_access) and (after in _WRITES or before in {"++", "--", "<->"}):
                    self.writes.append((() if global_access else scope, symbol))

            if symbols[i] == "{":
                scopes.append((self.serial, i))
            elif symbols[i] == "}":
                scopes.pop()

    def _lookup_scope(self, scope, name):
        while scope and name not in self.bindings.get(scope, {}):
            scope = scope[:-1]
        return scope

    def _resolve(self, value, scope, position, visited, *, window=False):
        if isinstance(value, str):
            if value.startswith("global."):
                scope, value = (), value[7:]
            scope = self._lookup_scope(scope, value)
            symbol = (scope, value)
            if symbol in visited or len(visited) >= 32:
                return None
            bindings = self.bindings.get(scope, {}).get(value, ())
            if len(bindings) != 1 or symbol in self._modified:
                return None
            declaration, value = bindings[0]
            if scope and declaration >= position:
                return None
            return self._resolve(value, scope, declaration, visited | {symbol}, window=window)
        if window:
            return value[1] if isinstance(value, tuple) and value[0] == "new" else None
        return value if type(value) is int and 0 < value <= 0x7fffffff else None

    def result(self):
        self._modified = {(self._lookup_scope(scope, name), name) for scope, name in self.writes}
        size = None
        for owner, receiver, scope, i, path, args in self.calls:
            if owner is not None:
                if owner not in self.created:
                    continue
            elif self._resolve(receiver, scope, i, set(), window=True) not in self.window_classes | {"Window"}:
                continue
            if len(args) != 2:
                return None
            width, height = (self._resolve(arg, scope, i, set()) for arg in args)
            if width is None or height is None or (size and size[:2] != (width, height)):
                return None
            if size is None:
                size = WindowSize(width, height, path)
        return size


def find_script_window_size(scripts, *, encoding="auto"):
    """Scan readable TJS files and TJS blocks in KAG scripts for one initial size.

    The input yields (storage path, bytes). The scanner recognizes a direct
    Window constructor or a top-level call on a named Window instance. It
    follows integer literals and unambiguous bindings across script files.
    """
    scan = _Scan()
    for path, raw in scripts:
        if not path.lower().endswith(SCRIPT_EXTENSIONS) or raw.startswith(b"\xfe\xfe"):
            continue
        try:
            text = decode_text(raw, encoding).text
        except UnicodeError:
            continue
        if "\0" in text:
            continue
        for block in _code_blocks(path, text):
            try:
                scan.add(path, block)
            except TjsLexError:
                continue
    return scan.result()
