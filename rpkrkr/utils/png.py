# -*- coding: utf-8 -*-
"""Decode PNG images and KAG province masks.

Supports 8-bit PNGs and grayscale or indexed PNGs with 1, 2, or 4 bits
per pixel. Scanline reconstruction can use the optional native backend.
"""

import struct
import zlib

__all__ = ["decode_png", "decode_png_indices", "png_size"]


def _paeth(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def png_size(raw):
    """Read the width and height from the PNG header."""
    if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是 PNG")
    width, height = struct.unpack(">II", raw[16:24])
    return width, height


def _decode_samples(raw, *, indices_only=False):
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是 PNG")

    pos = 8
    width = height = bitdepth = colortype = None
    interlace = 0
    idat = bytearray()
    palette = b""
    trns = b""

    while pos + 8 <= len(raw):
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        data = raw[pos + 8:pos + 8 + length]
        pos += 12 + length

        if ctype == b"IHDR":
            width, height, bitdepth, colortype = struct.unpack(">IIBB", data[:10])
            interlace = data[12] if len(data) >= 13 else 0
        elif ctype == b"IDAT":
            idat += data
        elif ctype == b"PLTE":
            palette = data
        elif ctype == b"tRNS":
            trns = data
        elif ctype == b"IEND":
            break

    if width is None:
        raise ValueError("缺少 IHDR")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(colortype)
    if channels is None:
        raise ValueError("不支持的 PNG 颜色类型 %r" % (colortype,))
    if indices_only and colortype not in (0, 3):
        raise ValueError("Expected a palettized or grayscale PNG")
    unpack = None
    scale = 1
    if bitdepth != 8:
        if colortype not in (0, 3) or bitdepth not in (1, 2, 4):
            raise ValueError("不支持的 PNG 位深 %r" % (bitdepth,))
        mask = (1 << bitdepth) - 1
        scale = 255 // mask if colortype == 0 else 1
        shifts = range(8 - bitdepth, -1, -bitdepth)
        unpack = [bytes(((sample >> s) & mask) * scale for s in shifts)
                  for sample in range(256)]

    inflated = zlib.decompress(bytes(idat))
    stride = width * channels
    filter_bytes = max(1, (channels * bitdepth + 7) // 8)
    from ..tjs import layer_pixels_native

    def _unfilter(src_off, w, h):
        """Reconstruct filtered scanlines and return the pixels and next offset."""
        row_bytes = (w * channels * bitdepth + 7) // 8
        pstride = w * channels
        pout = bytearray(pstride * h)
        if layer_pixels_native.png_unfilter(pout, inflated, src_off, w, h, channels, bitdepth, scale):
            return pout, src_off + (row_bytes + 1) * h
        prev = bytearray(row_bytes)
        for y in range(h):
            if src_off + 1 + row_bytes > len(inflated):
                raise ValueError("PNG 扫描行数据不完整")
            ft = inflated[src_off]
            src_off += 1
            line = bytearray(inflated[src_off:src_off + row_bytes])
            src_off += row_bytes

            if ft == 1:  # Sub
                for i in range(filter_bytes, row_bytes):
                    line[i] = (line[i] + line[i - filter_bytes]) & 0xFF
            elif ft == 2:  # Up
                for i in range(row_bytes):
                    line[i] = (line[i] + prev[i]) & 0xFF
            elif ft == 3:  # Average
                for i in range(row_bytes):
                    a = line[i - filter_bytes] if i >= filter_bytes else 0
                    line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
            elif ft == 4:  # Paeth
                for i in range(row_bytes):
                    a = line[i - filter_bytes] if i >= filter_bytes else 0
                    c = prev[i - filter_bytes] if i >= filter_bytes else 0
                    line[i] = (line[i] + _paeth(a, prev[i], c)) & 0xFF
            elif ft != 0:
                raise ValueError("未知 PNG 滤波器 %r" % (ft,))

            pout[y * pstride:(y + 1) * pstride] = (
                line if unpack is None else b"".join(unpack[value] for value in line)[:w])
            prev = line
        return pout, src_off

    if interlace == 0:
        out, _ = _unfilter(0, width, height)
    elif interlace == 1:
        # Adam7 pass origins and strides.
        passes = (
            (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
            (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2),
        )
        out = bytearray(stride * height)
        src = 0
        for x0, y0, dx, dy in passes:
            pw = (width - x0 + dx - 1) // dx if width > x0 else 0
            ph = (height - y0 + dy - 1) // dy if height > y0 else 0
            if pw <= 0 or ph <= 0:
                continue
            pdata, src = _unfilter(src, pw, ph)
            pstride = pw * channels
            for py in range(ph):
                trow = (y0 + py * dy) * stride
                prow = py * pstride
                for px in range(pw):
                    tx = x0 + px * dx
                    out[trow + tx * channels:trow + (tx + 1) * channels] = \
                        pdata[prow + px * channels:prow + (px + 1) * channels]
    else:
        raise ValueError("不支持的 PNG interlace %r" % (interlace,))

    return width, height, colortype, out, palette, trns


def decode_png_indices(raw):
    """Return palette indices or grayscale samples as one byte per pixel."""
    width, height, _, samples, _, _ = _decode_samples(raw, indices_only=True)
    return width, height, samples


def decode_png(raw, palette_index=False):
    """Return (width, height, RGBA pixels), optionally preserving palette indices."""
    width, height, colortype, out, palette, trns = _decode_samples(raw)
    # Convert to RGBA.
    pixels = []
    if colortype == 3:
        if palette_index:
            for i in range(width * height):
                idx = out[i]
                a = trns[idx] if idx < len(trns) else 255
                pixels.append((idx, idx, idx, a))
        else:
            for i in range(width * height):
                idx = out[i]
                if idx * 3 + 2 < len(palette):
                    r, g, b = palette[idx * 3:idx * 3 + 3]
                else:
                    r = g = b = 0
                a = trns[idx] if idx < len(trns) else 255
                pixels.append((r, g, b, a))
    elif colortype == 2:
        for i in range(width * height):
            r, g, b = out[i * 3:i * 3 + 3]
            pixels.append((r, g, b, 255))
    elif colortype == 6:
        for i in range(width * height):
            r, g, b, a = out[i * 4:i * 4 + 4]
            pixels.append((r, g, b, a))
    elif colortype == 0:
        for i in range(width * height):
            v = out[i]
            pixels.append((v, v, v, 255))
    elif colortype == 4:
        for i in range(width * height):
            v, a = out[i * 2:i * 2 + 2]
            pixels.append((v, v, v, a))

    return width, height, pixels
