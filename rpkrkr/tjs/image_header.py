"""Metadata exposed by the KRKRZ bitmap header readers."""

import os
import struct
import zlib


_PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_JPEG_FRAMES = {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf}


def _read(stream, size):
    raw = stream.read(size)
    if len(raw) != size:
        raise ValueError("Incomplete image header")
    return raw


def _png_header(stream, *, bitmap_metadata=False):
    if _read(stream, 8) != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Invalid PNG signature")
    if _read(stream, 8) != b"\x00\x00\x00\x0dIHDR":
        raise ValueError("Missing PNG IHDR")
    raw = _read(stream, 13)
    if struct.unpack(">I", _read(stream, 4))[0] != zlib.crc32(b"IHDR" + raw):
        raise ValueError("Invalid PNG IHDR checksum")
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", raw)
    if (not 0 < width <= 0x7fffffff or not 0 < height <= 0x7fffffff
            or depth not in _PNG_DEPTHS.get(color, ()) or compression or filtering or interlace > 1):
        raise ValueError("Invalid PNG IHDR")
    fields = {"width": width, "height": height, "bpp": depth * _PNG_CHANNELS[color]}
    palette = False
    while True:
        length, chunk = struct.unpack(">I4s", _read(stream, 8))
        if chunk == b"IDAT" and not bitmap_metadata:
            if color == 3 and not palette:
                raise ValueError("Missing PNG palette")
            return fields
        if chunk == b"IEND" and bitmap_metadata:
            return fields
        if chunk in (b"IEND", b"IHDR") or length > 0x7fffffff:
            raise ValueError("Invalid PNG chunk before IDAT")
        if chunk == b"PLTE":
            if not 0 < length <= 768 or length % 3:
                raise ValueError("Invalid PNG palette")
            palette = True
        if (chunk in (b"oFFs", b"pHYs") or (bitmap_metadata and chunk == b"vpAg")) and length == 9:
            raw = _read(stream, length)
            if struct.unpack(">I", _read(stream, 4))[0] != zlib.crc32(chunk + raw):
                continue
            if chunk == b"oFFs":
                x, y, unit = struct.unpack(">iiB", raw)
                fields.update({"offset x": x, "offset y": y,
                               "offset unit": {0: "pixel", 1: "micro meter"}.get(unit, "unknown")})
            elif chunk == b"pHYs":
                x, y, unit = struct.unpack(">IIB", raw)
                fields.update({"resolution x": x, "resolution y": y,
                               "resolution unit": "meter" if unit == 1 else "unknown"})
            else:
                w, h, unit = struct.unpack(">IIB", raw)
                fields.update(vpag_w=w, vpag_h=h,
                              vpag_unit={0: "pixel", 1: "micrometer"}.get(unit, "unknown"))
        else:
            stream.seek(length + 4, 1)


def _bmp_header(stream):
    if _read(stream, 14)[:2] != b"BM":
        raise ValueError("Invalid BMP signature")
    size = struct.unpack("<I", _read(stream, 4))[0]
    if size == 12:
        width, height, _, depth = struct.unpack("<HHHH", _read(stream, 8))
    elif size == 40:
        width, height, _, depth = struct.unpack_from("<iiHH", _read(stream, 36))
    else:
        raise ValueError("Unsupported BMP header version")
    return {"width": width, "height": height, "bpp": depth, "palette": int(depth <= 8)}


def _jpeg_header(stream):
    if _read(stream, 2) != b"\xff\xd8":
        raise ValueError("Invalid JPEG signature")
    while True:
        if _read(stream, 1) != b"\xff":
            raise ValueError("Invalid JPEG marker")
        marker = _read(stream, 1)[0]
        while marker == 0xff:
            marker = _read(stream, 1)[0]
        if marker in (0xd9, 0xda):
            raise ValueError("Missing JPEG frame")
        if marker == 1 or 0xd0 <= marker <= 0xd7:
            continue
        size = struct.unpack(">H", _read(stream, 2))[0]
        if size < 2:
            raise ValueError("Invalid JPEG segment size")
        if marker in _JPEG_FRAMES:
            if size < 8:
                raise ValueError("Incomplete JPEG frame")
            _, height, width, components = struct.unpack(">BHHB", _read(stream, 6))
            if not width or not height or not components or size != 8 + 3 * components:
                raise ValueError("Invalid JPEG frame")
            _read(stream, 3 * components)
            return {"width": width, "height": height}
        stream.seek(size - 2, 1)


def _tlg_header(stream):
    signature = _read(stream, 11)
    if signature == b"TLG0.0\x00sds\x1a\x00":
        _read(stream, 4)
        signature = _read(stream, 11)
    if signature == b"TLG5.0\x00raw\x1a\x00":
        colors = _read(stream, 1)[0]
    elif signature == b"TLG6.0\x00raw\x1a\x00":
        colors = _read(stream, 4)[0]
    else:
        raise ValueError("Invalid TLG signature")
    width, height = struct.unpack("<ii", _read(stream, 8))
    return {"width": width, "height": height, "bpp": colors * 8}


_READERS = {
    ".png": _png_header,
    ".bmp": _bmp_header, ".dib": _bmp_header,
    ".jpg": _jpeg_header, ".jpeg": _jpeg_header, ".jif": _jpeg_header,
    ".tlg": _tlg_header, ".tlg5": _tlg_header, ".tlg6": _tlg_header,
}


def read_image_header(stream, extension):
    reader = _READERS.get(extension)
    if reader is None:
        raise ValueError("Unsupported image extension: " + extension)
    return reader(stream)


class _LimitedHeaderStream:
    def __init__(self, stream, limit):
        self.stream = stream
        self.start = stream.tell()
        self.limit = limit

    def tell(self):
        return self.stream.tell() - self.start

    def read(self, size=-1):
        position = self.tell()
        if size < 0:
            size = self.limit - position
        if size < 0 or position + size > self.limit:
            raise ValueError("Image header exceeds read limit")
        return self.stream.read(size)

    def seek(self, offset, whence=os.SEEK_SET):
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self.tell() + offset
        else:
            raise ValueError("Unsupported image header seek")
        if position < 0 or position > self.limit:
            raise ValueError("Image header exceeds read limit")
        self.stream.seek(self.start + position, os.SEEK_SET)
        return position


def read_image_header_limited(stream, extension, limit):
    if type(limit) is not int or limit <= 0:
        raise ValueError("Image header limit must be a positive integer")
    return read_image_header(_LimitedHeaderStream(stream, limit), extension)


def read_bitmap_metadata(stream, extension):
    if extension != ".png":
        return {}
    fields = _png_header(stream, bitmap_metadata=True)
    tags = {"offset x": "offs_x", "offset y": "offs_y", "offset unit": "offs_unit",
            "resolution x": "reso_x", "resolution y": "reso_y", "resolution unit": "reso_unit",
            "vpag_w": "vpag_w", "vpag_h": "vpag_h", "vpag_unit": "vpag_unit"}
    metadata = {tag: str(fields[name]) for name, tag in tags.items() if name in fields}
    if metadata.get("offs_unit") == "micro meter":
        metadata["offs_unit"] = "micrometer"
    return metadata
