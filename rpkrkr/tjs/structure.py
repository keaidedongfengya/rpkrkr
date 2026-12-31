"""KiriKiri's KBAD100 binary Dictionary/Array format."""

import struct

from .interp import NULL, TjsArray, TjsObject, TjsRuntimeError, to_int, to_num, to_str


HEADER = b"KBAD100\0"
_SCALARS = dict(zip((0xca, 0xcb, *range(0xcc, 0xd4)), "fdBHIqbhiq"))


def parse_text_structure(source, name, *, allow_legacy_dictionary=False, numeric_casts=False):
    """Parse saved literals without evaluating script expressions from the file."""
    from .lexer import Lexer
    from .parser import ArrayLit, DictLit, Null, Num, Parser, Str, UnOp, Void

    parser = Parser(Lexer(source, name).tokenize(), name)
    legacy = allow_legacy_dictionary and parser.at("T_PERCENT")
    if not legacy and not (parser.at("T_LPARENTHESIS") and parser.peek(1).kind == "T_CONST"):
        raise TjsRuntimeError("Expected a constant TJS structure: " + name)
    node = parser.parse_expr()
    parser.expect("T_EOF")

    def literal(node):
        if isinstance(node, (Num, Str)):
            return node.value
        if isinstance(node, Void):
            return None
        if isinstance(node, Null):
            return NULL
        if isinstance(node, UnOp) and (isinstance(node.operand, Num) or numeric_casts):
            value = literal(node.operand)
            if isinstance(value, (int, float)):
                if node.op in ("T_PLUS", "T_MINUS"):
                    value = to_num(value)
                    if node.op == "T_MINUS":
                        value = -value
                    return to_int(value) if isinstance(value, int) else value
                if numeric_casts and node.op in ("T_INT", "T_REAL"):
                    return to_int(value) if node.op == "T_INT" else float(value)
        if isinstance(node, ArrayLit):
            return TjsArray(literal(item) if item is not None else None for item in node.items)
        if isinstance(node, DictLit):
            result = TjsObject()
            for key, item in node.items:
                if not isinstance(key, (Num, Str, Null)):
                    raise TjsRuntimeError("Expected a constant TJS dictionary key: " + name)
                result.set(to_str(literal(key)), literal(item))
            return result
        raise TjsRuntimeError("Expected a literal TJS value: " + name)

    return literal(node), legacy


def read_structure(raw):
    if not raw.startswith(HEADER):
        raise TjsRuntimeError("Invalid KBAD100 header")
    pos = len(HEADER)

    def read(size):
        nonlocal pos
        end = pos + size
        if end > len(raw):
            raise TjsRuntimeError("Truncated KBAD100 structure")
        data = raw[pos:end]
        pos = end
        return data

    def count(width):
        return int.from_bytes(read(width), "little")

    def value(depth):
        if depth > 200:
            raise TjsRuntimeError("KBAD100 structure is too deeply nested")
        tag = count(1)
        if tag < 0x80:
            return tag
        if tag >= 0xe0:
            # The original reader keeps the unsigned value of these tags.
            return tag
        if 0xc0 <= tag <= 0xc3:
            return (NULL, None, 1, 0)[tag - 0xc0]
        if tag in _SCALARS:
            fmt = "<" + _SCALARS[tag]
            return struct.unpack(fmt, read(struct.calcsize(fmt)))[0]
        if 0xa0 <= tag <= 0xbf or 0xc4 <= tag <= 0xc6:
            size = tag - 0xa0 if tag <= 0xbf else count(1 << (tag - 0xc4))
            return read(size * 2).decode("utf-16-le", "surrogatepass")
        if 0xd4 <= tag <= 0xdb:
            size = tag - 0xd4 if tag <= 0xd9 else count(2 if tag == 0xda else 4)
            return read(size)
        if 0x80 <= tag <= 0x9f:
            size = tag & 0x0f
            dictionary = tag < 0x90
        elif 0xdc <= tag <= 0xdf:
            size = count(2 if tag % 2 == 0 else 4)
            dictionary = tag >= 0xde
        else:
            raise TjsRuntimeError("Unknown KBAD100 type 0x%02x" % tag)
        if size * (2 if dictionary else 1) > len(raw) - pos:
            raise TjsRuntimeError("Truncated KBAD100 container")
        if not dictionary:
            return TjsArray(value(depth + 1) for _ in range(size))
        result = TjsObject()
        for _ in range(size):
            key = value(depth + 1)
            if not isinstance(key, str):
                raise TjsRuntimeError("Invalid KBAD100 Dictionary key")
            result.set(key, value(depth + 1))
        return result

    return value(0)


def write_structure(root):
    data = bytearray(HEADER)
    active = set()

    def sized(size, short, limit, extended):
        if size <= limit:
            data.append(short + size)
            return
        for tag, width in extended:
            if size < 1 << (width * 8):
                data.append(tag)
                data.extend(size.to_bytes(width, "little"))
                return
        raise TjsRuntimeError("KBAD100 value is too large")

    def value(item):
        if item is None:
            data.append(0xc1)
        elif isinstance(item, int):
            if 0 <= item < 128:
                data.append(item)
                return
            kinds = range(0xd0, 0xd4) if item < 0 else range(0xcc, 0xd0)
            for tag in kinds:
                try:
                    packed = struct.pack("<" + ("Q" if tag == 0xcf else _SCALARS[tag]), item)
                except struct.error:
                    continue
                data.append(tag)
                data.extend(packed)
                return
            raise TjsRuntimeError("Integer is outside the KBAD100 range")
        elif isinstance(item, float):
            data.append(0xcb)
            data.extend(struct.pack("<d", item))
        elif isinstance(item, str):
            raw = item.encode("utf-16-le", "surrogatepass")
            sized(len(raw) // 2, 0xa0, 31, ((0xc4, 1), (0xc5, 2), (0xc6, 4)))
            data.extend(raw)
        elif isinstance(item, bytes):
            sized(len(item), 0xd4, 5, ((0xda, 2), (0xdb, 4)))
            data.extend(item)
        elif isinstance(item, TjsArray) or type(item) is TjsObject and item.cls is None:
            if id(item) in active:
                data.append(0xc0)
                return
            active.add(id(item))
            if isinstance(item, TjsArray):
                sized(len(item.items), 0x90, 15, ((0xdc, 2), (0xdd, 4)))
                for child in item.items:
                    value(child)
            else:
                keys = item.visible_keys()
                sized(len(keys), 0x80, 15, ((0xde, 2), (0xdf, 4)))
                for key in keys:
                    value(key)
                    value(item.props[key])
            active.remove(id(item))
        else:
            data.append(0xc0)

    value(root)
    return bytes(data)
