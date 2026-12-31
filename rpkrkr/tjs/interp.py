# -*- coding: utf-8 -*-
"""Execute TJS2 source and implement its values, scopes, and object model."""

from codecs import unicode_escape_decode
import math
import re
from contextlib import contextmanager
from functools import cmp_to_key

from .eval_native import _LOOPS as _NATIVE_CONTROL_TYPES, run_control as _run_native_control
from .parser import (
    _parse_runtime_expression,
    Num, Null, Str, Regex, Ident, This, Super, Global, Void,
    BinOp, UnOp, Assign, Cond, Member, Index, Call, New,
    ArrayLit, DictLit, FuncExpr, Comma,
    ExprStmt, VarDecl, If, While, DoWhile, For, Break, Continue, Return,
    Block, FuncDecl, ClassDecl, PropertyDecl, Switch, Case, Try, Throw, With,
    Program,
)

__all__ = [
    "TjsError", "TjsRuntimeError", "Interpreter", "Scope",
    "TjsObject", "TjsArray", "TjsFunction", "BoundMethod",
    "to_bool", "to_str", "to_num", "to_int", "equal", "strict_equal",
]


class TjsError(Exception):
    pass


class TjsRuntimeError(TjsError):
    def __init__(self, message, line=0):
        self.line = line
        super().__init__(message)


# Control-flow signals.

class _Return(Exception):
    def __init__(self, value):
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Throw(Exception):
    def __init__(self, value):
        self.value = value


# ============================================================================
# Value semantics.
# ============================================================================


def to_bool(v):
    if v is None or v is NULL:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return to_int(v) != 0
    if isinstance(v, bytes):
        return bool(v)
    return True



_NUMBER_PREFIX = re.compile(
    r"[+-]?(?:0[xX][0-9a-fA-F]+|0[bB][01]+|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
)
_ASTRAL_CHAR = re.compile(r"[\U00010000-\U0010ffff]")
_INT_MASK = (1 << 64) - 1


def _signed_int(value):
    sign = 1 << 63
    return ((value & _INT_MASK) ^ sign) - sign


def _utf16_units(text):
    if type(text) is str:
        if text.isascii() or _ASTRAL_CHAR.search(text) is None:
            return text
    elif all(ord(character) <= 0xffff for character in text):
        return text
    return _expand_utf16_units(text)


def _expand_utf16_units(text):
    raw = text.encode("utf-16-le", "surrogatepass")
    return _decode_utf16_units(raw)


def _decode_utf16_units(raw):
    if type(raw) is bytes and len(raw) >= 128 and not len(raw) % 2:
        # Escape each code unit independently so adjacent surrogates stay
        # separate without consulting a registered codec error handler.
        hexadecimal = raw.hex().encode("ascii")
        escaped = bytearray(b"\\u0000" * (len(raw) // 2))
        escaped[2::6] = hexadecimal[2::4]
        escaped[3::6] = hexadecimal[3::4]
        escaped[4::6] = hexadecimal[::4]
        escaped[5::6] = hexadecimal[1::4]
        return unicode_escape_decode(escaped)[0]
    return "".join(chr(lo | (hi << 8)) for lo, hi in zip(raw[::2], raw[1::2]))


def _join_utf16_units(units):
    return units.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def _string_index(units, index):
    return units[index] if 0 <= index < len(units) else ""


def _encoded_utf16_index(units, index):
    if type(index) is not int:
        return _string_index(_decode_utf16_units(units), index)
    if 0 <= index < len(units) // 2:
        offset = 2 * index
        return chr(units[offset] | units[offset + 1] << 8)
    return ""


_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_TJS_WHITESPACE = "".join(map(chr, range(1, 33)))
_STRING_RAW_MEMBERS = frozenset(("sprintf", "escape", "replace", "split", "repeat",
                                 "toUpperCase", "toLowerCase", "trim"))
_STRING_SINGLE_UNIT_MEMBERS = frozenset(("length", "count", "charAt"))


_C_ESCAPES = {
    "\a": r"\a", "\b": r"\b", "\f": r"\f", "\n": r"\n",
    "\r": r"\r", "\t": r"\t", "\v": r"\v", "\\": r"\\",
    "'": r"\'", '"': r'\"',
}
_ESCAPE_C_NEEDS_WORK = re.compile(r"""[\x00-\x1f\\'"]""")


def _escape_c(text):
    if type(text) is not str or len(text) < 256:
        return _escape_c_python(text)
    nul = text.find("\0")
    if 0 <= nul < len(text) // 2:
        text = text[:nul]
    if len(text) < 256:
        return _escape_c_python(text)
    if len(text) <= 512 and text.isascii() and _ESCAPE_C_NEEDS_WORK.search(text) is None:
        return text
    from .native_accel import escape_c

    result = escape_c(text)
    if result is not None:
        return result
    return _escape_c_python(text)


def _escape_c_python(text):
    # Match tTJSString::EscapeC, including hex digits after a hex escape.
    escaped = []
    after_hex = False
    for character in text.partition("\0")[0]:
        if character in _C_ESCAPES:
            escaped.append(_C_ESCAPES[character])
            after_hex = False
        elif ord(character) < 0x20 or (after_hex and character in "0123456789abcdefABCDEF"):
            escaped.append("\\x%02x" % ord(character))
            after_hex = True
        else:
            escaped.append(character)
            after_hex = False
    return "".join(escaped)


def _tjs_parse_number(s):
    """Parse the numeric prefix used by TJS conversions such as int '16x'."""
    s = s.lstrip()
    word = re.match(r"[A-Za-z_][A-Za-z_0-9]*", s)
    if word:
        return {"true": 1, "false": 0, "NaN": math.nan, "Infinity": math.inf}.get(word[0])
    match = _NUMBER_PREFIX.match(s)
    if not match:
        return None
    digits = match[0]
    unsigned = digits.lstrip("+-").lower()
    if unsigned.startswith(("0x", "0b")):
        return _signed_int(int(digits, 0))
    if "." in digits or "e" in unsigned:
        return float(digits)
    return _signed_int(int(digits))


def to_int(v):
    if v is None:
        return 0
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return 0
        return int(v)
    if isinstance(v, str):
        n = _tjs_parse_number(v)
        return to_int(n)
    return 0


def to_num(v):
    if type(v) is int:
        return v
    if v is None:
        return 0
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        n = _tjs_parse_number(v)
        return n if n is not None else 0
    return 0


def to_str(v):
    if type(v) is str:
        return v
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if math.isnan(v):
            return "NaN"
        if math.isinf(v):
            return "Infinity" if v > 0 else "-Infinity"
        # Format integral real values without a fractional part.
        if v == int(v) and abs(v) < 1e16:
            return str(int(v))
        return repr(v)
    if isinstance(v, bytes):
        return v.decode("latin-1")
    if isinstance(v, TjsObject):
        return "[object]"
    return str(v)


_SPRINTF_FIELD = re.compile(r"%([-+ #0]*)([0-9]*|\*)(?:\.([0-9]+|\*))?([diouxXfegEGcs%])|%")


def _sprintf(fmt, args):
    values = iter(args)

    def replace(match):
        flags, width, precision, kind = match.groups()
        if kind is None:
            raise TjsRuntimeError("Invalid sprintf format")
        if kind == "%":
            return "%"
        try:
            width = to_int(next(values)) if width == "*" else int(width or 0)
            if precision is not None:
                precision = to_int(next(values)) if precision == "*" else int(precision)
                if precision < 0:
                    precision = None
            value = next(values)
        except StopIteration as exc:
            raise TjsRuntimeError("Not enough arguments for sprintf") from exc
        if width < 0:
            flags += "-"
            width = -width
        if kind in "cs":
            text = to_str(value)
            if kind == "c":
                text = text[:1]
            elif precision:
                text = text[:precision]
            return text.ljust(width) if "-" in flags else text.rjust(width)
        if width + (precision or 0) > 900:
            raise TjsRuntimeError("sprintf numeric field is too wide")
        if kind in "diouxX":
            value = to_int(value)
            if kind in "ouxX":
                value &= (1 << 64) - 1
        else:
            value = to_num(value)
        spec = "%" + flags + (str(width) if width else "")
        if precision is not None:
            spec += "." + str(precision)
        return (spec + kind) % value

    return _SPRINTF_FIELD.sub(replace, fmt)


def equal(a, b):
    """Compare TJS variants using == semantics."""
    if isinstance(a, str) and isinstance(b, (str, int, float, type(None))):
        return a == to_str(b)
    if isinstance(b, str) and isinstance(a, (int, float, type(None))):
        return to_str(a) == b
    if isinstance(a, (int, float, type(None))) and isinstance(b, (int, float, type(None))):
        return to_num(a) == to_num(b)
    if isinstance(a, bytes) and isinstance(b, bytes):
        return a == b
    return getattr(a, "func", a) is getattr(b, "func", b)


def strict_equal(a, b):
    """Compare TJS variants using === semantics."""
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    if isinstance(a, BoundMethod) or isinstance(b, BoundMethod):
        return (getattr(a, "func", a) is getattr(b, "func", b)
                and getattr(a, "this", None) is getattr(b, "this", None))
    if type(a) is not type(b):
        return False
    if isinstance(a, (str, float, bytes)):
        return a == b
    return a is b


# ============================================================================
# TJS object model.
# ============================================================================


class TjsObject:
    """TJS object with named members and optional class information."""

    __slots__ = ("props", "cls", "invalid", "class_names", "strict_member_reads", "_raw_members", "_call_missing",
                  "_hidden_members", "_native_invalidate", "_invalidating", "_rpkrkr_image_storage", "__weakref__")

    def __init__(self, cls=None):
        self.props = {}
        self.cls = cls
        self.invalid = False
        self.class_names = None
        self.strict_member_reads = False
        self._raw_members = None
        self._hidden_members = None
        self._call_missing = False
        self._rpkrkr_image_storage = ""

    def get(self, name):
        if type(name) is not str:
            name = to_str(name)
        props = self.props
        if name in props:
            return props[name]
        if self.cls is not None:
            return self.cls.lookup(name, self)
        return None

    def set(self, name, value):
        if type(name) is not str:
            name = to_str(name)
        if self._hidden_members is not None:
            self._hidden_members.discard(name)
        self.props[name] = value

    def set_raw(self, name, value):
        name = to_str(name)
        if self.cls is not None and isinstance(self.cls.lookup(name, self), PropertyRef):
            if self._raw_members is None:
                self._raw_members = set()
            self._raw_members.add(name)
        self.set(name, value)

    def delete(self, name):
        name = to_str(name)
        if self._raw_members is not None:
            self._raw_members.discard(name)
        if self._hidden_members is not None:
            self._hidden_members.discard(name)
        return self.props.pop(name, _MISSING) is not _MISSING

    def has(self, name):
        if type(name) is not str:
            name = to_str(name)
        return name in self.props or (self.cls is not None and self.cls.has(name))

    def keys(self):
        return list(self.props.keys())

    def visible_keys(self):
        keys = self.keys()
        if self._hidden_members:
            return [key for key in keys if key not in self._hidden_members]
        return keys

    def hide_member(self, name):
        if self._hidden_members is None:
            self._hidden_members = set()
        self._hidden_members.add(to_str(name))

    def __repr__(self):
        # Avoid traversing the entire object graph when formatting an object.
        return "TjsObject(<%d props>)" % len(self.props)


_ARRAY_INDEX_NAME = re.compile(r"[ \t\r\n\f\v]*([+-]?)[ \t\r\n\f\v]*([0-9]+)[0-9.]*[ \t\r\n\f\v]*")


class TjsArray(TjsObject):
    """TJS array with numeric indices and a length property."""

    __slots__ = ("items",)

    def __init__(self, items=None):
        super().__init__()
        self.items = list(items or [])

    def _index(self, name):
        if isinstance(name, float):
            # KiriKiri sends real keys to Array as member names using %.15g.
            # Array recognizes decimal names, including the signed real zero.
            name = format(name, ".15g")
        if isinstance(name, str):
            match = _ARRAY_INDEX_NAME.fullmatch(name)
            if match is None:
                return None
            sign, digits = match.groups()
            name = int(digits)
            if sign == "-":
                name = -name
        if not isinstance(name, int):
            return None
        return name + len(self.items) if name < 0 else name

    def get(self, name):
        if name in ("count", "length"):
            return len(self.items)
        index = self._index(name)
        if index is not None:
            return self.items[index] if 0 <= index < len(self.items) else None
        if self.props and name in self.props:
            return self.props[name]
        if name == "join":
            return NativeFunction("join", self._join)
        if name == "sort":
            return _ArraySort(self)
        if name == "reverse":
            return NativeFunction("reverse", lambda t, a: self.items.reverse())
        if name == "clear":
            return NativeFunction("clear", lambda t, a: self.items.clear())
        if name == "erase":
            return NativeFunction("erase", self._erase)
        if name == "assign":
            def _assign(t, a):
                self.items.clear()
                if a and isinstance(a[0], TjsArray):
                    self.items.extend(a[0].items)
                elif a and isinstance(a[0], TjsObject):
                    for key in a[0].visible_keys():
                        value = a[0].get(key)
                        self.items.extend((key, value))
                elif a and isinstance(a[0], list):
                    self.items.extend(a[0])
                return None
            return NativeFunction("assign", _assign)
        if name == "add":
            return NativeFunction("add", self._add)
        if name == "remove":
            return NativeFunction("remove", self._remove)
        if name == "push":
            return NativeFunction("push", self._push)
        if name == "unshift":
            return NativeFunction("unshift", self._unshift)
        if name == "pop":
            return NativeFunction(
                "pop", lambda t, a: self.items.pop() if self.items else None)
        if name == "shift":
            return NativeFunction("shift", lambda t, a: self.items.pop(0) if self.items else None)
        if name == "insert":
            return NativeFunction("insert", self._insert)
        if name == "find":
            return NativeFunction("find", self._find)
        if name == "indexOf":
            return NativeFunction(
                "indexOf",
                lambda t, a: self.items.index(a[0]) if a and a[0] in self.items else -1)
        return super().get(name)

    def set(self, name, value):
        if name in ("count", "length"):
            count = to_int(value)
            if count < 0:
                raise TjsRuntimeError("Invalid Array length: %s" % count)
            del self.items[count:]
            self.items.extend([None] * (count - len(self.items)))
            return
        index = self._index(name)
        if index is not None:
            if index < 0:
                raise TjsRuntimeError("Array index out of range: %s" % name)
            if index >= len(self.items):
                self.items.extend([None] * (index + 1 - len(self.items)))
            self.items[index] = value
            return
        super().set(name, value)

    def delete(self, name):
        index = self._index(name)
        if index is not None and 0 <= index < len(self.items):
            del self.items[index]
            return True
        return super().delete(name)

    def has(self, name):
        index = self._index(name)
        if index is not None:
            return 0 <= index < len(self.items)
        return super().has(name)

    def _join(self, this, args):
        if not args:
            raise TjsRuntimeError("Array.join requires a delimiter")
        purge_void = len(args) >= 3 and to_bool(args[2])
        return to_str(args[0]).join(to_str(item) for item in self.items
                                    if not purge_void or item is not None)

    def _erase(self, this, args):
        if not args:
            raise TjsRuntimeError("Array.erase requires an index")
        index = self._index(to_int(args[0]))
        if not 0 <= index < len(self.items):
            raise TjsRuntimeError("Array index out of range: %s" % args[0])
        del self.items[index]

    def _add(self, this, args):
        if not args:
            raise TjsRuntimeError("Array.add requires a value")
        self.items.append(args[0])
        return len(self.items) - 1

    def _remove(self, this, args):
        if not args:
            raise TjsRuntimeError("Array.remove requires a value")
        if len(args) >= 2 and not to_bool(args[1]):
            index = self._find(this, args[:1])
            if index == -1:
                return 0
            del self.items[index]
            return 1
        remaining = [item for item in self.items if not strict_equal(args[0], item)]
        count = len(self.items) - len(remaining)
        self.items[:] = remaining
        return count

    def _push(self, this, args):
        self.items.extend(args)
        return len(self.items)

    def _unshift(self, this, args):
        self.items[:0] = args
        return len(self.items)

    def _insert(self, this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Array.insert requires an index and a value")
        index = self._index(to_int(args[0]))
        if not 0 <= index <= len(self.items):
            raise TjsRuntimeError("Array index out of range: %s" % args[0])
        self.items.insert(index, args[1])

    def _find(self, this, args):
        if not args:
            raise TjsRuntimeError("Array.find requires a value")
        start = to_int(args[1]) if len(args) > 1 else 0
        if start < 0:
            start = max(0, start + len(self.items))
        for index in range(start, len(self.items)):
            if strict_equal(args[0], self.items[index]):
                return index
        return -1

    def __repr__(self):
        return "TjsArray(<%d items>)" % len(self.items)


def _null():
    return NULL


class _Null(TjsObject):
    __slots__ = ()

    def __bool__(self):
        return False

    def __reduce__(self):
        return _null, ()

    def set(self, name, value):
        raise TjsRuntimeError("Cannot set a member on null")


NULL = _Null()
NULL.invalid = True


def _clone_value(v):
    """Copy mutable defaults so instances receive independent values."""
    if v is NULL:
        return v
    if isinstance(v, TjsArray):
        return TjsArray([_clone_value(x) for x in v.items])
    if isinstance(v, TjsObject):
        o = TjsObject(v.cls)
        o.props = {k: _clone_value(x) for k, x in v.props.items()}
        return o
    return v


class TjsClass:
    """TJS class with methods, per-instance defaults, and base classes."""

    __slots__ = ("name", "methods", "properties", "bases", "scope", "fields", "unresolved_bases",
                 "field_initializers", "members", "_call_missing", "trace_location",
                 "strict_member_reads", "class_names", "_static_members", "_hidden_members",
                 "bases_need_resolution")

    def __init__(self, name, bases=None, scope=None):
        self.name = name
        self.methods = {}
        self.properties = {}
        self.members = {}
        self._static_members = None
        self._hidden_members = None
        self.trace_location = None
        self.class_names = None
        self.bases = list(bases or [])
        self.unresolved_bases = ()
        self.bases_need_resolution = any(getattr(base, "bases_need_resolution", False) for base in self.bases)
        self.strict_member_reads = any(getattr(base, "strict_member_reads", False) for base in self.bases)
        self.scope = scope
        #: Default values for members declared with var in the class body.
        self.fields = {}
        self.field_initializers = []
        self._call_missing = False

    def lookup(self, name, instance, *, bind_method=True):
        cls = self
        while True:
            if instance is None and name in cls.members:
                return cls.members[name]
            accessors = cls.properties.get(name, _MISSING)
            if accessors is not _MISSING:
                getter, setter = accessors
                return PropertyRef(getter, setter, instance)
            method = cls.methods.get(name, _MISSING)
            if method is not _MISSING:
                if not bind_method and type(method) in (TjsFunction, NativeFunction):
                    return method
                return BoundMethod(method, instance)
            bases = cls.bases
            if len(bases) == 1:
                base = bases[0]
                if type(base) is TjsClass or (instance is not None and type(base) is NativeClass):
                    # The common instance lookup can walk a single base without
                    # recursive calls. Keep custom and static lookups dispatched.
                    cls = base
                    continue
            # TJS registers bases in declaration order and looks them up in
            # reverse, so the last base overrides earlier inherited members.
            for base in reversed(bases):
                if isinstance(base, TjsClass):
                    if not bind_method and type(base) in (TjsClass, NativeClass):
                        value = TjsClass.lookup(base, name, instance, bind_method=False)
                    else:
                        value = base.lookup(name, instance)
                    if value is not None:
                        return value
            return None

    def has(self, name):
        if name in self.methods or name in self.properties:
            return True
        for base in self.bases:
            if isinstance(base, TjsClass) and base.has(name):
                return True
        return False

    def get(self, name):
        return self.members.get(to_str(name))

    def set(self, name, value):
        self.members[to_str(name)] = value

    def initialize_fields(self, interp, instance):
        for base in self.bases:
            if isinstance(base, TjsClass):
                base.initialize_fields(interp, instance)
        for name, value in self.fields.items():
            instance.props[name] = _clone_value(value)
        # RegisterObjectMember copies class values, including object references.
        for name, value in self.members.items():
            if self._static_members is None or name not in self._static_members:
                # Script class registration rebinds copied closures to the new
                # instance. Native classes install their members separately.
                if not isinstance(self, NativeClass):
                    value = interp.change_this(value, instance)
                instance.set(name, value)
                if self._hidden_members and name in self._hidden_members:
                    instance.hide_member(name)
        if self.field_initializers:
            if interp.trace_enabled and self.trace_location is not None:
                filename, line = self.trace_location
                with interp.trace_frame(filename, line, "class", self.name):
                    self._initialize_script_fields(interp, instance)
            else:
                self._initialize_script_fields(interp, instance)

    def _initialize_script_fields(self, interp, instance):
        scope = Scope(parent=self.scope, this_obj=instance)
        scope.declare("this", instance)
        scope.declare("__owner_class", self)
        with interp.source_frame():
            for name, expr in self.field_initializers:
                instance.props[name] = interp.eval(expr, scope)

    def initialize(self, interp, this, args):
        ctor = self.methods.get(self.name) or self.methods.get("constructor")
        if ctor is not None:
            ctor.call(interp, this, args)


class PropertyRef:
    """Accessor reference resolved by the interpreter on member access."""

    __slots__ = ("getter", "setter", "instance")

    def __init__(self, getter, setter, instance):
        self.getter = getter
        self.setter = setter
        self.instance = instance

    def __repr__(self):
        return "PropertyRef(%r)" % (self.instance,)


class TjsFunction:
    """Script-defined TJS function."""

    __slots__ = ("name", "params", "rest", "body", "closure", "owner_class", "trace_kind", "trace_name")

    def __init__(self, name, params, rest, body, closure, *, trace_kind="function", trace_name=None):
        self.name = name or "(anonymous)"
        self.params = params
        self.rest = rest
        self.body = body
        self.closure = closure
        self.trace_kind = trace_kind
        self.trace_name = trace_name or self.name
        #: The declaring class determines where super lookup starts.
        self.owner_class = None

    def call(self, interp, this, args):
        previous = interp._source_frame
        interp._source_frame = _SourceFrame(local_functions=self.trace_kind == "function")
        try:
            if interp.trace_enabled:
                with interp.trace_frame(getattr(self.body, "filename", "<tjs>"),
                                        getattr(self.body, "line", 1), self.trace_kind, self.trace_name):
                    return self._call(interp, this, args)
            return self._call(interp, this, args)
        finally:
            interp._source_frame = previous

    def _call(self, interp, this, args):
        scope = Scope(parent=self.closure, this_obj=this)
        variables = scope.vars
        variables["this"] = this
        # Forward the original arguments so nested calls can use the ... form.
        variables["__args"] = args
        variables["__rest_start"] = len(self.params) if self.rest is not None else 0
        if self.owner_class is not None:
            variables["__owner_class"] = self.owner_class

        for i, (pname, default) in enumerate(self.params):
            if i < len(args) and args[i] is not None:
                variables[pname] = args[i]
            elif default is not None:
                variables[pname] = interp.eval(default, scope)
            else:
                variables[pname] = None

        if self.rest is not None:
            rest_name = self.rest if isinstance(self.rest, str) and self.rest != "*" else "args"
            variables[rest_name] = TjsArray(args[len(self.params):])

        try:
            interp.exec_stmt(self.body, scope)
        except _Return as r:
            return r.value
        return None

    def __repr__(self):
        return "TjsFunction(%s)" % self.name


class CallArguments(list):
    """Call values, array spreads, and the VM slots a native function can write through."""

    __slots__ = ("bindings", "array_spread")

    def __init__(self):
        super().__init__()
        self.bindings = {}
        self.array_spread = False

    def append_bound(self, owner, key, value):
        self.bindings[len(self)] = owner, key
        self.append(value)

    def refreshed(self):
        for index, (owner, key) in self.bindings.items():
            self[index] = owner.get(key) if isinstance(owner, dict) else owner[key]
        return self

    def extend_array(self, values):
        self.array_spread |= bool(values)
        self.extend(values)

    def extend_forwarded(self, args, start):
        bindings = {}
        if isinstance(args, CallArguments):
            args.refreshed()
            bindings = args.bindings
        for index in range(start, len(args)):
            owner, key = bindings.get(index, (args, index))
            self.append_bound(owner, key, args[index])

    def write(self, index, value):
        binding = self.bindings.get(index)
        if binding is not None:
            owner, key = binding
            owner[key] = value
        self[index] = value


class NativeFunction:
    """Callable backed by a Python function."""

    __slots__ = ("name", "fn", "members", "without_result")

    def __init__(self, name, fn, *, members=None, without_result=None):
        self.name = name
        self.fn = fn
        self.members = members
        self.without_result = without_result

    def call(self, interp, this, args, *, result_required=True):
        callback = self.fn if result_required or self.without_result is None else self.without_result
        hooks = interp._native_interceptors.get(self)
        if hooks:
            handlers = tuple(hooks.values())

            def invoke(index, forwarded):
                if index < 0:
                    return callback(this, forwarded)
                return handlers[index](lambda updated: invoke(index - 1, updated), this, forwarded)

            return invoke(len(handlers) - 1, args)
        return callback(this, args)

    def __repr__(self):
        return "NativeFunction(%s)" % self.name


class NativeArrayClass(NativeFunction):
    __slots__ = ("script_members",)

    def __init__(self, members):
        super().__init__("Array", None, members=members)
        self.script_members = {}

    def call(self, interp, this, args):
        if args:
            raise TjsRuntimeError("Array takes no constructor arguments")
        array = TjsArray()
        for name, value in self.script_members.items():
            receiver = value.this if isinstance(value, BoundMethod) else (
                value.instance if isinstance(value, PropertyRef) else None)
            if receiver is None or receiver is NULL:
                value = interp.change_this(value, array)
            array.set_raw(name, value)
        return array


class _ArraySort(NativeFunction):
    def __init__(self, array):
        super().__init__("sort", None)
        self.array = array

    def call(self, interp, this, args):
        order = args[0] if args else None
        if hasattr(order, "call"):
            def compare(left, right):
                if to_bool(order.call(interp, None, [left, right])):
                    return -1
                return int(to_bool(order.call(interp, None, [right, left])))
            key = cmp_to_key(compare)
        elif order in ("0", "9"):
            key = to_num
        elif order in ("a", "z"):
            key = to_str
        else:
            def compare(left, right):
                if interp.binop("T_LT", left, right):
                    return -1
                return int(interp.binop("T_LT", right, left))
            key = cmp_to_key(compare)
        self.array.items[:] = sorted(self.array.items, key=key, reverse=order in ("-", "9", "z"))


class BoundMethod:
    """Bind a function to its receiver for member access and incontextof."""

    __slots__ = ("func", "this")

    def __init__(self, func, this):
        self.func = func
        self.this = this

    def receiver(self, context):
        return context if self.this is None or self.this is NULL else self.this

    def call(self, interp, this, args):
        return self.func.call(interp, self.receiver(this), args)

    def __repr__(self):
        return "BoundMethod(%r, %r)" % (self.func, self.this)


class SuperProxy:
    """Resolve super against the base class while keeping the current receiver."""

    __slots__ = ("cls", "this")

    def __init__(self, cls, this):
        self.cls = cls
        self.this = this

    def __repr__(self):
        return "SuperProxy(%r)" % (self.cls,)


class GlobalProperty:
    """Top-level TJS property accessor."""

    def __init__(self, getter, setter):
        self.getter = getter
        self.setter = setter

    def get(self, interp):
        if self.getter is None:
            return None
        return self.getter.call(interp, None, [])

    def set(self, interp, value):
        if self.setter is None:
            raise TjsRuntimeError(interp.messages.get("TJSAccessDenyed", "Cannot write a read-only property"))
        self.setter.call(interp, None, [value])

    def __repr__(self):
        return "GlobalProperty(getter=%r, setter=%r)" % (self.getter, self.setter)


class Scope:
    """Resolve locals, receiver members, enclosing scopes, and globals in that order."""

    __slots__ = ("vars", "parent", "this_obj", "export")

    def __init__(self, parent=None, this_obj=None, *, export=False):
        self.vars = {}
        self.parent = parent
        self.this_obj = this_obj
        self.export = export

    def declare(self, name, value=None):
        if self.export:
            self.this_obj.set(name, value)
        else:
            self.vars[name] = value

    def lookup(self, name):
        s = self
        while s is not None:
            if name in s.vars:
                return s.vars[name]
            if s.this_obj is not None and isinstance(s.this_obj, TjsObject):
                v = s.this_obj.get(name)
                if v is not None:
                    return v
            s = s.parent
        return None

    def has(self, name):
        s = self
        while s is not None:
            if name in s.vars:
                return True
            if isinstance(s.this_obj, TjsObject):
                if s.this_obj.has(name) or s.this_obj.get(name) is not None:
                    return True
            s = s.parent
        return False

    def assign(self, name, value):
        s = self
        while s is not None:
            if name in s.vars:
                s.vars[name] = value
                return
            if s.this_obj is not None and isinstance(s.this_obj, TjsObject):
                if name in s.this_obj.props:
                    s.this_obj.props[name] = value
                    return
            s = s.parent
        # Assign to the global scope when the name has no declaration.
        root = self
        while root.parent is not None:
            root = root.parent
        root.vars[name] = value


# ============================================================================
# Interpreter.
# ============================================================================


class _GlobalObject(TjsObject):
    """Expose global_scope so x and global.x refer to the same global declaration."""

    __slots__ = ("interp",)

    def __init__(self, interp):
        super().__init__()
        self.interp = interp

    def get(self, name):
        return self.interp.global_scope.vars.get(name)

    def set(self, name, value):
        self.interp.global_scope.vars[name] = value

    def keys(self):
        return list(self.interp.global_scope.vars.keys())

    def has(self, name):
        return to_str(name) in self.interp.global_scope.vars

    def delete(self, name):
        return self.interp.global_scope.vars.pop(to_str(name), _MISSING) is not _MISSING

    def __repr__(self):
        return "global"


class _SourceFrame:
    """Positive TJS VM registers retained between expressions in one invocation."""

    __slots__ = ("values", "base", "next_register", "result", "evaluating", "local_functions")

    def __init__(self, *, local_functions=False):
        self.values = {}
        self.base = self.next_register = 1
        self.result = 0
        self.evaluating = False
        self.local_functions = local_functions

    def reserve(self):
        register = self.next_register
        self.next_register += 1
        return register

    def store(self, value, register=0):
        if not register:
            register = self.next_register
            self.next_register = register + 1
        self.result = register
        self.values[register] = value
        return value

    @contextmanager
    def hold(self, value):
        base = self.base
        self.values[base] = value
        self.base += 1
        try:
            yield base
        finally:
            self.base = base


_SOURCE_CONSTANTS = (Num, Null, Str, Global, FuncExpr)
_SOURCE_CONSTANT_TYPES = frozenset(_SOURCE_CONSTANTS)
_CONDITIONAL_EXPRESSION_TYPES = frozenset((Cond, Comma, BinOp, UnOp))
_RESULT_EXPRESSION_TYPES = frozenset((Call, New, Assign, ArrayLit, DictLit))
_TYPE_NAMES = {"int": "Integer", "real": "Real", "string": "String", "octet": "Octet",
               "object": "Object", "function": "Object", "undefined": "void"}
_COMPARISONS = frozenset(("T_NOTEQUAL", "T_EQUALEQUAL", "T_DISCNOTEQUAL", "T_DISCEQUAL",
                          "T_LT", "T_GT", "T_LTOREQUAL", "T_GTOREQUAL"))
_LOGICAL = frozenset(("T_LOGICALAND", "T_LOGICALOR"))
_COMPOUND_ASSIGNMENTS = {
    "T_PLUSEQUAL": "T_PLUS",
    "T_MINUSEQUAL": "T_MINUS",
    "T_ASTERISKEQUAL": "T_ASTERISK",
    "T_SLASHEQUAL": "T_SLASH",
    "T_PERCENTEQUAL": "T_PERCENT",
    "T_BACKSLASHEQUAL": "T_BACKSLASH",
    "T_AMPERSANDEQUAL": "T_AMPERSAND",
    "T_VERTLINEEQUAL": "T_VERTLINE",
    "T_CHEVRONEQUAL": "T_CHEVRON",
    "T_LARITHSHIFTEQUAL": "T_LARITHSHIFT",
    "T_RARITHSHIFTEQUAL": "T_RARITHSHIFT",
    "T_RBITSHIFTEQUAL": "T_RBITSHIFT",
    "T_LOGICALOREQUAL": "T_LOGICALOR",
    "T_LOGICALANDEQUAL": "T_LOGICALAND",
}
_FOLDABLE_BINARY = _COMPARISONS | _LOGICAL | frozenset((
    "T_PLUS", "T_MINUS", "T_ASTERISK", "T_SLASH", "T_BACKSLASH", "T_PERCENT",
    "T_VERTLINE", "T_CHEVRON", "T_AMPERSAND", "T_RARITHSHIFT", "T_LARITHSHIFT", "T_RBITSHIFT",
))
_FOLDABLE_UNARY = frozenset(("T_EXCRAMATION", "T_TILDE", "T_SHARP", "T_DOLLAR",
                             "T_UPLUS", "T_UMINUS", "T_INT", "T_REAL", "T_STRING", "T_OCTET"))


def _is_constant(node):
    node_type = type(node)
    if node_type is BinOp:
        return node.op in _FOLDABLE_BINARY and _is_constant(node.left) and _is_constant(node.right)
    if node_type is UnOp:
        return node.op in _FOLDABLE_UNARY and _is_constant(node.operand)
    if node_type is Comma:
        return _is_constant(node.left) and _is_constant(node.right)
    return node_type is Num or node_type is Null or node_type is Str


class Interpreter:
    def __init__(self):
        from .parser import DEFAULT_PREPROCESSOR_SYMBOLS

        self.global_scope = Scope()
        self.globals = _GlobalObject(self)
        self.global_scope.declare("global", self.globals)
        self._native_interceptors = {}
        self.array_methods = {}
        self.schedule_gui_event = None
        self.preprocessor = DEFAULT_PREPROCESSOR_SYMBOLS.copy()
        self.messages = {}
        self._depth = 0
        self.max_depth = 200
        self.trace_enabled = False
        self._trace_stack = []
        self._source_frame = _SourceFrame()

    # Native bindings.

    def set_global(self, name, value):
        self.global_scope.declare(name, value)

    def get_global(self, name):
        return self.global_scope.lookup(name)

    # Execution.

    @contextmanager
    def source_frame(self, *, local_functions=False):
        previous = self._source_frame
        self._source_frame = _SourceFrame(local_functions=local_functions)
        try:
            yield
        finally:
            self._source_frame = previous

    @contextmanager
    def trace_frame(self, filename, line, kind="top level script", name="global"):
        self._trace_stack.append([filename, line, kind, name])
        try:
            yield
        finally:
            self._trace_stack.pop()

    def _trace_line(self, node):
        frame = self._trace_stack[-1]
        frame[1] = getattr(node, "line", frame[1])

    def get_trace_string(self, limit=0):
        frames = reversed(self._trace_stack if not limit else self._trace_stack[-max(1, limit):])
        return " <-- ".join("%s(%d)[(%s) %s]" % tuple(frame) for frame in frames)

    def evaluation_scope(self, context=None, *, export=False):
        if context is None or context is NULL or context is self.globals:
            return self.global_scope
        if not isinstance(context, TjsObject):
            raise TjsRuntimeError("Invalid TJS2 script context")
        return Scope(parent=self.global_scope, this_obj=context, export=export)

    def run(self, program, context=None):
        with self.source_frame():
            if self.trace_enabled:
                with self.trace_frame(getattr(program, "filename", "<tjs>"), getattr(program, "line", 1)):
                    return self._run(program, context)
            return self._run(program, context)

    def _run(self, program, context):
        scope = self.evaluation_scope(context, export=True)
        for stmt in program.stmts:
            if isinstance(stmt, FuncDecl):
                self.exec_func_decl(stmt, scope)
        for stmt in program.stmts:
            if not isinstance(stmt, FuncDecl):
                self.exec_stmt(stmt, scope)

    def run_source(self, source, filename="<tjs>", *, encoding="auto", context=None, line_offset=0):
        from .parser import parse
        if isinstance(source, bytes):
            from ..utils.text import decode_script_text
            from .bytecode import execute_bytecode, is_bytecode

            if is_bytecode(source):
                return execute_bytecode(source, self, filename, None if context is NULL else context)
            source = decode_script_text(source, encoding)
        program = parse(source, filename, line_offset=line_offset, preprocessor=self.preprocessor)
        self.run(program, context)

    def eval_source(self, source, filename="<tjs>", *, context=None, line_offset=0, result_required=True):
        if not source.strip():
            return None
        if not result_required:
            # TJS appends a semicolon in both eval modes. Only the mode that
            # requires a result starts with an implicit return.
            try:
                self.run_source(source + ";", filename, context=context, line_offset=line_offset)
            except _Return:
                pass
            return None
        expr = _parse_runtime_expression(source, filename, line_offset, self.preprocessor)
        scope = self.evaluation_scope(context)
        with self.source_frame():
            if self.trace_enabled:
                with self.trace_frame(filename, line_offset + 1):
                    return self.eval(expr, scope)
            return self.eval(expr, scope)

    # Statement evaluation.

    def exec_stmt(self, node, scope):
        node_type = type(node)
        if (type(self) is Interpreter and node_type in _NATIVE_CONTROL_TYPES
                and _run_native_control(self, node, scope)):
            return None
        method = _STMT_DISPATCH.get(node_type)
        if method is None:
            raise TjsRuntimeError("未知语句 %r" % (node,))
        return method(self, node, scope)

    def _native_loop_compatible(self):
        return (self._join_branch_layouts is _NATIVE_JOIN_BRANCH_LAYOUTS
                and Scope.declare is _NATIVE_DECLARE and _SourceFrame.store is _NATIVE_STORE_REGISTER
                and all(getattr(getattr(self, method), "__func__", None) is implementation
                    for method, implementation in _NATIVE_LOOP_METHODS)
                and all(_STMT_DISPATCH.get(node) is method for node, method in _NATIVE_LOOP_STATEMENTS)
                and all(_EXPR_DISPATCH.get(node) is method for node, method in _NATIVE_LOOP_EXPRESSIONS)
                and all(globals().get(name) is function for name, function in _NATIVE_LOOP_VALUE_FUNCTIONS))

    def exec_block(self, node, scope):
        inner = Scope(parent=scope)
        for stmt in node.stmts:
            self.exec_stmt(stmt, inner)

    def exec_expr_stmt(self, node, scope):
        self.eval(node.expr, scope, result_required=False)

    def exec_var(self, node, scope):
        for name, init in node.items:
            value = self.eval(init, scope) if init is not None else None
            scope.declare(name, value)
            if scope is self.global_scope:
                self.globals.set(name, value)

    def exec_if(self, node, scope):
        if to_bool(self.eval(node.cond, scope, condition=True)):
            self.exec_stmt(node.then, scope)
        elif node.otherwise is not None:
            self.exec_stmt(node.otherwise, scope)

    def exec_while(self, node, scope):
        guard = 0
        while to_bool(self.eval(node.cond, scope, condition=True)):
            guard += 1
            if guard > 10000000:
                raise TjsRuntimeError("while 循环次数异常")
            try:
                self.exec_stmt(node.body, scope)
            except _Break:
                break
            except _Continue:
                continue

    def exec_do_while(self, node, scope):
        guard = 0
        while True:
            guard += 1
            if guard > 10000000:
                raise TjsRuntimeError("do-while 循环次数异常")
            try:
                self.exec_stmt(node.body, scope)
            except _Break:
                break
            except _Continue:
                pass
            if not to_bool(self.eval(node.cond, scope, condition=True)):
                break

    def exec_for(self, node, scope):
        inner = Scope(parent=scope)
        if node.init is not None:
            self.exec_stmt(node.init, inner)

        guard = 0
        while True:
            if node.cond is not None and not to_bool(self.eval(node.cond, inner, condition=True)):
                break
            guard += 1
            if guard > 10000000:
                raise TjsRuntimeError("for 循环次数异常")
            try:
                self.exec_stmt(node.body, inner)
            except _Break:
                break
            except _Continue:
                pass
            if node.step is not None:
                self.eval(node.step, inner, result_required=False)

    def exec_return(self, node, scope):
        value = self.eval(node.value, scope) if node.value is not None else None
        raise _Return(value)

    def exec_break(self, node, scope):
        raise _Break()

    def exec_continue(self, node, scope):
        raise _Continue()

    def exec_throw(self, node, scope):
        raise _Throw(self.eval(node.expr, scope))

    def exec_try(self, node, scope):
        try:
            self.exec_stmt(node.body, scope)
        except _Throw as t:
            self._source_frame.values[self._source_frame.base] = t.value
            inner = Scope(parent=scope)
            if node.catch_name:
                inner.declare(node.catch_name, t.value)
            self.exec_stmt(node.catch_body, inner)
        except (_Return, _Break, _Continue):
            raise
        except Exception as e:
            # Translate host exceptions so TJS catch blocks can handle errors from native calls.
            inner = Scope(parent=scope)
            ex = TjsObject()
            ex.set("message", str(e))
            ex.set("name", type(e).__name__)
            self._source_frame.values[self._source_frame.base] = ex
            if node.catch_name:
                inner.declare(node.catch_name, ex)
            self.exec_stmt(node.catch_body, inner)

    def exec_switch(self, node, scope):
        value = self.eval(node.expr, scope)
        with self._source_frame.hold(value):
            self._exec_switch_cases(node.cases, value, scope)

    def _exec_switch_cases(self, cases, value, scope):
        start = len(cases)
        for index, case in enumerate(cases):
            if case.value is None:
                start = index
            elif equal(value, self.eval(case.value, scope)):
                start = index
                break
        try:
            for case in cases[start:]:
                inner = Scope(parent=scope)
                for stmt in case.stmts:
                    self.exec_stmt(stmt, inner)
        except _Break:
            pass

    def exec_with(self, node, scope):
        inner = Scope(parent=scope)
        value = self.eval(node.expr, scope)
        with self._source_frame.hold(value) as register:
            inner.declare(".with", value)
            inner.declare(".with_register", register)
            self.exec_stmt(node.body, inner)

    def exec_func_decl(self, node, scope):
        fn = TjsFunction(node.name, node.args, node.rest_arg, node.body, scope)
        if scope is self.global_scope:
            # Top-level declarations keep their global receiver when called by a method.
            scope.declare(node.name, BoundMethod(fn, self.globals))
        else:
            scope.declare(node.name, fn)
        frame = self._source_frame
        if frame.local_functions:
            frame.values[frame.base] = fn

    def exec_class_decl(self, node, scope):
        bases = [self.eval(b, scope) for b in node.bases]
        cls = TjsClass(node.name, bases, scope)
        # An extender can refer to a class declared later, including in a
        # separate Scripts.execStorage call. Resolve it before creating an instance.
        cls.unresolved_bases = tuple((i, expr) for i, expr in enumerate(node.bases)
                                     if bases[i] is None or bases[i] is NULL)
        cls.bases_need_resolution |= bool(cls.unresolved_bases)
        cls.trace_location = getattr(node.body, "filename", "<tjs>"), getattr(node.body, "line", 1)
        inner = Scope(parent=scope)
        inner.declare("this", None)

        for stmt in node.body.stmts:
            if isinstance(stmt, FuncDecl):
                fn = TjsFunction(stmt.name, stmt.args, stmt.rest_arg, stmt.body, inner)
                fn.owner_class = cls
                cls.methods[stmt.name] = fn
            elif isinstance(stmt, PropertyDecl):
                getter = None
                setter = None
                if stmt.getter is not None:
                    getter = TjsFunction("(getter)", [], None, stmt.getter, inner,
                                         trace_kind="property getter", trace_name=stmt.name)
                    getter.owner_class = cls
                if stmt.setter is not None:
                    setter = TjsFunction("(setter)", [(stmt.setter_param, None)], None, stmt.setter, inner,
                                         trace_kind="property setter", trace_name=stmt.name)
                    setter.owner_class = cls
                cls.properties[stmt.name] = (getter, setter)
            elif isinstance(stmt, VarDecl):
                cls.field_initializers.extend(stmt.items)
            elif isinstance(stmt, ClassDecl):
                self.exec_class_decl(stmt, inner)
                cls.set(stmt.name, inner.vars[stmt.name])
        cls.scope = inner
        scope.declare(node.name, cls)
        if scope is self.global_scope:
            self.globals.set(node.name, cls)

    def exec_property_decl(self, node, scope):
        """Register a top-level TJS property accessor."""
        getter = None
        setter = None
        if node.getter is not None:
            getter = TjsFunction("(getter)", [], None, node.getter, scope,
                                 trace_kind="property getter", trace_name=node.name)
        if node.setter is not None:
            setter = TjsFunction("(setter)", [(node.setter_param, None)], None, node.setter, scope,
                                 trace_kind="property setter", trace_name=node.name)
        prop = GlobalProperty(getter, setter)
        scope.declare(node.name, prop)
        if scope is self.global_scope:
            self.globals.set(node.name, prop)

    # Expression evaluation.

    def eval(self, node, scope, *, result_required=True, condition=False):
        frame = self._source_frame
        frame.result = 0
        if not frame.evaluating:
            frame.next_register = frame.base
            frame.evaluating = True
            try:
                return Interpreter.eval(self, node, scope, result_required=result_required, condition=condition)
            finally:
                frame.evaluating = False
        if node is None:
            return None
        node_type = type(node)
        if node_type is Ident:
            return Interpreter.eval_ident(self, node, scope, register=True)
        if node_type is Member or node_type is Index:
            value = Interpreter.eval_member(self, node, scope)
            return self._source_frame.store(value)
        if node_type is Num:
            value = Interpreter.eval_num(self, node, scope)
            return frame.store(value) if result_required else value
        method = _EXPR_DISPATCH.get(node_type)
        if method is None:
            raise TjsRuntimeError("未知表达式 %r" % (node,))
        if node_type in _CONDITIONAL_EXPRESSION_TYPES:
            if _is_constant(node):
                value = self._constant_value(node, scope)
                return self._source_frame.store(value) if result_required else value
            return method(self, node, scope, result_required=result_required, condition=condition)
        if node_type in _RESULT_EXPRESSION_TYPES:
            return method(self, node, scope, result_required=result_required)
        value = method(self, node, scope)
        frame = self._source_frame
        if result_required and node_type in _SOURCE_CONSTANT_TYPES:
            return frame.store(value)
        if node_type is Regex and result_required:
            register = frame.reserve()
            frame.values[register + 1] = self.get_global("RegExp")
            frame.values[register + 2] = "//" + node.flags + "/" + node.pattern
            return frame.store(value, register)
        return value

    def _constant_value(self, node, scope):
        if isinstance(node, BinOp):
            left = self._constant_value(node.left, scope)
            if node.op in _LOGICAL and to_bool(left) == (node.op == "T_LOGICALOR"):
                return int(to_bool(left))
            return self.binop(node.op, left, self._constant_value(node.right, scope))
        if isinstance(node, UnOp):
            value = self._constant_value(node.operand, scope)
            return self._unary_value(node.op, value, node.operand, scope)
        if isinstance(node, Comma):
            self._constant_value(node.left, scope)
            return self._constant_value(node.right, scope)
        return _EXPR_DISPATCH[type(node)](self, node, scope)

    def eval_num(self, node, scope):
        if type(node.value) is int:
            return _signed_int(node.value)
        return node.value

    def eval_null(self, node, scope):
        return NULL

    def eval_str(self, node, scope):
        return node.value

    def eval_regex(self, node, scope):
        return self.construct(self.get_global("RegExp"), [node.pattern, node.flags])

    def eval_ident(self, node, scope, *, ignore_property=False, arguments=None, register=False):
        if self._trace_stack:
            self._trace_line(node)
        origin = scope
        direct_local = register and arguments is None
        name = node.name
        can_bind = arguments is not None
        while scope is not None:
            variables = scope.vars
            value = variables.get(name, _MISSING)
            if value is not _MISSING:
                if (not ignore_property and isinstance(value, (GlobalProperty, PropertyRef))
                        and (scope is self.global_scope or not isinstance(value, PropertyRef))):
                    value = self._read_property(value)
                elif direct_local and not scope.export and scope is not self.global_scope:
                    return value
                if can_bind and scope is not self.global_scope:
                    arguments.append_bound(variables, name, value)
                    return value
                break
            obj = scope.this_obj
            if obj is not None:
                # A property or missing-member hook may change local bindings.
                direct_local = False
                value = self.get_member(obj, name, missing=_MISSING, ignore_property=ignore_property)
                if value is not _MISSING:
                    break
            if can_bind or direct_local:
                if "__args" in variables:
                    # Only the current function's locals have their own argument slots.
                    can_bind = direct_local = False
                elif scope.export or scope is self.global_scope:
                    direct_local = False
            scope = scope.parent
        else:
            value = None
            if name in ("NaN", "Infinity"):
                value = float("nan") if name == "NaN" else float("inf")
        if arguments is not None:
            arguments.append(value)
        if register and not self._is_local_identifier(node, origin):
            return self._source_frame.store(value)
        return value

    def eval_this(self, node, scope):
        while scope is not None:
            receiver = scope.this_obj
            if receiver is not None:
                return receiver
            receiver = scope.vars.get("this")
            if receiver is not None:
                return receiver
            scope = scope.parent
        return self.globals

    def eval_super(self, node, scope):
        this = scope.lookup("this")
        owner = scope.lookup("__owner_class")
        if owner is None and isinstance(this, TjsObject):
            owner = this.cls
        if owner is not None and getattr(owner, "bases", None):
            return SuperProxy(owner, this)
        return None

    def eval_global(self, node, scope):
        return self.globals

    def eval_void(self, node, scope):
        return None

    def eval_member(self, node, scope):
        obj, name = self._member_target(node, scope)
        return self.read_member(obj, name)

    def eval_index(self, node, scope):
        obj, key = self._member_target(node, scope)
        return self.read_member(obj, key)

    def eval_call(self, node, scope, *, result_required=True):
        frame = self._source_frame
        context = self.eval_this(None, scope)
        target = node.func
        member = isinstance(target, (Member, Index))
        nonlocal_name = isinstance(target, Ident) and not self._is_local_identifier(target, scope)
        direct = member or nonlocal_name
        # CALL reserves its result before the operands. CALLD/CALLI place it after them.
        destination = frame.reserve() if result_required and not direct else 0
        first_operand = frame.next_register
        args = self.eval_args(node.args, scope)
        if member:
            this, name = self._member_target(target, scope)
            func, this = self.read_callable_member(this, name, context)
        else:
            this = context
            func = self.eval_ident(target, scope) if nonlocal_name else self.eval(target, scope)
        if isinstance(args, CallArguments) and args.bindings:
            args.refreshed()
        if direct and result_required:
            destination = frame.reserve()
        if not direct:
            frame.next_register = first_operand

        if self._trace_stack:
            self._trace_line(self._call_source_node(node, scope))
        if isinstance(func, (BoundMethod, TjsFunction, NativeFunction, NativeClass)):
            value = self.call_function(func, this, args, result_required=result_required)
        elif callable(func):
            value = func(*args)
        else:
            raise TjsRuntimeError("不能调用非函数: %r（表达式 %r）" % (func, target))
        frame.result = destination
        if destination:
            native = func.func if isinstance(func, BoundMethod) else func
            if isinstance(native, NativeClass):
                return frame.values.get(destination)
            return frame.store(value, destination)
        return value

    def read_callable_member(self, target, name, context):
        if type(target) is TjsObject:
            return self.read_member(target, name, _for_call=True), target
        func = self.read_member(target, name)
        native = target.func if isinstance(target, BoundMethod) else target
        if not isinstance(native, NativeClass):
            # A script class can name a saved method while the running method's
            # instance supplies the receiver for an unbound closure.
            return func, context if isinstance(native, TjsClass) else target

        receiver = target.this if isinstance(target, BoundMethod) and target.this is not None else context
        if isinstance(func, BoundMethod) and func.this is None:
            func = BoundMethod(func.func, receiver)
        return func, receiver

    def _call_source_node(self, node, scope):
        target = node.func
        if isinstance(target, (Member, Index)) or isinstance(target, Ident) and not self._is_local_identifier(target, scope):
            return target
        return node

    def _is_local_identifier(self, target, scope):
        name = target.name
        while scope is not None and scope is not self.global_scope and not scope.export:
            variables = scope.vars
            if name in variables:
                return True
            if "__args" in variables:
                break
            scope = scope.parent
        return False

    def call_function(self, func, this, args, *, result_required=True):
        if not result_required:
            native = func.func if isinstance(func, BoundMethod) else func
            if isinstance(native, NativeFunction) and native.without_result is not None:
                receiver = func.receiver(this) if isinstance(func, BoundMethod) else this
                return native.call(self, receiver, args, result_required=False)
        return func.call(self, this, args)

    def eval_new(self, node, scope, *, result_required=True):
        frame = self._source_frame
        destination = frame.reserve() if result_required else 0
        first_operand = frame.next_register
        args = self.eval_args(node.args, scope)
        cls = self.eval(node.func, scope)
        if isinstance(args, CallArguments) and args.bindings:
            args.refreshed()
        frame.next_register = first_operand
        if self._trace_stack:
            self._trace_line(node)
        value = self.construct(cls, args)
        frame.result = destination
        return frame.store(value, destination) if destination else value

    def construct(self, cls, args):
        if isinstance(cls, BoundMethod) and isinstance(cls.func, NativeClass):
            cls = cls.func
        if isinstance(cls, TjsClass):
            if cls.bases_need_resolution:
                self._resolve_class_bases(cls, set())
            obj = TjsObject(cls)
            cls.initialize_fields(self, obj)
            cls.initialize(self, obj, args)
            return obj

        if isinstance(cls, (TjsFunction, NativeFunction)):
            return cls.call(self, None, args)

        if isinstance(cls, NativeObject) and cls.static_class_name is not None:
            raise TjsRuntimeError("Cannot create an instance of %s" % cls.static_class_name)
        if cls is None or cls is NULL:
            raise TjsRuntimeError("Cannot construct a missing class")
        return TjsObject()

    def _resolve_class_bases(self, cls, resolving):
        if cls in resolving:
            raise TjsRuntimeError("Circular inheritance in class %s" % cls.name)
        resolving.add(cls)
        try:
            if cls.unresolved_bases:
                with self.source_frame():
                    for index, expr in cls.unresolved_bases:
                        base = self.eval(expr, cls.scope.parent)
                        if not isinstance(base, TjsClass):
                            raise TjsRuntimeError("Base class of %s is unavailable" % cls.name)
                        cls.bases[index] = base
            for base in cls.bases:
                if isinstance(base, TjsClass):
                    if base.bases_need_resolution:
                        self._resolve_class_bases(base, resolving)
                    cls.strict_member_reads |= base.strict_member_reads
            cls.unresolved_bases = ()
            cls.bases_need_resolution = False
        finally:
            resolving.remove(cls)

    def eval_args(self, node_args, scope):
        """Evaluate normal and expanded arguments. A None argument list represents ...."""
        if node_args is None:
            # Forward all arguments from the current call.
            args = scope.lookup("__args") or []
            return args.refreshed() if isinstance(args, CallArguments) else args
        if not node_args:
            return []
        out = CallArguments()
        for kind, expr in node_args:
            if kind == "normal":
                if isinstance(expr, Ident):
                    value = self.eval_ident(expr, scope, arguments=out)
                    if not self._is_local_identifier(expr, scope):
                        self._source_frame.store(value)
                else:
                    out.append(self.eval(expr, scope))
            elif kind == "expand":
                if expr is None:
                    out.extend_forwarded(scope.lookup("__args") or [], scope.lookup("__rest_start") or 0)
                else:
                    v = self.eval(expr, scope)
                    if isinstance(v, TjsArray):
                        out.extend_array(v.items)
                    elif isinstance(v, list):
                        out.extend_array(v)
                    else:
                        raise TjsRuntimeError("TJS2 argument expansion requires an Array")
        return out.refreshed() if out.bindings else out

    def eval_array(self, node, scope, *, result_required=True):
        frame = self._source_frame
        array_class = self.globals.get("Array")
        if isinstance(array_class, NativeArrayClass) and array_class.script_members:
            array = array_class.call(self, None, [])
        else:
            array = TjsArray()
        frame.store(array)
        register = frame.result
        counter = frame.reserve()
        frame.values[counter] = 0
        element_register = frame.next_register
        for item in node.items:
            array.items.append(self.eval(item, scope))
            frame.values[counter] += 1
            frame.next_register = element_register
        frame.result = register if result_required else 0
        return array

    def eval_dict(self, node, scope, *, result_required=True):
        frame = self._source_frame
        obj = TjsObject()
        frame.store(obj)
        register = frame.result
        element_register = frame.next_register
        frame.values[element_register] = self.get_global("Dictionary")
        for key_node, value_node in node.items:
            # The parser turns a shorthand key followed by ':' into Str.
            # Keys followed by '=>' remain expressions, including identifiers.
            key = self.eval(key_node, scope)
            obj.set(key, self.eval(value_node, scope))
            frame.next_register = element_register
        frame.result = register if result_required else 0
        return obj

    def eval_func_expr(self, node, scope):
        return TjsFunction(node.name, node.args, node.rest_arg, node.body, scope,
                           trace_kind="function expression", trace_name="(anonymous)")

    def eval_comma(self, node, scope, *, result_required=True, condition=False):
        self.eval(node.left, scope, result_required=False)
        return self.eval(node.right, scope, result_required=result_required, condition=condition)

    def eval_cond(self, node, scope, *, result_required=True, condition=False):
        select_then = to_bool(self.eval(node.cond, scope, condition=True))
        frame = self._source_frame
        start = frame.next_register
        branch = node.then if select_then else node.otherwise
        value = self.eval(branch, scope, result_required=result_required, condition=condition)
        taken = frame.next_register, frame.result
        skipped = node.otherwise if select_then else node.then
        other = self._register_layout(skipped, scope, start, result_required, condition)
        then, otherwise = (taken, other) if select_then else (other, taken)
        frame.next_register, frame.result = self._join_branch_layouts(then, otherwise, result_required, condition)
        if frame.result:
            frame.store(value, frame.result)
        return value

    @staticmethod
    def _join_branch_layouts(then, otherwise, result_required, condition):
        then_end, register = then
        else_end, else_result = otherwise
        if not result_required or condition:
            return max(then_end, else_end), 0
        if not register:
            register = then_end
            then_end += 1
        if register != else_result:
            else_end += 1
        return max(then_end, else_end), register

    def _register_layout(self, node, scope, cursor, required=True, condition=False):
        """Allocate skipped branches without evaluating them or writing their registers."""
        if node is None or isinstance(node, (Void, This, Super)):
            return cursor, 0
        if isinstance(node, _SOURCE_CONSTANTS) or isinstance(node, Regex) or _is_constant(node):
            return (cursor + 1, cursor) if required else (cursor, 0)
        if isinstance(node, Ident):
            return (cursor, 0) if self._is_local_identifier(node, scope) else (cursor + 1, cursor)
        if isinstance(node, (Member, Index)):
            cursor = self._target_layout(node, scope, cursor)
            return cursor + 1, cursor
        if isinstance(node, (Call, New)):
            member = isinstance(node, Call) and isinstance(node.func, (Member, Index))
            nonlocal_name = (isinstance(node, Call) and isinstance(node.func, Ident)
                             and not self._is_local_identifier(node.func, scope))
            if not (member or nonlocal_name):
                # CALL/NEW release every operand register once the call is emitted.
                return (cursor + 1, cursor) if required else (cursor, 0)
            for _, arg in node.args or ():
                cursor, _ = self._register_layout(arg, scope, cursor)
            if member:
                cursor = self._target_layout(node.func, scope, cursor)
            return (cursor + 1, cursor) if required else (cursor, 0)
        if isinstance(node, (ArrayLit, DictLit)):
            return cursor + (2 if isinstance(node, ArrayLit) else 1), cursor if required else 0
        if isinstance(node, Cond):
            start, _ = self._register_layout(node.cond, scope, cursor, condition=True)
            then = self._register_layout(node.then, scope, start, required, condition)
            otherwise = self._register_layout(node.otherwise, scope, start, required, condition)
            return self._join_branch_layouts(then, otherwise, required, condition)
        if isinstance(node, Comma):
            cursor, _ = self._register_layout(node.left, scope, cursor, required=False)
            return self._register_layout(node.right, scope, cursor, required, condition)
        if isinstance(node, BinOp):
            op = node.op
            if op == "T_INCONTEXTOF" and not required:
                return cursor, 0
            logical = op in _LOGICAL
            sets_flag = condition and (logical or op in _COMPARISONS)
            cursor, register = self._register_layout(node.left, scope, cursor, condition=logical)
            if not register and not (sets_flag or logical or op == "T_INCONTEXTOF"):
                register, cursor = cursor, cursor + 1
            cursor, _ = self._register_layout(node.right, scope, cursor, condition=logical)
            if sets_flag:
                return cursor, 0
            return (cursor, register) if register else (cursor + 1, cursor)
        if isinstance(node, Assign):
            if node.op == "T_SWAP":
                cursor, register = self._register_layout(node.target, scope, cursor)
                cursor, _ = self._register_layout(node.value, scope, cursor + (not register))
                cursor = self._target_layout(node.target, scope, cursor)
                return self._target_layout(node.value, scope, cursor), 0
            cursor, register = self._register_layout(node.value, scope, cursor)
            cursor = self._target_layout(node.target, scope, cursor)
            if node.op == "T_EQUAL":
                return cursor, register
            local = isinstance(node.target, Ident) and self._is_local_identifier(node.target, scope)
            return (cursor + 1, cursor) if required and not local else (cursor, 0)
        if isinstance(node, UnOp):
            target = node.operand
            op = node.op
            if op == "T_WITH_OBJECT":
                return cursor, scope.lookup(".with_register") or 0
            if op in ("T_INCREMENT", "T_POSTINCREMENT", "T_DECREMENT", "T_POSTDECREMENT", "T_DELETE"):
                cursor = self._target_layout(target, scope, cursor)
                local = isinstance(target, Ident) and self._is_local_identifier(target, scope)
                return (cursor + 1, cursor) if required and (not local or op.startswith("T_POST")) else (cursor, 0)
            logical_not = op == "T_EXCRAMATION"
            cursor, register = self._register_layout(target, scope, cursor, required or not logical_not,
                                                      condition and logical_not)
            if logical_not and condition:
                return cursor, 0
            if op == "T_AMPERSAND" or register and op != "T_ASTERISK":
                return cursor, register
            return cursor + 1, cursor
        return cursor, 0

    def _target_layout(self, target, scope, cursor):
        if isinstance(target, (Member, Index)):
            cursor, _ = self._register_layout(target.obj, scope, cursor)
            if isinstance(target, Index):
                cursor, _ = self._register_layout(target.index, scope, cursor)
        elif isinstance(target, UnOp):
            if target.op == "T_ASTERISK":
                cursor, _ = self._register_layout(target.operand, scope, cursor)
            elif target.op == "T_AMPERSAND":
                cursor = self._target_layout(target.operand, scope, cursor)
        return cursor

    def eval_binop(self, node, scope, *, result_required=True, condition=False):
        op = node.op
        frame = self._source_frame

        # Short-circuit evaluation.
        if op in _LOGICAL:
            left = to_bool(self.eval(node.left, scope, condition=True))
            register = frame.result
            value = left
            if left == (op == "T_LOGICALAND"):
                value = to_bool(self.eval(node.right, scope, condition=True))
            else:
                frame.next_register, _ = self._register_layout(node.right, scope, frame.next_register, condition=True)
            if condition:
                frame.result = 0
                return int(value)
            return frame.store(int(value), register)

        if op == "T_INCONTEXTOF":
            if not result_required:
                return None
            left = self.eval(node.left, scope)
            register = frame.result
            value = self.change_this(left, self.eval(node.right, scope))
            return frame.store(value, register)

        left = self.eval(node.left, scope)
        register = frame.result
        sets_flag = condition and op in _COMPARISONS
        if not register and not sets_flag:
            frame.store(left)
            register = frame.result
        right = self.eval(node.right, scope)
        value = self.binop(op, left, right)
        if sets_flag:
            frame.result = 0
            return value
        return frame.store(value, register)

    def change_this(self, value, context):
        if isinstance(value, BoundMethod):
            value = value.func
        if isinstance(value, (GlobalProperty, PropertyRef)):
            # '&' exposes the property closure without invoking its accessor.
            # Rebind the copy so both accessors use the supplied receiver.
            return PropertyRef(value.getter, value.setter, context if context is not NULL else None)
        if isinstance(value, NativeClass):
            if context is NULL:
                return value
            if context is None or isinstance(context, (int, float, str, bytes)):
                readable = "(void)" if context is None else "(%s)%s" % (self.typeof(context), to_str(context))
                message = self.messages.get("TJSVariantConvertErrorToObject", "不能将 %1 转换为 Object 类型")
                raise TjsRuntimeError(message.replace("%1", readable, 1))
        if isinstance(value, (TjsFunction, NativeFunction, NativeClass)) or hasattr(value, "call"):
            return BoundMethod(value, context)
        return value

    def binop(self, op, a, b):
        if op == "T_PLUS":
            if isinstance(a, str) or isinstance(b, str):
                return to_str(a) + to_str(b)
            if isinstance(a, bytes) and isinstance(b, bytes):
                return a + b
            result = to_num(a) + to_num(b)
            return _signed_int(result) if isinstance(result, int) else result

        if op == "T_MINUS":
            result = to_num(a) - to_num(b)
            return _signed_int(result) if isinstance(result, int) else result
        if op == "T_ASTERISK":
            result = to_num(a) * to_num(b)
            return _signed_int(result) if isinstance(result, int) else result
        if op == "T_SLASH":
            x, y = to_num(a), to_num(b)
            if y == 0:
                if x == 0 or math.isnan(x):
                    return math.nan
                return math.copysign(math.inf, math.copysign(1, x) * math.copysign(1, y))
            return x / y
        if op in ("T_IDIV", "T_BACKSLASH", "T_PERCENT"):
            x, y = to_int(a), to_int(b)
            if y == 0:
                raise TjsRuntimeError(self.messages.get("TJSDivideByZero", "Integer division by zero"))
            quotient = abs(x) // abs(y)
            if (x < 0) != (y < 0):
                quotient = -quotient
            return x - quotient * y if op == "T_PERCENT" else _signed_int(quotient)
        if op == "T_LOGICALOR":
            return int(to_bool(a) or to_bool(b))
        if op == "T_LOGICALAND":
            return int(to_bool(a) and to_bool(b))

        if op == "T_EQUALEQUAL":
            return equal(a, b)
        if op == "T_NOTEQUAL":
            return not equal(a, b)
        if op == "T_DISCEQUAL":
            return strict_equal(a, b)
        if op == "T_DISCNOTEQUAL":
            return not strict_equal(a, b)

        if op in ("T_LT", "T_GT", "T_LTOREQUAL", "T_GTOREQUAL"):
            if isinstance(a, str) and isinstance(b, str):
                x, y = a, b
            else:
                x, y = to_num(a), to_num(b)
            if op == "T_LT":
                return x < y
            if op == "T_GT":
                return x > y
            if op == "T_LTOREQUAL":
                return x <= y
            return x >= y

        if op == "T_AMPERSAND":
            return to_int(a) & to_int(b)
        if op == "T_VERTLINE":
            return to_int(a) | to_int(b)
        if op == "T_CHEVRON":
            return to_int(a) ^ to_int(b)
        if op == "T_LARITHSHIFT":
            return _signed_int(to_int(a) << (to_int(b) & 63))
        if op == "T_RARITHSHIFT":
            return to_int(a) >> (to_int(b) & 63)
        if op == "T_RBITSHIFT":
            return _signed_int((to_int(a) & _INT_MASK) >> (to_int(b) & 63))

        if op == "T_INSTANCEOF":
            if isinstance(a, BoundMethod):
                a = a.func
            if isinstance(b, BoundMethod) and isinstance(b.func, NativeClass):
                b = b.func
            name = b.name if isinstance(b, (TjsClass, NativeFunction)) else to_str(b)
            if a is None:
                return 0
            if name == "Object":
                return 1
            if isinstance(a, TjsArray) and name == "Array":
                return 1
            if type(a) is TjsObject and a.cls is None and a is not NULL and name == "Dictionary":
                return 1
            if isinstance(a, NativeClass) and name in ("Class", a.name):
                return 1
            if name == "Function" and isinstance(a, (TjsFunction, NativeFunction)) and not isinstance(a, NativeArrayClass):
                return 1
            if isinstance(a, NativeObject) and a.static_class_name is not None and name in ("Class", a.static_class_name):
                return 1
            if isinstance(a, (TjsObject, TjsClass)):
                if name in (a.class_names or ()):
                    return 1
            if isinstance(a, TjsObject):
                remaining = [a.cls] if a.cls is not None else []
                while remaining:
                    cls = remaining.pop()
                    if cls.name == name:
                        return 1
                    remaining.extend(base for base in cls.bases if isinstance(base, TjsClass))
            return int((name == "Number" and isinstance(a, (int, float)))
                       or (name == "String" and isinstance(a, str))
                       or (name == "Octet" and isinstance(a, bytes)))

        raise TjsRuntimeError("未实现的二元运算符 %s" % op)

    def eval_unop(self, node, scope, *, result_required=True, condition=False):
        op = node.op
        target = node.operand
        frame = self._source_frame
        if op == "T_WITH_OBJECT":
            frame.result = scope.lookup(".with_register") or 0
            return scope.lookup(".with") if scope.has(".with") else self.globals
        if op == "T_DELETE":
            if isinstance(target, (Member, Index)):
                value = self.delete_member(*self._member_target(target, scope))
            elif isinstance(target, Ident):
                value = self.delete_member(self.eval_this(None, scope), target.name)
            else:
                raise TjsRuntimeError("Invalid delete target")
            return frame.store(value) if result_required else value
        if op == "T_TYPEOF" and isinstance(target, (Member, Index)):
            return frame.store(self.typeof_member(*self._member_target(target, scope)))
        if op == "T_AMPERSAND":
            # TJS_IGNOREPROP suppresses the accessor on the final member only.
            if isinstance(target, (Member, Index)):
                return frame.store(self.read_member(*self._member_target(target, scope), ignore_property=True))
            if isinstance(target, Ident):
                value = self.eval_ident(target, scope, ignore_property=True)
                return value if self._is_local_identifier(target, scope) else frame.store(value)
            return self.eval(target, scope)
        if op in ("T_INCREMENT", "T_DECREMENT", "T_POSTINCREMENT", "T_POSTDECREMENT"):
            delta = 1 if op in ("T_INCREMENT", "T_POSTINCREMENT") else -1
            old, new = self._modify_target(target, scope, lambda value: to_num(value) + delta)
            postfix = op.startswith("T_POST")
            value = old if postfix else new
            frame.result = 0
            local = isinstance(target, Ident) and self._is_local_identifier(target, scope)
            return frame.store(value) if result_required and (postfix or not local) else value

        logical_not = op == "T_EXCRAMATION"
        operand = self.eval(target, scope, result_required=result_required or not logical_not,
                            condition=condition and logical_not)
        register = frame.result
        value = self._unary_value(op, operand, target, scope, result_required=result_required)
        if logical_not and condition:
            frame.result = 0
            return value
        return frame.store(value, 0 if op == "T_ASTERISK" else register)

    def _unary_value(self, op, operand, target, scope, *, result_required=True):
        if op == "T_ASTERISK":
            return self.read_property_ref(operand, self.eval_this(None, scope))
        if op == "T_EXCRAMATION":
            return int(not to_bool(operand))
        if op == "T_TILDE":
            return ~to_int(operand)
        if op == "T_TYPEOF":
            if operand is None and isinstance(target, Ident) and not scope.has(target.name):
                raise TjsRuntimeError("Missing member %s" % target.name)
            return self.type_name(operand)
        if op == "T_EVAL":
            return self.eval_operator(operand, self.eval_this(None, scope), result_required=result_required)
        if op in ("T_UMINUS", "T_MINUS"):
            return -to_num(operand)
        if op in ("T_UPLUS", "T_PLUS"):
            return to_num(operand)
        if op == "T_INT":
            return to_int(operand)
        if op == "T_REAL":
            return float(to_num(operand))
        if op == "T_STRING":
            return to_str(operand)
        if op == "T_OCTET":
            if isinstance(operand, bytes):
                return operand
            return to_str(operand).encode("latin-1", "replace")
        if op == "T_ISVALID":
            if isinstance(operand, TjsObject):
                return int(operand is not NULL and not operand.invalid)
            return 1
        if op == "T_INVALIDATE":
            return self.invalidate(operand)
        if op == "T_SHARP":
            return ord((_utf16_units(to_str(operand)) or "\0")[0])
        if op == "T_DOLLAR":
            return chr(to_int(operand) & 0xffff)

        raise TjsRuntimeError("未实现的一元运算符 %s" % op)

    def eval_assign(self, node, scope, *, result_required=True):
        frame = self._source_frame
        if node.op == "T_EQUAL":
            value = self.eval(node.value, scope)
            register = frame.result
            self.assign_to(node.target, value, scope)
            frame.result = register
            return value

        if node.op == "T_SWAP":
            left = self.eval(node.target, scope)
            if not frame.result:
                frame.store(left)
            right = self.eval(node.value, scope)
            self.assign_to(node.target, right, scope)
            self.assign_to(node.value, left, scope)
            frame.result = 0
            return right

        # Compound assignment.
        base_op = _COMPOUND_ASSIGNMENTS.get(node.op)

        if base_op is None:
            raise TjsRuntimeError("未实现的赋值运算符 %s" % node.op)

        right = self.eval(node.value, scope)
        _, value = self._modify_target(node.target, scope, lambda left: self.binop(base_op, left, right))
        frame.result = 0
        if result_required and not (isinstance(node.target, Ident) and self._is_local_identifier(node.target, scope)):
            return frame.store(value)
        return value

    # Assignment targets.

    @staticmethod
    def _scopes(scope):
        while scope is not None:
            yield scope
            scope = scope.parent

    def _member_target(self, target, scope):
        obj = self.eval(target.obj, scope)
        name = target.name if isinstance(target, Member) else self.eval(target.index, scope)
        if self._trace_stack:
            self._trace_line(target)
        if isinstance(obj, NativeClass):
            obj = self.contextual_native_member(obj, name, self.eval_this(None, scope))
        return obj, name

    def contextual_native_member(self, cls, name, context):
        # Native instance accessors on a class use the running method's object
        # context. This also bypasses any script property overriding the accessor.
        if (isinstance(name, str) and name in cls.properties
                and name not in cls.members and name not in cls.static_properties
                and isinstance(context, TjsObject) and self.binop("T_INSTANCEOF", context, cls)):
            return BoundMethod(cls, context)
        return cls

    def _modify_target(self, target, scope, operation):
        if isinstance(target, (Member, Index)):
            obj, name = self._member_target(target, scope)
            old = self.read_member(obj, name)
            value = operation(old)
            self.set_member(obj, name, value)
        elif isinstance(target, UnOp) and target.op == "T_ASTERISK":
            ref = self.eval(target.operand, scope)
            context = self.eval_this(None, scope)
            old = self.read_property_ref(ref, context)
            value = operation(old)
            self.write_property_ref(ref, value, context)
        elif isinstance(target, Ident):
            old = self.eval_ident(target, scope)
            value = operation(old)
            self.assign_to(target, value, scope)
        else:
            raise TjsRuntimeError("Invalid modification target")
        return old, value

    def assign_to(self, target, value, scope, *, ignore_property=False):
        if isinstance(target, UnOp):
            if target.op == "T_AMPERSAND":
                self.assign_to(target.operand, value, scope, ignore_property=True)
                return
            if target.op == "T_ASTERISK":
                self.write_property_ref(self.eval(target.operand, scope), value, self.eval_this(None, scope))
                return
        if isinstance(target, Ident):
            if self._trace_stack:
                self._trace_line(target)
            # Resolve assignments to receiver properties through their setters before considering globals.
            name = target.name
            while scope is not None:
                variables = scope.vars
                if name in variables:
                    cur = variables[name]
                    if isinstance(cur, GlobalProperty) and not ignore_property:
                        cur.set(self, value)
                    else:
                        variables[name] = value
                    return
                receiver = scope.this_obj
                if isinstance(receiver, TjsObject) and receiver.has(name):
                    self.set_member(receiver, name, value, ignore_property=ignore_property)
                    return
                scope = scope.parent
            self.global_scope.vars[name] = value
            return

        if isinstance(target, Member):
            obj, name = self._member_target(target, scope)
            if obj is None:
                raise TjsRuntimeError(
                    "给 None 设置属性 %r（表达式 %r）" % (target.name, target.obj))
            self.set_member(obj, name, value, ignore_property=ignore_property)
            return

        if isinstance(target, Index):
            obj, key = self._member_target(target, scope)
            if obj is None:
                raise TjsRuntimeError(
                    "给 None 设置下标 %r（表达式 %r）" % (key, target.obj))
            self.set_member(obj, key, value, ignore_property=ignore_property)
            return

        raise TjsRuntimeError("非法赋值目标 %r" % (target,))

    # Member access.

    def _read_property(self, value):
        if isinstance(value, GlobalProperty):
            return value.get(self)
        if isinstance(value, PropertyRef):
            if value.getter is None:
                raise TjsRuntimeError("Cannot read a write-only property")
            return value.getter.call(self, value.instance, [])
        return value

    def read_property_ref(self, value, context=None):
        if isinstance(value, GlobalProperty) and value.getter is not None:
            return value.get(self)
        if isinstance(value, PropertyRef) and value.getter is not None:
            owner = value.instance if value.instance is not None else context
            return value.getter.call(self, owner, [])
        raise TjsRuntimeError("Cannot read property reference")

    def write_property_ref(self, ref, value, context=None):
        if isinstance(ref, GlobalProperty) and ref.setter is not None:
            ref.set(self, value)
            return
        if isinstance(ref, PropertyRef) and ref.setter is not None:
            owner = ref.instance if ref.instance is not None else context
            ref.setter.call(self, owner, [value])
            return
        raise TjsRuntimeError("Cannot write property reference")

    @staticmethod
    def _object_property(obj, name):
        if type(name) is not str:
            name = to_str(name)
        member = obj.props.get(name)
        if isinstance(member, (GlobalProperty, PropertyRef)):
            return member
        if obj.cls is not None and (obj._raw_members is None or name not in obj._raw_members):
            member = obj.cls.lookup(name, obj)
            if isinstance(member, PropertyRef):
                return member
        return None

    def _check_object(self, obj):
        if isinstance(obj, TjsObject) and obj.invalid:
            raise TjsRuntimeError(self.messages.get("TJSInvalidObject", "TJS2 object is invalid"))

    def invalidate(self, obj):
        if not isinstance(obj, TjsObject) or obj is NULL or obj.invalid:
            return 0
        if getattr(obj, "_invalidating", False):
            return 1
        obj._invalidating = True
        try:
            if obj.cls is not None:
                finalize = self.get_member(obj, "finalize")
                if hasattr(finalize, "call"):
                    self.call_function(finalize, obj, [], result_required=False)
            cleanup = getattr(obj, "_native_invalidate", None)
            if cleanup is not None:
                cleanup(obj)
                del obj._native_invalidate
            obj.invalid = True
        finally:
            obj._invalidating = False
        return 1

    def delete_member(self, obj, name):
        if isinstance(obj, BoundMethod) and isinstance(obj.func, NativeClass):
            obj = obj.func
        self._check_object(obj)
        if isinstance(obj, TjsObject) and obj is not NULL:
            return int(obj.delete(name))
        if isinstance(obj, TjsClass):
            key = to_str(name)
            if obj._hidden_members is not None:
                obj._hidden_members.discard(key)
            if obj._static_members is not None:
                obj._static_members.discard(key)
            return int(obj.members.pop(key, _MISSING) is not _MISSING)
        if isinstance(obj, NativeArrayClass):
            return int(obj.script_members.pop(to_str(name), _MISSING) is not _MISSING)
        raise TjsRuntimeError("Invalid TJS2 delete target")

    def eval_operator(self, operand, context, *, result_required=True):
        source = to_str(operand)
        return self.eval_source(source, context=context, result_required=result_required)

    def typeof_member(self, obj, name):
        value = self.get_member(obj, name, missing=_MISSING)
        return "undefined" if value is _MISSING else self.type_name(value)

    def class_instance_names(self, obj):
        if obj is NULL:
            return []
        if obj.class_names is not None:
            return list(obj.class_names)
        if obj is self.globals or isinstance(obj, TjsClass):
            return []
        if obj.cls is None:
            return ["Array" if isinstance(obj, TjsArray) else "Dictionary"]

        names, classes = [], [obj.cls]
        while classes:
            cls = classes.pop()
            names.append(cls.name)
            classes.extend(base for base in reversed(cls.bases) if isinstance(base, TjsClass))
        return names

    def read_member(self, obj, name, *, ignore_property=False, _for_call=False):
        if type(obj) is TjsObject:
            cls = obj.cls
            strict = obj.strict_member_reads or isinstance(cls, TjsClass) and cls.strict_member_reads
            value = self._get_object_member(obj, name, missing=_MISSING if strict else None,
                                            ignore_property=ignore_property, for_call=_for_call)
            if strict and value is _MISSING:
                self._raise_missing_member(name)
            return value

        registered_base = False
        if isinstance(obj, TjsObject):
            cls = obj.cls
            registered_base = obj.strict_member_reads
        elif isinstance(obj, SuperProxy):
            cls = obj.cls
        elif isinstance(obj, BoundMethod):
            cls = obj.func
        else:
            cls = obj
        if not (registered_base or isinstance(cls, TjsClass) and cls.strict_member_reads):
            return self.get_member(obj, name, ignore_property=ignore_property)
        value = self.get_member(obj, name, missing=_MISSING, ignore_property=ignore_property)
        if value is _MISSING:
            self._raise_missing_member(name)
        return value

    def _raise_missing_member(self, name):
        message = self.messages.get("TJSMemberNotFound", '未找到 Member "%1"')
        raise TjsRuntimeError(message.replace("%1", to_str(name), 1))

    def _call_missing(self, obj, name, mode, value=None):
        if obj._call_missing is not True:
            return _MISSING
        if isinstance(obj, TjsArray) and obj._index(name) is not None:
            return _MISSING

        def get_slot(this, args):
            return value

        def set_slot(this, args):
            nonlocal value
            value = args[0]

        obj._call_missing = None
        try:
            handler = self.get_member(obj, "missing")
            if hasattr(handler, "call"):
                slot = PropertyRef(NativeFunction("get", get_slot), NativeFunction("set", set_slot), None)
                handled = handler.call(self, obj, [mode, to_str(name), slot])
                if to_int(handled):
                    return value
            return _MISSING
        finally:
            obj._call_missing = True

    def _get_object_member(self, obj, name, *, missing=None, ignore_property=False, for_call=False):
        if obj.invalid:
            self._check_object(obj)
        if type(name) is not str:
            name = to_str(name)
        value = obj.props.get(name, _MISSING)
        cls = obj.cls
        if (cls is not None and not isinstance(value, (GlobalProperty, PropertyRef))
                and (obj._raw_members is None or name not in obj._raw_members)):
            if for_call and type(cls) in (TjsClass, NativeClass):
                # Direct calls already carry their receiver. Stored methods, accessors,
                # and custom class lookups still produce their normal values.
                member = TjsClass.lookup(cls, name, obj, bind_method=False)
            else:
                member = cls.lookup(name, obj)
            if isinstance(member, PropertyRef) or (value is _MISSING and member is not None):
                value = member
        if value is _MISSING:
            if obj._call_missing is True:
                value = self._call_missing(obj, name, 0)
            if value is _MISSING:
                return missing
        if not ignore_property and isinstance(value, (GlobalProperty, PropertyRef)):
            return self._read_property(value)
        return value

    def get_member(self, obj, name, *, missing=None, ignore_property=False):
        if type(obj) is TjsObject:
            return self._get_object_member(obj, name, missing=missing, ignore_property=ignore_property)

        if type(obj) is TjsArray and not obj.invalid and obj.cls is None and not obj.props:
            items = obj.items
            size = len(items)
            if type(name) is int and -size <= name < size:
                value = items[name]
                if value is not None:
                    if not ignore_property and isinstance(value, (GlobalProperty, PropertyRef)):
                        return self._read_property(value)
                    return value
            if type(name) is str and name in ("count", "length"):
                return size

        class_context = None
        if isinstance(obj, BoundMethod) and isinstance(obj.func, NativeClass):
            class_context, obj = obj.this, obj.func
        self._check_object(obj)
        if obj is None:
            return missing

        if isinstance(obj, SuperProxy):
            owner = obj.cls
            bases = getattr(owner, "bases", [])
            # super.BaseName(...) selects a constructor in a multiple-inheritance hierarchy.
            for base in bases:
                if isinstance(base, TjsClass) and base.name == name:
                    ctor = base.methods.get(name)
                    if ctor is not None:
                        return BoundMethod(ctor, obj.this)
            # Select the first base class by default.
            if bases:
                member = bases[0].lookup(name, obj.this)
                if member is None and isinstance(obj.this, TjsObject):
                    member = obj.this.props.get(name, missing)
                return member if ignore_property else self._read_property(member)
            return missing

        if isinstance(obj, TjsObject):
            v = self._object_property(obj, name) or obj.get(name)
            if v is None and isinstance(obj, TjsArray):
                v = self.array_methods.get(name)
            if v is None and (obj._call_missing or missing is not None) and not obj.has(name):
                v = self._call_missing(obj, name, 0)
                if v is _MISSING:
                    return missing
            return v if ignore_property else self._read_property(v)

        if isinstance(obj, TjsClass):
            name = to_str(name)
            if name in obj.members:
                value = obj.members[name]
                return value if ignore_property else self._read_property(value)
            value = obj.lookup(name, class_context)
            if value is None and class_context is not None:
                value = obj.lookup(name, None)
            if isinstance(value, GlobalProperty):
                return value if ignore_property else value.get(self)
            if value is None:
                value = self._call_missing(obj, name, 0)
                if value is _MISSING:
                    return missing
                return value if ignore_property else self._read_property(value)
            if class_context is not None and isinstance(value, PropertyRef) and not ignore_property:
                return self._read_property(value)
            return value

        if isinstance(obj, NativeArrayClass):
            value = obj.script_members.get(to_str(name), _MISSING)
            if value is not _MISSING:
                return value if ignore_property else self._read_property(value)
        if isinstance(obj, NativeFunction) and obj.members is not None:
            return obj.members.get(to_str(name), missing)

        if isinstance(obj, str):
            if type(obj) is str:
                if obj.isascii() or _ASTRAL_CHAR.search(obj) is None:
                    units = obj
                elif len(obj) >= 64 and type(name) in (str, int):
                    if name in _STRING_RAW_MEMBERS:
                        units = obj
                    elif type(name) is int or name in _STRING_SINGLE_UNIT_MEMBERS or name.isdecimal():
                        # Code-unit count and access work on the codec's output directly.
                        units = obj.encode("utf-16-le", "surrogatepass")
                    else:
                        units = _expand_utf16_units(obj)
                else:
                    units = _expand_utf16_units(obj)
            else:
                # Preserve host string subclasses' iteration and codec hooks.
                units = _utf16_units(obj)
            if name in ("length", "count"):
                return len(units) // 2 if type(units) is bytes else len(units)
            if name == "charAt":
                index = _encoded_utf16_index if type(units) is bytes else _string_index
                def char_at(t, args):
                    if len(args) != 1:
                        raise TjsRuntimeError("String.charAt requires one index")
                    return index(units, to_int(args[0]))
                return NativeFunction(name, char_at)
            if name in ("indexOf",):
                def index_of(t, args):
                    if len(args) not in (1, 2):
                        raise TjsRuntimeError("String.indexOf requires a string and an optional start")
                    start = to_int(args[1]) if len(args) == 2 else 0
                    pattern = _utf16_units(to_str(args[0]))
                    return units.find(pattern, start) if 0 <= start < len(units) and pattern else -1
                return NativeFunction(name, index_of)
            if name == "sprintf":
                return NativeFunction("sprintf", lambda t, a: _sprintf(obj, a))
            if name == "escape":
                return NativeFunction("escape", lambda t, a: _escape_c(obj))
            if name == "replace":
                def replace(t, args):
                    if len(args) < 2:
                        raise TjsRuntimeError("String.replace requires a pattern and replacement")
                    pattern, replacement = args[:2]
                    if isinstance(pattern, TjsObject):
                        method = self.get_member(pattern, "replace")
                        if hasattr(method, "call"):
                            return method.call(self, pattern, [obj, replacement])
                    raise TjsRuntimeError("String.replace requires an object with a replace method")
                return NativeFunction("replace", replace)
            if name in ("substring", "substr"):
                def _substr(t, a):
                    if len(a) not in (1, 2):
                        raise TjsRuntimeError("String.%s requires a start and an optional length" % name)
                    start = to_int(a[0])
                    if start < 0:
                        return ""
                    end = start + to_int(a[1]) if len(a) == 2 else len(units)
                    return _join_utf16_units(units[start:max(start, end)])
                return NativeFunction(name, _substr)
            if name == "split":
                def split(t, args):
                    if not args:
                        raise TjsRuntimeError("String.split requires a delimiter")
                    result = TjsArray()
                    method = self.get_member(result, "split")
                    return method.call(self, result, [args[0], obj, *args[1:3]])
                return NativeFunction(name, split)
            if name == "repeat":
                def repeat(t, args):
                    if len(args) != 1:
                        raise TjsRuntimeError("String.repeat requires one count")
                    return obj * max(0, to_int(args[0]))
                return NativeFunction(name, repeat)
            if name in ("toUpperCase", "toLowerCase", "trim", "reverse"):
                def convert(t, args):
                    if args:
                        raise TjsRuntimeError("String.%s takes no arguments" % name)
                    if name == "toUpperCase":
                        return obj.translate(_ASCII_UPPER)
                    if name == "toLowerCase":
                        return obj.translate(_ASCII_LOWER)
                    if name == "trim":
                        return obj.strip(_TJS_WHITESPACE)
                    return _join_utf16_units(units[::-1])
                return NativeFunction(name, convert)
            if isinstance(name, int) or isinstance(name, str) and name.isdecimal():
                index = _encoded_utf16_index if type(units) is bytes else _string_index
                return index(units, to_int(name))

        if isinstance(obj, bytes):
            if name == "unpack":
                from .octet_pack import unpack
                return NativeFunction("unpack", lambda t, args: unpack(obj, args))
            if name == "length":
                return len(obj)
            if name == "count":
                return len(obj)
            if isinstance(name, int) or isinstance(name, str) and name.isdecimal():
                index = to_int(name)
                if 0 <= index < len(obj):
                    return obj[index]

        if isinstance(obj, list):
            if name in ("length", "count"):
                return len(obj)

        # Host dictionary.
        if isinstance(obj, dict):
            return obj.get(name, missing)

        return missing

    def set_member(self, obj, name, value, *, ignore_property=False):
        if isinstance(obj, NativeArrayClass):
            name = to_str(name)
            member = obj.script_members.get(name)
            if isinstance(member, (GlobalProperty, PropertyRef)) and not ignore_property:
                self.write_property_ref(member, value, obj)
            else:
                obj.script_members[name] = value
            return
        if isinstance(obj, BoundMethod) and isinstance(obj.func, NativeClass):
            if not ignore_property:
                member = self.get_member(obj, name, ignore_property=True)
                if isinstance(member, PropertyRef):
                    self.write_property_ref(member, value, obj.this)
                    return
            obj = obj.func
        self._check_object(obj)
        # Invoke the base property setter with the current receiver.
        if isinstance(obj, SuperProxy):
            if ignore_property:
                self.set_member(obj.this, name, value, ignore_property=True)
                return
            bases = getattr(obj.cls, "bases", [])
            member = bases[0].lookup(name, obj.this) if bases else None
            if isinstance(member, PropertyRef):
                if member.setter is None:
                    raise TjsRuntimeError(self.messages.get("TJSAccessDenyed", "Cannot write a read-only property"))
                member.setter.call(self, member.instance, [value])
                return
            if isinstance(obj.this, TjsObject):
                obj.this.set(name, value)
                return
            raise TjsRuntimeError("不能给 super 设置属性 %r" % (name,))

        if isinstance(obj, TjsObject):
            if obj._call_missing and not obj.has(name) and self._call_missing(obj, name, 1, value) is not _MISSING:
                return
            if ignore_property:
                obj.set_raw(name, value)
                return
            member = self._object_property(obj, name)
            if obj is self.globals:
                member = obj.get(name)
            if isinstance(member, GlobalProperty):
                member.set(self, value)
                return
            if isinstance(member, PropertyRef):
                if member.setter is None:
                    raise TjsRuntimeError(self.messages.get("TJSAccessDenyed", "Cannot write a read-only property"))
                member.setter.call(self, member.instance, [value])
                return
            obj.set(name, value)
            return
        if isinstance(obj, dict):
            obj[name] = value
            return
        if isinstance(obj, TjsClass):
            name = to_str(name)
            member = obj.members.get(name)
            if member is None and isinstance(obj, NativeClass):
                member = obj.static_properties.get(name)
                if member is None and name in obj.properties and not ignore_property:
                    raise TjsRuntimeError(self.messages.get("TJSNativeClassCrash", "Invalid native object context"))
            if (obj._call_missing and name not in obj.members and not obj.has(name)
                    and member is None
                    and self._call_missing(obj, name, 1, value) is not _MISSING):
                return
            if isinstance(member, GlobalProperty) and not ignore_property:
                member.set(self, value)
            elif isinstance(member, PropertyRef) and not ignore_property:
                if member.setter is None:
                    raise TjsRuntimeError(self.messages.get("TJSAccessDenyed", "Cannot write a read-only property"))
                self.write_property_ref(member, value, obj)
            else:
                if obj._hidden_members is not None:
                    obj._hidden_members.discard(name)
                if obj._static_members is not None:
                    obj._static_members.discard(name)
                obj.members[name] = value
            return
        raise TjsRuntimeError("不能给 %r 设置属性 %r" % (obj, name))

    # Type operations.

    def type_name(self, value):
        return _TYPE_NAMES[self.typeof(value)]

    def typeof(self, v):
        if v is None:
            # TJS uses "undefined" for the type of void.
            return "undefined"
        if isinstance(v, bool):
            return "int"
        if isinstance(v, int):
            return "int"
        if isinstance(v, float):
            return "real"
        if isinstance(v, str):
            return "string"
        if isinstance(v, bytes):
            return "octet"
        if isinstance(v, (TjsFunction, NativeFunction, BoundMethod)):
            return "function"
        return "object"


class NativeClass(TjsClass):
    """Native class with a Python constructor and method implementations."""

    __slots__ = ("static_methods", "static_properties", "bound_members")

    def __init__(self, name, *, strict_member_reads=False):
        super().__init__(name)
        self.strict_member_reads = strict_member_reads
        self.static_methods = {}
        self.static_properties = {}
        self.bound_members = frozenset()

    def initialize_fields(self, interp, instance):
        super().initialize_fields(interp, instance)
        for name in self.bound_members:
            value = self.members.get(name)
            if isinstance(value, NativeClass):
                instance.props[name] = BoundMethod(value, instance)

    def call(self, interp, this, args):
        if this is NULL or not isinstance(this, (TjsObject, TjsClass)):
            raise TjsRuntimeError(interp.messages.get("TJSNativeClassCrash", "无效的 object context"))
        interp._check_object(this)
        install_member = this.set_raw if isinstance(this, TjsObject) else this.set
        names = interp.class_instance_names(this)
        if self.name not in names:
            for name, default in self.fields.items():
                install_member(name, _clone_value(default))
        this.class_names = [*names, self.name]
        this.strict_member_reads |= self.strict_member_reads
        for name, value in tuple(self.members.items()):
            if not isinstance(value, BoundMethod) or value.this is None:
                value = interp.change_this(value, this)
            install_member(name, value)
        for name in self.methods.keys() | self.properties.keys():
            install_member(name, self.lookup(name, this))

    def lookup(self, name, instance):
        if instance is None:
            if name in self.static_methods:
                return self.static_methods[name]
            if name in self.static_properties:
                return self.static_properties[name]
        return super().lookup(name, instance)


class NativeObject(TjsObject):
    """Native object with optional Python member access callbacks."""

    __slots__ = ("_getter", "_setter", "static_class_name")

    def __init__(self, getter=None, setter=None, *, static_class_name=None):
        super().__init__()
        self._getter = getter
        self._setter = setter
        self.static_class_name = static_class_name

    def get(self, name):
        if self._getter is not None:
            v = self._getter(name)
            if v is not _MISSING:
                return v
        return super().get(name)

    def set(self, name, value):
        if self._setter is not None:
            if self._setter(name, value):
                return
        super().set(name, value)


_MISSING = object()


# ============================================================================
# Operator dispatch.
# ============================================================================

_STMT_DISPATCH = {
    Block: Interpreter.exec_block,
    ExprStmt: Interpreter.exec_expr_stmt,
    VarDecl: Interpreter.exec_var,
    If: Interpreter.exec_if,
    While: Interpreter.exec_while,
    DoWhile: Interpreter.exec_do_while,
    For: Interpreter.exec_for,
    Return: Interpreter.exec_return,
    Break: Interpreter.exec_break,
    Continue: Interpreter.exec_continue,
    Throw: Interpreter.exec_throw,
    Try: Interpreter.exec_try,
    Switch: Interpreter.exec_switch,
    With: Interpreter.exec_with,
    FuncDecl: Interpreter.exec_func_decl,
    ClassDecl: Interpreter.exec_class_decl,
    PropertyDecl: Interpreter.exec_property_decl,
}

_EXPR_DISPATCH = {
    Num: Interpreter.eval_num,
    Null: Interpreter.eval_null,
    Str: Interpreter.eval_str,
    Regex: Interpreter.eval_regex,
    Ident: Interpreter.eval_ident,
    This: Interpreter.eval_this,
    Super: Interpreter.eval_super,
    Global: Interpreter.eval_global,
    Void: Interpreter.eval_void,
    Member: Interpreter.eval_member,
    Index: Interpreter.eval_index,
    Call: Interpreter.eval_call,
    New: Interpreter.eval_new,
    ArrayLit: Interpreter.eval_array,
    DictLit: Interpreter.eval_dict,
    FuncExpr: Interpreter.eval_func_expr,
    Comma: Interpreter.eval_comma,
    Cond: Interpreter.eval_cond,
    BinOp: Interpreter.eval_binop,
    UnOp: Interpreter.eval_unop,
    Assign: Interpreter.eval_assign,
}

_NATIVE_LOOP_METHODS = tuple((name, getattr(Interpreter, name)) for name in (
    "exec_stmt", "eval", "eval_ident", "eval_num", "binop", "_is_local_identifier",
    "_constant_value", "_modify_target", "assign_to", "_unary_value", "_register_layout",
))
_NATIVE_JOIN_BRANCH_LAYOUTS = Interpreter._join_branch_layouts
_NATIVE_DECLARE = Scope.declare
_NATIVE_STORE_REGISTER = _SourceFrame.store
_NATIVE_LOOP_STATEMENTS = tuple((node, _STMT_DISPATCH[node]) for node in (
    Block, ExprStmt, VarDecl, If, While, DoWhile, For, Break, Continue,
))
_NATIVE_LOOP_EXPRESSIONS = tuple((node, _EXPR_DISPATCH[node]) for node in (Num, Ident, BinOp, UnOp, Comma, Assign, Cond))
_NATIVE_LOOP_VALUE_FUNCTIONS = tuple((fn.__name__, fn) for fn in (
    _is_constant, _signed_int, to_bool, to_int, to_num, equal, strict_equal,
))
