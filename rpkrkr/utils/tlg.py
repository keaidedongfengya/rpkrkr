# -*- coding: utf-8 -*-
"""Decode KiriKiri TLG images and encode RGBA pixels as PNG.

The desktop importer can use a native TLG5 and TLG6 decoder. The Python
fallback implements the format rules from visual/LoadTLG.cpp and visual/tvpgl.c.
"""

import struct
import zlib

__all__ = [
    "is_tlg",
    "decode_tlg",
    "decode_tlg_to_png",
    "encode_png",
    "encode_tlg5",
    "TLGError",
]


class TLGError(Exception):
    pass


# TLG6 constants.
TLG6_W_BLOCK_SIZE = 8
TLG6_H_BLOCK_SIZE = 8
TLG6_GOLOMB_N_COUNT = 4

_GOLOMB_COMPRESSED = (
    (3, 7, 15, 27, 63, 108, 223, 448, 130),
    (3, 5, 13, 24, 51, 95, 192, 384, 257),
    (2, 5, 12, 21, 39, 86, 155, 320, 384),
    (2, 3, 9, 18, 33, 61, 129, 258, 511),
)


# ============================================================================
# PNG encoding.
# ============================================================================


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def encode_png(width: int, height: int, rgba: bytes, level: int = 6) -> bytes:
    """Encode RGBA as PNG using filter type zero for each scanline."""
    if width <= 0 or height <= 0:
        raise TLGError("PNG: 尺寸非法 %dx%d" % (width, height))

    stride = width * 4
    if len(rgba) != stride * height:
        raise TLGError("PNG: 像素数据长度不符（期望 %d，实际 %d）"
                       % (stride * height, len(rgba)))

    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type: None
        start = y * stride
        raw += rgba[start:start + stride]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)

    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), level))
        + _png_chunk(b"IEND", b"")
    )


def encode_tlg5(width, height, rgba, tags=()):
    """Encode a lossless TLG5 image using the raw channel block representation."""
    if min(width, height) <= 0 or len(rgba) != width * height * 4:
        raise TLGError("Invalid TLG5 image dimensions")
    block_height = 4
    stride = width * 4
    blocks = bytearray()
    sizes = bytearray()
    empty_row = bytes(stride)
    upper = empty_row
    for start in range(0, height, block_height):
        rows = min(block_height, height - start)
        count = width * rows
        channels = [bytearray(count) for _ in range(4)]
        for y in range(rows):
            offset = (start + y) * stride
            row = rgba[offset:offset + stride]
            prev_r = prev_g = prev_b = prev_a = 0
            for x in range(width):
                p, i = x * 4, y * width + x
                r, g, b, a = (row[p + c] - upper[p + c] for c in range(4))
                dg = g - prev_g
                channels[0][i] = (b - prev_b - dg) & 255
                channels[1][i] = dg & 255
                channels[2][i] = (r - prev_r - dg) & 255
                channels[3][i] = (a - prev_a) & 255
                prev_r, prev_g, prev_b, prev_a = r, g, b, a
            upper = row
        header = struct.pack("<BI", 1, count)
        for channel in channels:
            blocks.extend(header)
            blocks.extend(channel)
        sizes.extend(struct.pack("<I", 4 * (len(header) + count)))
    payload = b"TLG5.0\0raw\x1a\x04" + struct.pack("<III", width, height, block_height) + sizes + blocks
    if not tags:
        return payload
    fields = bytearray()
    for name, value in tags:
        key, text = name.encode("utf-8"), value.encode("utf-8")
        if key:
            fields.extend(b"%d:%s=%d:%s," % (len(key), key, len(text), text))
    return (b"TLG0.0\0sds\x1a" + struct.pack("<I", len(payload)) + payload + b"tags"
            + struct.pack("<I", len(fields)) + fields)


# ============================================================================
# TLG entry points.
# ============================================================================


def is_tlg(data: bytes) -> bool:
    if data[:7] == b"TLG0.0\x00":
        return len(data) >= 15
    for i in range(min(0x20, max(0, len(data) - 6))):
        head = data[i:i + 7]
        if head in (b"TLG5.0\x00", b"TLG6.0\x00"):
            return True
    return False


def decode_tlg(data: bytes):
    """Decode TLG into width, height, and RGBA bytes, or return None on failure."""
    return _decode_tlg(data, use_native=False)


def _decode_tlg(data, *, use_native):
    offset = -1
    if data.startswith(b"TLG0.0\0sds\x1a"):
        if len(data) < 15:
            return None
        size = struct.unpack_from("<I", data, 11)[0]
        if 15 + size > len(data):
            return None
        data = data[15:15 + size]
    elif data[0:7] == b"TLG0.0\x00":
        # Handle the uncompressed TLG0 raw variant.
        return _decode_tlg0(data)
    for i in range(min(0x20, max(0, len(data) - 6))):
        if data[i:i + 7] in (b"TLG5.0\x00", b"TLG6.0\x00"):
            offset = i
            break
    if offset < 0 or offset + 12 > len(data):
        return None

    if data[offset + 7:offset + 11] != b"raw\x1a":
        return None

    version = 6 if data[offset:offset + 7] == b"TLG6.0\x00" else 5
    colors = data[offset + 11]

    if version == 6:
        if colors not in (1, 3, 4) or data[offset + 12:offset + 15] != b"\0\0\0":
            return None
        offset += 15
    else:
        if colors not in (3, 4):
            return None
        offset += 12

    if offset + 8 > len(data):
        return None

    width = struct.unpack_from("<I", data, offset)[0]
    height = struct.unpack_from("<I", data, offset + 4)[0]
    data_offset = offset + 8

    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        return None

    if use_native:
        from ._tlg_native import load

        decoder = load()
        if decoder is not None:
            rgba = decoder(data, data_offset, version, width, height, colors)
            return (width, height, rgba) if rgba is not None else None

    if version == 6:
        pixels = _decode_tlg6(data, data_offset, width, height, colors)
    else:
        pixels = _decode_tlg5(data, data_offset, width, height, colors)

    if pixels is None:
        return None
    # The native TLG5 and TLG6 predictors both produce BGRA.
    rgba = pixels if isinstance(pixels, bytearray) else bytearray(pixels)
    rgba[0::4], rgba[2::4] = pixels[2::4], pixels[0::4]
    return width, height, bytes(rgba)


def decode_tlg_to_png(data: bytes, level: int = 6):
    """Return a PNG for a decodable TLG image, or None."""
    result = _decode_tlg(data, use_native=True)
    if result is None:
        return None
    width, height, rgba = result
    return encode_png(width, height, rgba, level)


# ============================================================================
# Uncompressed TLG0.
# ============================================================================


def _decode_tlg0(data: bytes):
    # TLG0.0\x00raw\x1a + colors(1) + width(4) + height(4)
    if len(data) < 20 or data[7:11] != b"raw\x1a":
        return None
    colors = data[11]
    width, height = struct.unpack_from("<II", data, 12)
    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        return None

    offset = 20
    count = width * height
    if colors not in (3, 4) or len(data) - offset < count * colors:
        return None
    rgba = bytearray(count * 4)
    if colors == 4:
        need = count * 4
        # Four-channel TLG0 uses BGRA order.
        raw = data[offset:offset + need]
        for i in range(count):
            b, g, r, a = raw[i * 4:i * 4 + 4]
            rgba[i * 4:i * 4 + 4] = bytes((r, g, b, a))
    else:
        need = count * 3
        raw = data[offset:offset + need]
        for i in range(count):
            b, g, r = raw[i * 3:i * 3 + 3]
            rgba[i * 4:i * 4 + 4] = bytes((r, g, b, 0xFF))

    return width, height, bytes(rgba)


# ============================================================================
# TLG5
# ============================================================================


def _lzss_decompress_slide(outbuf, inbuf: bytes, text: bytearray, initial_r: int) -> int:
    """Decode the TLG5 LZSS variant with a 4096-byte sliding window."""
    r = initial_r
    flags = 0
    o = 0
    i = 0
    out_len = len(outbuf)
    inbuf_size = len(inbuf)

    while i < inbuf_size:
        flags >>= 1
        if (flags & 256) == 0:
            flags = inbuf[i] | 0xFF00
            i += 1

        if flags & 1:
            if i + 1 >= inbuf_size:
                raise TLGError("Incomplete LZSS match")
            mpos = inbuf[i] | ((inbuf[i + 1] & 0xF) << 8)
            mlen = (inbuf[i + 1] & 0xF0) >> 4
            i += 2
            mlen += 3
            if mlen == 18:
                if i >= inbuf_size:
                    raise TLGError("Missing LZSS match length")
                mlen += inbuf[i]
                i += 1

            if mlen > out_len - o:
                raise TLGError("LZSS match exceeds output length")
            for _ in range(mlen):
                val = text[mpos & 0xFFF]
                outbuf[o] = val
                text[r] = val
                o += 1
                mpos += 1
                r = (r + 1) & 0xFFF
        else:
            if i >= inbuf_size or o >= out_len:
                raise TLGError("Invalid LZSS literal")
            c = inbuf[i]
            i += 1
            outbuf[o] = c
            text[r] = c
            o += 1
            r = (r + 1) & 0xFFF

    if o != out_len:
        raise TLGError("Incomplete LZSS output")
    return r


def _decode_tlg5(data: bytes, offset: int, width: int, height: int, colors: int):
    try:
        p = offset
        if p + 4 > len(data):
            return None
        blockheight = struct.unpack_from("<I", data, p)[0]
        p += 4

        if blockheight <= 0 or blockheight > height:
            blockheight = max(1, min(blockheight, height))

        blockcount = (height - 1) // blockheight + 1
        p += blockcount * 4  # Skip the block size table.

        stride = width * 4
        image = bytearray(height * stride)
        text = bytearray(4096)

        outbuf = [bytearray(blockheight * width) for _ in range(colors)]
        prevline = -1
        lzss_r = 0

        for y_blk in range(0, height, blockheight):
            y_lim = min(y_blk + blockheight, height)
            block_pixels = (y_lim - y_blk) * width
            for c in range(colors):
                if p + 5 > len(data):
                    return None
                mark = data[p]
                size = struct.unpack_from("<I", data, p + 1)[0]
                p += 5

                if p + size > len(data):
                    return None
                chunk = data[p:p + size]
                p += size

                if mark == 0:
                    lzss_r = _lzss_decompress_slide(memoryview(outbuf[c])[:block_pixels], chunk, text, lzss_r)
                else:
                    if size != block_pixels:
                        return None
                    outbuf[c][:size] = chunk

            pos = 0

            for y in range(y_blk, y_lim):
                cur = y * stride

                if prevline >= 0:
                    if colors == 3:
                        _compose_3_to_4(image, cur, prevline, outbuf, pos, width)
                    else:
                        _compose_4_to_4(image, cur, prevline, outbuf, pos, width)
                else:
                    if colors == 3:
                        pb = pg = pr = 0
                        for x in range(width):
                            b = outbuf[0][pos + x]
                            g = outbuf[1][pos + x]
                            r = outbuf[2][pos + x]
                            b = (b + g) & 0xFF
                            r = (r + g) & 0xFF
                            pb = (pb + b) & 0xFF
                            pg = (pg + g) & 0xFF
                            pr = (pr + r) & 0xFF
                            image[cur] = pb
                            image[cur + 1] = pg
                            image[cur + 2] = pr
                            image[cur + 3] = 0xFF
                            cur += 4
                    else:
                        pb = pg = pr = pa = 0
                        for x in range(width):
                            b = outbuf[0][pos + x]
                            g = outbuf[1][pos + x]
                            r = outbuf[2][pos + x]
                            a = outbuf[3][pos + x]
                            b = (b + g) & 0xFF
                            r = (r + g) & 0xFF
                            pb = (pb + b) & 0xFF
                            pg = (pg + g) & 0xFF
                            pr = (pr + r) & 0xFF
                            pa = (pa + a) & 0xFF
                            image[cur] = pb
                            image[cur + 1] = pg
                            image[cur + 2] = pr
                            image[cur + 3] = pa
                            cur += 4

                pos += width
                prevline = y * stride

        return image

    except Exception:
        return None


def _compose_3_to_4(outp, out_index, upper, buf, bufpos, width):
    pc0 = pc1 = pc2 = 0
    for x in range(width):
        c0 = buf[0][bufpos + x]
        c1 = buf[1][bufpos + x]
        c2 = buf[2][bufpos + x]
        c0 = (c0 + c1) & 0xFF
        c2 = (c2 + c1) & 0xFF
        outp[out_index] = (pc0 + c0 + outp[upper]) & 0xFF
        pc0 = (pc0 + c0) & 0xFF
        outp[out_index + 1] = (pc1 + c1 + outp[upper + 1]) & 0xFF
        pc1 = (pc1 + c1) & 0xFF
        outp[out_index + 2] = (pc2 + c2 + outp[upper + 2]) & 0xFF
        pc2 = (pc2 + c2) & 0xFF
        outp[out_index + 3] = 0xFF
        out_index += 4
        upper += 4


def _compose_4_to_4(outp, out_index, upper, buf, bufpos, width):
    pc0 = pc1 = pc2 = pc3 = 0
    for x in range(width):
        c0 = buf[0][bufpos + x]
        c1 = buf[1][bufpos + x]
        c2 = buf[2][bufpos + x]
        c3 = buf[3][bufpos + x]
        c0 = (c0 + c1) & 0xFF
        c2 = (c2 + c1) & 0xFF
        outp[out_index] = (pc0 + c0 + outp[upper]) & 0xFF
        pc0 = (pc0 + c0) & 0xFF
        outp[out_index + 1] = (pc1 + c1 + outp[upper + 1]) & 0xFF
        pc1 = (pc1 + c1) & 0xFF
        outp[out_index + 2] = (pc2 + c2 + outp[upper + 2]) & 0xFF
        pc2 = (pc2 + c2) & 0xFF
        outp[out_index + 3] = (pc3 + c3 + outp[upper + 3]) & 0xFF
        pc3 = (pc3 + c3) & 0xFF
        out_index += 4
        upper += 4


# ============================================================================
# TLG6
# ============================================================================


def _golomb_table():
    table = []
    for counts in _GOLOMB_COMPRESSED:
        row = []
        for bit_width, count in enumerate(counts):
            row.extend([bit_width] * count)
        table.append(row)
    return table


_GOLOMB = _golomb_table()


def _decode_golomb_values(pixelbuf, channel, pixel_count, bit_pool, bit_length):
    # A fresh, padded little-endian input window is used for each channel.
    shift = channel * 8
    mask = ~(0xFF << shift) if channel else 0
    read_word = struct.Struct("<I").unpack_from
    bit_pos = 1
    nonzero = bit_pool[0] & 1
    pixel = 0
    n = TLG6_GOLOMB_N_COUNT - 1
    a = 0

    while pixel < pixel_count:
        # The longest possible run is width * 8, so its gamma prefix fits
        # within the 25 or more bits in the current unaligned input window.
        window = read_word(bit_pool, bit_pos >> 3)[0] >> (bit_pos & 7)
        if not window:
            raise TLGError("Missing TLG6 run length")
        prefix = (window & -window).bit_length() - 1
        bit_pos += prefix + 1
        if prefix >= (pixel_count - pixel).bit_length() or bit_pos + prefix > bit_length:
            raise TLGError("Invalid TLG6 run length")
        count = 1 << prefix
        suffix = read_word(bit_pool, bit_pos >> 3)[0] >> (bit_pos & 7)
        count += suffix & (count - 1)
        bit_pos += prefix
        if count > pixel_count - pixel:
            raise TLGError("TLG6 run exceeds channel size")

        end = pixel + count
        if not nonzero:
            if mask:
                for i in range(pixel, end):
                    pixelbuf[i] &= mask
            else:
                pixelbuf[pixel:end] = [0] * count
        else:
            for i in range(pixel, end):
                k = _GOLOMB[n][a]
                byte_pos = bit_pos >> 3
                window = read_word(bit_pool, byte_pos)[0] >> (bit_pos & 7)
                if window:
                    quotient = (window & -window).bit_length() - 1
                    bit_pos += quotient + 1
                else:
                    # A long unary prefix is stored as one byte immediately
                    # after the four-byte window that starts at byte_pos.
                    bit_pos = (byte_pos + 5) * 8
                    if bit_pos > bit_length:
                        raise TLGError("Incomplete TLG6 Golomb escape")
                    quotient = bit_pool[byte_pos + 4]
                if bit_pos + k > bit_length:
                    raise TLGError("Incomplete TLG6 Golomb value")
                remainder = read_word(bit_pool, bit_pos >> 3)[0] >> (bit_pos & 7)
                value = (quotient << k) | (remainder & ((1 << k) - 1))
                if value > 254:
                    raise TLGError("TLG6 residual is out of range")
                magnitude = value >> 1
                signed = (magnitude + 1) if value & 1 else -(magnitude + 1)
                pixelbuf[i] = (pixelbuf[i] & mask) | ((signed & 0xFF) << shift)

                bit_pos += k
                a += magnitude
                n -= 1
                if n < 0:
                    a >>= 1
                    n = TLG6_GOLOMB_N_COUNT - 1
        pixel = end
        nonzero ^= 1


def _filter_med(p: int, u: int, up: int, v: int) -> int:
    """Apply the per-byte median predictor used by do_med."""
    out = 0
    for shift in (0, 8, 16, 24):
        pb = (p >> shift) & 0xFF
        ub = (u >> shift) & 0xFF
        upb = (up >> shift) & 0xFF
        vb = (v >> shift) & 0xFF

        a = pb if pb > ub else ub
        b = pb if pb < ub else ub
        vb = (vb + a) & 0xFF
        t = a if a < upb else upb
        vb = (vb + b) & 0xFF
        a2 = t if t > b else b
        vb = (vb - a2) & 0xFF
        out |= vb << shift
    return out


def _filter_avg(p: int, u: int, _up: int, v: int) -> int:
    """Apply the per-byte average predictor used by do_avg."""
    out = 0
    for shift in (0, 8, 16, 24):
        pb = (p >> shift) & 0xFF
        ub = (u >> shift) & 0xFF
        vb = (v >> shift) & 0xFF
        vb = (vb + ((pb + ub + 1) >> 1)) & 0xFF
        out |= vb << shift
    return out


# Inverse color-correlation filters from TVPTLG6DecodeLineGeneric_c.
# Each row gives the coefficients for B, G, and R, in native channel order.
_TLG6_COLOR_FILTERS = (
    ((1, 0, 0), (0, 1, 0), (0, 0, 1)),
    ((1, 1, 0), (0, 1, 0), (0, 1, 1)),
    ((1, 0, 0), (1, 1, 0), (1, 1, 1)),
    ((1, 1, 1), (0, 1, 1), (0, 0, 1)),
    ((1, 0, 1), (1, 1, 1), (1, 1, 2)),
    ((1, 0, 1), (1, 1, 1), (0, 0, 1)),
    ((1, 1, 0), (0, 1, 0), (0, 0, 1)),
    ((1, 0, 0), (1, 1, 0), (0, 0, 1)),
    ((1, 0, 0), (0, 1, 0), (0, 1, 1)),
    ((2, 1, 1), (1, 1, 1), (1, 0, 1)),
    ((1, 0, 1), (0, 1, 1), (0, 0, 1)),
    ((1, 0, 0), (1, 1, 0), (1, 0, 1)),
    ((1, 0, 0), (1, 1, 1), (1, 0, 1)),
    ((1, 1, 0), (1, 2, 1), (1, 1, 1)),
    ((1, 1, 1), (0, 1, 1), (1, 1, 2)),
    ((1, 0, 0), (2, 1, 0), (2, 0, 1)),
)


def _decode_line_generic(prevline, prevline_index, curline, curline_index,
                         width, start_block, block_limit,
                         filtertypes, ft_index, skipblockbytes,
                         inbuf, inbuf_index,
                         initialp, oddskip, dir_bit):
    if start_block != 0:
        prevline_index += start_block * TLG6_W_BLOCK_SIZE
        curline_index += start_block * TLG6_W_BLOCK_SIZE
        p = curline[curline_index - 1]
        up = prevline[prevline_index - 1]
    else:
        p = initialp
        up = initialp

    inbuf_index += skipblockbytes * start_block
    step = 1 if (dir_bit & 1) != 0 else -1

    for i in range(start_block, block_limit):
        w = width - i * TLG6_W_BLOCK_SIZE
        if w > TLG6_W_BLOCK_SIZE:
            w = TLG6_W_BLOCK_SIZE

        if step == -1:
            inbuf_index += w - 1
        if (i & 1) != 0:
            inbuf_index += oddskip * w

        ft = filtertypes[ft_index + i]
        predict = _filter_avg if ft & 1 else _filter_med
        (bb, bg, br), (gb, gg, gr), (rb, rg, rr) = _TLG6_COLOR_FILTERS[ft >> 1]

        for _ in range(w):
            u = prevline[prevline_index]
            v = inbuf[inbuf_index]
            if ft >= 2:
                b, g, r = v & 255, (v >> 8) & 255, (v >> 16) & 255
                v = ((v & 0xFF000000) | ((bb * b + bg * g + br * r) & 255)
                     | (((gb * b + gg * g + gr * r) & 255) << 8)
                     | (((rb * b + rg * g + rr * r) & 255) << 16))
            p = predict(p, u, up, v)
            up = u
            curline[curline_index] = p
            curline_index += 1
            prevline_index += 1
            inbuf_index += step

        if step == 1:
            inbuf_index += skipblockbytes - w
        else:
            inbuf_index += skipblockbytes + 1
        if (i & 1) != 0:
            inbuf_index -= oddskip * w


def _decode_tlg6(data: bytes, offset: int, width: int, height: int, colors: int):
    try:
        p = offset
        if p + 8 > len(data):
            return None
        max_bit_length = struct.unpack_from("<I", data, p)[0]
        p += 4

        x_block_count = (width - 1) // TLG6_W_BLOCK_SIZE + 1
        y_block_count = (height - 1) // TLG6_H_BLOCK_SIZE + 1
        main_count = width // TLG6_W_BLOCK_SIZE
        fraction = width - main_count * TLG6_W_BLOCK_SIZE

        inbuf_size = struct.unpack_from("<I", data, p)[0]
        p += 4
        # At least a length field and one payload byte per channel and group.
        if not max_bit_length or p + inbuf_size + 5 * colors * y_block_count > len(data):
            return None
        inbuf = data[p:p + inbuf_size]
        p += inbuf_size
        filter_types = bytearray(x_block_count * y_block_count)

        # Initialize the LZSS dictionary.
        text = bytearray(4096)
        tp = 0
        i_val = 0
        while i_val < 32 * 0x01010101 and tp + 8 <= 4096:
            j_val = 0
            while j_val < 16 * 0x01010101 and tp + 8 <= 4096:
                text[tp] = i_val & 0xFF
                text[tp + 1] = (i_val >> 8) & 0xFF
                text[tp + 2] = (i_val >> 16) & 0xFF
                text[tp + 3] = (i_val >> 24) & 0xFF
                text[tp + 4] = j_val & 0xFF
                text[tp + 5] = (j_val >> 8) & 0xFF
                text[tp + 6] = (j_val >> 16) & 0xFF
                text[tp + 7] = (j_val >> 24) & 0xFF
                tp += 8
                j_val += 0x01010101
            i_val += 0x01010101

        _lzss_decompress_slide(filter_types, inbuf, text, 0)
        if any(ft >= 32 for ft in filter_types):
            return None

        # The prediction only needs the line above the current one.
        initial_pixel = 0xFF000000 if colors == 3 else 0
        prevline = [initial_pixel] * width
        curline = [0] * width
        pixelbuf = [0] * (width * TLG6_H_BLOCK_SIZE)
        pack_line = struct.Struct(f"<{width}I").pack
        pixels = bytearray()

        for y in range(0, height, TLG6_H_BLOCK_SIZE):
            ylim = min(y + TLG6_H_BLOCK_SIZE, height)
            pixel_count = (ylim - y) * width

            for c in range(colors):
                if p + 4 > len(data):
                    return None
                bit_length = struct.unpack_from("<I", data, p)[0]
                p += 4
                method = (bit_length >> 30) & 3
                bit_length &= 0x3FFFFFFF

                byte_length = (bit_length + 7) // 8
                if method != 0 or not 0 < bit_length <= max_bit_length or p + byte_length > len(data):
                    return None

                bit_pool = data[p:p + byte_length] + b"\0" * 4
                p += byte_length
                _decode_golomb_values(pixelbuf, c, pixel_count, bit_pool, bit_length)

            ft = (y // TLG6_H_BLOCK_SIZE) * x_block_count
            skipbytes = (ylim - y) * TLG6_W_BLOCK_SIZE

            for yy in range(y, ylim):
                dir_bit = (yy & 1) ^ 1
                oddskip = (ylim - yy - 1) - (yy - y)

                if main_count != 0:
                    start = min(width, TLG6_W_BLOCK_SIZE) * (yy - y)
                    _decode_line_generic(
                        prevline, 0,
                        curline, 0,
                        width, 0, main_count,
                        filter_types, ft, skipbytes,
                        pixelbuf, start,
                        initial_pixel, oddskip, dir_bit)

                if main_count != x_block_count:
                    ww = fraction
                    if ww > TLG6_W_BLOCK_SIZE:
                        ww = TLG6_W_BLOCK_SIZE
                    start = ww * (yy - y)
                    _decode_line_generic(
                        prevline, 0,
                        curline, 0,
                        width, main_count, x_block_count,
                        filter_types, ft, skipbytes,
                        pixelbuf, start,
                        initial_pixel, oddskip, dir_bit)

                pixels.extend(pack_line(*curline))
                curline, prevline = prevline, curline

        return pixels

    except (IndexError, struct.error, TLGError):
        return None
