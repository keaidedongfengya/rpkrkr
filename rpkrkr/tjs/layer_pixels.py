"""CPU pixel planes for TJS Layer operations, with a portable PNG representation."""

import math
import re
import struct
import sys
import zlib
from array import array
from collections import OrderedDict
from functools import lru_cache, partial
from itertools import accumulate, groupby
from weakref import WeakSet

from ..plugin_cache import plugin_cache_allowed
from ..utils.png import decode_png, decode_png_indices
from . import layer_pixels_native
from .interp import TjsRuntimeError

try:
    from ctypes import addressof, c_ubyte, memmove, string_at
except ImportError:
    # Ren'Py Web still uses the portable pixel planes but exposes no host address.
    c_ubyte = None

_VISIBLE_ALPHA_RUN = re.compile(rb"[^\x00]+")
_PARTIAL_ALPHA_RUN = re.compile(rb"([\x01-\xfe])\1*")
_BLUR_ALPHA_RUN = re.compile(rb"\x00+|([\x01-\xfe])\1*")
_ALPHA_SPANS = re.compile(rb"\x00+|\xff+|[^\x00\xff]+")
_TRANSPARENT_ALPHA_RUN = re.compile(rb"\x00+")
_EMPTY_RGBA_RUN = re.compile(rb"\x00{8,}")
_UNPACK_RGBA = struct.Struct("4B").unpack_from
_BMP_DITHER = ((0, 12, 2, 14), (8, 4, 10, 6), (3, 15, 1, 13), (11, 7, 9, 5))


def clear_rgb_key(target, key):
    if layer_pixels_native.color_key(target, key):
        return
    color = key.to_bytes(3, "big")
    for offset in range(0, len(target), 4):
        if target[offset:offset + 3] == color:
            target[offset + 3] = 0


def rgba_differences(target, reference, width, height, *, bounds=False, same=None, changed=None):
    handled, result = layer_pixels_native.diff_rgba(target, reference, width, height, bounds, same, changed)
    if handled:
        return result
    left, top, right, bottom = width, None, 0, 0
    count = 0
    words = zip(memoryview(target).cast("I"), memoryview(reference).cast("I"))
    for index, (value, old) in enumerate(words):
        alpha = index * 4 + 3
        differs = value != old and bool(target[alpha] or reference[alpha])
        count += differs
        if bounds and differs:
            y, x = divmod(index, width)
            left, right = min(left, x), max(right, x + 1)
            if top is None:
                top = y
            bottom = y + 1
        color = changed if differs else same
        if color is not None:
            start = alpha - 3
            target[start:start + 4] = color
    if bounds:
        return None if top is None else (left, top, right - left, bottom - top)
    return count


def rgba(color):
    return tuple((color >> shift) & 255 for shift in (16, 8, 0, 24))


_ALPHA_SCALE = tuple(bytes((value * alpha + 127) // 255 for value in range(256))
                     for alpha in range(256))
_SATURATE_BYTE = bytes(range(256)) + b"\xff" * 255
_PACKED_RGBA_BYTES = 32 * 1024


def apply_alpha_mask(target, target_stride, target_offset, mask, mask_stride, mask_offset,
                     width, height, step, operation):
    """Apply a validated, non-overlapping mask rectangle to a packed RGBA plane."""
    if layer_pixels_native.mask(target, target_stride, target_offset, mask, mask_stride, mask_offset,
                               width, height, step, operation):
        return
    mask_row = (width - 1) * step + 1
    for row in range(height):
        src = mask_offset + row * mask_stride
        dst = target_offset + row * target_stride
        limits = mask[src:src + mask_row:step]
        if operation == 0:
            target[dst + 3:dst + 4 * width:4] = limits
        elif operation == 1:
            alphas = target[dst + 3:dst + 4 * width:4]
            target[dst + 3:dst + 4 * width:4] = bytes(
                _ALPHA_SCALE[mask_alpha][alpha] for mask_alpha, alpha in zip(limits, alphas))
        else:
            for alpha in limits:
                if alpha != 255:
                    target[dst:dst + 4] = target[dst:dst + 4].translate(_ALPHA_SCALE[alpha])
                dst += 4


def gamma_tables(channels):
    tables = []
    for gamma, low, high in channels:
        try:
            gamma = struct.unpack("<f", struct.pack("<f", gamma))[0]
        except OverflowError:
            gamma = math.copysign(math.inf, gamma)
        inverse = 1.0 / gamma if gamma else math.copysign(math.inf, gamma)
        amplitude = high - low
        table = bytearray(256)
        for i in range(256):
            # Match TVPInitGammaAdjustTempData_c, including IEEE division by zero.
            log_rate = math.log(i / 255.0) if i else -math.inf
            try:
                value = math.exp(log_rate * inverse) * amplitude + 0.5 + low
            except OverflowError:
                continue
            # The original x86 conversion yields INT_MIN for invalid values.
            if 0 <= value < 2**31:
                table[i] = min(255, int(value))
        tables.append(bytes(table))
    return tables


def box_blur_radii(width, height, radius_x, radius_y):
    x, y = abs(radius_x), abs(radius_y)
    return min(x, width - 1), min(y, height - 1), (2 * x + 1) * (2 * y + 1) < 256


@lru_cache(maxsize=32)
def _rgba_lane_masks(pixels):
    return tuple(int.from_bytes(pattern * pixels, "little")
                 for pattern in (b"\xff\0\xff\0", b"\x01\0\x01\0", b"\xff\xff\xff\0"))


def _saturate_lanes(value, lanes, units):
    carry = (value >> 8) & units
    return (value | ((carry << 8) - carry)) & lanes


def _extreme_lanes(a, b, guards, units, lighten):
    # The guard bit prevents borrows from crossing color channels.
    ge = (((a | guards) - b) >> 8) & units
    return (b if lighten else a) ^ ((a ^ b) & ((ge << 8) - ge))


def _lerp_opaque_layer_row(source, dest, alpha):
    """Interpolate RGBA by the already scaled, fixed-point layer alpha."""
    lanes, units, _ = _rgba_lane_masks(len(alpha))
    above = int.from_bytes(source, "little")
    below = int.from_bytes(dest, "little")
    src0, src1 = above & lanes, (above >> 8) & lanes
    dst0, dst1 = below & lanes, (below >> 8) & lanes
    if alpha.count(alpha[0]) == len(alpha):
        factor = alpha[0]
        low = src0 * factor + dst0 * (256 - factor)
        high = src1 * factor + dst1 * (256 - factor)
    else:
        packed = bytearray(len(source))
        packed[::4] = alpha
        factors = int.from_bytes(packed, "little") * 0x00010001
        diff0, diff1 = src0 ^ dst0, src1 ^ dst1
        # The extra destination term makes the divisor 256. Each bit
        # contributes either a source or a destination byte to each lane.
        low, high = dst0, dst1
        for bit in range(8):
            flags = factors & units
            mask = (flags << 8) - flags
            low += (dst0 ^ (diff0 & mask)) << bit
            high += (dst1 ^ (diff1 & mask)) << bit
            factors >>= 1
    return (((low >> 8) & lanes) | (high & (lanes << 8))).to_bytes(len(source), "little")


def _operate_rgb_row(source, dest, operation, opacity):
    """Apply a Layer RGB blit while preserving destination alpha."""
    lanes, units, rgb = _rgba_lane_masks(len(source) // 4)
    above = int.from_bytes(source, "little")
    below = int.from_bytes(dest, "little")
    src0, src1 = above & lanes, (above >> 8) & lanes
    dst0, dst1 = below & lanes, (below >> 8) & lanes
    if operation in (3, 4):
        low, high = src0 + dst0, src1 + dst1
        clamped_low = _saturate_lanes(low, lanes, units)
        clamped_high = _saturate_lanes(high, lanes, units)
        if operation == 4:
            low, high = low - clamped_low, high - clamped_high
        else:
            low, high = clamped_low, clamped_high
    else:
        guards = units << 8
        low = _extreme_lanes(src0, dst0, guards, units, operation == 10)
        high = _extreme_lanes(src1, dst1, guards, units, operation == 10)
    if opacity != 255:
        # These blits interpolate the blended RGB, with a different rounding
        # rule from the child-layer compositor.
        rounding = units * 128
        low = low * opacity + dst0 * (255 - opacity) + rounding
        high = high * opacity + dst1 * (255 - opacity) + rounding
        # Fold each 16-bit lane to compute the rounded division by 255.
        low = ((low + ((low >> 8) & lanes)) >> 8) & lanes
        high = ((high + ((high >> 8) & lanes)) >> 8) & lanes
    return ((below & ~rgb) | ((low | (high << 8)) & rgb)).to_bytes(len(source), "little")


@lru_cache(maxsize=32)
def _additive_span_masks(pixels):
    return (
        int.from_bytes(b"\x01\0" * (4 * pixels), "little"),
        int.from_bytes(b"\xff\0" * (4 * pixels), "little"),
        int.from_bytes(b"\x80\0" * (4 * pixels), "little"),
        int.from_bytes(b"\0\0\0\0\0\0\xff\0" * pixels, "little"),
    )


def _blend_additive_span(source, dest, keep_alpha):
    """Batch full-opacity additive-alpha compositing with 16 bits per channel."""
    size = len(source)
    units, low_bytes, product, alpha_mask = _additive_span_masks(size // 4)
    expanded = bytearray(2 * size)
    expanded[::8] = source[3::4]
    # Replicate each pixel's inverse coverage across its four channel lanes.
    factors = (int.from_bytes(expanded, "little") * 0x0001000100010001) ^ low_bytes
    expanded[::2] = dest
    under = int.from_bytes(expanded, "little")
    for bit in range(8):
        selected = factors & units
        if selected:
            product += (under & ((selected << 8) - selected)) << bit
        factors >>= 1
    # Product starts at 128. This fold computes (v + 127) // 255 in every lane.
    remaining = ((product + ((product >> 8) & low_bytes)) >> 8) & low_bytes
    expanded[::2] = source
    combined = int.from_bytes(expanded, "little") + remaining
    carry = (combined >> 8) & units
    result = (combined | ((carry << 8) - carry)) & low_bytes
    if keep_alpha:
        result = (result & ~alpha_mask) | (under & alpha_mask)
    return result.to_bytes(2 * size, "little")[::2]


@lru_cache(maxsize=254)
def _straight_alpha_table(alpha):
    return bytes(min(255, (value * 255 + alpha // 2) // alpha) for value in range(256))


def straight_alpha_rgba(source, width, height):
    """Convert partial alpha for a renderer that multiplies RGB during blits."""
    alpha = source[3::4]
    if alpha.count(0) + alpha.count(255) == len(alpha):
        return bytes(source)
    data = bytearray(source)
    if len(data) == width * height * 4 and layer_pixels_native.straight_alpha_for_blit(data, width, height):
        return bytes(data)
    for run in _PARTIAL_ALPHA_RUN.finditer(alpha):
        start, end = run.start() * 4, run.end() * 4
        if data.count(0, start, end) == (end - start) * 3 // 4:
            continue  # Black stays black at any coverage.
        data[start:end] = data[start:end].translate(_straight_alpha_table(alpha[run.start()]))
    data[3::4] = alpha
    return bytes(data)


@lru_cache(maxsize=510)
def _blur_alpha_table(alpha, restore):
    if not alpha:
        return bytes(256)
    if restore:
        return bytes(min(255, value * 255 // alpha) for value in range(256))
    weight = alpha + (alpha >> 7)
    return bytes(value * weight >> 8 for value in range(256))


def _weight_blur_row(pixels, restore):
    alpha = pixels[3::4]
    if alpha.count(255) == len(alpha):
        return pixels
    result = bytearray(pixels)
    for run in _BLUR_ALPHA_RUN.finditer(alpha):
        left, right = run.start() * 4, run.end() * 4
        table = _blur_alpha_table(alpha[run.start()], restore)
        result[left:right] = pixels[left:right].translate(table)
    result[3::4] = alpha
    return result


def _horizontal_box_sum(row, size, pixel_bits):
    # Doubling a block builds sums of 2, 4, 8, ... adjacent samples. Use
    # the set bits of the window size to tile a window with those blocks.
    total = offset = 0
    step = pixel_bits
    while size:
        if size & 1:
            total += row << offset
            offset += step
        size >>= 1
        if size:
            row += row << step
            step *= 2
    return total


@lru_cache(maxsize=64)
def _additive_source_colors(red, green, blue):
    return tuple((scale[red], scale[green], scale[blue]) for scale in _ALPHA_SCALE)


def _bicubic(distance, sharpness):
    if distance <= 1:
        return ((sharpness + 2) * distance - (sharpness + 3)) * distance ** 2 + 1
    if distance < 2:
        return sharpness * (distance - 1) * (distance - 2) ** 2
    return 0.0


def _sinc(distance):
    if abs(distance) < 1.1920928955078125e-7:
        return 1.0
    angle = math.pi * distance
    return math.sin(angle) / angle


def _lanczos(distance, radius):
    return _sinc(distance) * _sinc(distance / radius) if distance < radius else 0.0


def _spline16(x):
    if x <= 1:
        return x ** 3 - 9 * x ** 2 / 5 - x / 5 + 1
    if x <= 2:
        return -x ** 3 / 3 + 9 * x ** 2 / 5 - 46 * x / 15 + 8 / 5
    return 0.0


def _spline36(x):
    if x <= 1:
        return 13 * x ** 3 / 11 - (453 * x ** 2 + 3 * x) / 209 + 1
    if x <= 2:
        return -6 * x ** 3 / 11 + (612 * x ** 2 - 1038 * x + 540) / 209
    if x <= 3:
        return x ** 3 / 11 + (-159 * x ** 2 + 434 * x - 384) / 209
    return 0.0


def _blackman_sinc(x):
    angle = math.pi * x / 4
    return (0.42 + 0.5 * math.cos(angle) + 0.08 * math.cos(2 * angle)) * _sinc(x)


_STRETCH_KERNELS = {
    2: (1, lambda x: max(0.0, 1.0 - x)),
    4: (1, lambda x: max(0.0, 1.0 - x)),
    6: (2, partial(_lanczos, radius=2)),
    8: (3, partial(_lanczos, radius=3)),
    10: (2, _spline16),
    12: (3, _spline36),
    16: (2, lambda x: math.exp(-2 * x * x)),
    18: (4, _blackman_sinc),
}


def _kernel_axis(point, start, length, output, limit, radius, kernel):
    center = start + (point + 0.5) * length / output
    scale = max(1.0, length / output)
    window = radius * scale
    weights = {}
    for index in range(math.floor(center - window), math.floor(center + window)):
        weight = kernel(abs(index + 0.5 - center) / scale)
        pixel = max(0, start, min(index, start + length - 1, limit - 1))
        weights[pixel] = weights.get(pixel, 0) + weight
    total = sum(weights.values())
    return tuple((index, weight / total) for index, weight in weights.items()) if total > 0 else ()


def _area_axis(point, start, length, output):
    left = point * length
    right = left + length
    return [(start + index, min(right, (index + 1) * output) - max(left, index * output))
            for index in range(left // output, (right + output - 1) // output)]


def _weighted_pixel(samples, divisor=1):
    channels = [0] * 4
    for color, weight in samples:
        for channel, component in enumerate(color):
            channels[channel] += component * weight
    return tuple(max(0, min(255, int(component / divisor))) for component in channels)


def _linear_rgba(raw, upper, lower, tap, top_weight, bottom_weight):
    left, right, left_weight, right_weight = tap
    ar, ag, ab, aa = _UNPACK_RGBA(raw, upper + left)
    br, bg, bb, ba = _UNPACK_RGBA(raw, upper + right)
    cr, cg, cb, ca = _UNPACK_RGBA(raw, lower + left)
    dr, dg, db, da = _UNPACK_RGBA(raw, lower + right)
    wa, wb = left_weight * top_weight, right_weight * top_weight
    wc, wd = left_weight * bottom_weight, right_weight * bottom_weight
    # Keep sum's float rounding and the original order before truncating.
    return (int(sum((ar * wa, br * wb, cr * wc, dr * wd))),
            int(sum((ag * wa, bg * wb, cg * wc, dg * wd))),
            int(sum((ab * wa, bb * wb, cb * wc, db * wd))),
            int(sum((aa * wa, ba * wb, ca * wc, da * wd))))


class RuntimePixelCache:
    """Bounded memoization of deterministic pixel operations by exact input."""

    def __init__(self, *, byte_limit, entry_limit, item_limit=64 * 1024):
        self.byte_limit = byte_limit
        self.entry_limit = entry_limit
        self.item_limit = item_limit
        self._entries = OrderedDict()
        self.preparation = None
        self.clear()

    def clear(self):
        self._entries.clear()
        self.retained_bytes = self.hits = self.misses = self.evictions = 0
        if self.preparation is not None:
            self.preparation.clear_pixels()

    def snapshot(self):
        return {"entries": len(self._entries), "retained_bytes": self.retained_bytes,
                "hits": self.hits, "misses": self.misses, "evictions": self.evictions}

    def mask(self, operation, alpha, options, output_size):
        width, height = options[:2]
        if (type(alpha) not in (bytes, bytearray) or any(type(value) is not int for value in options)
                or min(width, height) < 1 or len(alpha) != width * height
                or not self.entry_limit):
            return operation(alpha, *options)

        key = self._key(operation, alpha, options, output_size, self.item_limit)
        if key is None:
            return operation(alpha, *options)
        cached = self._lookup(key)
        if cached is not None:
            try:
                return bytearray(cached)
            except MemoryError:
                self.clear()
                return operation(alpha, *options)
        result = operation(key[2], *options)
        self._store(key, result, output_size)
        return result

    def _key(self, operation, data, options, output_size, item_limit):
        # Cache neither a transient source copy nor an unbounded entry.
        cost = len(data) + output_size + 256
        if not plugin_cache_allowed() or not self.entry_limit or cost > min(self.byte_limit, item_limit):
            return None
        try:
            return operation, options, bytes(data)
        except MemoryError:
            self.clear()
            return None

    def _lookup(self, key):
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
            self.hits += 1
            return entry[0]
        if self.preparation is not None:
            try:
                result = self.preparation.take_pixel(key)
            except Exception:
                result = None
            if result is not None:
                self._store(key, result, len(result), count_miss=False)
                self.hits += 1
                return result
        return None

    def has_result(self, key):
        return key in self._entries

    def _store(self, key, result, output_size, *, count_miss=True):
        self.misses += count_miss
        cost = len(key[2]) + max(len(result), output_size) + 256
        if cost > self.byte_limit:
            return
        try:
            result = bytes(result)
            while self._entries and (len(self._entries) >= self.entry_limit
                                     or self.retained_bytes + cost > self.byte_limit):
                _, (_, removed) = self._entries.popitem(last=False)
                self.retained_bytes -= removed
                self.evictions += 1
            self._entries[key] = (result, cost)
            self.retained_bytes += cost
            if self.preparation is not None:
                try:
                    self.preparation.observe_pixels(key, len(result))
                except Exception:
                    pass
        except MemoryError:
            self.clear()

    def box_blur_key(self, data, width, height, radius_x, radius_y, alpha_weighted):
        # Check the shared per-item limit before copying or hashing a full image.
        return self._key(LayerPixels.box_blur, data,
                         (width, height, radius_x, radius_y, alpha_weighted),
                         len(data), self.item_limit)


def blur_alpha_mask(alpha, width, height, radius, *, cache=None):
    """Apply the unweighted Layer box filter to a flat coverage plane."""
    if not radius:
        return alpha
    if type(alpha) in (bytes, bytearray) and len(alpha) == width * height <= 4096:
        return bytearray(_cached_alpha_box_blur(bytes(alpha), width, height, radius))
    if cache is not None and type(radius) is int and radius > 0:
        return cache.mask(_alpha_box_blur, alpha, (width, height, radius), width * height)
    return _alpha_box_blur(alpha, width, height, radius)


@lru_cache(maxsize=256)
def _cached_alpha_box_blur(alpha, width, height, radius):
    return bytes(_alpha_box_blur(alpha, width, height, radius))


def _alpha_box_blur(alpha, width, height, radius):
    native = layer_pixels_native.alpha_box_u8(alpha, width, height, radius)
    if native is not None:
        return native
    columns = [(max(0, x - radius), min(width, x + radius + 1)) for x in range(width)]
    rows = [(max(0, y - radius), min(height, y + radius + 1)) for y in range(height)]
    horizontal = []
    for offset in range(0, width * height, width):
        summed = (0, *accumulate(alpha[offset:offset + width]))
        horizontal.append(array("I", (summed[end] - summed[start] for start, end in columns)))
    result = bytearray(width * height)
    vertical = zip(*horizontal) if height <= 4096 else ((row[x] for row in horizontal) for x in range(width))
    for x, ((left, right), column) in enumerate(zip(columns, vertical)):
        summed = (0, *accumulate(column))
        span = right - left
        for y, (top, bottom) in enumerate(rows):
            count = span * (bottom - top)
            result[y * width + x] = (summed[bottom] - summed[top] + count // 2) // count
    return result


def blur_bitmap_glyph(alpha, width, height, radius, level, maximum, *, cache=None):
    """Apply the weighted shadow used by KRKRZ's bitmap glyph renderer."""
    if cache is not None and type(radius) is int and 0 < radius < 128:
        output_size = (width + 2 * radius) * (height + 2 * radius)
        return cache.mask(_blur_bitmap_glyph, alpha, (width, height, radius, level, maximum), output_size)
    return _blur_bitmap_glyph(alpha, width, height, radius, level, maximum)


def _blur_bitmap_glyph(alpha, width, height, radius, level, maximum):
    if not radius:
        if level == 255:
            return alpha
        # With zero radius, the Windows renderer scales padded rows using unsigned SSE2 lanes.
        high, low = (level >> 6) & 0xffff, (level << 10) & 0xffff
        lookup = bytes(min(maximum, min(0xffff, ((value * high) & 0xffff) + (value * low >> 16)) >> 2)
                       for value in range(256))
        return alpha.translate(lookup)

    out_width, out_height = width + radius * 2, height + radius * 2
    result = bytearray(out_width * out_height)
    # At radius 128 the central 65×65 taps alone have total weight above 2^18.
    # The native fixed-point normalization is then zero at this and larger radii.
    if radius >= 128:
        return result
    if layer_pixels_native.glyph_shadow(result, alpha, width, height, radius, level, maximum):
        return result

    taps = []
    for y in range(-radius, radius + 1):
        for x in range(-radius, radius + 1):
            major, minor = max(abs(x), abs(y)), min(abs(x), abs(y))
            scaled_minor = minor + (minor >> 1)
            distance = major - (major >> 5) - (major >> 7) + (scaled_minor >> 2) + (scaled_minor >> 6)
            if distance <= radius:
                taps.append((x + radius, y + radius, radius + 1 - distance))
    normalization = (1 << 18) // sum(weight for _, _, weight in taps)
    tables = {}
    peak = max(alpha, default=0)
    add = (lambda a, b: a + b) if level <= 255 else (lambda a, b: min(maximum, a + b))
    for x, y, weight in taps:
        factor = weight * normalization * level >> 8
        if factor >= 0 and peak * factor < 1 << 18:
            continue
        lookup = tables.get(factor)
        if lookup is None:
            contributions = (min(maximum, value * factor >> 18) for value in range(256))
            lookup = tuple(contributions) if factor < 0 else bytes(contributions)
            tables[factor] = lookup
        for sy in range(height):
            start = (y + sy) * out_width + x
            row = result[start:start + width]
            values = alpha[sy * width:(sy + 1) * width]
            if factor < 0:
                result[start:start + width] = bytes(min(maximum, a + lookup[b]) & 255 for a, b in zip(row, values))
            else:
                result[start:start + width] = bytes(map(add, row, values.translate(lookup)))
    return result


@lru_cache(maxsize=2)
def _glyph_color_weights(levels):
    """Build the KRKRZ opacity table with its single-precision rounding."""
    float32 = struct.Struct("<f")

    def round_float(value):
        return float32.unpack(float32.pack(value))[0]

    dest = tuple(round_float(value / 255) for value in range(1, 256))
    table = []
    for value in range(levels):
        src = round_float(value / (levels - 1))
        row = bytearray((255,))
        for alpha in dest:
            ratio = round_float(src / alpha)
            combined = round_float(1.0 - src + ratio)
            row.append(int(round_float(round_float(ratio / combined) * 255)))
        table.append(bytes(row))
    return tuple(table)


@lru_cache(maxsize=2)
def _glyph_weight_bytes(levels):
    return b"".join(_glyph_color_weights(levels))


def _over(src, dst):
    source_weight = src[3] * 255
    dest_weight = dst[3] * (255 - src[3])
    alpha = source_weight + dest_weight
    if not alpha:
        return (0, 0, 0, 0)
    if not dest_weight:
        return tuple(src)
    if not source_weight:
        return tuple(dst)
    rounding = alpha // 2
    return ((src[0] * source_weight + dst[0] * dest_weight + rounding) // alpha,
            (src[1] * source_weight + dst[1] * dest_weight + rounding) // alpha,
            (src[2] * source_weight + dst[2] * dest_weight + rounding) // alpha,
            (alpha + 127) // 255)


BLEND_MODES = {
    "omOpaque": 1, "omAlpha": 2, "omAdditive": 3, "omSubtractive": 4,
    "omMultiplicative": 5, "omDodge": 8, "omDarken": 9, "omLighten": 10,
    "omScreen": 11, "omAddAlpha": 12, "omPsNormal": 13, "omPsAdditive": 14,
    "omPsSubtractive": 15, "omPsMultiplicative": 16, "omPsScreen": 17,
    "omPsOverlay": 18, "omPsHardLight": 19, "omPsSoftLight": 20,
    "omPsColorDodge": 21, "omPsColorDodge5": 22, "omPsColorBurn": 23,
    "omPsLighten": 24, "omPsDarken": 25, "omPsDifference": 26,
    "omPsDifference5": 27, "omPsExclusion": 28,
}


def _overlay(source, dest):
    product = (dest * (source | 1)) >> 7
    return product if dest < 128 else 2 * ((source & 254) + dest) - 255 - product


def _hard_light(source, dest):
    product = ((dest | 1) * source) >> 7
    return product if source < 128 else 2 * (source + (dest & 254)) - 255 - product


def _dodge(source, dest):
    return 255 if 255 - source <= dest else dest * 255 // (255 - source)


_RGB_BLEND = {
    3: lambda s, d: min(255, s + d),
    4: lambda s, d: max(0, s + d - 255),
    5: lambda s, d: (s * d + 127) // 255,
    8: lambda s, d: min(255, (d << 8) // (256 - s)),
    9: min,
    10: max,
    11: lambda s, d: 255 - ((255 - s) * (255 - d) + 127) // 255,
}
_PS_BLEND = {
    13: lambda s, d: s,
    14: _RGB_BLEND[3],
    15: _RGB_BLEND[4],
    16: lambda s, d: (s * d) >> 8,
    17: lambda s, d: s + d - ((s * d) >> 8),
    18: _overlay,
    19: _hard_light,
    20: lambda s, d: int((d / 255.0) ** (128.0 / s if s >= 128 else 2 * (1 - s / 255.0)) * 255),
    21: _dodge,
    22: _dodge,
    23: lambda s, d: 0 if s <= 255 - d else 255 - (255 - d) * 255 // s,
    24: max,
    25: min,
    26: lambda s, d: abs(d - s),
    27: lambda s, d: abs(d - s),
    28: lambda s, d: s + d - ((s * d) >> 7),
}


def _premultiplied_over(src, dst, opacity, face, hold_alpha, source_additive):
    sa = (src[3] * opacity + 127) // 255
    da = 255 if face == 1 else dst[3]
    add_dest = face in (1, 4)
    if add_dest and 0 <= opacity <= 255:
        source = _ALPHA_SCALE[opacity if source_additive else sa]
        dest = _ALPHA_SCALE[255 - sa]
        return (_SATURATE_BYTE[source[src[0]] + dest[dst[0]]],
                _SATURATE_BYTE[source[src[1]] + dest[dst[1]]],
                _SATURATE_BYTE[source[src[2]] + dest[dst[2]]],
                dst[3] if hold_alpha or face == 1 else sa + dest[da])
    alpha = sa + (da * (255 - sa) + 127) // 255
    if source_additive and opacity == 255 and not (add_dest or da):
        if not sa:
            return (0, 0, 0, 0)
        rounding = sa // 2
        return (min(255, (src[0] * 255 + rounding) // sa),
                min(255, (src[1] * 255 + rounding) // sa),
                min(255, (src[2] * 255 + rounding) // sa),
                0 if hold_alpha else sa)
    channels = []
    for s, d in zip(src[:3], dst[:3]):
        contribution = (s * (opacity if source_additive else sa) + 127) // 255
        dest = d if add_dest else (d * da + 127) // 255
        composed = min(255, contribution + (dest * (255 - sa) + 127) // 255)
        value = composed
        if not add_dest:
            value = min(255, (composed * 255 + alpha // 2) // alpha) if alpha else 0
        channels.append(value)
    return (*channels, dst[3] if hold_alpha or face == 1 else alpha)


def _operate(src, dst, mode, opacity, hold_alpha, face):
    if mode in _PS_BLEND:
        alpha = src[3] if opacity == 255 else (src[3] * opacity) >> 8
        blend = _PS_BLEND[mode]
        if mode in (22, 27):
            rgb = tuple(blend((s * alpha) >> 8, d) for s, d in zip(src[:3], dst[:3]))
        else:
            rgb = tuple(d + (((blend(s, d) - d) * alpha) >> 8) for s, d in zip(src[:3], dst[:3]))
        return (*rgb, dst[3] if hold_alpha else 0)
    if mode == 12 or (face == 4 and mode in (1, 2)):
        source = (*src[:3], 255) if mode == 1 else src
        return _premultiplied_over(source, dst, opacity, face, hold_alpha, mode == 12)
    if mode in (1, 2) and face == 0:
        alpha = opacity if mode == 1 else (src[3] * opacity + 127) // 255
        return _over((*src[:3], alpha), dst)
    if mode == 2:
        opacity = (src[3] * opacity + 127) // 255
    rgb = src[:3] if mode in (1, 2) else tuple(_RGB_BLEND[mode](s, d) for s, d in zip(src[:3], dst[:3]))
    channels = tuple((s * opacity + d * (255 - opacity) + 127) // 255 for s, d in zip(rgb, dst[:3]))
    return (*channels, dst[3] if hold_alpha or mode != 1 else
            (src[3] * opacity + dst[3] * (255 - opacity) + 127) // 255)


def blend_bitmap_pixel(src, dst, mode, opacity, hold_alpha, face):
    """Blend a Bitmap sample using KRKRZ's fixed-point color interpolation."""
    if mode == 12 and face == 0:
        # bmAddAlphaOnAlpha has no pixel operation in the blit/affine paths.
        return dst
    if mode == 1:
        if opacity == 255:
            alpha = 255 if face != 1 else dst[3] if hold_alpha else src[3]
            return (*src[:3], alpha)
        if face == 0:
            source_alpha = opacity
        elif face == 1:
            channels = tuple(d + ((s - d) * opacity >> 8) for s, d in zip(src, dst))
            return (*channels[:3], dst[3]) if hold_alpha else channels
        else:
            return _operate(src, dst, mode, opacity, False, face)
    elif mode == 2:
        source_alpha = src[3] if opacity == 255 else (src[3] * opacity >> 8) & 255
        if not source_alpha:
            return dst
        if face == 1:
            if opacity == 255 and not hold_alpha and source_alpha == 255:
                return tuple(src)
            channels = tuple(d + ((s - d) * source_alpha >> 8) for s, d in zip(src, dst))
            return (*channels[:3], dst[3]) if hold_alpha else channels
        if face == 4:
            return _operate(src, dst, mode, opacity, False, face)
    elif mode == 3:
        if opacity == 255:
            channels = tuple(min(255, s + d) for s, d in zip(src, dst))
            return (*channels[:3], dst[3]) if hold_alpha else channels
        return (*(min(255, d + (s * opacity >> 8)) for s, d in zip(src[:3], dst[:3])), dst[3])
    else:
        return _operate(src, dst, mode, opacity, hold_alpha, face)

    dest_alpha = dst[3]
    combined = source_alpha * 255 + dest_alpha * (255 - source_alpha)
    weight = source_alpha * 65025 // combined if dest_alpha else 255
    color = tuple(d + ((s - d) * weight >> 8) for s, d in zip(src[:3], dst[:3]))
    return (*color, 255 - ((255 - source_alpha) * (255 - dest_alpha)) // 255)


def blend_layer_pixel(src, dst, mode, opacity, hold_alpha, face):
    """Blend a child Layer into its parent's completed bitmap."""
    if mode in (1, 2, 12):
        return blend_bitmap_pixel(src, dst, mode, opacity, hold_alpha, face)
    if mode in _PS_BLEND:
        alpha = src[3] >> 1
        if opacity != 255:
            alpha = alpha * opacity >> 8
        blend = _PS_BLEND[mode]
        if mode in (22, 27):
            color = tuple(blend(s * alpha >> 7, d) for s, d in zip(src[:3], dst[:3]))
        else:
            if mode == 18:
                blend = _layer_overlay
            elif mode == 19:
                blend = _layer_hard_light
            elif mode == 20:
                blend = _layer_soft_light
            color = tuple(d + ((blend(s, d) - d) * alpha >> 7) for s, d in zip(src[:3], dst[:3]))
        return (*(min(255, max(0, value)) for value in color), dst[3])

    blend = _LAYER_BLEND[mode]
    return (*(blend(s, d, opacity) for s, d in zip(src[:3], dst[:3])), dst[3])


def _layer_scaled(value, opacity):
    return value if opacity == 255 else value * opacity >> 8


def _layer_dodge(source, dest, opacity):
    divisor = 255 - _layer_scaled(source, opacity)
    reciprocal = 65536 // divisor if divisor else 65536
    return min(255, dest * reciprocal >> 8)


def _layer_overlay(source, dest):
    product = (source * dest) >> 7
    return product if dest < 128 else 2 * (source + dest) - 255 - product


def _layer_hard_light(source, dest):
    return _layer_overlay(dest, source)


def _layer_soft_light(source, dest):
    exponent = 128.0 / source if source >= 128 else (1.0 - source / 255.0) * 2.0
    return int((dest / 255.0) ** exponent * 255.0)


@lru_cache(maxsize=1)
def _soft_light_table():
    # Using the scalar path's curve avoids libm rounding differences across platforms.
    return bytes(_layer_soft_light(source, dest) for source in range(256) for dest in range(256))


_LAYER_BLEND = {
    3: lambda s, d, a: min(255, d + _layer_scaled(s, a)),
    4: lambda s, d, a: max(0, d - _layer_scaled(255 - s, a)),
    5: lambda s, d, a: d * (255 - _layer_scaled(255 - s, a)) >> 8,
    8: _layer_dodge,
    9: lambda s, d, a: min(s, d) if a == 255 else d + ((min(s, d) - d) * a >> 8),
    10: lambda s, d, a: max(s, d) if a == 255 else d + ((max(s, d) - d) * a >> 8),
    11: lambda s, d, a: 255 - ((255 - d) * (255 - _layer_scaled(s, a)) >> 8),
}


def decode_province(raw):
    """Read the indices of a palettized PNG or uncompressed 8-bit bitmap."""
    if raw.startswith(b"BM"):
        if len(raw) < 54:
            raise TjsRuntimeError("Truncated province BMP")
        offset, header_size = struct.unpack_from("<II", raw, 10)
        width, height, planes, bits, compression = struct.unpack_from("<iiHHI", raw, 18)
        rows = abs(height)
        pitch = (width + 3) & ~3
        if (header_size < 40 or width < 1 or rows < 1 or width * rows > 16_777_216
                or offset < 14 + header_size or planes != 1 or bits != 8 or compression
                or offset + pitch * rows > len(raw)):
            raise TjsRuntimeError("Expected an uncompressed 8-bit province BMP")
        order = range(rows - 1, -1, -1) if height > 0 else range(rows)
        return width, rows, bytearray(b"".join(
            raw[offset + row * pitch:offset + row * pitch + width] for row in order))
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) < 26 or raw[25] not in (0, 3):
        raise TjsRuntimeError("Expected a palettized or grayscale province PNG")
    width, height = struct.unpack_from(">II", raw, 16)
    if width < 1 or height < 1 or width * height > 16_777_216:
        raise TjsRuntimeError("Invalid province PNG size")
    return decode_png_indices(raw)


def bitmap_pitch(width, plane):
    return (width * (4 if plane == "data" else 1) + 15) & ~15


class _NativePixelBuffer:
    def __init__(self, width, height, plane, source):
        self.height = height
        self.color = plane == "data"
        self.pitch = bitmap_pitch(width, plane)
        self.row_bytes = width * (4 if self.color else 1)
        self.buffer = (c_ubyte * (self.pitch * height))()
        self.packed = b""
        self.source = b""
        self.sync(source)

    @property
    def address(self):
        return addressof(self.buffer) + (self.height - 1) * self.pitch

    def _reorder(self, raw, source_pitch, target_pitch):
        result = bytearray(self.height * target_pitch)
        for row in range(self.height):
            start = row * source_pitch
            line = raw[start:start + self.row_bytes]
            offset = (self.height - row - 1) * target_pitch
            result[offset:offset + self.row_bytes] = line
            if self.color:
                stop = offset + self.row_bytes
                result[offset:stop:4] = line[2::4]
                result[offset + 2:stop:4] = line[::4]
        return bytes(result)

    def sync(self, source):
        if self.packed:
            packed = string_at(addressof(self.buffer), len(self.buffer))
            if packed != self.packed:
                self.packed = packed
                self.source = self._reorder(packed, self.pitch, self.row_bytes)
                source[:] = self.source
                return True
        if source != self.source:
            self.source = bytes(source)
            self.packed = self._reorder(source, self.row_bytes, self.pitch)
            memmove(self.buffer, self.packed, len(self.packed))
        return False


MAX_LAYER_PIXELS = 16_777_216


class LayerPixels:
    def __init__(self, width, height, data=None):
        self._init_size(width, height)
        self.data = bytearray(width * height * 4) if data is None else bytearray(data)

    def _init_size(self, width, height):
        if min(width, height) < 1 or width * height > MAX_LAYER_PIXELS:
            raise TjsRuntimeError("Invalid layer image size: %d×%d" % (width, height))
        self.width = width
        self.height = height
        self.province = None
        self.video_rgb = False
        self._png = None
        self._shared = {}
        self._native_planes = {}

    def __getstate__(self):
        self.sync_native()
        return {name: value for name, value in vars(self).items() if name != "_native_planes"}

    def __setstate__(self, state):
        vars(self).update(state)
        self._native_planes = {}

    @classmethod
    def deferred(cls, width, height):
        pixels = cls.__new__(cls)
        pixels._init_size(width, height)
        pixels.data = None
        return pixels

    def materialize(self, pixels):
        for owner in self._shared.get("data") or (self,):
            owner.width = pixels.width
            owner.height = pixels.height
            owner.data = pixels.data
            owner._png = pixels._png

    def shares_main(self, other):
        owners = self._shared.get("data")
        return self is other or (owners is not None and other in owners)

    def share(self):
        pixels = self.deferred(self.width, self.height)
        pixels._native_planes.update(self._native_planes)
        pixels._png = self._png
        pixels.video_rgb = self.video_rgb
        for plane in ("data", "province"):
            data = getattr(self, plane)
            if plane == "province" and data is None:
                continue
            owners = self._shared.get(plane)
            if owners is None:
                owners = self._shared[plane] = WeakSet((self,))
            owners.add(pixels)
            pixels._shared[plane] = owners
            setattr(pixels, plane, data)
        return pixels

    def _replace_plane(self, plane, data):
        self._native_planes.pop(plane, None)
        owners = self._shared.pop(plane, None)
        if owners is not None:
            owners.discard(self)
        setattr(self, plane, data)
        if plane == "data":
            self._png = None

    def replace_province(self, data):
        self._replace_plane("province", data)

    def replace_data(self, data):
        self._replace_plane("data", bytearray(data))

    def independ(self, plane, copy=True):
        owners = self._shared.get(plane)
        if owners is None or len(owners) < 2:
            return False
        data = getattr(self, plane)
        if not copy:
            data = bytearray(self.width * self.height * (4 if plane == "data" else 1))
        elif data is not None:
            data = bytearray(data)
        self._replace_plane(plane, data)
        return True

    def sync_native(self):
        for plane, native in self._native_planes.items():
            if native.sync(getattr(self, plane)) and plane == "data":
                for owner in self._shared.get(plane) or (self,):
                    owner._png = None

    def native_address(self, plane, write=False):
        if c_ubyte is None:
            return 0
        self.sync_native()
        if write:
            self.independ(plane)
            if plane == "data":
                self._png = None
        native = self._native_planes.get(plane)
        if native is None:
            native = _NativePixelBuffer(self.width, self.height, plane, getattr(self, plane))
            for owner in self._shared.get(plane) or (self,):
                owner._native_planes[plane] = native
        return native.address

    def writable_data(self):
        self.independ("data")
        self._png = None
        return self.data

    @classmethod
    def from_png(cls, raw):
        width, height, pixels = decode_png(raw)
        return cls(width, height, bytes(value for pixel in pixels for value in pixel))

    @classmethod
    def from_surface(cls, surface):
        """Copy a native RGB or RGBA surface into the layer's RGBA plane."""
        width, height = surface.get_size()
        pixel_size = surface.get_bytesize()
        masks = surface.get_masks()
        shifts = surface.get_shifts()
        if pixel_size not in (3, 4) or not all(masks[:3]):
            return None
        if any(mask and (not 0 <= shift < pixel_size * 8 or shift % 8 or mask != 0xff << shift)
               for mask, shift in zip(masks, shifts)):
            return None
        get_color_key = getattr(surface, "get_colorkey", None)
        if get_color_key is not None and get_color_key() is not None:
            return None

        row_size = width * pixel_size
        pitch = surface.get_pitch()
        if pitch < row_size:
            return None
        try:
            buffer = memoryview(surface).cast("B")
        except (BufferError, TypeError):
            return None
        with buffer:
            if len(buffer) < (height - 1) * pitch + row_size:
                return None
            if pitch == row_size:
                packed = bytes(buffer[:row_size * height])
            else:
                packed = b"".join(buffer[row:row + row_size] for row in range(0, pitch * height, pitch))
        offsets = tuple(shift // 8 for shift in shifts)
        if sys.byteorder == "big":
            offsets = tuple(pixel_size - 1 - offset for offset in offsets)
        if pixel_size == 4 and masks[3] and offsets == (0, 1, 2, 3):
            return cls(width, height, packed)
        pixels = cls(width, height)
        for index, (mask, offset) in enumerate(zip(masks, offsets)):
            pixels.data[index::4] = packed[offset::pixel_size] if mask else b"\xff" * (width * height)
        return pixels

    def resized(self, width, height):
        if (width, height) == (self.width, self.height):
            pixels = LayerPixels(width, height, self.data)
            pixels.province = bytearray(self.province) if self.province is not None else None
            pixels._png = self._png
            return pixels

        pixels = LayerPixels(width, height)
        columns = min(width, self.width)
        rows = min(height, self.height)
        for row in range(rows):
            src = row * self.width * 4
            dst = row * width * 4
            pixels.data[dst:dst + columns * 4] = self.data[src:src + columns * 4]
        if self.province is not None:
            pixels.province = bytearray(width * height)
            for row in range(rows):
                src = row * self.width
                dst = row * width
                pixels.province[dst:dst + columns] = self.province[src:src + columns]
        return pixels

    def bounds(self, rect=None):
        if rect is None:
            return 0, 0, self.width, self.height
        x, y, w, h = rect
        return max(0, x), max(0, y), min(self.width, x + w), min(self.height, y + h)

    def _index(self, x, y):
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise TjsRuntimeError("Pixel outside layer image: (%d, %d)" % (x, y))
        return y * self.width + x

    def get(self, x, y, plane):
        pixel = self._index(x, y)
        base = pixel * 4
        if plane == "province":
            return self.province[pixel] if self.province is not None else 0
        if plane == "mask":
            return self.data[base + 3]
        r, g, b = self.data[base:base + 3]
        return r << 16 | g << 8 | b

    def set(self, x, y, plane, value):
        pixel = self._index(x, y)
        base = pixel * 4
        if plane == "province":
            if self.province is None:
                self.province = bytearray(self.width * self.height)
            # The native 8-bit SetPoint writes directly into the shared buffer.
            self.province[pixel] = value & 255
        elif plane == "mask":
            self.writable_data()[base + 3] = value & 255
        else:
            self.writable_data()[base:base + 3] = bytes(rgba(value)[:3])

    def fill(self, rect, color, face=0, opacity=None, clip=None, hold_alpha=False):
        x, y, right, bottom = self.bounds(rect)
        if clip is not None:
            cx, cy, cr, cb = self.bounds(clip)
            x, y, right, bottom = max(x, cx), max(y, cy), min(right, cr), min(bottom, cb)
        if x >= right or y >= bottom:
            return False
        if opacity == 0 and face in (0, 1, 4):
            return False
        if face == 4 and opacity is not None and opacity < 0:
            raise TjsRuntimeError("Negative opacity is unsupported on an additive alpha face")
        full = x == y == 0 and right == self.width and bottom == self.height
        if face != 3:
            self.independ("data", copy=not (full and opacity is None and face != 2
                                           and not (face == 1 and hold_alpha)))
            self._png = None
        rgb = rgba(color)
        if face == 3:
            value = color & 255
            if not value and (full or self.province is None):
                changed = self.province is not None
                self.replace_province(None)
                return changed
            self.independ("province", copy=not full)
            if self.province is None:
                self.province = bytearray(self.width * self.height)
            row = bytes([value]) * (right - x)
            for iy in range(y, bottom):
                start = iy * self.width + x
                self.province[start:start + len(row)] = row
        elif face == 2:
            alpha = bytes((color & 255,)) * (right - x)
            for iy in range(y, bottom):
                start = (iy * self.width + x) * 4 + 3
                self.data[start:start + len(alpha) * 4:4] = alpha
        elif opacity is None and not (face == 1 and hold_alpha):
            row = bytes(rgb) * (right - x)
            if bottom == y + 1:
                start = (y * self.width + x) * 4
                self.data[start:start + len(row)] = row
                return True
            rows_per_write = max(1, (256 * 1024) // len(row)) if len(row) == self.width * 4 else 1
            rows_per_write = min(rows_per_write, bottom - y)
            block = row * rows_per_write
            for iy in range(y, bottom, rows_per_write):
                start = (iy * self.width + x) * 4
                length = min(len(block), (bottom - iy) * len(row))
                self.data[start:start + length] = block[:length]
        else:
            stride = self.width * 4
            if layer_pixels_native.fill(self.data, stride, y * stride + x * 4, right - x, bottom - y,
                                         color, face, 255 if opacity is None else opacity):
                return True
            for iy in range(y, bottom):
                for ix in range(x, right):
                    offset = (iy * self.width + ix) * 4
                    dst = self.data[offset:offset + 4]
                    if opacity is None:
                        dst[:3] = rgb[:3]
                    elif face == 1:
                        amount = max(0, min(255, opacity))
                        dst[:3] = (rgb[:3] if amount == 255 else
                                   [(s * amount + d * (255 - amount)) >> 8 for s, d in zip(rgb, dst[:3])])
                    elif face == 4:
                        amount = min(255, opacity)
                        dst = _premultiplied_over((*rgb[:3], amount), dst, 255, 4, False, False)
                    elif opacity >= 255:
                        dst = (*rgb[:3], 255)
                    elif opacity > 0:
                        alpha = dst[3]
                        combined = opacity * 255 + alpha * (255 - opacity)
                        amount = opacity * 65025 // combined
                        dst = (*(d + ((s - d) * amount >> 8) for s, d in zip(rgb, dst[:3])),
                               255 - (255 - opacity) * (255 - alpha) // 255)
                    else:
                        dst[3] = dst[3] * max(0, 255 + opacity) >> 8
                    self.data[offset:offset + 4] = dst
        return True

    def flip(self, horizontal, rect=None):
        left, top, right, bottom = self.bounds(rect)
        if left >= right or top >= bottom:
            return
        self.independ("data")
        self.independ("province")
        for data, stride in ((self.data, 4), (self.province, 1)):
            if data is None:
                continue
            pitch = self.width * stride
            span = (right - left) * stride
            if horizontal:
                if stride == 4 and layer_pixels_native.flip_horizontal(
                        data, pitch, top * pitch + left * stride, right - left, bottom - top):
                    continue
                for row_index in range(top, bottom):
                    start = row_index * pitch + left * stride
                    row = data[start:start + span]
                    data[start:start + span] = (row[::-1] if stride == 1 else b"".join(
                        row[end - stride:end] for end in range(span, 0, -stride)))
            else:
                for offset in range((bottom - top) // 2):
                    start = (top + offset) * pitch + left * stride
                    end = (bottom - offset - 1) * pitch + left * stride
                    data[start:start + span], data[end:end + span] = data[end:end + span], data[start:start + span]
        self._png = None

    def convert_alpha(self, *, additive):
        self.independ("data")
        if (len(self.data) == self.width * self.height * 4
                and layer_pixels_native.convert_alpha(self.data, self.width * 4, 0,
                                                      self.width, self.height, additive)):
            self._png = None
            return
        for index in range(0, len(self.data), 4):
            alpha = self.data[index + 3]
            rgb = self.data[index:index + 3]
            if additive:
                converted = (value * alpha >> 8 for value in rgb)
            else:
                converted = (min(255, value * 255 // alpha) if alpha else 0 for value in rgb)
            self.data[index:index + 3] = bytes(converted)
        self._png = None

    def straight_alpha_rgba(self):
        """Return straight RGBA for a renderer that multiplies RGB by alpha during blits."""
        return straight_alpha_rgba(self.data, self.width, self.height)

    def copy_nine_patch(self, source):
        """Copy the image interior using the marked stretch region and return its margins."""
        width, height = source.width, source.height
        if width < 11 or height < 11 or self.width < width - 2 or self.height < height - 2:
            return None
        rgba = source.data

        def marker_run(start, step, length):
            first = -1
            for index in range(1, length - 1):
                alpha = rgba[(start + index * step) * 4 + 3]
                if first == -1 and alpha == 255:
                    first = index
                elif first != -1 and alpha == 0:
                    return first, index
            return first, -1

        left, right = marker_run(0, 1, width)
        top, bottom = marker_run(0, width, height)
        if -1 in (left, top, right, bottom):
            return None
        ml, mr = marker_run((height - 1) * width, 1, width)
        mt, mb = marker_run(width - 1, width, height)
        margin = (ml - 1 if ml != -1 else -1, mt - 1 if mt != -1 else -1,
                  width - mr - 1 if mr != -1 else -1, height - mb - 1 if mb != -1 else -1)

        dst_x = (0, left - 1, self.width - (width - 1 - right), self.width)
        dst_y = (0, top - 1, self.height - (height - 1 - bottom), self.height)
        src_x, src_y = (1, left, right, width - 1), (1, top, bottom, height - 1)
        patch_width = right - left
        output_width = dst_x[2] - dst_x[1]
        step = (patch_width << 16) // output_width
        self.independ("data")

        def spans(start, size, output):
            for pixel in range(output):
                center = start + (pixel + 0.5) * size / output
                weights = {}
                for tap in range(math.floor(center - 1), math.floor(center + 1)):
                    index = max(start, min(start + size - 1, tap))
                    weight = max(0, 1 - abs(tap + 0.5 - center))
                    weights[index] = weights.get(index, 0) + weight
                total = sum(weights.values())
                yield tuple((index, weight / total) for index, weight in weights.items() if weight)

        for row in range(3):
            sy, dy = src_y[row], dst_y[row]
            sh, dh = src_y[row + 1] - sy, dst_y[row + 1] - dy
            for column in range(3):
                sx, dx = src_x[column], dst_x[column]
                sw, dw = src_x[column + 1] - sx, dst_x[column + 1] - dx
                if not min(sw, dw, sh, dh):
                    continue
                center = row == 1 and sh > 1
                if (center or column == 1) and layer_pixels_native.nine_patch(
                        self, source, rgba, (sx, sy, sw, sh), (dx, dy, dw, dh), center=center):
                    continue
                if center:
                    x_weights = tuple(spans(sx, sw, dw))
                    for y, y_weights in enumerate(spans(sy, sh, dh)):
                        start = ((dy + y) * self.width + dx) * 4
                        scanline = bytearray()
                        for x_weight in x_weights:
                            colors = [(rgba[(iy * width + ix) * 4:(iy * width + ix) * 4 + 4], wy * wx)
                                      for iy, wy in y_weights for ix, wx in x_weight]
                            scanline.extend(int(sum(color[channel] * weight for color, weight in colors) + 0.5)
                                            for channel in range(4))
                        self.data[start:start + dw * 4] = scanline
                elif column == 1:
                    # The native top/bottom strips sample from the left edge in 16.16 fixed point.
                    samples = [((x * step) >> 16, ((x * step) >> 8) & 255) for x in range(dw)]
                    for y in range(dh):
                        start = ((sy + (0 if sh == 1 else y)) * width + sx) * 4
                        target = ((dy + y) * self.width + dx) * 4
                        if sw == 1:
                            scanline = rgba[start:start + 4] * dw
                        else:
                            scanline = bytearray()
                            for sample, fraction in samples:
                                i = start + sample * 4
                                scanline.extend(a + ((b - a) * fraction >> 8)
                                                for a, b in zip(rgba[i:i + 4], rgba[i + 4:i + 8]))
                        self.data[target:target + dw * 4] = scanline
                else:
                    self.copy(source, (sx, sy, sw, sh), (dx, dy, dw, dh))
        self._png = None
        return margin

    def paint_mask(self, alpha, width, height, dx, dy, color, opacity, face, clip, hold_alpha, *, levels=None):
        """Blend a flat color through a glyph coverage mask."""
        left, top, right, bottom = self.bounds(clip)
        start_x, end_x = max(left, dx), min(right, dx + width)
        start_y, end_y = max(top, dy), min(bottom, dy + height)
        if not opacity or start_x >= end_x or start_y >= end_y:
            return
        bounds = start_x, start_y, end_x, end_y
        self.independ("data")
        stride = self.width * 4
        target = start_y * stride + start_x * 4
        source = (start_y - dy) * width + start_x - dx
        if layer_pixels_native.glyph_paint(self.data, stride, target, alpha, width, source,
                                          end_x - start_x, end_y - start_y, color, opacity, face, hold_alpha, levels):
            self._png = None
            return bounds
        if levels is not None:
            self._paint_bitmap_mask(alpha, width, dx, dy, color, opacity, face, hold_alpha, levels, bounds)
            return bounds
        rgb = rgba(color)[:3]
        if face == 4 and 0 < opacity <= 255:
            self._paint_additive_mask(alpha, width, dx, dy, rgb, opacity, hold_alpha, bounds)
            self._png = None
            return bounds
        data = self.data
        straight_alpha = face == 0 and opacity > 0
        if straight_alpha:
            colors = tuple(bytes((*rgb, (coverage * opacity + 127) // 255)) for coverage in range(256))
        for y in range(start_y, end_y):
            start = (y - dy) * width + start_x - dx
            pos = (y * self.width + start_x) * 4
            for coverage in alpha[start:start + end_x - start_x]:
                if coverage:
                    if straight_alpha:
                        src = colors[coverage]
                        if src[3] == 255 or not data[pos + 3]:
                            data[pos:pos + 4] = src if src[3] else b"\0\0\0\0"
                        elif src[3]:
                            data[pos:pos + 4] = _over(src, data[pos:pos + 4])
                    elif opacity < 0:
                        data[pos + 3] = data[pos + 3] * (255 - coverage * -opacity // 255) // 255
                    else:
                        data[pos:pos + 4] = _operate((*rgb, coverage), data[pos:pos + 4], 2,
                                                   opacity, hold_alpha, face)
                pos += 4
        self._png = None
        return bounds

    def _paint_additive_mask(self, alpha, width, dx, dy, rgb, opacity, hold_alpha, bounds):
        x, y, right, bottom = bounds
        data = self.data
        if opacity != 255:
            alpha = alpha.translate(_ALPHA_SCALE[opacity])
        colors = _additive_source_colors(*rgb)
        byte_mask = type(alpha) in (bytes, bytearray)
        red, green, blue = (_ALPHA_SCALE[channel] for channel in rgb)
        length = (right - x) * 4
        empty = bytes(length)
        for row in range(y, bottom):
            start = (row - dy) * width + x - dx
            mask = alpha[start:start + right - x]
            target = (row * self.width + x) * 4
            end = target + length
            if byte_mask and len(mask) * 4 == length and data[target:end] == empty:
                # A clear destination only needs the source color scaled by coverage.
                data[target:end:4] = mask.translate(red)
                data[target + 1:end:4] = mask.translate(green)
                data[target + 2:end:4] = mask.translate(blue)
                if not hold_alpha:
                    data[target + 3:end:4] = mask
                continue
            for run in _VISIBLE_ALPHA_RUN.finditer(mask):
                for offset in range(run.start(), run.end()):
                    coverage = mask[offset]
                    dest = _ALPHA_SCALE[255 - coverage]
                    r, g, b = colors[coverage]
                    pos = target + offset * 4
                    data[pos] = r + dest[data[pos]]
                    data[pos + 1] = g + dest[data[pos + 1]]
                    data[pos + 2] = b + dest[data[pos + 2]]
                    if not hold_alpha:
                        data[pos + 3] = coverage + dest[data[pos + 3]]

    def _paint_bitmap_mask(self, alpha, width, dx, dy, color, opacity, face, hold_alpha, levels, bounds):
        rgb = rgba(color)[:3]
        shift = 8 if levels == 256 else 6
        maximum = levels - 1
        x, y, right, bottom = bounds
        data = self.data
        if opacity < 0:
            erase = -opacity
            if erase == 255:
                factors = [(maximum - n, shift) for n in range(levels)]
            else:
                erase += erase >> 7
                total = 65535 if shift == 8 else 16384
                factors = [(total - n * erase, shift + 8) for n in range(levels)]
        elif opacity != 255:
            alpha = alpha.translate(bytes(min(maximum, n) * opacity >> 8 for n in range(256)))
        if opacity > 0 and face == 0:
            weights = _glyph_color_weights(levels)
        aligned_color_map = levels == 65 and face == 0 and opacity == 255
        if aligned_color_map:
            full_color = bytes((*rgb, 255))

        for row in range(y, bottom):
            mask_start = (row - dy) * width + x - dx
            offset = (row * self.width + x) * 4
            mask = alpha[mask_start:mask_start + right - x]
            if aligned_color_map:
                # KRKRZ's GDI compositor processes aligned groups of four on x86.
                # Mixed groups round coverage with >> 8, including their zero lanes.
                block_begin = min(len(mask), (-(offset // 4)) & 3)
                block_end = block_begin + ((len(mask) - block_begin) & ~3)
            for column, coverage in enumerate(mask):
                coverage = min(maximum, coverage)
                dest_alpha = data[offset + 3]
                divisor = 255
                if aligned_color_map:
                    if block_begin <= column < block_end:
                        if (column - block_begin) % 4 == 0:
                            group = mask[column:column + 4]
                        if group == b"\x40\x40\x40\x40":
                            data[offset:offset + 4] = full_color
                            offset += 4
                            continue
                        if group == b"\0\0\0\0":
                            offset += 4
                            continue
                        divisor = 256
                    elif not coverage:
                        offset += 4
                        continue
                if opacity < 0:
                    factor, bits = factors[coverage]
                    data[offset + 3] = dest_alpha * factor >> bits
                elif face == 0:
                    weight = weights[coverage][dest_alpha]
                    src_alpha = coverage if levels == 256 else min(255, coverage * 4)
                    data[offset:offset + 4] = (
                        *(d + ((s - d) * weight >> 8) for s, d in zip(rgb, data[offset:offset + 3])),
                        255 - (255 - src_alpha) * (255 - dest_alpha) // divisor)
                elif face == 1:
                    data[offset:offset + 3] = (d + ((s - d) * coverage >> shift)
                                               for s, d in zip(rgb, data[offset:offset + 3]))
                    if not hold_alpha:
                        data[offset + 3] = dest_alpha + (-dest_alpha * coverage >> shift)
                else:
                    data[offset:offset + 3] = (min(255, d - (d * coverage >> shift) + (s * coverage >> shift))
                                               for s, d in zip(rgb, data[offset:offset + 3]))
                    src_alpha = coverage if levels == 256 else min(255, coverage * 4)
                    data[offset + 3] = min(255, dest_alpha + src_alpha - (dest_alpha * coverage >> shift))
                offset += 4
        self._png = None

    def _copy_full_additive_row(self, scanline, target, keep_alpha):
        data = self.data
        end = target + len(scanline)
        if not keep_alpha and data[target:end].count(0) == len(scanline):
            data[target:end] = scanline
            return

        offset = 0
        # Regex offsets are in bytes. Only skip whole zero RGBA pixels.
        for run in _EMPTY_RGBA_RUN.finditer(scanline):
            first = (run.start() + 3) & ~3
            self._blend_full_additive_span(scanline, target, offset, first, keep_alpha)
            offset = run.end() & ~3
        self._blend_full_additive_span(scanline, target, offset, len(scanline), keep_alpha)

    def _blend_full_additive_span(self, scanline, target, first, end, keep_alpha):
        data = self.data
        if end - first >= 16 * 4:
            begin, stop = target + first, target + end
            data[begin:stop] = _blend_additive_span(scanline[first:end], data[begin:stop], keep_alpha)
            return
        for offset in range(first, end, 4):
            start = target + offset
            red, green, blue, alpha = _UNPACK_RGBA(scanline, offset)
            scale = _ALPHA_SCALE[255 - alpha]
            data[start] = _SATURATE_BYTE[red + scale[data[start]]]
            data[start + 1] = _SATURATE_BYTE[green + scale[data[start + 1]]]
            data[start + 2] = _SATURATE_BYTE[blue + scale[data[start + 2]]]
            if not keep_alpha:
                data[start + 3] = alpha + scale[data[start + 3]]

    def _copy_additive_row(self, scanline, target, opacity, face, hold_alpha):
        if opacity == 255 and face in (1, 4):
            self._copy_full_additive_row(scanline, target, hold_alpha or face == 1)
            return
        length = len(scanline)
        first, last = 0, length
        can_trim = face in (1, 4)
        if not can_trim:
            alpha = self.data[target + 3:target + length:4]
            if alpha.count(0) == len(alpha):
                # Source-over ignores RGB hidden behind zero destination alpha.
                self.data[target:target + length] = bytes(length)
                can_trim = True
            else:
                can_trim = alpha.count(255) == len(alpha)
        if can_trim:
            first = (length - len(scanline.lstrip(b"\0"))) & ~3
            last = (len(scanline.rstrip(b"\0")) + 3) & ~3
        for offset in range(first, last, 4):
            start = target + offset
            end = start + 4
            value = scanline[offset:offset + 4]
            dest = self.data[start:end]
            if value == b"\0\0\0\0" and (can_trim or dest[3] == 255 or dest == value):
                continue
            self.data[start:end] = _premultiplied_over(value, dest, opacity, face, hold_alpha, True)

    def _copy_over_row(self, scanline, target, source_alpha=None):
        end = target + len(scanline)
        if source_alpha is None:
            source_alpha = scanline[3::4]
        data = self.data
        dest_alpha = data[target + 3:end:4]
        if dest_alpha.count(0) == len(dest_alpha):
            # With no destination coverage, only RGB hidden by zero source alpha is discarded.
            data[target:end] = scanline
            if 0 in source_alpha:
                for run in _TRANSPARENT_ALPHA_RUN.finditer(source_alpha):
                    left, right = run.start() * 4, run.end() * 4
                    data[target + left:target + right] = bytes(right - left)
            return

        opaque_dest = dest_alpha.count(255) == len(dest_alpha)
        for span in _ALPHA_SPANS.finditer(source_alpha):
            left, right = span.start() * 4, span.end() * 4
            alpha = source_alpha[span.start()]
            if alpha == 255:
                data[target + left:target + right] = scanline[left:right]
            elif alpha == 0:
                # A transparent source preserves visible destination pixels and clears hidden RGB.
                if not opaque_dest:
                    for run in _TRANSPARENT_ALPHA_RUN.finditer(dest_alpha, span.start(), span.end()):
                        first, last = target + run.start() * 4, target + run.end() * 4
                        data[first:last] = bytes(last - first)
            elif opaque_dest:
                for offset in range(left, right, 4):
                    red, green, blue, coverage = _UNPACK_RGBA(scanline, offset)
                    first = target + offset
                    remain = 255 - coverage
                    data[first] = (red * coverage + data[first] * remain + 127) // 255
                    data[first + 1] = (green * coverage + data[first + 1] * remain + 127) // 255
                    data[first + 2] = (blue * coverage + data[first + 2] * remain + 127) // 255
            else:
                for offset in range(left, right, 4):
                    first = target + offset
                    data[first:first + 4] = _over(scanline[offset:offset + 4], data[first:first + 4])

    def _copy_alpha_row(self, scanline, target, opacity):
        # operateRect/operateStretch leave even hidden RGB intact at source alpha zero.
        active = scanline[3::4]
        if opacity == 255 and active.count(255) == len(active):
            self.data[target:target + len(scanline)] = scanline
            return
        effective = active
        if opacity < 255:
            scanline = bytearray(scanline)
            effective = active.translate(_ALPHA_SCALE[opacity])
            scanline[3::4] = effective
        if 0 not in active:
            self._copy_over_row(scanline, target, effective)
            return
        for run in _VISIBLE_ALPHA_RUN.finditer(active):
            left, right = run.start() * 4, run.end() * 4
            self._copy_over_row(scanline[left:right], target + left)

    def _copy_rgb_operation_row(self, scanline, target, operation, opacity):
        if opacity and (operation == 9 or scanline.count(0) != len(scanline)):
            for offset in range(0, len(scanline), _PACKED_RGBA_BYTES):
                end = min(offset + _PACKED_RGBA_BYTES, len(scanline))
                start, stop = target + offset, target + end
                self.data[start:stop] = _operate_rgb_row(scanline[offset:end], self.data[start:stop], operation, opacity)

    def copy(self, source, src, dest, *, clip=None, face=0, blend=False, opacity=255, linear=False,
             sampling=0, sharpness=0.0, bitmap_province=False, operation=None, hold_alpha=False,
             pixel_blend=_operate, prepared=None, area_source_origin=False):
        sx, sy, sw, sh = src
        dx, dy, dw, dh = dest
        if min(sw, sh, dw, dh) <= 0:
            return
        x, y, right, bottom = self.bounds(dest)
        cx, cy, cr, cb = self.bounds(clip)
        x, y, right, bottom = max(x, cx), max(y, cy), min(right, cr), min(bottom, cb)
        if x >= right or y >= bottom:
            return
        province_only = operation is None and face == 3
        scaled = (sw, sh) != (dw, dh)
        linear = linear and not province_only and scaled
        is_area = sampling in (14, 15)
        weighted = sampling and not province_only and (
            scaled or (is_area and (x, y, right, bottom) != (dx, dy, dx + dw, dy + dh)))
        if weighted:
            if is_area:
                if dw > sw or dh > sh:
                    return
                # The TJS area resampler starts at row zero. The packed plugin
                # API instead promises to sample the supplied source rectangle.
                if not area_source_origin:
                    sy = 0
            if sx < 0 or sy < 0 or sx + sw > source.width or sy + sh > source.height:
                raise TjsRuntimeError("Source rectangle is outside the bitmap")
        raw = bytes(source.data) if source is self else source.data
        province = bytes(source.province) if source is self and source.province else source.province
        plane = "province" if province_only else "data"
        skip_empty_additive = pixel_blend is _operate and operation == 12 and not (linear or weighted)
        opaque_copy = pixel_blend is _operate and operation == 1 and face == 0 and opacity == 255
        plain_rgba = operation is None and face == 0 and (not blend or opacity == 255)
        straight_alpha = pixel_blend is _operate and operation == 2 and face == 0 and 0 <= opacity <= 255
        rgb_rows = (pixel_blend is _operate and operation in (3, 4, 9, 10)
                    and type(opacity) is int and 0 <= opacity <= 255)
        additive_rows = pixel_blend is _operate and type(operation) is int and operation == 12
        layer_alpha_rows = (pixel_blend is blend_layer_pixel and type(operation) is int and operation == 2
                            and type(face) is int and face == 4 and type(opacity) is int and 0 <= opacity <= 255)
        if not (scaled or weighted) and face == 0 and type(opacity) is int and 0 <= opacity <= 255:
            fixed_point_over = (type(operation) is int and operation == 2
                                and (pixel_blend is blend_bitmap_pixel or pixel_blend is blend_layer_pixel))
            if fixed_point_over or (operation is None and blend):
                left, top = max(x, dx - sx), max(y, dy - sy)
                stop_x, stop_y = min(right, dx - sx + source.width), min(bottom, dy - sy + source.height)
                if left < stop_x and top < stop_y:
                    self.independ("data")
                    target_stride, source_stride = self.width * 4, source.width * 4
                    target = top * target_stride + left * 4
                    origin = (sy + top - dy) * source_stride + (sx + left - dx) * 4
                    if layer_pixels_native.over(self.data, target_stride, target, raw, source_stride, origin,
                                                stop_x - left, stop_y - top, opacity, fixed_point=fixed_point_over):
                        self._png = None
                        return
        if not scaled and not weighted and (
                province_only or plain_rgba or opaque_copy or rgb_rows
                or layer_alpha_rows
                or (pixel_blend is _operate and operation in (2, 12))):
            x, right = max(x, dx - sx), min(right, dx - sx + source.width)
            y, bottom = max(y, dy - sy), min(bottom, dy - sy + source.height)
            if province_only and self.province is None:
                self.province = bytearray(self.width * self.height)
            if plain_rgba and x == 0 and right == self.width == source.width and bottom > y:
                # Matching pitches let a pixel span cross row boundaries. Limit
                # temporary alpha planes even for large images.
                self.independ(plane)
                stride = self.width * 4
                start = y * stride
                stop = bottom * stride
                shift = (sy - dy) * stride
                for target in range(start, stop, 256 * 1024):
                    end = min(target + 256 * 1024, stop)
                    span = raw[target + shift:end + shift]
                    if blend and span[3::4].count(255) != len(span) // 4:
                        self._copy_over_row(span, target)
                    else:
                        self.data[target:end] = span
                self._png = None
                return
            if x < right:
                self.independ(plane)
                columns = right - x
                length = columns * 4
                if (straight_alpha or rgb_rows or additive_rows or layer_alpha_rows) and y < bottom:
                    source_stride, target_stride = source.width * 4, self.width * 4
                    origin = (sy + y - dy) * source_stride + (sx + x - dx) * 4
                    target = y * target_stride + x * 4
                    rect = (self.data, target_stride, target, raw, source_stride, origin, columns, bottom - y)
                    if rgb_rows:
                        # Older kernels implement subtractive compositing only.
                        # Layer blits interpolate the result with a different rounding rule.
                        handled = operation != 4 and layer_pixels_native.rgb(*rect, operation, opacity)
                    elif straight_alpha:
                        handled = layer_pixels_native.alpha(*rect, opacity)
                    elif layer_alpha_rows:
                        handled = layer_pixels_native.layer_alpha_over(*rect, opacity)
                    else:
                        handled = layer_pixels_native.additive(*rect, opacity, face, hold_alpha)
                    if handled:
                        self._png = None
                        return
                blank_province = bytes(columns) if province_only and not province else None
                for row in range(y, bottom):
                    origin = (sy + row - dy) * source.width + sx + x - dx
                    target = row * self.width + x
                    if province_only:
                        if bitmap_province:
                            # CopyRect uses byte offsets into the source's BGRA row for this face.
                            source_row, offset = divmod(origin, source.width)
                            start = source_row * source.width * 4
                            line = bytes(raw[start + index // 4 * 4 + (2, 1, 0, 3)[index % 4]]
                                         for index in range(offset, offset + columns))
                        else:
                            line = province[origin:origin + columns] if province else blank_province
                        self.province[target:target + columns] = line
                        continue
                    a, b = origin * 4, target * 4
                    scanline = raw[a:a + length]
                    if opaque_copy:
                        # Full-opacity Layer operation 1 copies RGB and forces alpha to 255.
                        self.data[b:b + length] = scanline
                        self.data[b + 3:b + length:4] = b"\xff" * columns
                    elif operation == 12:
                        self._copy_additive_row(scanline, b, opacity, face, hold_alpha)
                    elif rgb_rows:
                        self._copy_rgb_operation_row(scanline, b, operation, opacity)
                    elif straight_alpha:
                        self._copy_alpha_row(scanline, b, opacity)
                    elif operation == 2:
                        for run in _VISIBLE_ALPHA_RUN.finditer(scanline[3::4]):
                            for offset in range(run.start() * 4, run.end() * 4, 4):
                                first = b + offset
                                last = first + 4
                                self.data[first:last] = pixel_blend(scanline[offset:offset + 4],
                                                                   self.data[first:last], 2, opacity, hold_alpha, face)
                    elif blend and scanline[3::4].count(255) != columns:
                        self._copy_over_row(scanline, b)
                    else:
                        self.data[b:b + length] = scanline
                self._png = None
            elif rgb_rows:
                self.independ("data")
                self._png = None
            return

        if (straight_alpha or rgb_rows) and not (linear or weighted):
            # Gather contiguous spans from the nearest sample positions once per stretch.
            x = max(x, dx - (sx * dw // sw))
            right = min(right, dx - ((sx - source.width) * dw // sw))
            if x >= right:
                if rgb_rows:
                    self.independ("data")
                    self._png = None
                return
            if straight_alpha and prepared is not None and prepared.copy_rows(
                    self, src, dest, (x, y, right, bottom), opacity):
                return True
            if operation != 4 and layer_pixels_native.nearest(
                    self, source, raw, src, dest, (x, y, right, bottom), operation, opacity):
                self._png = None
                return
            spans = []
            start = end = (sx + (x - dx) * sw // dw) * 4
            for column in range(x, right):
                offset = (sx + (column - dx) * sw // dw) * 4
                if offset != end:
                    spans.append((start, end))
                    start = offset
                end = offset + 4
            spans.append((start, end))
            self.independ("data")
            last_row = -1
            scale = _ALPHA_SCALE[opacity] if opacity < 255 else None
            for y_out in range(y, bottom):
                row = sy + (y_out - dy) * sh // dh
                if not 0 <= row < source.height:
                    continue
                if row != last_row:
                    base = row * source.width * 4
                    scanline = bytearray().join([raw[base + lo:base + hi] for lo, hi in spans])
                    if straight_alpha:
                        alpha = scanline[3::4]
                        all_visible = 0 not in alpha
                        if all_visible and scale is not None:
                            alpha = alpha.translate(scale)
                            scanline[3::4] = alpha
                    last_row = row
                target = (y_out * self.width + x) * 4
                if rgb_rows:
                    self._copy_rgb_operation_row(scanline, target, operation, opacity)
                elif all_visible:
                    self._copy_over_row(scanline, target, alpha)
                else:
                    self._copy_alpha_row(scanline, target, opacity)
            self._png = None
            return

        def neighbors(point, start, length, output, limit):
            pos = start + (point + 0.5) * length / output - 0.5
            lo = max(start, 0)
            hi = min(start + length - 1, limit - 1)
            pos = min(hi, max(lo, pos))
            first = math.floor(pos)
            return first, min(hi, first + 1), pos - first

        if province_only and self.province is None:
            self.province = bytearray(self.width * self.height)
        if (not (linear or weighted) and operation is None and face == 0 and not blend
                and layer_pixels_native.nearest(self, source, raw, src, dest, (x, y, right, bottom), 0, 255)):
            self._png = None
            return
        resample_operation = None
        if operation is None and face == 0 and not blend:
            resample_operation = 0
        elif straight_alpha and type(operation) is int and type(opacity) is int:
            resample_operation = 2
        if (linear and not weighted and resample_operation is not None
                and layer_pixels_native.bilinear(self, source, raw, src, dest, (x, y, right, bottom),
                                                resample_operation, opacity if resample_operation else 255)):
            self._png = None
            return
        if (linear and not weighted and rgb_rows and operation == 4
                and 0 <= sx <= source.width - sw and 0 <= sy <= source.height - sh
                and (right - x) * (bottom - y) <= 256 * 1024):
            # Sample the clipped rectangle into a temporary RGBA buffer. This
            # reuses the regular bilinear sampler, including its native kernel.
            width = right - x
            sampled = LayerPixels(width, bottom - y)
            sampled.copy(source, src, (dx - x, dy - y, dw, dh), linear=True)
            self.independ("data")
            for iy in range(y, bottom):
                offset = (iy - y) * width * 4
                self._copy_rgb_operation_row(sampled.data[offset:offset + width * 4],
                                             (iy * self.width + x) * 4, operation, opacity)
            self._png = None
            return
        self.independ(plane)
        if (not (scaled or weighted) and pixel_blend is blend_layer_pixel
                and type(operation) is int and operation in _PS_BLEND):
            left, top = max(x, dx - sx), max(y, dy - sy)
            stop_x, stop_y = min(right, dx - sx + source.width), min(bottom, dy - sy + source.height)
            target_stride, source_stride = self.width * 4, source.width * 4
            target = top * target_stride + left * 4
            origin = (sy + top - dy) * source_stride + (sx + left - dx) * 4
            if layer_pixels_native.photoshop(self.data, target_stride, target, raw, source_stride, origin,
                                             stop_x - left, stop_y - top, operation, opacity):
                self._png = None
                return
        if linear:
            horizontal = []
            for ix in range(x, right):
                xa, xb, tx = neighbors(ix - dx, sx, sw, dw, source.width)
                horizontal.append((xa * 4, xb * 4, 1 - tx, tx))
            if (operation is None and face == 0 and not blend
                    and 0 <= sx <= source.width - sw and 0 <= sy <= source.height - sh):
                data = self.data
                source_stride = source.width * 4
                for iy in range(y, bottom):
                    ya, yb, ty = neighbors(iy - dy, sy, sh, dh, source.height)
                    upper, lower = ya * source_stride, yb * source_stride
                    top_weight = 1 - ty
                    target = (iy * self.width + x) * 4
                    for tap in horizontal:
                        (data[target], data[target + 1], data[target + 2], data[target + 3]) = _linear_rgba(
                            raw, upper, lower, tap, top_weight, ty)
                        target += 4
                self._png = None
                return
        elif weighted:
            if resample_operation is not None:
                # The Python bindings may come from an older SDK snapshot.
                weighted_resample = getattr(layer_pixels_native, "weighted_resample", None)
                if weighted_resample is not None and weighted_resample(
                        self, source, raw, (sx, sy, sw, sh), dest, (x, y, right, bottom), sampling,
                        resample_operation, opacity if resample_operation else 255):
                    self._png = None
                    return
            if is_area:
                horizontal = [_area_axis(ix - dx, sx, sw, dw) for ix in range(x, right)]
                vertical_axis = partial(_area_axis, start=sy, length=sh, output=dh)
            else:
                if sampling in (3, 5):
                    radius, kernel = 2, partial(_bicubic, sharpness=sharpness)
                else:
                    radius, kernel = _STRETCH_KERNELS[sampling & ~1]
                horizontal = [_kernel_axis(ix - dx, sx, sw, dw, source.width, radius, kernel)
                              for ix in range(x, right)]
                vertical_axis = partial(_kernel_axis, start=sy, length=sh, output=dh, limit=source.height,
                                        radius=radius, kernel=kernel)
            columns = sorted({column for weights in horizontal for column, _ in weights})
            horizontal_divisor, vertical_divisor = (sw, sh) if is_area else (1, 1)
            if columns and resample_operation is not None:
                samples = (columns[0], sy, columns[-1] - columns[0] + 1, sh)
                vertical_taps = (vertical_axis(row - dy) for row in range(y, bottom))
                if layer_pixels_native.weighted(
                        self, source, raw, (x, y, right, bottom), samples, horizontal, vertical_taps,
                        (horizontal_divisor, vertical_divisor), resample_operation,
                        opacity if resample_operation else 255):
                    self._png = None
                    return
        for iy in range(y, bottom):
            py = sy + (iy - dy) * sh // dh
            if not 0 <= py < source.height:
                continue
            if linear:
                ya, yb, ty = neighbors(iy - dy, sy, sh, dh, source.height)
                upper_row = ya * source.width * 4
                lower_row = yb * source.width * 4
                upper_weight = 1 - ty
            elif weighted:
                vertical = vertical_axis(iy - dy)
                # KRKRZ quantizes the vertical pass before filtering horizontally.
                passes = [(row * source.width * 4, weight) for row, weight in vertical]
                vertical_pixels = {}
                for column in columns:
                    offset = column * 4
                    samples = ((raw[base + offset:base + offset + 4], weight) for base, weight in passes)
                    vertical_pixels[column] = _weighted_pixel(samples, vertical_divisor)
            for ix in range(x, right):
                px = sx + (ix - dx) * sw // dw
                if not 0 <= px < source.width:
                    continue
                origin = py * source.width + px
                target = iy * self.width + ix
                if province_only:
                    self.province[target] = province[origin] if province else 0
                    continue
                a, b = origin * 4, target * 4
                if linear:
                    value = list(_linear_rgba(raw, upper_row, lower_row, horizontal[ix - x], upper_weight, ty))
                elif weighted:
                    samples = ((vertical_pixels[column], weight) for column, weight in horizontal[ix - x])
                    value = _weighted_pixel(samples, horizontal_divisor)
                else:
                    value = raw[a:a + 4]
                if operation is not None:
                    if pixel_blend is _operate and operation == 2 and not value[3]:
                        continue
                    if skip_empty_additive and value == b"\0\0\0\0":
                        # Empty pixels cannot change these destinations in an additive alpha copy.
                        if face in (1, 4) or self.data[b + 3] == 255 or self.data[b:b + 4] == value:
                            continue
                    self.data[b:b + 4] = pixel_blend(value, self.data[b:b + 4], operation, opacity, hold_alpha, face)
                elif face == 2:
                    self.data[b + 3] = value[3]
                elif face == 1:
                    self.data[b:b + 3] = value[:3]
                elif blend:
                    value = (*value[:3], value[3] * opacity // 255)
                    self.data[b:b + 4] = _over(value, self.data[b:b + 4])
                else:
                    self.data[b:b + 4] = value
        self._png = None

    def affine(self, source, src, matrix, *, clip=None, linear=False, ref_no_clip=False, clear=None,
               operation=None, opacity=255, hold_alpha=False, face=0, pixel_blend=_operate,
               report_bounds=False, draw=True):
        sx, sy, sw, sh = src
        a, b, c, d, tx, ty = matrix
        det = a * d - b * c
        if sw <= 0 or sh <= 0:
            return
        if sx < 0 or sy < 0 or sx + sw > source.width or sy + sh > source.height:
            raise TjsRuntimeError("Source rectangle is outside the bitmap")
        if not det or not math.isfinite(det) or not all(map(math.isfinite, matrix)):
            return
        corners = [(a * x + c * y + tx, b * x + d * y + ty)
                   for x in (-0.5, sw - 0.5) for y in (-0.5, sh - 0.5)]
        xs, ys = zip(*corners)
        if not all(map(math.isfinite, (*xs, *ys))):
            return
        left, top, right, bottom = self.bounds(clip)
        raw = bytes(source.data) if source is self else source.data
        if clear is not None:
            self.fill(clip or (0, 0, self.width, self.height), clear,
                      face=1 if hold_alpha else 0, hold_alpha=hold_alpha)
        if draw:
            self.independ("data")
        sample_bounds = source.bounds(None if ref_no_clip else src)
        source_left, source_top, source_right, source_bottom = sample_bounds
        bounds = (max(left, math.ceil(min(xs))), max(top, math.ceil(min(ys))),
                  min(right, math.floor(max(xs)) + 1), min(bottom, math.floor(max(ys)) + 1))
        if not draw or operation is None or pixel_blend is _operate or pixel_blend is blend_bitmap_pixel:
            handled, changed = layer_pixels_native.affine(
                self.data, (self.width, self.height), raw, (source.width, source.height), src, matrix,
                bounds, sample_bounds, det, linear=linear, hold_alpha=hold_alpha, operation=operation,
                opacity=opacity, face=face, bitmap_blend=pixel_blend is blend_bitmap_pixel, draw=draw,
                report_bounds=report_bounds)
            if handled:
                if draw:
                    self._png = None
                return changed
        left, top, right, bottom = bounds
        changed_left, changed_top, changed_right, changed_bottom = self.width, self.height, -1, -1
        for y in range(top, bottom):
            for x in range(left, right):
                u = (d * (x - tx) - c * (y - ty)) / det
                v = (a * (y - ty) - b * (x - tx)) / det
                if not (-0.5 <= u < sw - 0.5 and -0.5 <= v < sh - 0.5):
                    continue
                px, py = sx + math.floor(u + 0.5), sy + math.floor(v + 0.5)
                if not (source_left <= px < source_right and source_top <= py < source_bottom):
                    continue
                if report_bounds:
                    changed_left = min(changed_left, x)
                    changed_top = min(changed_top, y)
                    changed_right = max(changed_right, x)
                    changed_bottom = y
                if not draw:
                    continue
                if linear:
                    rx = min(source_right - 1, max(source_left, sx + u))
                    ry = min(source_bottom - 1, max(source_top, sy + v))
                    x0, y0 = math.floor(rx), math.floor(ry)
                    x1, y1 = min(x0 + 1, source_right - 1), min(y0 + 1, source_bottom - 1)
                    wx, wy = int((rx - x0) * 256), int((ry - y0) * 256)
                    wx, wy = wx + (wx >> 7), wy + (wy >> 7)
                    positions = [(iy * source.width + ix) * 4 for iy in (y0, y1) for ix in (x0, x1)]
                    result = []
                    for ul, ur, ll, lr in zip(*(raw[start:start + 4] for start in positions)):
                        upper = (ul * (256 - wx) + ur * wx) >> 8
                        lower = (ll * (256 - wx) + lr * wx) >> 8
                        result.append((upper * (256 - wy) + lower * wy) >> 8)
                    value = bytes(result)
                else:
                    offset = (py * source.width + px) * 4
                    value = raw[offset:offset + 4]
                offset = (y * self.width + x) * 4
                if operation is not None:
                    self.data[offset:offset + 4] = pixel_blend(
                        value, self.data[offset:offset + 4], operation, opacity, hold_alpha, face)
                elif hold_alpha:
                    self.data[offset:offset + 3] = value[:3]
                else:
                    self.data[offset:offset + 4] = value
        if draw:
            self._png = None
        if report_bounds and changed_right >= 0:
            # The scanline end is exclusive, but KRKRZ adds one more column to its update rectangle.
            return changed_left, changed_top, changed_right + 2, changed_bottom + 1

    def grayscale(self, clip=None):
        x, y, right, bottom = self.bounds(clip)
        if x >= right or y >= bottom:
            return
        self.independ("data")
        stride = self.width * 4
        if layer_pixels_native.grayscale(self.data, stride, y * stride + x * 4, right - x, bottom - y):
            self._png = None
            return
        for row in range(y, bottom):
            for offset in range((row * self.width + x) * 4, (row * self.width + right) * 4, 4):
                r, g, b = self.data[offset:offset + 3]
                gray = (54 * r + 183 * g + 19 * b) >> 8
                self.data[offset:offset + 3] = bytes([gray]) * 3
        self._png = None

    def gamma(self, channels, clip=None, additive=False):
        left, top, right, bottom = self.bounds(clip)
        if left >= right or top >= bottom:
            return
        if all((gamma, low, high) == (1, 0, 255) for gamma, low, high in channels):
            return
        tables = gamma_tables(channels)
        self.independ("data")
        stride = self.width * 4
        if len(tables) == 3 and layer_pixels_native.gamma(self.data, stride, top * stride + left * 4,
                                                           right - left, bottom - top, b"".join(tables), additive):
            self._png = None
            return
        if additive:
            for y in range(top, bottom):
                for offset in range((y * self.width + left) * 4, (y * self.width + right) * 4, 4):
                    alpha = self.data[offset + 3]
                    if not alpha:
                        continue
                    alpha_weight = alpha + (alpha >> 7)
                    reciprocal = min(32767, 65536 // alpha)
                    for channel, table in enumerate(tables):
                        color = self.data[offset + channel]
                        straight = color if alpha == 255 else min(255, reciprocal * color >> 8)
                        extra = max(0, color - alpha)
                        self.data[offset + channel] = min(255, (table[straight] * alpha_weight >> 8) + extra)
        else:
            for y in range(top, bottom):
                start = (y * self.width + left) * 4
                end = (y * self.width + right) * 4
                if 0 not in self.data[start + 3:end:4]:
                    for channel, table in enumerate(tables):
                        self.data[start + channel:end:4] = self.data[start + channel:end:4].translate(table)
                else:
                    for offset in range(start, end, 4):
                        if self.data[offset + 3]:
                            for channel, table in enumerate(tables):
                                self.data[offset + channel] = table[self.data[offset + channel]]
        self._png = None

    def box_blur(self, radius_x, radius_y, clip=None, alpha_weighted=True, *, cache=None, workspace=None):
        left, top, right, bottom = self.bounds(clip)
        if left >= right or top >= bottom or not (radius_x or radius_y):
            return
        key = None
        if (cache is not None and (left, top, right, bottom) == (0, 0, self.width, self.height)
                and type(radius_x) is int and type(radius_y) is int and type(alpha_weighted) is bool
                and type(self.data) is bytearray and len(self.data) == self.width * self.height * 4):
            self.sync_native()
            key = cache.box_blur_key(self.data, self.width, self.height,
                                     abs(radius_x), abs(radius_y), alpha_weighted)
            if key is not None:
                result = cache._lookup(key)
                if result is not None:
                    self.writable_data()[:] = result
                    return
        # A clip limits the writes. Source samples still come from the bitmap
        # on either side of that clip, truncated only at the image boundary.
        source = key[2] if key is not None else self.data
        if not self.independ("data") and key is None:
            source = workspace.snapshot(source) if workspace is not None else bytes(source)
        radius_x, radius_y, use_fixed_point = box_blur_radii(self.width, self.height, radius_x, radius_y)
        if layer_pixels_native.box_blur(self.data, source, self.width, self.height, (left, top, right, bottom),
                                        radius_x, radius_y, alpha_weighted, use_fixed_point, workspace=workspace):
            self._png = None
            if key is not None:
                cache._store(key, self.data, len(self.data))
            return
        first_column = max(0, left - radius_x)
        last_column = min(self.width, right + radius_x)
        window_width, window_height = 2 * radius_x + 1, 2 * radius_y + 1
        max_count = min(window_width, self.width) * min(window_height, self.height)
        # Space out each channel so integer addition and normalization operate
        # on a whole row without carrying into adjacent channels.
        fraction_bytes = 2 if use_fixed_point else ((256 * max_count**2).bit_length() + 7) // 8
        lane_bytes = fraction_bytes + 1
        row_bytes = (last_column - first_column) * 4
        opaque = all(source[start + 3:start + row_bytes:4].count(255) == row_bytes // 4
                     for y in range(max(0, top - radius_y), min(self.height, bottom + radius_y))
                     for start in ((y * self.width + first_column) * 4,))
        channel_count = 3 if opaque else 4
        pixel_bits = lane_bytes * channel_count * 8
        numerator = 1 << (8 * fraction_bytes)
        padded = bytearray((last_column - first_column) * channel_count * lane_bytes)

        # Keep one previously packed source row when its byte comparison is cheap.
        reuse_rows = 128 <= row_bytes and len(padded) <= 64 * 1024
        previous_input = previous_packed = None

        def pack_row(y):
            nonlocal previous_input, previous_packed
            offset = (y * self.width + first_column) * 4
            pixels = source[offset:offset + row_bytes]
            if reuse_rows and pixels == previous_input:
                return previous_packed
            if reuse_rows:
                previous_input = pixels
            if opaque:
                for channel in range(3):
                    padded[channel * lane_bytes::3 * lane_bytes] = pixels[channel::4]
            else:
                if alpha_weighted:
                    pixels = _weight_blur_row(pixels, False)
                padded[::lane_bytes] = pixels
            packed = int.from_bytes(padded, "little")
            if reuse_rows:
                previous_packed = packed
            return packed

        cached_rows = min(window_height, self.height)
        if cached_rows * len(padded) <= 1024 * 1024:
            # Reuse rows when they leave the rolling window. Bound the cache
            # so large radii cannot keep a second expanded image in memory.
            pack_row = lru_cache(maxsize=cached_rows)(pack_row)

        def horizontal_count(x):
            return min(self.width, x + radius_x + 1) - max(0, x - radius_x)

        spans = []
        shift = (left - first_column + radius_x) * pixel_bits
        for columns, span in groupby(range(left, right), key=horizontal_count):
            length = sum(1 for _ in span)
            span_bytes = length * channel_count * lane_bytes
            mask = (1 << (length * pixel_bits)) - 1
            ones = mask // ((1 << (lane_bytes * 8)) - 1)
            spans.append((columns, shift, mask, ones, span_bytes))
            shift += length * pixel_bits

        first_row = max(0, top - radius_y)
        last_row = min(self.height, top + radius_y + 1)
        vertical = sum(pack_row(y) for y in range(first_row, last_row))
        dest_row_bytes = (right - left) * 4

        @lru_cache(maxsize=16)
        def normalize_rows(rows):
            steps = []
            for columns, shift, mask, ones, span_bytes in spans:
                count = columns * rows
                # Match the truncated fixed-point reciprocal for small windows.
                reciprocal = numerator // count if use_fixed_point else (numerator + count - 1) // count
                bias = (count >> 1) * ones
                alpha = ((255 * count + (count >> 1)) * reciprocal) // numerator
                steps.append((shift, mask, bias, reciprocal, span_bytes, alpha))
            return steps

        same_window = False
        for y in range(top, bottom):
            if not same_window:
                rows = last_row - first_row
                totals = _horizontal_box_sum(vertical, window_width, pixel_bits)
                pieces = []
                for shift, mask, bias, reciprocal, span_bytes, alpha in normalize_rows(rows):
                    total = ((totals >> shift) & mask) + bias
                    scaled = (total * reciprocal).to_bytes(span_bytes, "little")
                    values = scaled[fraction_bytes::lane_bytes]
                    if opaque:
                        if alpha_weighted and alpha != 255:
                            values = values.translate(_blur_alpha_table(alpha, True))
                        pixels = bytearray(len(values) // 3 * 4)
                        for channel in range(3):
                            pixels[channel::4] = values[channel::3]
                        pixels[3::4] = bytes((alpha,)) * (len(values) // 3)
                        values = pixels
                    pieces.append(values)
                pixels = b"".join(pieces)
                if alpha_weighted and not opaque:
                    pixels = _weight_blur_row(pixels, True)
            offset = (y * self.width + left) * 4
            self.data[offset:offset + dest_row_bytes] = pixels
            advance_first = y - radius_y >= 0
            advance_last = last_row < self.height
            # Equal entering and leaving contributions preserve both the row
            # count and the sum. A fully clamped window also keeps both.
            if reuse_rows and advance_first == advance_last:
                if advance_first:
                    leaving = pack_row(first_row)
                    entering = pack_row(last_row)
                    same_window = entering == leaving
                    if not same_window:
                        vertical += entering - leaving
                    first_row += 1
                    last_row += 1
                else:
                    same_window = True
            else:
                same_window = False
                if advance_first:
                    vertical -= pack_row(first_row)
                    first_row += 1
                if advance_last:
                    vertical += pack_row(last_row)
                    last_row += 1
        self._png = None
        if key is not None:
            cache._store(key, self.data, len(self.data))

    def png(self, *, fast=False):
        self.sync_native()
        """Encode the RGBA plane, with lighter compression for display frames."""
        if self._png is None or (self._png[0] and not fast):
            def chunk(tag, body):
                return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

            pitch = self.width * 4
            rows = b"".join(b"\0" + self.data[i:i + pitch] for i in range(0, len(self.data), pitch))
            header = struct.pack(">IIBBBBB", self.width, self.height, 8, 6, 0, 0, 0)
            png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            png += chunk(b"IDAT", zlib.compress(rows, 1 if fast else -1)) + chunk(b"IEND", b"")
            self._png = (fast, png)
        return self._png[1]

    def bmp(self, bits=32):
        bytes_per_pixel = bits // 8
        stride = (self.width * bytes_per_pixel + 3) & ~3
        data = bytearray(stride * self.height)
        palette = b""
        if bits == 8:
            palette = bytes(component for blue in range(6) for green in range(7) for red in range(6)
                            for component in (blue * 255 // 5, green * 255 // 6, red * 255 // 5, 0))
            palette += bytes(16)
            if not layer_pixels_native.bmp_dither(data, self.data, self.width, self.height, stride):
                def quantize(value, levels, threshold):
                    whole, rest = divmod(value * levels, 255)
                    return whole + (rest * 16 > threshold * 255)

                for y in range(self.height):
                    pos = y * self.width * 4
                    row = self.data[pos:pos + self.width * 4]
                    start = (self.height - 1 - y) * stride
                    j = y % 4
                    for x in range(self.width):
                        i = x % 4
                        red, green, blue = row[4 * x:4 * x + 3]
                        r = quantize(red, 5, _BMP_DITHER[(i + 1) % 2][(j + 1) % 2])
                        g = quantize(green, 6, _BMP_DITHER[i][(j + 1) % 2])
                        b = quantize(blue, 5, _BMP_DITHER[i][j])
                        data[start + x] = r + 6 * g + 42 * b
        else:
            for y in range(self.height):
                pos = y * self.width * 4
                row = self.data[pos:pos + self.width * 4]
                start = (self.height - 1 - y) * stride
                end = start + self.width * bytes_per_pixel
                for target, source in enumerate((2, 1, 0, 3)[:bytes_per_pixel]):
                    data[start + target:end:bytes_per_pixel] = row[source::4]
        offset = 54 + len(palette)
        header = struct.pack("<2sIHHI", b"BM", offset + len(data), 0, 0, offset)
        info = struct.pack("<IiiHHIIiiII", 40, self.width, self.height, 1, bits, 0, 0, 0, 0, 0, 0)
        return header + info + palette + data
