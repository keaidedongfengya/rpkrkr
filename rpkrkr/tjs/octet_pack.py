"""TJS2 array and octet packing on little-endian KRKRZ builds."""

import base64
import math
import re
import struct

from .interp import NULL, TjsArray, TjsRuntimeError, _utf16_units, to_int, to_num, to_str


_FIELD = re.compile(r"([aAbBcCdfhHiIlLnNpPsSvVuwxX@m])([0-9]+|\*)?")
_NUMBER = {
    "c": "<b", "C": "<B", "d": "<d", "f": "<f",
    "i": "<i", "I": "<I", "l": "<i", "L": "<I",
    "s": "<h", "S": "<H", "n": ">H", "N": ">I",
    "v": "<H", "V": "<I",
}
_BASE64_DIGITS = {ch: i for i, ch in enumerate(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}


def _parse(args):
    if not args or not isinstance(args[0], str):
        raise TjsRuntimeError("Pack and unpack require a string template")
    template = args[0].split("\0", 1)[0]
    fields = []
    index = 0
    while index < len(template):
        match = _FIELD.match(template, index)
        if match is None:
            raise TjsRuntimeError("Unknown pack/unpack template character: %r" % template[index])
        code, count = match.groups()
        if count == "*":
            length = None
        else:
            length = int(count) if count is not None else 1
            if length > 0x7fffffff:
                raise TjsRuntimeError("Pack/unpack field length is out of range")
        fields.append((code, length))
        index = match.end()
    return fields


def _encode_text(code, value, length):
    value = _utf16_units(to_str(value))
    if code == "m":
        # KRKRZ treats unrecognized base64 digits as zero.
        data = bytearray()
        complete = len(value) // 4 * 4
        for index in range(0, complete, 4):
            block = value[index:index + 4]
            digits = [_BASE64_DIGITS.get(ch, 0) for ch in block]
            a, b, c, d = digits
            data.append((a << 2) | (b >> 4))
            if index + 4 != complete or block[2] != "=":
                data.append(((b << 4) | (c >> 2)) & 255)
                if index + 4 != complete or block[3] != "=":
                    data.append(((c << 6) | d) & 255)
        return data
    count = len(value) if length is None else length
    value = value[:count].split("\0", 1)[0]
    if code in "aA":
        fill = b" " if code == "A" else b"\0"
        return bytes(ord(ch) & 255 for ch in value).ljust(count, fill)
    is_hex = code in "hH"
    width = 4 if is_hex else 1
    per_byte = 8 // width
    output = bytearray((len(value) + per_byte - 1) // per_byte)
    digits = "0123456789abcdefABCDE" if is_hex else "01"
    for index, ch in enumerate(value):
        if ch not in digits:
            raise TjsRuntimeError("Invalid digit %r in pack field %s" % (ch, code))
        shift = index % per_byte
        if code.isupper():
            shift = per_byte - 1 - shift
        output[index // per_byte] |= int(ch, 16) << (shift * width)
    return output


def pack(items, args):
    fields = _parse(args)
    result = bytearray()
    index = 0
    for code, length in fields:
        if index == len(items):
            break
        if code in "uw":
            raise TjsRuntimeError("Unsupported pack format: " + code)
        if code in "xX@":
            if length is None:
                raise TjsRuntimeError("Pack cursor movement requires an explicit length")
            if code == "X":
                if length > len(result):
                    raise TjsRuntimeError("Pack cursor moved before the beginning")
                del result[len(result) - length:]
            else:
                count = length if code == "x" else max(0, length - len(result))
                result.extend(bytes(count))
            continue
        if code in _NUMBER:
            fmt = _NUMBER[code]
            size = struct.calcsize(fmt)
            end = len(items) if length is None else min(index + length, len(items))
            for value in items[index:end]:
                if code in "df":
                    number = float(to_num(value))
                    try:
                        result.extend(struct.pack(fmt, number))
                    except OverflowError:
                        result.extend(struct.pack(fmt, math.copysign(math.inf, number)))
                else:
                    number = to_int(value) & ((1 << (size * 8)) - 1)
                    result.extend(number.to_bytes(size, "little" if fmt[0] == "<" else "big"))
            index = end
        else:
            end = len(items) if length is None else index + 1
            if code not in "pP":  # The original pack pointer fields emit no bytes.
                for value in items[index:end]:
                    result.extend(_encode_text(code, value, length))
            index = end
    return bytes(result) if result else NULL


def unpack(data, args):
    fields = _parse(args)
    if not data:
        raise TjsRuntimeError("Cannot unpack a null octet")
    result = []
    offset = 0
    for code, length in fields:
        if offset >= len(data):
            break
        remaining = len(data) - offset
        if code in "pPuw":
            raise TjsRuntimeError("Unsupported unpack format: " + code)
        if code in "xX@":
            if code == "x":
                offset += remaining if length is None else length
            elif code == "X":
                offset = 0 if length is None else max(0, offset - length)
            else:
                offset = remaining if length is None else length
        elif code in _NUMBER:
            fmt = _NUMBER[code]
            size = struct.calcsize(fmt)
            count = (remaining + size - 1) // size if length is None else length
            limit = offset + count * size
            end = min(limit, len(data))
            if type(data) is bytes and end - offset >= 128:
                # Leave the final partial value to the existing zero-padding path.
                complete = end - (end - offset) % size
                values = struct.iter_unpack(fmt, memoryview(data)[offset:complete])
                result.extend(value for value, in values)
                offset = complete
            for index in range(offset, end, size):
                block = data[index:min(index + size, end)].ljust(size, b"\0")
                result.append(struct.unpack(fmt, block)[0])
            offset = limit
        elif code in "aA":
            count = remaining if length is None else length
            result.append(data[offset:offset + count].replace(b"\0", b"").decode("utf-8", "replace"))
            offset += count
        elif code == "m":
            result.append(base64.b64encode(data[offset:]).decode("ascii"))
            offset = len(data)
        else:
            is_hex = code in "hH"
            width = 4 if is_hex else 1
            per_byte = 8 // width
            count = remaining * per_byte if length is None else length
            digits = "0123456789ABCDEF" if is_hex else "01"
            shifts = range(per_byte - 1, -1, -1) if code.isupper() else range(per_byte)
            limit = offset + (count + per_byte - 1) // per_byte
            if is_hex and type(data) is bytes and min(limit, len(data)) - offset >= 128:
                encoded = data[offset:limit].hex().upper()
                if code == "h":
                    swapped = bytearray(encoded.encode("ascii"))
                    swapped[::2] = encoded[1::2].encode("ascii")
                    swapped[1::2] = encoded[::2].encode("ascii")
                    encoded = swapped.decode("ascii")
                result.append(encoded[:count])
            else:
                values = (digits[(byte >> (shift * width)) & ((1 << width) - 1)]
                          for byte in data[offset:limit] for shift in shifts)
                result.append("".join(values)[:count])
            offset = limit
    return TjsArray(result)
