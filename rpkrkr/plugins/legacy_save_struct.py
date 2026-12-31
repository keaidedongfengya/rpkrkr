"""Array and Dictionary serialization from saveStruct.dll."""

import math

from . import PythonPlugin
from .legacy_parsers import require
from .tjs import TjsRuntimeError, format_tjs_literal, plain_tjs_value, to_bool, to_int, to_str


def _serialize(value, newline):
    if isinstance(value, list):
        return "[" + ",".join(_serialize(item, newline) for item in value) + "]"
    if isinstance(value, dict):
        fields = (format_tjs_literal(to_str(key)) + "=>" + _serialize(item, newline) for key, item in value.items())
        return "%[" + ("," + newline).join(fields) + "]"
    if isinstance(value, bool):
        return "int " + str(int(value))
    if isinstance(value, int):
        return "int " + str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return "real " + format_tjs_literal(value)
        mantissa, exponent = value.hex().split("p")
        return "real " + mantissa.upper().replace("X", "x") + "p" + str(int(exponent))
    if isinstance(value, bytes):
        return "<% " + "".join(f"{byte:02x} " for byte in value) + "%>"
    return format_tjs_literal(value)


def _newline(mode):
    return "\n" if to_int(mode) == 1 else "\r\n"


def install(context):
    def to_struct_string(this, args):
        if this is None:
            raise TjsRuntimeError("A structured object is required")
        return _serialize(plain_tjs_value(this), _newline(args[0]) if args else "\r\n")

    def save(this, args, *, array_lines):
        require(args, 1, "Array.save2" if array_lines else "saveStruct2")
        filename = to_str(args[0])
        if context.storage.host_storage_unavailable(filename):
            return
        newline = _newline(args[2]) if len(args) > 2 else "\r\n"
        if array_lines:
            text = "".join(to_str(item) + newline for item in this.items)
        else:
            text = _serialize(plain_tjs_value(this), newline)
        encoding = "utf-8" if len(args) > 1 and to_bool(args[1]) else context.storage.text_encoding
        if encoding == "auto":
            encoding = "cp932"
        context.storage.storage_write(filename, text.encode(encoding, errors="replace"))

    context.method("Array.save2", lambda this, args: save(this, args, array_lines=True))
    for name in ("Array", "Dictionary"):
        context.method(name + ".saveStruct2", lambda this, args: save(this, args, array_lines=False))
        context.method(name + ".toStructString", to_struct_string)


PLUGINS = (PythonPlugin("savestruct.dll", install),)
