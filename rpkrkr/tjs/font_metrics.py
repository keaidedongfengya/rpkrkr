"""Font filters, SFNT metadata, and Windows GDI metrics and glyphs."""

import math
import sys
from contextlib import contextmanager
from functools import lru_cache
from struct import iter_unpack, unpack

from .constants import KRKRZ_CONSTANTS


def _font_flag(flags, name):
    return flags & KRKRZ_CONSTANTS["fsf" + name]


if sys.platform == "win32":
    import ctypes as ct
    from ctypes import wintypes as win

    class _LogFont(ct.Structure):
        _fields_ = [(name, win.LONG) for name in ("height", "width", "escapement", "orientation", "weight")] + [
            (name, win.BYTE) for name in ("italic", "underline", "strikeout", "charset",
                                          "output_precision", "clip_precision", "quality", "pitch_and_family")
        ] + [("face", win.WCHAR * 32)]

    class _TextMetric(ct.Structure):
        _fields_ = [(name, win.LONG) for name in ("height", "ascent", "descent", "internal_leading",
                                                  "external_leading", "average_width", "maximum_width", "weight",
                                                  "overhang", "aspect_x", "aspect_y")] + [
            (name, win.WCHAR) for name in ("first_char", "last_char", "default_char", "break_char")
        ] + [(name, win.BYTE) for name in ("italic", "underlined", "struck_out", "pitch_and_family", "charset")]

    class _OutlineMetric(ct.Structure):
        _fields_ = [("size", win.UINT), ("text_metric", _TextMetric), ("filler", win.BYTE),
                    ("panose", win.BYTE * 10), ("selection", win.UINT), ("type", win.UINT),
                    ("slope_rise", ct.c_int), ("slope_run", ct.c_int),
                    ("italic_angle", ct.c_int), ("units_per_em", win.UINT), ("ascent", ct.c_int),
                    ("descent", ct.c_int), ("line_gap", win.UINT), ("cap_height", win.UINT),
                    ("x_height", win.UINT), ("font_box", win.RECT), ("mac_ascent", ct.c_int),
                    ("mac_descent", ct.c_int), ("mac_line_gap", win.UINT), ("minimum_ppem", win.UINT),
                    ("subscript_size", win.POINT), ("subscript_offset", win.POINT),
                    ("superscript_size", win.POINT), ("superscript_offset", win.POINT),
                    ("strikeout_size", win.UINT), ("strikeout_position", ct.c_int),
                    ("underscore_size", ct.c_int), ("underscore_position", ct.c_int)]

    class _GlyphMetrics(ct.Structure):
        _fields_ = [("width", win.UINT), ("height", win.UINT), ("origin", win.POINT),
                    ("advance_x", ct.c_short), ("advance_y", ct.c_short)]

    class _Mat2(ct.Structure):
        # FIXED stores the unsigned fraction before its signed integer.
        _fields_ = [("values", win.WORD * 8)]

    _identity = _Mat2((win.WORD * 8)(0, 1, 0, 0, 0, 0, 0, 1))
    _mono_bytes = tuple(bytes(64 if value & (128 >> bit) else 0 for bit in range(8))
                        for value in range(256))

    _enum_callback = ct.WINFUNCTYPE(ct.c_int, ct.c_void_p, ct.c_void_p, win.DWORD, win.LPARAM)
    _gdi = ct.WinDLL("gdi32")
    _gdi.CreateCompatibleDC.argtypes = [win.HDC]
    _gdi.CreateCompatibleDC.restype = win.HDC
    _gdi.DeleteDC.argtypes = [win.HDC]
    _gdi.EnumFontFamiliesExW.argtypes = [win.HDC, ct.POINTER(_LogFont), _enum_callback, win.LPARAM, win.DWORD]
    _gdi.CreateFontIndirectW.argtypes = [ct.POINTER(_LogFont)]
    _gdi.CreateFontIndirectW.restype = win.HFONT
    _gdi.SelectObject.argtypes = [win.HDC, win.HGDIOBJ]
    _gdi.SelectObject.restype = win.HGDIOBJ
    _gdi.GetOutlineTextMetricsW.argtypes = [win.HDC, win.UINT, ct.c_void_p]
    _gdi.GetOutlineTextMetricsW.restype = win.UINT
    _gdi.DeleteObject.argtypes = [win.HGDIOBJ]
    _gdi.GetGlyphOutlineW.argtypes = [win.HDC, win.UINT, win.UINT, ct.POINTER(_GlyphMetrics),
                                    win.DWORD, ct.c_void_p, ct.POINTER(_Mat2)]
    _gdi.GetGlyphOutlineW.restype = win.DWORD
    _gdi.GetTextExtentPoint32W.argtypes = [win.HDC, win.LPCWSTR, ct.c_int, ct.POINTER(win.SIZE)]
    _gdi.GetTextExtentPoint32W.restype = win.BOOL
    _gdi.GetTextCharset.argtypes = [win.HDC]
    _gdi.GetTextCharset.restype = ct.c_int


@lru_cache(maxsize=128)
def system_font_family(face):
    """Resolve the first installed family, preserving the vertical-face marker."""
    if sys.platform != "win32":
        return None
    dc = _gdi.CreateCompatibleDC(None)
    if not dc:
        return None
    try:
        vertical = face.startswith("@")
        for family in face.removeprefix("@").split(","):
            family = family.strip().removeprefix("@")
            if not family or len(family) > 30:
                continue
            descriptor = _LogFont()
            descriptor.charset = 1  # DEFAULT_CHARSET
            descriptor.face = family
            found = False

            @_enum_callback
            def found_family(log_font, text_metric, font_type, parameter):
                nonlocal found
                found = True
                return 0

            _gdi.EnumFontFamiliesExW(dc, ct.byref(descriptor), found_family, 0, 0)
            if found:
                return ("@" if vertical else "") + family
    finally:
        _gdi.DeleteDC(dc)
    return None


def system_font_choices(face, flags):
    if sys.platform != "win32":
        return ()
    descriptor = _LogFont()
    descriptor.charset = 1  # DEFAULT_CHARSET
    if _font_flag(flags, "SameCharSet"):
        family = system_font_family(face) or ""
        with _font_dc(family, 12, False, False) as current:
            if current:
                descriptor.charset = _gdi.GetTextCharset(current)
    dc = _gdi.CreateCompatibleDC(None)
    if not dc:
        return ()
    names = set()
    fixed = _font_flag(flags, "FixedPitch")
    truetype = _font_flag(flags, "TrueTypeOnly")
    no_vertical = _font_flag(flags, "NoVertical")
    no_symbol = _font_flag(flags, "IgnoreSymbol")

    @_enum_callback
    def add(log_font, text_metric, font_type, _parameter):
        info = ct.cast(log_font, ct.POINTER(_LogFont)).contents
        metrics = ct.cast(text_metric, ct.POINTER(_TextMetric)).contents
        if (info.face and not (fixed and metrics.pitch_and_family & 1)
                and not (truetype and not font_type & 4)
                and not (no_vertical and info.face.startswith("@"))
                and not (no_symbol and info.charset == 2)):
            names.add(info.face)
        return 1

    try:
        _gdi.EnumFontFamiliesExW(dc, ct.byref(descriptor), add, 0, 0)
    finally:
        _gdi.DeleteDC(dc)
    return tuple(sorted(names, key=str.casefold))


def _resource_font_fields(stream, index):
    signature, count = unpack(">4sH", stream.read(6))
    if signature == b"ttcf":
        stream.seek(8)
        face_count = unpack(">I", stream.read(4))[0]
        if not 0 <= index < face_count:
            raise ValueError("Invalid font collection face")
        stream.seek(12 + 4 * index)
        stream.seek(unpack(">I", stream.read(4))[0])
        signature, count = unpack(">4sH", stream.read(6))
    elif index:
        raise ValueError("Face index requires a font collection")
    if signature not in (b"\0\1\0\0", b"OTTO", b"true") or not 1 <= count <= 4096:
        raise ValueError("Invalid font table directory")
    stream.seek(6, 1)
    tables = {}
    for _ in range(count):
        tag, _, offset, length = unpack(">4sIII", stream.read(16))
        tables[tag] = offset, length

    def field(tag, offset, length):
        start, size = tables.get(tag, (0, 0))
        if offset + length > size:
            return b""
        stream.seek(start + offset)
        return stream.read(length)

    return tables, field


def font_table_info(tables, field):
    """Read only the SFNT tables needed for the legacy font filters."""
    monospaced = bool(int.from_bytes(field(b"post", 12, 4), "big"))
    truetype = b"glyf" in tables
    codepages = int.from_bytes(field(b"OS/2", 78, 8), "big")
    symbol = bool(codepages & (1 << 63))
    return monospaced, truetype, codepages, symbol


def resource_font_typographic_ascent(stream, index=0):
    """Return the em-relative ascender used by GDI's outline text metrics."""
    _, field = _resource_font_fields(stream, index)
    em = int.from_bytes(field(b"head", 18, 2), "big")
    ascent = int.from_bytes(field(b"OS/2", 68, 2), "big", signed=True)
    return (ascent, em) if em > 0 and ascent > 0 else None


def resource_font_choices(fonts, current, flags, open_font, *, host_info=None):
    fixed = _font_flag(flags, "FixedPitch")
    truetype = _font_flag(flags, "TrueTypeOnly")
    same_charset = _font_flag(flags, "SameCharSet")
    ignore_symbol = _font_flag(flags, "IgnoreSymbol")
    no_vertical = _font_flag(flags, "NoVertical")
    candidates = tuple(name for name in fonts if not no_vertical or not name.startswith("@"))
    if not (fixed or truetype or same_charset or ignore_symbol):
        return candidates

    from struct import error as StructError

    infos = {}
    for name in candidates:
        if host_info is not None and (info := host_info(name)) is not None:
            infos[name] = info
            continue
        try:
            with open_font(name) as stream:
                infos[name] = font_table_info(*_resource_font_fields(stream, 0))
        except (OSError, ValueError, StructError):
            continue
    charset = infos.get(current, (False, False, 0, False))[2]
    return tuple(name for name, info in infos.items()
                 if (not fixed or info[0]) and (not truetype or info[1])
                 and (not same_charset or not charset or info[2] & charset)
                 and (not ignore_symbol or not info[3]))


@contextmanager
def _font_dc(family, size, bold, italic, underline=False, strikeout=False, angle=0):
    dc = _gdi.CreateCompatibleDC(None)
    if not dc:
        yield None
        return
    descriptor = _LogFont()
    descriptor.face = family
    descriptor.height = -size
    descriptor.weight = 700 if bold else 400
    descriptor.italic = bool(italic)
    descriptor.underline = bool(underline)
    descriptor.strikeout = bool(strikeout)
    descriptor.escapement = descriptor.orientation = angle
    descriptor.charset = 1  # DEFAULT_CHARSET
    font = old = None
    try:
        font = _gdi.CreateFontIndirectW(ct.byref(descriptor))
        if font:
            old = _gdi.SelectObject(dc, font)
            if old == ct.c_void_p(-1).value:
                old = None
        yield dc if old else None
    finally:
        if old:
            _gdi.SelectObject(dc, old)
        if font:
            _gdi.DeleteObject(font)
        _gdi.DeleteDC(dc)


def _outline_metrics(dc):
    if dc:
        length = _gdi.GetOutlineTextMetricsW(dc, 0, None)
        if length >= ct.sizeof(_OutlineMetric):
            buffer = ct.create_string_buffer(length)
            if _gdi.GetOutlineTextMetricsW(dc, length, buffer):
                return _OutlineMetric.from_buffer(buffer)
    return None


@lru_cache(maxsize=128)
def system_font_ascent(face, size, bold=False, italic=False):
    family = system_font_family(face)
    if family is not None and size > 0:
        with _font_dc(family, size, bold, italic) as dc:
            metrics = _outline_metrics(dc)
        if metrics is not None:
            return metrics.ascent
    return None


def _code_units(text):
    # TJS advances once for each UTF-16 code unit.
    return (code for (code,) in iter_unpack("<H", text.encode("utf-16-le", "surrogatepass")))


def _extent(dc, code):
    size = win.SIZE()
    _gdi.GetTextExtentPoint32W(dc, chr(code), 1, ct.byref(size))
    return size.cx, size.cy


@lru_cache(maxsize=2048)
def system_text_width(family, size, text, bold, italic):
    with _font_dc(family, size, False, italic) as dc:
        if dc:
            return sum(w + (h // 50 + 1 if bold else 0)
                       for w, h in (_extent(dc, code) for code in _code_units(text)))
    return None


def _decoration_lines(metrics, underline, strikeout):
    if underline and metrics.underscore_size > 0:
        y = min(metrics.text_metric.height - 1, metrics.ascent - metrics.underscore_position)
        if y >= 0:
            yield y, metrics.underscore_size
    if strikeout and metrics.strikeout_size > 0:
        y = metrics.ascent - metrics.strikeout_position
        if y >= 0:
            yield y, metrics.strikeout_size


def _glyph_bitmap(dc, code, antialias):
    glyph = _GlyphMetrics()
    mode = 6 if antialias else 1  # GGO_GRAY8_BITMAP or GGO_BITMAP
    length = _gdi.GetGlyphOutlineW(dc, code, mode, ct.byref(glyph), 0, None, ct.byref(_identity))
    if length == 0xFFFFFFFF:
        return None, b""
    width, height = glyph.width, glyph.height
    if not length or not width or not height:
        glyph.width = glyph.height = 0
        return glyph, b""
    if length > 16_777_216:
        return None, b""
    storage = ct.create_string_buffer(length)
    count = _gdi.GetGlyphOutlineW(dc, code, mode, ct.byref(glyph), length, storage, ct.byref(_identity))
    if count == 0xFFFFFFFF:
        return None, b""
    pitch = (length // height) & ~3
    data = storage.raw
    if antialias:
        return glyph, b"".join(data[y:y + width] for y in range(0, pitch * height, pitch))
    packed_width = (width + 7) // 8
    return glyph, b"".join(
        b"".join(_mono_bytes[value] for value in data[y:y + packed_width])[:width]
        for y in range(0, pitch * height, pitch))


def _horizontal_line(box, y, thickness, advance):
    left, top, width, height, alpha = box
    line_top = max(0, y - thickness // 2)
    new_left = min(left, 0)
    new_top = min(top, line_top)
    new_width = max(0, advance - new_left)
    new_height = max(top + height, line_top + thickness) - new_top
    if new_width * new_height > 16_777_216:
        return box
    coverage = bytearray(new_width * new_height)
    dx = left - new_left
    copy_width = min(width, max(0, new_width - dx))
    if copy_width:
        for row in range(height):
            start = (top - new_top + row) * new_width + dx
            coverage[start:start + copy_width] = alpha[row * width:row * width + copy_width]
    start = (line_top - new_top) * new_width
    coverage[start:start + thickness * new_width] = b"\x40" * (thickness * new_width)
    return new_left, new_top, new_width, new_height, bytes(coverage)


def system_font_glyphs(family, size, text, style, antialias):
    bold, italic, underline, strikeout, angle = style
    result = []
    with (_font_dc(family, size, *style) as dc,
          _font_dc(family, size, False, italic, underline, strikeout, angle) as regular):
        metrics = _outline_metrics(dc)
        if metrics is None or not regular:
            return None
        radians = angle * (math.pi / 1800)
        ascent_x = int(-math.cos(radians + math.pi / 2) * metrics.ascent)
        ascent_y = int(math.sin(radians + math.pi / 2) * metrics.ascent)
        lines = tuple(_decoration_lines(metrics, underline, strikeout))
        x = y = 0
        for code in _code_units(text):
            glyph, alpha = _glyph_bitmap(dc, code, antialias)
            if glyph is None:
                return None
            advance, _ = _extent(regular, code)
            if bold:
                advance += advance // 50 + 1
            if angle == 2700:
                dx, dy = 0, advance
            else:
                dx, dy = int(math.cos(radians) * advance), int(-math.sin(radians) * advance)
            box = (glyph.origin.x + ascent_x, ascent_y - glyph.origin.y, glyph.width, glyph.height, alpha)
            for line_y, thickness in lines:
                box = _horizontal_line(box, line_y, thickness, dx)
            left, top, width, height, alpha = box
            if width and height:
                result.append((left + x, top + y, width, height, alpha, 65))
            x += dx
            y += dy
    return tuple(result)


cached_system_font_glyphs = lru_cache(maxsize=2048)(system_font_glyphs)


@lru_cache(maxsize=256)
def system_font_preview(face, size, text, max_width, color):
    """Render a short dialog label or preview in a Windows font family."""
    if len(text) > 256:
        return None
    lines = text.splitlines()
    if not lines or len(lines) > 4:
        return None
    family = system_font_family(face)
    if not family:
        return None

    from .layer_pixels import LayerPixels

    line_height = size + (size + 3) // 4
    glyphs = []
    for index, line in enumerate(lines):
        row = system_font_glyphs(family, size, line, (False, False, False, False, 0), True)
        if row is None:
            return None
        glyphs.extend((x, y + line_height * index, w, h, alpha, levels)
                      for x, y, w, h, alpha, levels in row)
    left = min((0, *(x for x, _, _, _, _, _ in glyphs)))
    top = min((0, *(y for _, y, _, _, _, _ in glyphs)))
    right = max((1, *(x + w for x, _, w, _, _, _ in glyphs)))
    bottom = max((line_height * len(lines), *(y + h for _, y, _, h, _, _ in glyphs)))
    width, height = min(max(1, max_width), right - left), bottom - top
    pixels = LayerPixels(width, height)
    for x, y, w, h, alpha, levels in glyphs:
        pixels.paint_mask(alpha, w, h, x - left, y - top, color, 255, 0, None, False, levels=levels)
    return bytes(pixels.data), (width, height)
