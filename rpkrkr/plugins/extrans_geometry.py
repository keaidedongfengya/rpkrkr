"""Integer vertices and scanline interpolation used by the rotating transitions."""

from functools import lru_cache
from math import cos, pi, sin
from struct import pack, unpack


def _float32(value):
    return unpack("=f", pack("=f", value))[0]


_RIPPLE_XY = tuple((int(cos(angle) * 2048 + 0.5), int(sin(angle) * 2048 + 0.5))
                   for angle in (_float32((31.5 - i) * pi / 64) for i in range(32)))


@lru_cache(maxsize=4)
def _ripple_waveform(period):
    values = []
    for i in range(period):
        angle = _float32(i * (-2 * pi / period))
        wave = _float32((sin(angle) + sin(_float32(angle * 2 - 2)) * 0.2) / 1.19)
        values.append(int(min(1, _float32(wave * wave)) * 2048 + 0.5))
    return tuple(values)


def _rotation_vertices(size, angle, scale, source_center, destination_center, stretch=1):
    width, height = size
    angle = _float32(angle)
    c, s = _float32(cos(angle) * scale), _float32(sin(angle) * scale)
    sx, sy = source_center
    dx, dy = destination_center
    return tuple((int((x - sx) * c + (y - sy) * s + dx),
                  int((-(x - sx) * s + (y - sy) * c) * stretch + dy))
                 for x, y in ((0, 0), (width - 1, 0), (0, height - 1)))


def _quotient(value, divisor):
    return value // divisor if value >= 0 else -(-value // divisor)


def _rotate_line(size, points, row):
    """Sample a scanline through the integer parallelogram using 16.16 steps."""
    p, q, r = points
    corners = (p, q, (q[0] - p[0] + r[0], q[1] - p[1] + r[1]), r)
    ys = tuple(v[1] for v in corners)
    top, bottom = min(range(4), key=ys.__getitem__), max(range(4), key=ys.__getitem__)
    start_row = max(0, ys[top])
    if not start_row <= row <= ys[bottom]:
        return None
    width, height = size
    w, h = width << 16, height << 16
    src = ((0, 0), (w - 1, 0), (w - 1, h - 1), (0, h - 1))

    def edge(direction):
        a = top
        b = (a + direction) & 3
        while b != bottom and (ys[b] < row or ys[b] == start_row):
            a, b = b, (b + direction) & 3
        lines = ys[b] - ys[a] + 1
        offset = row - ys[a]
        dx = _quotient((corners[b][0] - corners[a][0]) << 16, lines)
        sx, sy = src[a]
        if sx != src[b][0]:
            sx += _quotient(w if sx == 0 else -w, lines) * offset
        if sy != src[b][1]:
            sy += _quotient(h if sy == 0 else -h, lines) * offset
        return corners[a][0] + (dx * offset >> 16), sx, sy

    left, right = edge(-1), edge(1)
    if left[0] > right[0]:
        left, right = right, left
    begin, sx, sy = left
    end, ex, ey = right
    count = end - begin + 1
    return begin, end + 1, sx, sy, _quotient(ex - sx + 1, count), _quotient(ey - sy + 1, count)
