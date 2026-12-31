"""RGBA scanline rendering for extrans on Ren'Py's software renderer."""

from array import array
from functools import lru_cache
from itertools import groupby, repeat
from math import atan2, hypot, pi, sin
from sys import byteorder

from ..tjs import layer_pixels_native
from .extrans_geometry import _RIPPLE_XY, _float32, _ripple_waveform, _rotate_line


# The KiriKiri 2 opacity table truncates a floating-point quotient. These
# entries round just below the integer quotient in the original C formula.
_OPACITY_ROUND_DOWN = frozenset(source * 256 + dest for source, dest in (
    (30, 17), (30, 51), (30, 68), (30, 136), (30, 221), (102, 85), (51, 153),
))


@lru_cache(maxsize=1)
def _opacity_table():
    return bytes(
        255 if not dest else (65025 * source // (255 * (source + dest) - source * dest)
                              - (source * 256 + dest in _OPACITY_ROUND_DOWN))
        for source in range(256) for dest in range(256)
    )


def rgba_words(data):
    pixels = array("I")
    pixels.frombytes(data)
    if byteorder == "big":
        pixels.byteswap()
    return pixels


def _mix(first, second, ratio, opacity_table=None):
    if first == second or (not ratio and opacity_table is None):
        return first
    a, b = first >> 24, second >> 24
    if opacity_table is not None:
        ratio += ratio > 127
    result_alpha = a + ((b - a) * ratio >> 8)
    if opacity_table is not None:
        ratio = opacity_table[((b * ratio) & 0xFF00) + (a * (256 - ratio) >> 8)]
    mask_rb = 0xFF00FF
    rb1, rb2 = first & mask_rb, second & mask_rb
    g1, g2 = first & 0xFF00, second & 0xFF00
    return (result_alpha << 24 | (rb1 + ((rb2 - rb1) * ratio >> 8)) & mask_rb
            | (g1 + ((g2 - g1) * ratio >> 8)) & 0xFF00)


def _ripple_mix(first, second, ratio):
    # The native MMX kernel uses signed pmulhw followed by a one-bit shift.
    result = 0
    for shift in (0, 8, 16, 24):
        a, b = first >> shift & 255, second >> shift & 255
        result |= max(0, a + (((b - a) * ratio >> 9) << 1)) << shift
    return result


@lru_cache(maxsize=4096)
def _turn_line(phase, row):
    q = min(phase, 63 - phase) ** 2 // 31
    d = int(sin(q * pi / 64) * 4)
    ax, ay = (q - d, 63 - q - d) if phase < 32 else (q + d, 63 - q + d)
    bx, by = 63 - ax, 63 - ay

    def edge(x, y, first):
        if row <= y:
            return x * row // y if y else first
        return x + (63 - x) * (row - y) // (63 - y)

    left = edge(ax, ay, 0)
    right = max(left, edge(bx, by, 63))
    sx, sy = (0, 63 * row // max(1, ay)) if row <= ay else (63 * (row - ay) // (63 - ay), 63)
    ex, ey = ((63 * row // by if by else 63), 0) if row <= by else (63, 63 * (row - by) // (63 - by))
    dx = int((ex - sx) * 65536 / max(1, right - left))
    dy = int((ey - sy) * 65536 / max(1, right - left))
    return left, right, sx << 16, sy << 16, dx, dy


_GLOSS = (0, 0, 0, 0, 16, 48, 80, 128, 192, 128, 80, 48, 16)


@lru_cache(maxsize=2)
def _ripple_directions(size, center, roundness):
    w, h = size
    cx, cy = center
    width = max(cx, w - cx)
    height = max(cy, h - cy)
    grid = array("I")
    roundness = _float32(roundness)
    for y in range(height):
        yy = _float32((y + 0.5) * roundness)
        factor = _float32(1 / yy)
        grid.extend(int(hypot(x + 0.5, yy)) * 32 + int(atan2(_float32((x + 0.5) * factor), 1) * 64 / pi)
                    for x in range(width))
    return grid


def _turn_spans(phase, bounds):
    left, top, right, bottom = bounds
    for y in range(top, bottom):
        yield from _turn_row(phase, left, right, y)


def _turn_row(phase, left, right, y):
    tile_y, row = divmod(y, 64)
    for x in range(left // 64 * 64, right, 64):
        n = min(63, max(0, phase - 2 * (x // 64 - tile_y)))
        start, stop = max(x, left), min(x + 64, right)
        if n in (0, 63):
            yield y, start, stop, start << 16, y << 16, 65536, 0, n >= 32, 0
        else:
            a, b, sx, sy, dx, dy = _turn_line(n, row)
            first, last = max(start, x + a), min(stop, x + b + 1)
            if first < last:
                local = first - x - a
                yield (y, first, last, (x << 16) + sx + local * dx, ((tile_y * 64) << 16) + sy + local * dy,
                       dx, dy, n >= 32, _GLOSS[n] if n < len(_GLOSS) else 0)


def _rotation_spans(layers, size, bounds):
    left, top, right, bottom = bounds
    for y in range(top, bottom):
        for plane, points in layers:
            span = _rotate_line(size, points, y)
            if span is None:
                continue
            begin, end, sx, sy, dx, dy = span
            start, stop = max(left, begin), min(right, end)
            if start < stop:
                span_start = start - begin
                yield y, start, stop, sx + dx * span_start, sy + dy * span_start, dx, dy, plane, 0


def _ripple_moves(drift, phase, period):
    waveform = _ripple_waveform(period)
    power = int(drift * 1024)
    for position in range(period):
        strength = waveform[(position + phase) % period] * power >> 10
        yield from ((u * strength >> 22, v * strength >> 22) for u, v in _RIPPLE_XY)


def render_pixels(effect, state, old, new, size, origin):
    width, height = size
    w, h = state["size"]
    ox, oy = origin
    left, top, right, bottom = max(0, -ox), max(0, -oy), min(w, width - ox), min(h, height - oy)
    output = array("I", old)
    if left >= right or top >= bottom:
        return old.tobytes() if byteorder == "little" else _rgba_bytes(output)
    ratio = int(state["blend"] * 256)
    color = sum(value << shift for shift, value in zip((0, 8, 16, 24), state["color"]))
    params = state["effect"]
    mode = effect.mode
    bounds, effect_size = (left, top, right, bottom), (w, h)
    opacity_table = _opacity_table() if effect.layer_type == 2 and mode == "wave" else None

    def read(frame, x, y):
        x, y = x + ox, y + oy
        return frame[y * width + x] if 0 <= x < width and 0 <= y < height else 0

    def mixed(x, y):
        return _mix(read(old, x, y), read(new, x, y), ratio, opacity_table)

    def write_row(y, values):
        start = (y + oy) * width + ox + left
        output[start:start + right - left] = array("I", values)

    if mode == "wave":
        amplitude, frequency = params[:2]
        columns = range(left, right)
        def wave_rows():
            for y in range(top, bottom):
                yield y, -int(sin((y - h // 2) * frequency) * amplitude)

        rows = wave_rows()
        if layer_pixels_native.mapped_axes_fit(right - left, bottom - top):
            rows = tuple(rows)
            if layer_pixels_native.mapped_lerp(output, old, new, size, (left, top, right, bottom), origin,
                                              w, columns, rows, color, ratio, coverage=opacity_table):
                return _rgba_bytes(output)
        for y, shift in rows:
            write_row(y, (mixed(x + shift, y) if 0 <= x + shift < w else color for x in columns))
    elif mode == "mosaic":
        block, x0, y0 = params[:3]
        columns = tuple(min(w - 1, max(0, (x - x0) // block * block + x0 + block // 2))
                        for x in range(left, right))
        rows = ((min(h - 1, max(0, (y - y0) // block * block + y0 + block // 2)), 0)
                for y in range(top, bottom))
        if layer_pixels_native.mapped_axes_fit(right - left, bottom - top):
            rows = tuple(rows)
            if layer_pixels_native.mapped_lerp(output, old, new, size, (left, top, right, bottom), origin,
                                              w, columns, rows, color, ratio, coverage=None, sample_block=block):
                return _rgba_bytes(output)
        runs = (tuple((x, sum(1 for _ in group)) for x, group in groupby(columns))
                if block > 1 and layer_pixels_native.mapped_axes_fit(len(columns), 0) else ())
        for y, (sy, _) in enumerate(rows, top):
            if y == top or sy != last_sy:
                if runs:
                    scan = array("I")
                    for sx, count in runs:
                        scan.extend(repeat(mixed(sx, sy), count))
                else:
                    scan = array("I", (mixed(sx, sy) for sx in columns))
                last_sy = sy
            start = (y + oy) * width + ox + left
            output[start:start + right - left] = scan
    elif mode == "turn":
        phase = params[0]
        white = 0xFFFFFFFF if effect.layer_type == 1 else 0x00FFFFFF
        if layer_pixels_native.extrans_spans(output, old, new, size, bounds, origin, effect_size, color, white,
                                            wrap=True, spans=_turn_spans(phase, bounds)):
            return _rgba_bytes(output)
        for y in range(top, bottom):
            scan = []
            for x in range(left, right):
                tile_x, tile_y = x // 64, y // 64
                n = min(63, max(0, phase - 2 * (tile_x - tile_y)))
                frame = new if n >= 32 else old
                pixel = color
                if n in (0, 63):
                    pixel = read(frame, x, y)
                else:
                    start, end, sx, sy, dx, dy = _turn_line(n, y % 64)
                    local = x % 64 - start
                    if 0 <= local <= end - start:
                        sample_x = tile_x * 64 + ((sx + dx * local) >> 16)
                        sample_y = tile_y * 64 + ((sy + dy * local) >> 16)
                        # The native scanline sampler uses a linear offset.
                        # Resolve it within the frozen bitmap before reading.
                        sample_y, sample_x = divmod(sample_y * w + sample_x, w)
                        if 0 <= sample_y < h:
                            pixel = read(frame, sample_x, sample_y)
                            if n < len(_GLOSS) and _GLOSS[n]:
                                pixel = _mix(pixel, white, _GLOSS[n])
                scan.append(pixel)
            write_row(y, scan)
    elif mode == "ripple":
        drift, phase, period, roundness = params
        center = state["centers"][:2]
        cx, cy = center
        transparent = effect.layer_type in (2, 12)
        margin = (int(drift) + 2) & ~1

        def steps():
            grid = _ripple_directions(effect_size, center, roundness)
            moves = array("i", (step for pair in _ripple_moves(drift, phase, period) for step in pair))
            return grid, moves

        if layer_pixels_native.extrans_ripple(output, old, new, size, bounds, origin, effect_size, center, ratio,
                                             transparent=transparent, margin=margin, period=period, steps=steps):
            return _rgba_bytes(output)
        grid = _ripple_directions(effect_size, center, roundness)
        moves = tuple(_ripple_moves(drift, phase, period))
        mask = period * 32 - 1
        grid_width = max(cx, w - cx)
        for y in range(top, bottom):
            row = (cy - y - 1 if y < cy else y - cy) * grid_width
            scan = []
            for x in range(left, right):
                column = cx - x - 1 if x < cx else x - cx
                dx, dy = moves[grid[row + column] & mask]
                sx = abs(x + dx if x < cx else x - dx)
                sy = abs(y + dy if y < cy else y - dy)
                sx, sy = min(sx, 2 * w - sx - 1), min(sy, 2 * h - sy - 1)
                if transparent and margin <= x < w - margin and margin <= y < h - margin:
                    scan.append(_ripple_mix(read(old, sx, sy), read(new, sx, sy), ratio))
                else:
                    pixel = mixed(sx, sy)
                    scan.append(pixel & 0xFFFFFF if transparent else pixel)
            write_row(y, scan)
    else:
        centers = state["centers"]
        first, second = state["first"], state["second"]
        layers = [(0, (first[:2], first[2:], centers[:2])), (1, (second[:2], second[2:], centers[2:]))]
        if mode == "rotatevanish" or (mode == "rotateswap" and state["blend"] < 0.5):
            layers.reverse()
        if layer_pixels_native.extrans_spans(output, old, new, size, bounds, origin, effect_size, color, 0,
                                            wrap=False, spans=_rotation_spans(layers, effect_size, bounds)):
            return _rgba_bytes(output)
        for y in range(top, bottom):
            scan = [color] * (right - left)
            for plane, points in layers:
                frame = new if plane else old
                span = _rotate_line(effect_size, points, y)
                if span is None:
                    continue
                begin, end, sx, sy, dx, dy = span
                start = max(left, begin)
                sx += dx * (start - begin)
                sy += dy * (start - begin)
                for x in range(start, min(right, end)):
                    scan[x - left] = read(frame, sx >> 16, sy >> 16)
                    sx += dx
                    sy += dy
            write_row(y, scan)
    return _rgba_bytes(output)


def _rgba_bytes(pixels):
    if byteorder == "big":
        pixels.byteswap()
    return pixels.tobytes()
