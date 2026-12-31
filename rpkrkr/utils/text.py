"""Decoding for script and configuration text shared by import and runtime."""

import codecs
import struct
import zlib
from typing import NamedTuple


class DecodedText(NamedTuple):
    text: str
    encoding: str
    bom: bytes = b""


_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_ALIASES = {
    "shift-jis": "cp932",
    "sjis": "cp932",
    "windows-31j": "cp932",
    "windows-936": "gbk",
    "windows-950": "cp950",
    "utf-8-sig": "utf-8",
    "utf-16": "utf-16-le",
    "utf-32": "utf-32-le",
}


def _guess_wide_encoding(data):
    """Detect zero-padded ASCII in BOM-less UTF-16 or UTF-32 scripts."""
    sample = data[:4096]
    for width in (4, 2):
        units = len(sample) // width
        if units < 2 or len(data) % width:
            continue
        zeros = [sample[lane::width].count(0) for lane in range(width)]
        for lane, endian in ((0, "le"), (width - 1, "be")):
            padding = min(count for index, count in enumerate(zeros) if index != lane)
            if padding >= 2 and padding * 4 >= units and padding > zeros[lane] * 4:
                return "utf-%d-%s" % (width * 8, endian)
    return None


def _legacy_noise(text, encoding):
    # Chinese text read as CP932 often turns into runs of halfwidth kana.
    # Conversely kana in a Chinese decoding is weaker than matching Han text.
    sample = text[:4096]
    noise = sum(0x7f <= ord(ch) <= 0x9f or 0xe000 <= ord(ch) <= 0xf8ff for ch in sample)
    kana = sum("\u3040" <= ch <= "\u30ff" for ch in sample)
    halfwidth = sum("\uff61" <= ch <= "\uff9f" for ch in sample)
    return noise * 8 + (max(0, halfwidth - kana) if encoding == "cp932" else kana + halfwidth)


def _decode_wrapped_text(data):
    if len(data) < 5 or data[2] > 2 or data[3:5] != codecs.BOM_UTF16_LE:
        raise UnicodeError("Invalid KiriKiri text stream header")
    mode = data[2]
    payload = data[5:]
    if mode == 2:
        if len(payload) < 16:
            raise UnicodeError("Truncated KiriKiri compressed text header")
        packed, size = struct.unpack_from("<QQ", payload)
        if packed > len(payload) - 16 or size > 0xffffffff or size % 2:
            raise UnicodeError("Invalid KiriKiri compressed text size")
        stream = zlib.decompressobj()
        try:
            payload = stream.decompress(payload[16:16 + packed], size + 1)
        except zlib.error as error:
            raise UnicodeError("Invalid KiriKiri compressed text") from error
        if not stream.eof or len(payload) != size:
            raise UnicodeError("KiriKiri compressed text size mismatch")
    else:
        # The original UTF-16 read loop discards a trailing partial code unit.
        payload = bytearray(payload[:len(payload) & ~1])
        for offset in range(0, len(payload), 2):
            unit = payload[offset] | (payload[offset + 1] << 8)
            if mode == 1:
                unit = ((unit & 0xaaaa) >> 1) | ((unit & 0x5555) << 1)
            elif unit >= 0x20:
                unit ^= ((unit & 0xfe) << 8) ^ 1
            struct.pack_into("<H", payload, offset, unit)
    return payload.decode("utf-16-le", "surrogatepass").partition("\0")[0]


def decode_text(data: bytes, encoding: str = "auto") -> DecodedText:
    """Decode strictly and report the payload codec and original BOM.

    A BOM takes precedence over the caller's encoding, like the krkrz text stream.
    For ambiguous legacy text, use the explicitly selected encoding.
    """
    if data.startswith(b"\xfe\xfe"):
        return DecodedText(_decode_wrapped_text(data), "utf-16-le", codecs.BOM_UTF16_LE)

    for bom, codec in _BOMS:
        if data.startswith(bom):
            return DecodedText(data[len(bom):].decode(codec), codec, bom)

    requested = (encoding or "auto").strip().lower().replace("_", "-")
    if requested and requested != "auto":
        codec = codecs.lookup(_ALIASES.get(requested, requested)).name
        codec = _ALIASES.get(codec, codec)
        return DecodedText(data.decode(codec), codec)

    if b"\0" in data:
        codec = _guess_wide_encoding(data)
        if codec is not None:
            text = data.decode(codec)
            if "\0" not in text:
                return DecodedText(text, codec)
        raise UnicodeError("Could not identify the encoding of text containing NUL bytes")

    try:
        return DecodedText(data.decode("utf-8"), "utf-8")
    except UnicodeDecodeError:
        pass

    candidates = []
    for codec in ("cp932", "gb18030", "cp950"):
        try:
            candidates.append(DecodedText(data.decode(codec), codec))
        except UnicodeDecodeError:
            continue
    if not candidates:
        raise UnicodeError("Could not decode text as UTF-8, CP932, GB18030, or Big5")
    return min(candidates, key=lambda decoded: _legacy_noise(decoded.text, decoded.encoding))


def decode_script_text(data: bytes, encoding: str = "auto") -> str:
    decoded = decode_text(data, encoding)
    if decoded.encoding == "utf-8" and any(ord(char) > 0xffff for char in decoded.text):
        # TVPUtf8ToWideChar writes one 16-bit tjs_char for each UTF-8 sequence.
        return "".join(chr(ord(char) & 0xffff) for char in decoded.text).partition("\0")[0]
    return decoded.text
