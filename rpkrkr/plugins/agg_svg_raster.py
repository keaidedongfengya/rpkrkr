"""Rasterize AGG SVG fills and strokes into RGBA layer pixels."""

from math import acos, atan2, cos, isfinite, pi, sin, sqrt, tau

from .agg_raster import _clip_polygon, _coverage_spans, _subpixel
from .agg_svg_geometry import _IDENTITY, _number, _numbers, _path_segments, _transforms


# Curve subdivision follows Anti-Grain Geometry.
# Copyright (C) 2002-2005 Maxim Shemanarev (http://www.antigrain.com)
# Permission to copy, use, modify, sell and distribute this software is granted
# provided this copyright notice appears in all copies. This software is
# provided "as is" without express or implied warranty, and with no claim as to
# its suitability for any purpose.
def _curve_inner(points, tolerance, angle, depth=0):
    """Return the intermediate points of a subdivided quadratic or cubic Bézier."""
    if depth > 32:
        return
    start, end = points[0], points[-1]
    control = points[1:-1]
    chord = end - start
    chord_sq = chord.real ** 2 + chord.imag ** 2
    deviations = [abs(((p - end).conjugate() * chord).imag) for p in control]
    between = tuple((a + b) * 0.5 for a, b in zip(points, points[1:]))
    if any(distance > 1e-30 for distance in deviations):
        if sum(deviations) ** 2 <= tolerance * chord_sq:
            if not angle:
                yield sum(between) * 0.5 if len(control) == 1 else between[1]
                return
            directions = [atan2((b - a).imag, (b - a).real) for a, b in zip(points, points[1:])]
            turns = [abs((b - a + pi) % tau - pi) for a, b in zip(directions, directions[1:])]
            if len(control) == 1:
                if turns[0] < angle:
                    yield sum(between) * 0.5
                    return
            elif all(distance > 1e-30 for distance in deviations):
                if sum(turns) < angle:
                    yield between[1]
                    return
            elif turns[int(deviations[1] > deviations[0])] < angle:
                yield from control
                return
    else:
        fractions = [((p - start).conjugate() * chord).real / chord_sq if chord_sq else 0 for p in control]
        if all(0 < fraction < 1 for fraction in fractions):
            return
        distances = [abs(p - (start + max(0, min(1, fraction)) * chord)) ** 2
                     for p, fraction in zip(control, fractions)]
        largest = max(distances)
        if largest < tolerance:
            yield control[-1] if distances[-1] == largest else control[0]
            return
    inner = tuple((a + b) * 0.5 for a, b in zip(between, between[1:]))
    middle = sum(inner) * 0.5 if len(inner) == 2 else inner[0]
    if len(control) == 1:
        first, second = (start, between[0], middle), (middle, between[1], end)
    else:
        first = (start, between[0], inner[0], middle)
        second = (middle, inner[1], between[-1], end)
    yield from _curve_inner(first, tolerance, angle, depth + 1)
    yield from _curve_inner(second, tolerance, angle, depth + 1)


def _area(points):
    return sum((a.conjugate() * b).imag for a, b in zip(points, points[1:] + points[:1]))


def _paths(node, tolerance, angle=0):
    def value(name):
        return _number(node.get(name, ""))

    if node.tag == "rect":
        x, y, w, h = (value(name) for name in ("x", "y", "width", "height"))
        if w > 0 and h > 0:
            yield [complex(x, y), complex(x + w, y), complex(x + w, y + h), complex(x, y + h)], True
    elif node.tag == "line":
        yield [complex(value("x1"), value("y1")), complex(value("x2"), value("y2"))], False
    elif node.tag in ("polyline", "polygon"):
        coords = _numbers(node.get("points", ""))
        path = [complex(x, y) for x, y in zip(coords[::2], coords[1::2])]
        yield path if _area(path) >= 0 else path[::-1], node.tag == "polygon"
    elif node.tag == "path":
        contour, controls = [], []
        for kind, points in _path_segments(node.get("d", "")):
            if kind in ("M", "Z"):
                if contour:
                    yield contour if _area(controls) >= 0 else contour[::-1], kind == "Z"
                contour = [points[-1]] if kind == "M" else []
                controls = contour.copy()
                continue
            if not contour:
                contour = [points[0]]
                controls = contour.copy()
            controls.extend(points[1:])
            if kind in ("C", "S", "Q", "T"):
                contour.extend(_curve_inner(points, tolerance, angle))
            contour.append(points[-1])
        if contour:
            yield contour if _area(controls) >= 0 else contour[::-1], False


def _stroke_outline(points, closed, half, scale, cap, join, miter_limit, final_cap=None):
    vertices = []
    for point in points:
        if not vertices or abs(point - vertices[-1]) > 1e-14:
            vertices.append(point)
    if closed and len(vertices) > 1 and abs(vertices[0] - vertices[-1]) <= 1e-14:
        vertices.pop()
    if len(vertices) < 2:
        return
    closed = closed and len(vertices) > 2
    angular_step = 2 * acos(half / (half + 0.125 / scale))

    def arc(p, first, last, delta):
        yield p + first
        angle = atan2(first.imag, first.real)
        for i in range(1, 1 + int(delta / angular_step)):
            a = angle + angular_step * i
            yield p + half * complex(cos(a), sin(a))
        yield p + last

    def end_cap(p, other, style):
        direction = (other - p) / abs(other - p)
        normal = -1j * direction * half
        if style == "round":
            yield from arc(p, -normal, normal, pi)
        else:
            shift = direction * half if style == "square" else 0
            yield p - normal - shift
            if style == "triangle":
                yield p - direction * half
            yield p + normal - shift

    def side(path):
        for i in range(0 if closed else 1, len(path) if closed else len(path) - 1):
            before, p, after = path[i - 1], path[i], path[(i + 1) % len(path)]
            first, second = p - before, after - p
            len1, len2 = abs(first), abs(second)
            a, b = -1j * first * half / len1, -1j * second * half / len2
            cross = (first.conjugate() * second).imag
            dot = (first.conjugate() * second).real
            if abs(cross) < 1e-14 and dot >= 0:
                yield p + a
                continue
            if abs(cross) >= 1e-14:
                offset = a + first * ((b - a).conjugate() * second).imag / cross
            else:
                offset = None
            if cross < 0:
                # AGG 2.3 uses a fixed inner miter limit even for round outer joins.
                if offset is not None and abs(offset) <= half * (1 + 1 / 64):
                    yield p + offset
                else:
                    yield p + a
                    yield p + b
                continue
            limit = half * miter_limit
            bevel = abs((a + b) * 0.5)
            if join == "miter":
                if offset is not None and abs(offset) <= limit:
                    yield p + offset
                    continue
                if offset is not None and abs(offset) > bevel:
                    excess = (limit - bevel) / (abs(offset) - bevel)
                    yield p + a + (offset - a) * excess
                    yield p + b + (offset - b) * excess
                    continue
            elif scale * (half - bevel) < half / 1024:
                yield p + (offset if offset is not None else a)
                continue
            elif join == "round":
                delta = (atan2(b.imag, b.real) - atan2(a.imag, a.real)) % tau
                yield from arc(p, a, b, delta)
                continue
            yield p + a
            yield p + b

    if closed:
        yield list(side(vertices))
        yield list(side(vertices[::-1]))
    else:
        yield [*end_cap(vertices[0], vertices[1], cap), *side(vertices),
               *end_cap(vertices[-1], vertices[-2], final_cap or cap), *side(vertices[::-1])]


def _over(dst, index, rgb, opacity):
    if opacity:
        for channel, color in enumerate(rgb):
            old = dst[index + channel]
            dst[index + channel] = old + ((color - old) * opacity >> 8)
        alpha = dst[index + 3]
        dst[index + 3] = opacity + alpha - ((opacity * alpha + 255) >> 8)


def rasterize_svg(root, width, height, color):
    data = bytearray(width * height * 4)
    clip_width, clip_height = (width - 1) * 256, (height - 1) * 256

    def draw(paths, matrix, value, opacity):
        if value == "none" or opacity <= 0:
            return
        a, b, c, d, x, y = matrix
        contours = []
        for path in paths:
            transformed = [(a * p.real + c * p.imag + x, b * p.real + d * p.imag + y) for p in path]
            if len(transformed) >= 3 and all(isfinite(u * 256) and isfinite(v * 256) for u, v in transformed):
                fixed = [(_subpixel(u), _subpixel(v)) for u, v in transformed]
                clipped = _clip_polygon(fixed, clip_width, clip_height)
                if len(clipped) >= 3:
                    contours.append(clipped)
        if not contours:
            return
        rgb = color(value)
        alpha = int(min(1, opacity) * 255 + 0.5)
        full = bytes((*rgb, 255))
        for row, spans in _coverage_spans(*contours):
            if 0 <= row < height:
                base = row * width * 4
                for first, end, cover in spans:
                    left, right = max(0, first), min(width, end)
                    opacity = alpha * (cover + 1) >> 8
                    if left < right and opacity == 255:
                        data[base + left * 4:base + right * 4] = full * (right - left)
                    else:
                        for column in range(left, right):
                            _over(data, base + column * 4, rgb, opacity)

    def paint(node, matrix, inherited):
        matrix = _transforms(node.get("transform", ""), matrix)
        attrs = inherited | node.attrib
        if node.tag in ("svg", "g"):
            for child in node:
                paint(child, matrix, attrs)
            return
        a, b, c, d = matrix[:4]
        scale = sqrt(((a + c) ** 2 + (b + d) ** 2) / 2)
        if not scale or not isfinite(scale):
            return
        tolerance = (0.5 / scale) ** 2
        draw((path for path, _ in _paths(node, tolerance)), matrix, attrs.get("fill", "#000000"),
             _number(attrs.get("fill-opacity", "1")))
        stroke = attrs.get("stroke", "none")
        half = 0.5 * _number(attrs.get("stroke-width", "1"))
        if stroke != "none" and half > 0:
            angle = 0.2 if 2 * half * scale > 1 else 0
            cap, join = attrs.get("stroke-linecap", "butt"), attrs.get("stroke-linejoin", "miter")
            limit = _number(attrs.get("stroke-miterlimit", "4"))
            outlines = (outline for path, closed in _paths(node, tolerance, angle)
                        for outline in _stroke_outline(path, closed, half, scale, cap, join, limit))
            draw(outlines, matrix, stroke, _number(attrs.get("stroke-opacity", "1")))

    paint(root, _IDENTITY, {})
    return data
