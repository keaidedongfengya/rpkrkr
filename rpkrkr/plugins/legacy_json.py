"""The data grammar and Scripts members exported by json.dll."""

import json
import re

from . import PythonPlugin
from .legacy_parsers import _read_text, require
from .tjs import TjsArray, TjsObject, TjsRuntimeError, to_int, to_str


_SKIP = re.compile(r"(?:[\x00-\x20]+|(?:#|//)[^\r\n]*|/\*[\s\S]*?\*/)*")
_NUMERIC = re.compile(r"[0-9.+-][0-9.+eE-]*")
_REAL_PREFIX = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INTEGER_PREFIX = re.compile(r"[+-]?(?:0[0-7]*|[1-9][0-9]*)")
_WORD = re.compile(r"[a-z]+")
_QUOTED = re.compile(r""""(?:[^"\\\r\n\x00]|\\[^\r\n])*"|'(?:[^'\\\r\n\x00]|\\[^\r\n])*'""")
_ESCAPE = re.compile(r"\\(u.{4}|x.{2}|.)", re.S)
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
_WORDS = {"true": 1, "false": 0, "null": None, "void": None}


def _unescape(match):
    text = match[1]
    if len(text) > 1:
        digits = re.match(r"[0-9a-fA-F]+", text[1:])
        return chr(int(digits[0], 16)) if digits else "\x00"
    return _ESCAPES.get(text, text)


def _number(token):
    if "." in token:
        prefix = _REAL_PREFIX.match(token)
        return float(prefix[0]) if prefix else 0.0
    prefix = _INTEGER_PREFIX.match(token)
    if prefix is None:
        return 0
    number = prefix[0]
    base = 8 if number.lstrip("+-").startswith("0") else 10
    # _wcstoi64 saturates on overflow.
    digits = number.lstrip("+-0")
    value = int(number, base) if len(digits) <= 22 else (-2**63 if number.startswith("-") else 2**63 - 1)
    return min(2**63 - 1, max(-2**63, value))


class _Reader:
    def __init__(self, text):
        self.text = text
        self.pos = 0

    def peek(self):
        self.pos = _SKIP.match(self.text, self.pos).end()
        return self.text[self.pos:self.pos + 1]

    def value(self):
        char = self.peek()
        if char in ("[", "{"):
            self.pos += 1
            return self.container(char == "{")
        if char in ("'", '"'):
            quoted = _QUOTED.match(self.text, self.pos)
            if quoted is not None:
                self.pos = quoted.end()
                text = _ESCAPE.sub(_unescape, quoted[0][1:-1])
                return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
        number = _NUMERIC.match(self.text, self.pos)
        if number is not None:
            self.pos = number.end()
            return _number(number[0])
        word = _WORD.match(self.text, self.pos)
        if word is not None and word[0] in _WORDS:
            self.pos = word.end()
            return _WORDS[word[0]]
        raise ValueError(self.pos)

    def container(self, is_object):
        close = "}" if is_object else "]"
        result = TjsObject() if is_object else TjsArray()
        while (char := self.peek()) != close:
            if char in (",", ";"):
                if not is_object:
                    result.items.append(None)
            elif is_object:
                key = to_str(self.value())
                sep = self.peek()
                if sep not in (":", "="):
                    raise ValueError(self.pos)
                self.pos += 2 if self.text.startswith("=>", self.pos) else 1
                result.set(key, self.value())
            else:
                result.items.append(self.value())
            char = self.peek()
            if char == close:
                break
            if char not in (",", ";"):
                raise ValueError(self.pos)
            self.pos += 1
        self.pos += 1
        return result


def _parse(text):
    try:
        return _Reader(text).value()
    except (ValueError, RecursionError) as error:
        raise TjsRuntimeError("JSONファイル のパースに失敗しました") from error


def _stringify(value, newline, depth=0, ancestors=None):
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)):
        return to_str(value).lstrip("+")
    if not isinstance(value, TjsObject) or value.invalid:
        return "null"
    if ancestors is None:
        ancestors = set()
    identity = id(value)
    if identity in ancestors:
        raise TjsRuntimeError("Cannot serialize a cyclic object to JSON")
    ancestors.add(identity)
    try:
        def child(item):
            return _stringify(item, newline, depth + 1, ancestors)

        if isinstance(value, TjsArray):
            start, end = "[", "]"
            items = [child(item) for item in value.items]
        else:
            start, end = "{", "}"
            items = [json.dumps(key, ensure_ascii=False) + ":" + child(item) for key, item in value.props.items()]
        indent = newline + " " * (depth + 1)
        return start + indent + ("," + indent).join(items) + newline + " " * depth + end
    finally:
        ancestors.remove(identity)


def install(context):
    def evaluate(this, args):
        require(args, 1, "Scripts.evalJSON")
        return _parse(to_str(args[0]))

    def evaluate_storage(this, args):
        require(args, 1, "Scripts.evalJSONStorage")
        if context.storage.host_storage_unavailable(args[0]):
            return None
        return _parse(_read_text(context, args))

    def stringify(this, args):
        require(args, 1, "Scripts.toJSONString")
        newline = "\n" if len(args) > 1 and to_int(args[1]) == 1 else "\r\n"
        return _stringify(args[0], newline)

    def save(this, args):
        require(args, 2, "Scripts.saveJSON")
        name = to_str(args[0])
        if context.storage.host_storage_unavailable(name):
            return
        text = stringify(this, [args[1], *args[3:4]])
        encoding = "utf-8" if len(args) > 2 and to_int(args[2]) else getattr(context.storage, "text_encoding", "cp932")
        if encoding == "auto":
            encoding = "cp932"
        try:
            context.storage.storage_write(name, text.encode(encoding, "replace"))
        except (OSError, ValueError) as error:
            raise TjsRuntimeError("cannot open : " + name) from error

    for name, callback in {"evalJSON": evaluate, "evalJSONStorage": evaluate_storage,
                           "toJSONString": stringify, "saveJSON": save}.items():
        context.method("Scripts." + name, callback)


PLUGINS = (PythonPlugin("json.dll", install),)
