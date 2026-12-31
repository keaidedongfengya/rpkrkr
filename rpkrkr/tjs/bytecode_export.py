"""Write a TJS2100 top-level context backed by the engine's source evaluator."""

import struct

from .bytecode import _OPCODES
from .lexer import Lexer
from .parser import Parser, _directive_handler


def _chunk(tag, payload, *, include_header=True):
    return tag + struct.pack("<i", len(payload) + 8 * include_header) + payload


def _script_text(source, name, expression, preprocessor):
    if not expression and source.startswith("#!"):
        source = "//" + source[2:]
    lexer = Lexer(source, name, directive=_directive_handler(preprocessor, name))
    lexer.discarded_source = []
    parser = Parser(lexer.tokenize(stop=";" if expression else None), name)
    if expression:
        parser.parse_expr()
        parser.expect("T_EOF")
    else:
        parser.parse_program()
    text = list(lexer.source[:lexer.pos])
    for start, end in lexer.discarded_source:
        text[start:end] = ["\n" if ch == "\n" else " " for ch in text[start:end]]
    return "".join(text)


def export_bytecode(source, name, *, expression, needs_result, debug, preprocessor):
    if not source:
        return b""
    source = _script_text(source, name, expression, preprocessor)
    # Use the standard Scripts evaluator with the same context as the loaded script.
    strings = ("global", "Scripts", "eval" if expression else "exec", source, name if debug else "")
    string_pool = bytearray(struct.pack("<i", len(strings)))
    for value in strings:
        raw = value.encode("utf-16-le", "surrogatepass")
        string_pool += struct.pack("<i", len(raw) // 2) + raw + bytes(-len(raw) % 4)
    data = bytes(20) + string_pool + bytes(4)

    words = []

    def emit(op, *operands):
        words.extend((_OPCODES.index(op), *operands))

    emit("GLOBAL", 1)
    emit("GPD", 1, 1, 0)
    emit("CONST", 2, 2)
    emit("CONST", 3, 3)
    result = 1 if expression and needs_result else 0
    call = len(words)
    emit("CALLD", result, 1, 1, 4, 2, 3, 0, -1)
    emit("SRV", result)
    emit("RET")
    code = struct.pack("<i", len(words)) + struct.pack(f"<{len(words)}h", *words) + bytes((len(words) % 2) * 2)
    constants = struct.pack("<i8h", 4, 3, 1, 3, 2, 3, 3, 3, 4)
    positions = struct.pack("<3i", 1, call, 0) if debug else bytes(4)
    context = struct.pack("<12i", -1, 0, 0, 0, 2, 3, 0, 0, -1, -1, -1, -1)
    objects = struct.pack("<2i", 0, 1) + _chunk(b"TJS2", context + positions + code + constants + bytes(8),
                                               include_header=False)
    payload = _chunk(b"DATA", data) + _chunk(b"OBJS", objects)
    return b"TJS2100\0" + struct.pack("<i", len(payload) + 12) + payload
