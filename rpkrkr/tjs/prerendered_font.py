"""KiriKiri TVP pre-rendered font files (PrerenderedFont.cpp)."""

import re
from dataclasses import dataclass
from struct import Struct

from .interp import TjsRuntimeError


_MAGIC = b"TVP pre-rendered font\x1a"
_HEADER = Struct("<BBIII")
_CODE_UNIT = Struct("<H")
_ITEM = Struct("<IHHhhhhhH")
_LITERAL_COVERAGE = re.compile(rb"[\x00-\x40]+")


@dataclass(frozen=True)
class PrerenderedGlyph:
    offset: int
    width: int
    height: int
    origin_x: int
    origin_y: int
    advance_x: int
    advance_y: int
    advance: int


class PrerenderedFont:
    def __init__(self, raw):
        raw = bytes(raw)
        header_end = len(_MAGIC) + _HEADER.size
        if len(raw) < header_end or not raw.startswith(_MAGIC):
            raise TjsRuntimeError("Invalid TVP pre-rendered font header")
        version, char_size, count, chars, items = _HEADER.unpack_from(raw, len(_MAGIC))
        if version not in (0, 1) or char_size != 2:
            raise TjsRuntimeError("Unsupported TVP pre-rendered font version")
        if (count > 65536 or chars < header_end or items < header_end
                or chars + count * _CODE_UNIT.size > len(raw) or items + count * _ITEM.size > len(raw)):
            raise TjsRuntimeError("Invalid TVP pre-rendered font index")
        self._raw = raw
        self._version = version
        self._items_offset = items
        self._item_indices = {}
        self._glyphs = {}
        codes = _CODE_UNIT.iter_unpack(memoryview(raw)[chars:chars + count * _CODE_UNIT.size])
        records = _ITEM.iter_unpack(memoryview(raw)[items:items + count * _ITEM.size])
        for index, ((code,), item) in enumerate(zip(codes, records)):
            if item[1] * item[2] and not header_end <= item[0] < len(raw):
                raise TjsRuntimeError("Invalid TVP pre-rendered font glyph offset")
            self._item_indices[code] = index

    def find(self, character):
        code = ord(character)
        glyph = self._glyphs.get(code)
        if glyph is None and (index := self._item_indices.get(code)) is not None:
            item = _ITEM.unpack_from(self._raw, self._items_offset + index * _ITEM.size)
            glyph = self._glyphs[code] = PrerenderedGlyph(*item[:-1])
        return glyph

    def coverage(self, glyph):
        size = glyph.width * glyph.height
        if size > 16_777_216:
            raise TjsRuntimeError("TVP pre-rendered font glyph is too large")
        alpha = bytearray()
        raw = self._raw
        pos = glyph.offset
        while len(alpha) < size:
            if pos >= len(raw):
                raise TjsRuntimeError("Truncated TVP pre-rendered font glyph")
            value = raw[pos]
            if value <= 0x40:
                end = _LITERAL_COVERAGE.match(raw, pos, pos + size - len(alpha)).end()
                alpha.extend(raw[pos:end])
                pos = end
                continue
            pos += 1
            if self._version == 0:
                if value != 0x41 or pos >= len(raw):
                    raise TjsRuntimeError("Invalid TVP pre-rendered font glyph")
                count = raw[pos]
                pos += 1
            else:
                count = value - 0x40
            if not alpha or count > size - len(alpha):
                raise TjsRuntimeError("Invalid TVP pre-rendered font glyph run")
            alpha.extend(bytes([alpha[-1]]) * count)
        return bytes(alpha)
