"""The KiriKiri 2 Layer.perspectiveCopy extension."""

import math
from struct import Struct

from ..tjs.layer_pixels_native import perspective_spans

from . import PythonPlugin
from .tjs import TjsRuntimeError, to_num
from .agg_raster import _clip_polygon, _coverage_spans, _scanlines, _subpixel
from .legacy_layer import _layer_pixels, _redraw_pixels
from .legacy_parsers import require


def _quad_transform(corners):
    x0, y0, x1, y1, x2, y2, x3, y3 = corners
    dx1, dy1, dx2, dy2 = x1 - x3, y1 - y3, x2 - x3, y2 - y3
    sx, sy = x0 - x1 - x2 + x3, y0 - y1 - y2 + y3
    determinant = dx1 * dy2 - dx2 * dy1
    if not determinant:
        return None
    g = (sx * dy2 - dx2 * sy) / determinant
    h = (dx1 * sy - sx * dy1) / determinant
    return x1 - x0 + g * x1, x2 - x0 + h * x2, x0, y1 - y0 + g * y1, y2 - y0 + h * y2, y0, g, h


_HERMITE = tuple(int((n / 256) ** 2 * (3 - 2 * n / 256) * 16384 + 0.5) for n in range(256))


def _sample(data, width, height, x, y):
    ix, fx = divmod(x - 128, 256)
    iy, fy = divmod(y - 128, 256)
    if not (fx or fy):
        if not (0 <= ix < width and 0 <= iy < height):
            return 0, 0, 0, 0
        offset = (iy * width + ix) * 4
        r, g, b, a = data[offset:offset + 4]
        return min(r, a), min(g, a), min(b, a), a
    wx, wy = _HERMITE[fx], _HERMITE[fy]
    color = [8192, 8192, 8192, 8192]
    for sy, v in ((iy, 16384 - wy), (iy + 1, wy)):
        if not 0 <= sy < height:
            continue
        for sx, u in ((ix, 16384 - wx), (ix + 1, wx)):
            if not 0 <= sx < width:
                continue
            weight = (u * v + 8192) >> 14
            offset = (sy * width + sx) * 4
            for channel in range(4):
                color[channel] += data[offset + channel] * weight
    alpha = min(255, color[3] >> 14)
    return *(min(alpha, amount >> 14) for amount in color[:3]), alpha


def _fixed_step(start, end, length):
    step, remainder = divmod(end - start - 1, length)
    remainder += 1
    return (start + i * step + ((i + 1) * remainder - 1) // length for i in range(length))


def _premultiplied_blend(dst, index, pixel, cover):
    if not pixel[3]:
        return
    opacity = (pixel[3] * (cover + 1)) >> 8
    if opacity == 255:
        dst[index:index + 4] = bytes(pixel)
        return
    inverse = 255 - opacity
    for c in range(3):
        dst[index + c] = min(255, (dst[index + c] * inverse + pixel[c] * (cover + 1)) >> 8)
    dst[index + 3] = 255 - ((inverse * (255 - dst[index + 3])) >> 8)


def _projected_segments(transform, source_rect, row, leftmost, end):
    a, b, c, d, e, f, g, h = transform
    left, top, width, height = source_rect
    y = row + 0.5
    dy = y - f
    yu, yv = d - g * y, e - h * y

    def coordinates(x):
        dx = x - c
        xu, xv = a - g * x, b - h * x
        determinant = xu * yv - xv * yu
        if not determinant:
            return None
        u = (dx * yv - xv * dy) / determinant
        v = (xu * dy - dx * yu) / determinant
        sx, sy = left + u * width, top + v * height
        if math.isfinite(sx * 256) and math.isfinite(sy * 256):
            return _subpixel(sx), _subpixel(sy)

    for start in range(leftmost, end, 16):
        count = min(16, end - start)
        # AGG resynchronizes before decrementing the final partial segment.
        steps = min(16, end - start + (start != leftmost))
        begin, finish = coordinates(start + 0.5), coordinates(start + steps + 0.5)
        if begin is not None and finish is not None:
            yield start, count, steps, begin, finish


_PERSPECTIVE_SEGMENT = Struct("<I4iBB2x16s")


def _packed_spans(vertices, transform, source_rect, width, height, limit):
    packet = bytearray()
    for row, spans in _coverage_spans(vertices):
        if not 0 <= row < height:
            return None
        leftmost = max(0, spans[0][0])
        end = min(width, spans[-1][1])
        if leftmost >= end:
            continue
        # Refuse large packets before allocating a row or running its projection.
        if len(packet) + ((end - leftmost + 15) // 16) * _PERSPECTIVE_SEGMENT.size > limit:
            return None
        coverage = bytearray(end - leftmost)
        for first, last, opacity in spans:
            first, last = max(first, leftmost), min(last, end)
            if first < last:
                coverage[first - leftmost:last - leftmost] = bytes((opacity,)) * (last - first)
        for start, count, steps, begin, finish in _projected_segments(transform, source_rect, row, leftmost, end):
            i = start - leftmost
            packet.extend(_PERSPECTIVE_SEGMENT.pack(row * width + start, *begin, *finish,
                                                    count, steps, bytes(coverage[i:i + count])))
    return packet


def install(context):
    def perspective_copy(layer, args):
        require(args, 13, "Layer.perspectiveCopy")
        target = _layer_pixels(context, layer)
        source = _layer_pixels(context, args[0])
        left, top, width, height = map(to_num, args[1:5])
        corners = tuple(map(to_num, args[5:13]))
        if not all(map(math.isfinite, (left, top, width, height, *corners))):
            raise TjsRuntimeError("Invalid perspective coordinates")
        transform = _quad_transform(corners)
        if transform is None or not width or not height or not all(map(math.isfinite, transform)):
            return
        min_x = max(0, math.floor(min(corners[::2])))
        max_x = min(target.width, math.ceil(max(corners[::2])))
        min_y = max(0, math.floor(min(corners[1::2])))
        max_y = min(target.height, math.ceil(max(corners[1::2])))
        if min_x >= max_x or min_y >= max_y:
            return
        fixed = tuple(map(_subpixel, corners))
        vertices = list(zip(fixed[::2], fixed[1::2]))
        vertices[2], vertices[3] = vertices[3], vertices[2]
        vertices = _clip_polygon(vertices, target.width * 256, target.height * 256)
        if len(vertices) < 3:
            return
        samples = bytes(source.data) if source is target else source.data
        output = target.writable_data()
        source_rect = left, top, width, height
        work = (max_x - min_x) * (max_y - min_y)
        if not perspective_spans(output, samples, (target.width, target.height), (source.width, source.height),
                                 work, lambda limit: _packed_spans(vertices, transform, source_rect,
                                                                   target.width, target.height, limit)):
            for row, coverage in _scanlines(vertices):
                end = min(target.width, max(coverage) + 1)
                leftmost = max(0, min(coverage))
                for start, count, steps, begin, finish in _projected_segments(transform, source_rect, row, leftmost, end):
                    xs = _fixed_step(begin[0], finish[0], steps)
                    ys = _fixed_step(begin[1], finish[1], steps)
                    for column, sx, sy in zip(range(start, start + count), xs, ys):
                        cover = coverage.get(column, 0)
                        if cover:
                            pixel = _sample(samples, source.width, source.height, sx, sy)
                            _premultiplied_blend(output, (row * target.width + column) * 4, pixel, cover)
        _redraw_pixels(context, layer, target, (min_x, min_y, max_x - min_x, max_y - min_y))

    context.method("Layer.perspectiveCopy", perspective_copy)


PLUGINS = (PythonPlugin("perspective.dll", install),)
